"""混合检索器（管线 Retriever 钩子实现）。

将用户问题与规划步骤拼接为检索语句，委托 ``RagBackend.retrieve`` 取得结构化
分块，再拼接为上下文文本，供 Agent 编排管线「行动」阶段注入外部知识。

文本拼接属于呈现策略，与用哪套后端无关，抽成 ``format_context`` 供各处复用。
"""

import logging
from typing import Protocol

from app.core.config import settings
from app.rag.access import ReadScope
from app.rag.backend.base import RagBackend
from app.rag.context_builder import (
    FENCE_CLOSE,
    UNTRUSTED_PREAMBLE,
    ContextPayload,
    build_context,
    build_from_rag_text,
    render_block,
    structured_hits,
)
from app.rag.query_rewrite import query_rewrite_enabled, rewrite_query
from app.rag.retrieval_status import RetrievalOutcome, RetrievalStatus, classify
from app.rag.semantic_rerank import rerank_by_semantic_similarity, semantic_rerank_active
from app.rag.vectorstore.base import ChunkResult

logger = logging.getLogger(__name__)


class ParentExpander(Protocol):
    """RAG-030：对话父块受控展开回调协议（由 ``RAGService`` 在 Service 层实现）。

    接收阈值过滤后的子块，返回「子块 + 已授权 / 版本 / 注入复核且去重的父块」。
    Context Builder 不直接访问数据库，父块回查一律走此回调。
    """

    async def __call__(
        self, hits: list[ChunkResult], *, query: str = ""
    ) -> list[ChunkResult]: ...

# 前导说明的唯一定义在 app.rag.context_builder，避免两处围栏文案漂移。
_UNTRUSTED_PREAMBLE = UNTRUSTED_PREAMBLE


def format_context(chunks: list[ChunkResult]) -> str:
    """将检索命中拼接为管线可用的上下文字符串；无结果返回空串。

    命中一律包在不可信围栏内。注入块应在检索后处理中剔除，不依赖模型自觉。
    渲染与围栏拼接统一走 ``context_builder``，保证与按块预算组装出的文本同源。
    """
    if not chunks:
        return ""
    blocks = [render_block(idx, hit) for idx, hit in enumerate(chunks, 1)]
    return _UNTRUSTED_PREAMBLE + "\n\n".join(blocks) + "\n" + FENCE_CLOSE


def assemble_retrieval(
    retriever: object,
    snippet: str,
    memory: str = "",
    *,
    trust_structured: bool = True,
) -> ContextPayload:
    """把一次检索的结果按块预算组装成送模型的 RAG 段落（**唯一入口**）。

    所有真实编排路径都必须调它，否则「未选块不出现在来源」在那条路径上就是空话：

    - 自研管线 ``AgentPipeline._fill_retrieval``
    - LangGraph 短路径 ``app.agents.fast_path.iter_fast_path``
    - LangGraph Supervisor ``SupervisorGraph._retrieve``

    ``memory`` 是检索前已有的会话记忆（``state.context``）。两条分支都先按
    ``RAG_MEMORY_CONTEXT_CHARS`` 独立裁剪记忆，再按 ``RAG_CONTEXT_CHARS`` 选块——
    记忆与 RAG 各用各的预算，互不挤占。调用方传空串即不注入记忆。

    ``trust_structured=False`` 表示**本轮检索没有可信结果**（调用方已收敛为
    unavailable）：此时即便检索器上一轮残留了 ``last_hits``，也**不得**把它当本轮
    证据组装——直接走记忆-only 降级并把 ``last_selected`` 清空，否则会把陈旧命中
    渲染进模型、并在对外来源里跨轮泄漏（P2-01）。

    两条分支都写回 ``retriever.last_selected``：能证明就写真实选入列表，证明不了
    就写空列表——**绝不留下 None**，否则入口会回落全量 ``last_hits``，又变成
    「展示的来源多于实际证据」。

    结构化命中一块都装不下时记一条明确日志（预算值、块数、最大块长度），
    调用方据此向用户说明「证据超出预算」，而不是伪装成「没有资料」。
    """
    hits = structured_hits(retriever) if trust_structured else []
    if hits:
        payload = build_context(memory, hits)
        _set_last_selected(retriever, payload.selected)
        if not payload.selected:
            logger.warning(
                "rag_context_budget_exhausted budget=%s blocks=%s max_block_chars=%s",
                settings.RAG_CONTEXT_CHARS,
                len(hits),
                max(len(hit.content) for hit in hits),
            )
        elif payload.dropped:
            logger.info(
                "rag_context_budget_dropped selected=%s dropped=%s reasons=%s",
                len(payload.selected),
                len(payload.dropped),
                payload.drop_reasons,
            )
        return payload
    # 降级：拿不到结构化命中（自定义 Retriever 只给字符串）。围栏闭合由
    # build_from_rag_text 保证；来源无法证明，因此声明为空。
    payload = build_from_rag_text(memory, snippet)
    _set_last_selected(retriever, [])
    return payload


def _set_last_selected(retriever: object, selected: list[ChunkResult]) -> None:
    """回写「实际进入 payload 的命中」。对象可能没有该字段，用 setattr。"""
    setattr(retriever, "last_selected", selected)


class HybridRetriever:
    """面向管线协议的混合检索器：``retrieve(query, plan) -> 上下文文本``。"""

    def __init__(
        self,
        backend: RagBackend,
        tenant_id: str,
        top_k: int = 5,
        read_scope: ReadScope | None = None,
        parent_expander: ParentExpander | None = None,
    ) -> None:
        self.backend = backend
        self.tenant_id = tenant_id
        self.top_k = top_k
        # 鉴权主体的有效读范围；None 等同同租户全可读，不构成 uploader 隔离。
        self.read_scope = read_scope
        # RAG-030：对话父块受控展开回调。协议为
        # ``async def expander(kept: list[ChunkResult], *, query: str) -> list[ChunkResult]``，
        # 由 ``RAGService.make_retriever`` 绑定到 ``_expand_parent_chunks``（Service 层，
        # 持 session，负责授权 / 版本 / 注入复核与去重）。None = 旧读路径（子块 only）。
        # Context Builder 不直接访问数据库，父块回查一律走此回调。
        self.parent_expander = parent_expander
        self.last_hits: list[ChunkResult] = []
        # 上一次检索中**实际进入模型 payload** 的命中。由管线在按块预算组装后
        # 回写（见 app.agents.pipeline._fill_retrieval）。``last_hits`` 是阈值过滤
        # 后的全部命中，两者不等：预算挤掉的块只在 last_hits 里。
        # None 表示这次检索还没有组装过 payload，读来源时回落 last_hits。
        self.last_selected: list[ChunkResult] | None = None
        # 上一次检索的终态。入口据此决定「是否必须向用户披露」，
        # 不能只靠解析返回文本来猜。
        self.last_status: RetrievalStatus = RetrievalStatus.NO_HIT
        self.last_outcome: RetrievalOutcome = RetrievalOutcome(
            status=RetrievalStatus.NO_HIT, backend=getattr(backend, "name", "")
        )

    async def retrieve(self, query: str, plan: str) -> str:
        """返回与问题相关的外部上下文文本。

        命中经稠密相似度阈值（``RAG_MIN_SIMILARITY``）过滤；全部被过滤且原本
        有命中时返回明确拒答提示，不硬凑回答。无结果返回空串。

        检索没跑完（嵌入 / 向量库 / 后端异常）时**不向上抛出**：异常只会让
        请求整体失败，用户得不到任何说明。改为收敛为 ``unavailable`` 状态并
        由入口强制披露，日志保留完整堆栈。
        """
        if query_rewrite_enabled():
            query = rewrite_query(query).text
        search_text = f"{query}\n{plan}".strip() if plan else (query or "").strip()
        if not search_text:
            self._settle(RetrievalOutcome(status=RetrievalStatus.NO_HIT, hits=[]))
            return ""
        error_type = ""
        results: list[ChunkResult] = []
        try:
            raw = await self.backend.retrieve(
                search_text,
                tenant_id=self.tenant_id,
                top_k=self.top_k,
                read_scope=self.read_scope,
            )
            # 返回值校验也在收敛边界内：后端违约返回 None / 不可迭代时
            # list() 抛 TypeError，被同一处收敛为 unavailable。若在边界外迭代，
            # 状态会停留在一个误导性的旧值上。
            results = list(raw)
            # 语义重排只调整已截断候选的顺序，不增删条目，阈值过滤与父块展开语义不变。
            if semantic_rerank_active(self.tenant_id):
                results = rerank_by_semantic_similarity(results)
        except Exception as exc:  # noqa: BLE001 — 任何检索故障都收敛为 unavailable
            error_type = type(exc).__name__
            logger.exception(
                "rag_retrieval_unavailable exception_type=%s tenant=%s",
                error_type,
                self.tenant_id,
            )
        threshold = settings.RAG_MIN_SIMILARITY
        kept = [hit for hit in results if hit.similarity >= threshold]
        # RAG-030：阈值过滤后再受控展开父块。父块继承触发子块的 similarity，不单独
        # 评分、不单独进候选，因此不可能让低分文档的父块越阈；展开在 Service 层
        # （``_expand_parent_chunks``）重做授权 / 版本 / 注入复核并去重。展开失败时
        # 回退到已通过 SQL 过滤与阈值的安全子块，不向上炸、不丢证据。
        expanded = await self._expand_parents(kept, search_text)
        dropped = len(results) - len(kept)
        status = classify(error_type=error_type, candidates=len(results), kept=len(kept))
        if dropped > 0:
            logger.info(
                "rag_low_similarity_filtered kept=%s/%s dropped=%s threshold=%s",
                len(kept),
                len(results),
                dropped,
                threshold,
            )
        outcome = RetrievalOutcome(
            status=status,
            hits=list(expanded),
            dropped_by_threshold=max(0, dropped),
            backend=getattr(self.backend, "name", ""),
            error_type=error_type,
        )
        self._settle(outcome)
        if error_type:
            # 检索未完成：不注入任何资料，也不冒充「没有相关资料」。
            return ""
        if expanded:
            return format_context(expanded)
        # 全部被低分过滤：拒答，给出明确提示语，不硬凑。
        if results:
            return settings.RAG_REFUSE_MESSAGE
        return ""

    async def _expand_parents(
        self, kept: list[ChunkResult], query: str
    ) -> list[ChunkResult]:
        """RAG-030：对阈值过滤后的子块受控展开父块。

        - 未绑定 ``parent_expander``（开关关闭 / 旧读路径）或 ``kept`` 为空：原样返回，
          不触发任何数据库回查。
        - expander 正常返回：用其结果（已授权 / 版本 / 注入复核 + 去重 + 定位元信息）。
        - expander 抛异常：记 warning 并回退到原 ``kept``——父块是「证据增强」，
          其回查失败不应让整条对话检索失败，也不应丢掉已通过 SQL 过滤与阈值的子块。
        """
        expander = self.parent_expander
        if expander is None or not kept:
            return kept
        try:
            expanded = await expander(kept, query=query)
        except Exception:  # noqa: BLE001 — 父块回查失败降级为子块 only
            logger.exception(
                "dialog_parent_expansion_failed_falling_back_to_child_hits tenant=%s",
                self.tenant_id,
            )
            return kept
        return list(expanded)

    def _settle(self, outcome: RetrievalOutcome) -> None:
        """写入上一次检索的终态与命中，供入口读取。"""
        self.last_outcome = outcome
        self.last_status = outcome.status
        self.last_hits = list(outcome.hits)
        # 每次检索都先把「已选入」清空，避免上一轮的 selected 残留到这一轮。
        self.last_selected = None

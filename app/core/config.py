"""应用配置。

基于 pydantic-settings，支持从环境变量 / .env 文件加载。
设计原则：
- 所有密钥类配置（JWT 密钥、LLM API Key）仅通过环境变量注入，不写代码默认值；
- 配置集中管理，业务代码通过 ``get_settings()`` 读取，避免硬编码；
- 生产环境（ENV=production）下由安全校验强制要求关键配置。
"""

import functools
import logging
import os
from pathlib import Path

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.security.secret_storage import (
    API_KEY_FIELDS,
    MASTER_KEY_ENV,
    PREFIX,
    SecretStorageError,
    decrypt_secret,
)

# 项目根目录下的 .env（相对路径会随进程工作目录变化，这里固定为绝对路径）
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_ENV_FILE = _PROJECT_ROOT / ".env"

logger = logging.getLogger(__name__)

#: 退避抖动的默认比例（±）。``RetryPolicy.jitter`` 的默认值与「总时限能否放下一次
#: 退避」的启动校验都取自这里，避免两处常量漂移。
RETRY_BACKOFF_JITTER_RATIO = 0.2


def retrieval_retry_effectively_disabled(
    *,
    deadline_seconds: float,
    max_attempts: int,
    backoff_base: float,
    backoff_max: float,
    enabled: bool = True,
    jitter: float = RETRY_BACKOFF_JITTER_RATIO,
) -> bool:
    """判断在当前配置下「有限退避重试」是否**实际不会发生**。

    判据（写死在这里，别处不得另算）：第一次退避等待的上界
    ``min(base, max) * (1 + jitter)`` 必须**严格小于**总时限，否则第一次失败后
    必然走进「预算不够等 → 放弃」分支，一次重试都不会发生。

    这是配置层的静态判据，与运行期 ``retry_async`` 的 ``give_up_budget`` 分支
    同源：后者比较的是「实际剩余预算」，这里比较的是「最坏情况下的初始预算」。
    二者由 ``test_deadline_backoff_constraint_*`` 一致性用例守护。

    注：``backoff_base<=0`` 表示**零退避**——``first_wait_upper=0 < deadline`` 本就
    返回 False（重试有效），运行期 ``wait=0`` 也视为「立即重试」而非「放弃」。
    这不是「重试被禁用」，不要把它写进告警口径。
    """
    if not enabled or max(1, int(max_attempts)) <= 1:
        return True
    if deadline_seconds <= 0:
        # 关闭时限时每次 attempt 都能打出去，重试本身有效（只是不再限时）。
        return False
    first_wait_upper = min(backoff_base, backoff_max) * (1.0 + jitter)
    return first_wait_upper >= deadline_seconds


class Settings(BaseSettings):
    """全局应用配置。

    字段命名使用大写，pydantic-settings 默认按字段名（大小写不敏感）映射环境变量。
    """

    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        hide_input_in_errors=True,
    )

    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings,
    ):
        def checked_persisted(source):
            values = source()
            if any(str(name).upper() == MASTER_KEY_ENV for name in values):
                raise SecretStorageError("Encryption key must be injected independently of dotenv")
            for name, value in values.items():
                if str(name).upper() in API_KEY_FIELDS and value:
                    if not isinstance(value, str) or not value.startswith(PREFIX):
                        raise SecretStorageError("Persisted API credentials must be encrypted")
                    decrypt_secret(str(name).upper(), value, os.environ.get(MASTER_KEY_ENV, ""))
            return values
        return (
            init_settings, env_settings,
            lambda: checked_persisted(dotenv_settings),
            lambda: checked_persisted(file_secret_settings),
        )

    @model_validator(mode="before")
    @classmethod
    def _decrypt_credentials(cls, values):
        if isinstance(values, dict):
            values = dict(values)
            for field in API_KEY_FIELDS:
                value = values.get(field)
                if isinstance(value, str) and value.startswith("enc:"):
                    values[field] = decrypt_secret(field, value, os.environ.get(MASTER_KEY_ENV, ""))
        return values

    # ── 应用 ──
    APP_NAME: str = "ai-assistant"
    APP_VERSION: str = "0.1.0"
    ENV: str = "development"  # development | production
    DEBUG: bool = False

    # 是否由本进程托管 frontend/dist 构建产物（单进程同时提供 API 与界面）。
    # 默认关闭：GET / 是既有的服务信息 JSON 契约，是否改为返回前端入口应取决于
    # 部署意图，而不是磁盘上恰好有没有构建产物——后者会让接口行为随本地构建
    # 状态漂移，测试也无法稳定断言。
    SERVE_FRONTEND: bool = False

    # ── 数据库 ──
    DATABASE_URL: str = "sqlite:///./data/ai_assistant.db"
    DB_ECHO: bool = False

    @field_validator("DATABASE_URL", mode="after")
    @classmethod
    def _anchor_default_database(cls, value: str) -> str:
        """Keep the default application database independent of the launch directory."""
        if value in {"sqlite:///./data/ai_assistant.db", "sqlite:///data/ai_assistant.db"}:
            return "sqlite:///" + (_PROJECT_ROOT / "data" / "ai_assistant.db").as_posix()
        return value

    # 零费用评测任务执行器；真实模型模式仍由业务预算策略拒绝。
    EVALUATION_JOB_MAX_CONCURRENCY: int = Field(default=1, ge=1, le=8)
    EVALUATION_JOB_TIMEOUT_SECONDS: int = Field(default=900, ge=30, le=7200)
    EVALUATION_QUALITY_ENABLED: bool = False
    EVALUATION_PRICE_BASE_URL: str = ""
    EVALUATION_PRICE_MODEL: str = ""
    EVALUATION_PRICE_REFERENCE: str = ""
    EVALUATION_INPUT_YUAN_PER_MTOK: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    EVALUATION_OUTPUT_YUAN_PER_MTOK: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    EVALUATION_EMBEDDING_PRICE_BASE_URL: str = ""
    EVALUATION_EMBEDDING_PRICE_MODEL: str = ""
    EVALUATION_EMBEDDING_PRICE_REFERENCE: str = ""
    EVALUATION_EMBEDDING_YUAN_PER_MTOK: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    RUN_HISTORY_RETENTION_DAYS: int = Field(default=30, ge=1, le=365)
    RUN_HISTORY_MAX_EVENTS: int = Field(default=200, ge=1, le=1000)

    # ── 安全 / JWT ──
    JWT_SECRET_KEY: str = "change-me-in-production-use-a-random-secret"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    AUTH_ENABLED: bool = True

    # ── 邀请码默认值 ──
    # 新邀请码使用这些默认角色、有效期和次数；已发出的邀请码不受后续改动影响。
    INVITE_DEFAULT_ROLE: str = "member"
    INVITE_EXPIRE_DAYS: int = Field(default=7, ge=1, le=365)
    INVITE_MAX_USES: int = Field(default=1, ge=1, le=10000)

    # ── 初始管理员（首次引导用，生产建议创建后移除）──
    INITIAL_ADMIN_USERNAME: str = ""
    INITIAL_ADMIN_PASSWORD: str = ""
    INITIAL_ADMIN_EMAIL: str = ""
    INITIAL_SYSTEM_PASSWORD: str = ""
    INITIAL_CULTURE_PASSWORD: str = ""

    # ── CORS ──
    CORS_ORIGINS: str = "*"  # 逗号分隔；生产环境应显式指定，禁止 *

    # ── 服务器 ──
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    LOG_LEVEL: str = "INFO"
    # 相对路径相对项目根目录。本地进程与容器都写这个文件。
    LOG_FILE: str = "logs/app.log"

    # ── LLM 提供商 ──
    # 以下为代码默认值，运行时会被 .env / 环境变量覆盖
    LLM_PROVIDER: str = "openai"  # openai | ollama | mock（兼容 OpenAI 接口的均可）
    LLM_BASE_URL: str = "https://api.deepseek.com/v1"
    LLM_API_KEY: str = Field(default="", repr=False, exclude=True)
    LLM_DEFAULT_MODEL: str = "deepseek-chat"
    LLM_TEMPERATURE: float = 0.7
    # Process caches are opt-in, bounded, and restricted to authenticated requests.
    LLM_RESPONSE_CACHE_ENABLED: bool = False
    RETRIEVAL_CACHE_ENABLED: bool = False
    CACHE_TTL_SECONDS: float = Field(default=60.0, gt=0, le=3600, allow_inf_nan=False)
    CACHE_MAX_ENTRIES: int = Field(default=256, ge=1, le=10000)
    CACHE_MAX_BYTES: int = Field(default=8 * 1024 * 1024, ge=1, le=64 * 1024 * 1024)
    CACHE_MAX_ENTRY_BYTES: int = Field(default=256 * 1024, ge=1, le=64 * 1024 * 1024)

    @field_validator(
        "CACHE_TTL_SECONDS", "CACHE_MAX_ENTRIES", "CACHE_MAX_BYTES", "CACHE_MAX_ENTRY_BYTES", mode="before"
    )
    @classmethod
    def _cache_numeric_types(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("cache budgets must be numeric, not boolean")
        return value

    @model_validator(mode="after")
    def _cache_size_budget(self) -> "Settings":
        if self.CACHE_MAX_ENTRY_BYTES > self.CACHE_MAX_BYTES:
            raise ValueError("CACHE_MAX_ENTRY_BYTES must not exceed CACHE_MAX_BYTES")
        return self
    LLM_MAX_TOKENS: int = 2048
    LLM_TIMEOUT: float = 60.0
    # 第二家。密钥为空表示没有兜底。
    LLM_FALLBACK_PROVIDER: str = "openai"
    LLM_FALLBACK_BASE_URL: str = ""
    LLM_FALLBACK_API_KEY: str = Field(default="", repr=False, exclude=True)
    LLM_FALLBACK_MODEL: str = ""
    # 意图分流。密钥为空表示复用对话主配置。
    LLM_INTENT_PROVIDER: str = ""
    LLM_INTENT_BASE_URL: str = ""
    LLM_INTENT_API_KEY: str = Field(default="", repr=False, exclude=True)
    LLM_INTENT_MODEL: str = ""
    # 失败后的尝试顺序。只认 chat、intent、fallback。
    LLM_CHAT_FALLBACK_CHAIN: str = "chat,fallback"
    LLM_INTENT_FALLBACK_CHAIN: str = "intent,chat,fallback"
    # Optional experiment only. Default remains off so simple routes keep
    # the chat-tier generation model until a real-model comparison is authorized.
    LLM_MODEL_TIER_ROUTING_ENABLED: bool = False
    # 重排仅登记独立配置，不自动启用检索路径或套用 chat 协议。
    LLM_RERANK_PROVIDER: str = ""
    LLM_RERANK_BASE_URL: str = ""
    LLM_RERANK_API_KEY: str = Field(default="", repr=False, exclude=True)
    LLM_RERANK_MODEL: str = ""
    LLM_CIRCUIT_FAILURE_THRESHOLD: int = Field(default=3, ge=1, le=100)
    LLM_CIRCUIT_COOLDOWN_SECONDS: float = Field(default=30.0, gt=0, le=3600, allow_inf_nan=False)

    @field_validator("LLM_CIRCUIT_FAILURE_THRESHOLD", "LLM_CIRCUIT_COOLDOWN_SECONDS", mode="before")
    @classmethod
    def _circuit_numeric_types(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("circuit budgets must be numeric, not boolean")
        return value

    # ── 模型能力契约与调用预算（RAG-028）──
    # 护栏在**每次真实请求发出前**核对：实际 payload + 输出预留 + 余量 ≤ 已验证上下文窗口。
    # 计数优先用官方计数器，没有官方计数器时用经校准的保守估算，并把方法名写进结果。
    LLM_CAPABILITY_GUARD_ENABLED: bool = True
    # 运营者声明：模型不在已核对能力表内时，必须显式登记窗口与最大输出才放行。
    # 格式：model=窗口:最大输出，多项用逗号分隔，例：my-model=32768:4096
    LLM_CAPABILITY_DECLARED: str = ""
    # 声明的依据来源（与声明同时填写，用于追溯依据，不填则声明不生效）
    LLM_CAPABILITY_DECLARED_SOURCE: str = ""
    # 预算余量：覆盖消息框架、工具描述等计数误差
    LLM_BUDGET_SAFETY_MARGIN: int = 512
    # max_tokens 未显式给出时，按此值预留输出（与 LLM_MAX_TOKENS 同量级）
    LLM_OUTPUT_RESERVE_TOKENS: int = 2048

    # ── 嵌入模型（RAG 检索）──
    # 默认使用阿里通义千问（DashScope 兼容模式）：与 OpenAI 的 /embeddings 协议一致。
    # 因 DeepSeek 不提供嵌入接口，向量模型与对话模型可以是不同厂商。
    RAG_ENABLED: bool = True  # 是否将检索上下文注入对话管线
    EMBEDDING_PROVIDER: str = "openai"  # openai | ollama | mock（千问走 openai 兼容模式）
    EMBEDDING_BASE_URL: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    EMBEDDING_API_KEY: str = Field(default="", repr=False, exclude=True)
    EMBEDDING_MODEL: str = "text-embedding-v3"  # 千问通用向量模型
    # 必须与模型实际返回维度一致：text-embedding-v3 默认 1024（可选 1024/768/512）
    EMBEDDING_DIM: int = 1024
    # 单次 /embeddings 请求的文本条数。DashScope text-embedding-v3/v4 上限为 10。
    EMBEDDING_BATCH_SIZE: int = 10
    # 单次嵌入 HTTP 超时（秒）。嵌入是短请求，不该复用 LLM_TIMEOUT（对话生成
    # 需要长输出，60s 合理）；且它必须能被下面的检索总时限夹住。
    # 注意：写入 / 导入 / 重建索引路径同样使用这个超时（它们是同一个 provider）。
    EMBEDDING_TIMEOUT_SECONDS: float = 15.0
    # 索引身份（ADR-0008）：换模型或改归一化/度量都要换索引，不能原地混写。
    EMBEDDING_INDEX_VERSION: str = "1"  # 显式索引版本，重建新索引时递增
    # 下面两项**只接受当前真实生效的那一组**（l2 / cosine）：实现固定按它们执行，
    # 其它取值会在索引身份构造时直接报 IndexIdentityError（摄取与检索一起失败），
    # 不存在「登记了一套、实际按另一套算」的中间态。要支持别的值，先实现对应行为。
    EMBEDDING_NORMALIZATION: str = "l2"
    EMBEDDING_METRIC: str = "cosine"

    # ── 检索调用韧性（RAG-038）：总时限 + 有限退避 + 取消传播 ──
    # 一次检索 = 嵌入 + 向量检索，**共用**这一个总预算，而不是每个子调用各一个。
    # 依赖方抖动时宁可「体面失败 + 明确披露」，也不要把整个请求拖死。
    RAG_RETRIEVAL_RESILIENCE_ENABLED: bool = True
    # 总时限（秒）。0 或负数 = 关闭时限与重试（休眠/无网排障用）。
    RAG_RETRIEVAL_DEADLINE_SECONDS: float = 8.0
    # 单个子调用的最大尝试次数（**含首次**）。3 = 最多 2 次重试；
    # 只对连接错误 / 读超时 / 429 / 5xx 重试，4xx 与业务错误一律只打一次。
    RAG_RETRIEVAL_MAX_ATTEMPTS: int = 3
    # 退避基数与上限（秒）：第 n 次失败等 base * 2**(n-1)，夹到 max，再叠抖动。
    # ⚠️ 约束：总时限必须**严格大于**「第一次退避等待的上界」
    # min(base, max) * (1 + RETRY_BACKOFF_JITTER_RATIO)，否则第一次失败后必然走
    # 「预算不够等 → 放弃」，一次重试都不会发生（启动告警会明确指出）。
    RAG_RETRIEVAL_BACKOFF_BASE_SECONDS: float = 0.2
    RAG_RETRIEVAL_BACKOFF_MAX_SECONDS: float = 1.5
    # 嵌入**单批**的写入侧预算（秒）。未绑定检索 deadline 时（导入 / 重建索引 /
    # 语义切分等写入路径）每批各拿一个，不复用上面的检索总时限——写入一通调用
    # 可能含几十批，用 8s 的检索预算覆盖整通会把正常导入打断（RAG-038 复审 High-01）。
    # 0 或负数 = 写入侧不限时（只受 EMBEDDING_TIMEOUT_SECONDS 约束）。
    RAG_EMBED_BATCH_DEADLINE_SECONDS: float = 20.0

    # ── 向量库与检索 ──
    RAG_VECTOR_STORE: str = "milvus"  # milvus | local（仅显式离线评测/隔离测试）
    RAG_CHUNK_SIZE: int = 500  # 分块字符数上限
    RAG_CHUNK_OVERLAP: int = 64  # 分块重叠字符数
    # 默认切分策略：structured | paragraph | sliding_window | token_aware |
    # semantic | parent_child | auto（按文档特征路由）
    RAG_CHUNK_STRATEGY: str = "structured"
    # ── RAG-031 LLM 辅助切分边界（默认关闭）──
    # 结构保护之后，对正文间隙的主题边界让 LLM 只建议「句子序号」，代码按序号切取原文；
    # 坏 JSON / 注入 / 超时 / 预算耗尽一律规则降级，不改写原文、不阻塞摄取。
    RAG_LLM_BOUNDARY_ENABLED: bool = False
    # 单次发给模型的正文片段上限（字符）。超过则该间隙不调用模型，规则切分。
    RAG_LLM_BOUNDARY_MAX_CHARS: int = 1500
    # 单篇文档最多发起几次边界建议调用（费用护栏）。
    RAG_LLM_BOUNDARY_MAX_CALLS: int = 3
    # 模型输出预留 token（边界序号数组很短）。
    RAG_LLM_BOUNDARY_MAX_OUTPUT_TOKENS: int = 256
    # 单次边界建议调用超时（秒）。
    RAG_LLM_BOUNDARY_TIMEOUT_SECONDS: float = 15.0
    # ── RAG-040 章节摘要（默认关闭；派生数据，不进检索向量，不替代原文块）──
    # 章节摘要是可选、版本绑定的派生数据；原文仍是事实与引用依据（ADR-0005 §3/§9）。
    RAG_SECTION_SUMMARY_ENABLED: bool = False
    # 单任务最多发起几次摘要调用（费用护栏）。
    RAG_SECTION_SUMMARY_MAX_CALLS: int = 8
    # 单批正文字符上限：大章节超此值切批逐批摘要后合并。
    RAG_SECTION_SUMMARY_MAX_CHARS_PER_BATCH: int = 4000
    # 单条摘要输出预留 token。
    RAG_SECTION_SUMMARY_MAX_OUTPUT_TOKENS: int = 256
    # 单次摘要调用超时（秒）。
    RAG_SECTION_SUMMARY_TIMEOUT_SECONDS: float = 20.0
    RAG_TOP_K: int = 5  # 每次检索返回的最大块数
    RAG_MIN_SIMILARITY: float = 0.4  # 稠密相似度低于该值可少返回或全不返回（0.4 为 2026-10-02 拍板阈值）
    # 全被低分过滤时的拒答提示
    RAG_REFUSE_MESSAGE: str = (
        "未检索到足够相关的知识库资料，未能给出可靠答案。"
        "请补充关键词，或确认相关资料已上传至知识库。"
    )
    # 只控制「面向用户的提示层」：关闭后不再给模型注入披露指令，
    # 也不再前置披露语、不再做全低分终态拒答（等同 RAG-037 之前的旧行为）。
    # 检索状态本身（ok / no_hit / below_threshold / unavailable）仍照常记录与暴露。
    RAG_STATUS_NOTICE_ENABLED: bool = True
    # 零候选时的披露语：允许基于模型知识作答，但须声明未使用知识库内容。
    RAG_NO_HIT_NOTICE: str = (
        "知识库中没有检索到与问题相关的资料。"
        "本次回答未使用知识库内容，属于模型自身知识，不能当作知识库结论引用。"
    )
    # 检索未完成（嵌入 / 向量库 / 后端异常）时给模型的指令：必须说明检索不可用。
    RAG_UNAVAILABLE_NOTICE: str = (
        "知识库检索服务当前不可用，本次没有取得任何知识库资料。"
        "必须明确告知用户检索失败，不得把模型自身知识包装成知识库结论。"
    )
    # 上面两条是给模型的指令，下面是应用层确定性前置到最终回复的面向用户文案。
    # 两者必须分开：指令用于约束生成，前置文案用于保证「不冒充」不依赖模型服从。
    RAG_NO_HIT_REPLY: str = "【提示】知识库中没有检索到相关资料，以下回答基于模型自身知识，不是知识库结论。"
    RAG_UNAVAILABLE_REPLY: str = "【提示】知识库检索服务当前不可用，以下回答不含知识库内容。"
    RAG_HYBRID_RRF_K: int = 60  # 倒数排名融合（RRF）的常数 k
    # 语义重排：对已截断混合候选按稠密相似度重排，只改顺序不增删候选。
    # 默认关闭；开启后按租户百分比灰度（桶位由租户 ID 哈希确定）。
    RAG_SEMANTIC_RERANK_ENABLED: bool = False
    RAG_SEMANTIC_RERANK_GRAY_PERCENT: int = 100
    # 检索过取倍数：先取 top_k * N，再剔除注入块后截断到 top_k。
    RAG_RETRIEVAL_CANDIDATE_MULTIPLIER: int = 3
    # 检索后剔除高置信度 Prompt Injection 分块。关闭则仅保留不可信围栏。
    RAG_DROP_INJECTED_CHUNKS: bool = True
    # 知识库读范围：tenant=同租户当前版本（ADR-0001 To-Be）；uploader=回滚到上传者私有。
    RAG_KB_SCOPE: str = "tenant"
    RAG_RESOURCE_ACL_ENABLED: bool = False
    # 注入管线时记忆 / RAG 各自的字符预算，防止一侧挤掉另一侧。
    RAG_MEMORY_CONTEXT_CHARS: int = 2000
    RAG_CONTEXT_CHARS: int = 6000
    # ADR-0003：按生效日期过滤。生产默认开启，按查询日检索已生效版本与到期预告；官方 35 条门槛评测仍冻结为关闭。
    RAG_EFFECTIVE_DATE_FILTER: bool = True
    # RAG 切分/检索策略后端：native（自研，默认）| langchain | llamaindex
    RAG_BACKEND: str = "native"
    # LangChain TextSplitter 类型（当前仅 recursive）
    RAG_LANGCHAIN_SPLITTER: str = "recursive"
    # LlamaIndex NodeParser 类型：sentence | markdown
    RAG_LLAMAINDEX_SPLITTER: str = "sentence"
    # 异步导入平台：后台扫描导入任务并处理文件 / URL / 重解析。
    RAG_IMPORT_ENABLED: bool = True
    RAG_IMPORT_INTERVAL_SECONDS: float = 3.0
    RAG_IMPORT_FETCH_TIMEOUT: float = 30.0
    # 单进程所有执行入口共用并发上限；每轮批次数与并发数分别控制。
    RAG_IMPORT_MAX_CONCURRENCY: int = Field(default=2, ge=1, le=1000)
    RAG_IMPORT_BATCH_SIZE: int = Field(default=2, ge=1, le=1000)
    # 单文件上传上限（字节）。默认 10 MiB。等于上限可以上传，超过则拒绝。
    RAG_UPLOAD_MAX_BYTES: int = 10 * 1024 * 1024
    # 允许的扩展名，逗号分隔，不带点。只看文件名的最后一个后缀。
    RAG_UPLOAD_ALLOWED_EXTENSIONS: str = (
        "txt,md,json,xml,csv,doc,xls,ppt,docx,xlsx,pptx,pdf"
    )
    RAG_OCR_ENABLED: bool = False
    RAG_OCR_PROVIDER: str = "tesseract"
    RAG_OCR_LANGUAGES: str = "chi_sim+eng"
    RAG_OCR_TIMEOUT_SECONDS: float = 60.0
    RAG_OCR_BASE_URL: str = ""
    RAG_OCR_API_KEY: str = Field(default="", repr=False, exclude=True)
    RAG_OCR_MODEL: str = ""

    # ── Agent 工具调用（Function Calling）──
    # 「行动」阶段单次对话最多执行的工具调用次数（PRD §5.1.3 max_tool_calls=10）。
    # 范围 1~100；达到上限后停止工具行动并在最终回复前说明（PAGT-003）。
    AGENT_MAX_TOOL_ROUNDS: int = Field(default=10, ge=1, le=100)

    # ── 技能系统（Skill System）──
    # YAML 声明式技能注册，Agent 按条件匹配激活（Prompt 注入 / 工具模式）
    SKILL_ENABLED: bool = True  # 是否启用技能系统
    SKILL_DIRS: str = ""  # 自定义技能目录（逗号分隔）；为空时仅使用内置技能

    # ── 记忆系统（Memory System）──
    # 对话窗口管理 + LLM 压缩，超长对话自动摘要保留关键信息
    MEMORY_ENABLED: bool = True  # 是否启用记忆系统
    MEMORY_WINDOW_SIZE: int = 20  # 对话窗口大小（最多保留最近 N 轮）
    MEMORY_COMPRESSION_THRESHOLD: int = 30  # 压缩阈值（超过此数量触发 LLM 压缩）
    MEMORY_STRATEGY: str = "summary"  # 压缩策略：summary | key_points | none
    MEMORY_MAX_SUMMARY_CHARS: int = 2000  # 压缩摘要最大字符数
    MEMORY_KEEP_RECENT: int = 5  # 压缩时保留最近 N 轮不压缩
    MEMORY_CROSS_SESSION_ENABLED: bool = False  # 关闭时停止跨会话读写，已写入的记录保留
    MEMORY_CROSS_SESSION_TOP_K: int = Field(default=3, ge=1, le=10)
    MEMORY_SNAPSHOT_RETENTION_DAYS: int = Field(default=30, ge=1, le=365)

    # ── 审计日志（Audit Log）──
    # 可审计事件记录：DB 持久化 + structlog 降级，Admin API 查询/过滤/分页
    AUDIT_ENABLED: bool = True  # 是否启用审计日志
    AUDIT_RETENTION_DAYS: int = Field(default=90, ge=90)  # 在线保留天数，不能少于 90 天
    AUDIT_ARCHIVE_DIR: str = "data/audit-archive"  # 超期记录归档目录，相对路径以项目根为准

    # ── 进化系统（Evolution）──
    # Reflect 异步反思 + 夜间蒸馏调度器，Agent 自我改进闭环
    EVOLUTION_ENABLED: bool = False  # 是否启用进化系统（默认关闭，需显式开启）
    EVOLUTION_REFLECT_ENABLED: bool = True  # 对话结束后是否触发异步反思
    EVOLUTION_REFLECT_ASYNC: bool = True  # 反思是否异步执行（不阻塞对话响应）
    EVOLUTION_REFLECT_BUDGET_MAX_LLM_CALLS: int = 1  # 单次反思最多调用模型的次数

    # ── 安全治理（Security）──
    # 6 层防护：输入过滤 / 输出过滤 / Prompt 注入检测 / 日志脱敏 / 速率限制
    SECURITY_ENABLED: bool = True  # 是否启用安全治理
    SECURITY_INPUT_FILTER: bool = True  # 输入过滤（PII 检测 + 敏感词）
    SECURITY_OUTPUT_FILTER: bool = True  # 输出过滤（有害内容检测）
    SECURITY_INJECTION_DETECTION: bool = True  # Prompt 注入检测
    SECURITY_LOG_SANITIZE: bool = True  # 日志脱敏
    SECURITY_RATE_LIMIT: bool = False  # 速率限制（默认关闭，按需开启）
    SECURITY_RATE_LIMIT_RATE: float = 60.0  # 每秒补充 token 数
    SECURITY_RATE_LIMIT_CAPACITY: float = 60.0  # 桶容量
    SECURITY_INJECTION_THRESHOLD: float = 0.5  # 注入检测置信度阈值
    SECURITY_BLOCK_ON_INJECTION: bool = False  # 检测到注入时是否阻断（默认仅告警）

    # ── 调试与追踪（Debug / Trace）──
    # Agent 管线执行全链路追踪，开发者模式查看完整工具调用与阶段耗时
    DEBUG_ENABLED: bool = False  # 是否启用调试模式（全局开关）
    DEBUG_TRACE_MAX_SIZE: int = 100  # 内存中保留最近 N 条 trace

    # ── 代码沙箱（Code Sandbox）──
    # 四层防护：AST 白名单 → 进程隔离 → 资源限制 → 超时 Kill
    SANDBOX_ENABLED: bool = True  # 是否启用代码沙箱工具（关闭后 code_sandbox 不注册）
    SANDBOX_TIMEOUT_SECONDS: float = 30.0  # 单次执行最大秒数
    SANDBOX_MAX_MEMORY_MB: int = 256  # 最大内存（MB）
    SANDBOX_MAX_CPU_SECONDS: int = 10  # 最大 CPU 时间（秒）
    SANDBOX_MAX_OUTPUT_CHARS: int = 100_000  # stdout+stderr 最大字符数
    SANDBOX_MAX_DISK_MB: int = 50  # 最大写入磁盘量（MB）

    # ── Agent 编排与质量 ──
    # 编排实现：self（自研五阶段管线，默认）| langgraph（LangGraph Supervisor 子编排）
    # LangGraph 仅覆盖「多 Agent 协作」这一层，由本开关切换，不影响自研路径。
    AGENT_ORCHESTRATION: str = "self"
    AGENT_QUALITY_GATE_ENABLED: bool = False  # 质量门：低于阈值触发自纠错（默认关闭）
    AGENT_QUALITY_THRESHOLD: float = 0.6  # 质量门合格阈值
    AGENT_MAX_REVISIONS: int = 2  # 「行动」草稿不合格时的最大自纠错轮数

    # ── Agent 运行时状态持久化（PAGT-006，ADR-0010 决定3）──
    # 仅在工具轮/终态写 checkpoint，不逐 token、不逐 LLM 阶段写。
    AGENT_STATE_PERSIST_ENABLED: bool = True  # 是否落 agent_run_states checkpoint
    AGENT_STATE_TTL_SECONDS: int = 604800  # checkpoint 存活时长（秒），默认 7 天
    AGENT_STATE_CHECKPOINT_TOOL_ROUND: bool = True  # 是否在每个工具轮结束时写 checkpoint

    # ── 国内联网搜索与共享资料只读工具 ──
    # 未配置密钥时搜索不注册，不影响服务启动。未知 provider 在可用性检查中拒绝。
    SEARCH_PROVIDER: str = "dashscope"
    SEARCH_DASHSCOPE_API_KEY: str = Field(default="", repr=False, exclude=True)
    SEARCH_ZHIPU_API_KEY: str = Field(default="", repr=False, exclude=True)
    SEARCH_BOCHA_API_KEY: str = Field(default="", repr=False, exclude=True)
    SEARCH_BAIDU_API_KEY: str = Field(default="", repr=False, exclude=True)
    SEARCH_DASHSCOPE_MODEL: str = "qwen-plus"
    SEARCH_ZHIPU_MODEL: str = "web-search-pro"
    SEARCH_BAIDU_MODEL: str = "ernie-4.5-turbo-32k"
    SEARCH_TIMEOUT_SECONDS: float = 15.0
    SEARCH_MAX_RESULTS: int = 5
    SEARCH_MAX_RESPONSE_BYTES: int = 1048576
    FILE_OPS_ENABLED: bool = False
    # 仅限运维授权公开共享资料：JSON 对象 {别名: 绝对根路径}。
    FILE_OPS_ALLOWED_ROOTS: str = "{}"
    FILE_OPS_MAX_BYTES: int = 65536

    # ── MCP（Model Context Protocol）客户端 ──
    # 将企业系统的 MCP 服务器工具注入 Agent 工具箱，打通「AI ↔ 企业系统」。
    MCP_ENABLED: bool = False  # 是否启用 MCP 客户端（默认关闭，避免无配置时尝试连接）
    MCP_SERVERS: str = ""  # JSON 数组。env/headers 只写环境变量名，见 app/mcp/config.py
    MCP_CALL_TIMEOUT_SECONDS: float = Field(default=30.0, gt=0, le=120)
    MCP_CONNECT_TIMEOUT_SECONDS: float = Field(default=30.0, gt=0, le=120)
    MCP_HEARTBEAT_SECONDS: float = Field(default=30.0, ge=0, le=300)
    MCP_RECONNECT_ATTEMPTS: int = Field(default=1, ge=0, le=3)

    # ── Workflow 工作流引擎 ──
    # 定时任务（cron）触发 Agent 执行，打通「自动化」场景。
    WORKFLOW_ENABLED: bool = False  # 是否启用工作流引擎（调度器 + 路由）；默认关闭
    WORKFLOW_MAX_CONCURRENCY: int = Field(default=4, ge=1, le=1000)
    WORKFLOW_DEFAULT_TIMEZONE: str = "Asia/Shanghai"  # cron 解析默认时区（IANA 名称）
    WORKFLOW_SCHEDULER_INTERVAL: float = 30.0  # 调度循环扫描间隔（秒）
    WORKFLOW_MAX_EXECUTION_SECONDS: float = 300.0  # 单次任务执行超时（秒）
    WORKFLOW_RETRY_MAX: int = 0  # 失败后的额外重试次数；默认 0，最大按 3
    WORKFLOW_RETRY_BASE_SECONDS: float = 1.0  # 第一次重试前的等待基数（秒），最大按 30
    WORKFLOW_RETRY_MAX_DELAY_SECONDS: float = 8.0  # 单次退避等待上限（秒），最大按 30

    # ── Evolution 进化系统（夜间蒸馏）──
    # 定时批量分析近期对话，提炼改进建议与技能改善方向
    EVOLUTION_DISTILL_ENABLED: bool = False  # 是否启用夜间蒸馏调度器（默认关闭）
    EVOLUTION_DISTILL_INTERVAL_SECONDS: float = 3600.0  # 调度器扫描间隔（秒）
    EVOLUTION_DISTILL_HOURS: int = 24  # 分析最近多少小时的对话
    EVOLUTION_DISTILL_MAX_CONVERSATIONS: int = 50  # 单次蒸馏最多分析的会话数
    EVOLUTION_DISTILL_MIN_INTERVAL_HOURS: int = 6  # 两次蒸馏之间的最小间隔（小时）
    EVOLUTION_DISTILL_WINDOW_START_HOUR: int = 2  # 蒸馏时间窗口起始（UTC 小时）
    EVOLUTION_DISTILL_WINDOW_END_HOUR: int = 5  # 蒸馏时间窗口结束（UTC 小时）
    EVOLUTION_DISTILL_BUDGET_MAX_LLM_CALLS: int = 1  # 单次蒸馏最多调用模型的次数

    # ── Milvus（可选，仅当 RAG_VECTOR_STORE=milvus 时使用）──
    MILVUS_URI: str = "http://localhost:19530"
    MILVUS_TOKEN: str = ""
    # 开发环境启动时，仅本机服务不可达才允许改用 Lite 文件。生产环境忽略该开关。
    MILVUS_LITE_FALLBACK: bool = True
    MILVUS_LITE_PATH: str = "data/milvus-lite/dev.db"
    MILVUS_STARTUP_PROBE_TIMEOUT_SECONDS: float = 2.0
    MILVUS_COLLECTION: str = "ai_assistant_chunks"
    MILVUS_INDEX_TYPE: str = "AUTOINDEX"  # 向量索引类型，IVF_* 时检索参数带 nprobe
    MILVUS_NPROBE: int = 16  # IVF_* 索引的查询聚类数，仅对该类索引生效

    @field_validator("INVITE_DEFAULT_ROLE", mode="before")
    @classmethod
    def _validate_invite_default_role(cls, value: object) -> object:
        if not isinstance(value, str):
            raise ValueError("邀请码默认角色必须是 member、tenant_admin 或 viewer")
        normalized = value.strip().lower()
        if normalized not in {"member", "tenant_admin", "viewer"}:
            raise ValueError("邀请码默认角色必须是 member、tenant_admin 或 viewer")
        return normalized

    @field_validator("INVITE_EXPIRE_DAYS", "INVITE_MAX_USES", mode="before")
    @classmethod
    def _validate_invite_budget_type(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int | str):
            raise ValueError("邀请码有效期和次数必须是整数")
        return value

    @property
    def is_production(self) -> bool:
        """是否为生产环境。"""
        return self.ENV.strip().lower() in ("production", "prod")

    @property
    def is_development(self) -> bool:
        """是否为开发环境。"""
        return self.ENV.strip().lower() == "development"

    @property
    def cors_origin_list(self) -> list[str]:
        """解析 CORS_ORIGINS 为列表。"""
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",") if origin.strip()]

    @field_validator("RAG_IMPORT_BATCH_SIZE", "RAG_IMPORT_MAX_CONCURRENCY", mode="before")
    @classmethod
    def _validate_import_budget_type(cls, value: object) -> object:
        """环境变量可用整数字符串；布尔值与浮点数不能冒充调度预算。"""
        if isinstance(value, bool) or not isinstance(value, int | str):
            raise ValueError("导入批次与并发上限必须是 1..1000 的整数")
        return value

    @field_validator("WORKFLOW_MAX_CONCURRENCY", mode="before")
    @classmethod
    def _validate_workflow_concurrency(cls, value: object) -> object:
        """仅接受整数或环境变量中的十进制整数字符串。"""
        if isinstance(value, bool) or not isinstance(value, int | str):
            raise ValueError("工作流并发上限必须是 1..1000 的整数")
        if isinstance(value, str):
            normalized = value.strip()
            if not normalized or not normalized.isascii() or not normalized.isdecimal():
                raise ValueError("工作流并发上限必须是 1..1000 的整数")
            return int(normalized)
        return value

    @field_validator("AGENT_MAX_TOOL_ROUNDS", mode="before")
    @classmethod
    def _validate_tool_budget_type(cls, value: object) -> object:
        """环境变量可用整数字符串；布尔值与浮点数不能冒充工具调用预算（PAGT-003）。"""
        if isinstance(value, bool) or not isinstance(value, int | str):
            raise ValueError("单次对话工具调用上限必须是 1..100 的整数")
        return value

    @model_validator(mode="after")
    def _warn_if_retry_effectively_disabled(self) -> "Settings":
        """总时限小到放不下一次退避时，启动即告警。

        「有限退避重试」是 RAG-038 的承诺之一，但它在总时限偏小时会被静默禁用：
        第一次失败后剩余预算不够等退避，直接走 ``give_up_budget``，一次都不重试。
        这时配置看起来启用着重试，实际等价于 ``MAX_ATTEMPTS=1``。与其让人从日志里
        猜，不如在配置装载时就说清楚。
        """
        if not retrieval_retry_effectively_disabled(
            deadline_seconds=self.RAG_RETRIEVAL_DEADLINE_SECONDS,
            max_attempts=self.RAG_RETRIEVAL_MAX_ATTEMPTS,
            backoff_base=self.RAG_RETRIEVAL_BACKOFF_BASE_SECONDS,
            backoff_max=self.RAG_RETRIEVAL_BACKOFF_MAX_SECONDS,
            enabled=self.RAG_RETRIEVAL_RESILIENCE_ENABLED,
        ):
            return self
        reason = (
            "总开关关闭"
            if not self.RAG_RETRIEVAL_RESILIENCE_ENABLED
            else f"MAX_ATTEMPTS={self.RAG_RETRIEVAL_MAX_ATTEMPTS}"
            if self.RAG_RETRIEVAL_MAX_ATTEMPTS <= 1
            else "总时限放不下第一次退避等待"
        )
        logger.warning(
            "rag_retry_effectively_disabled deadline=%.3f backoff_base=%.3f "
            "backoff_max=%.3f max_attempts=%s reason=%s hint=%s",
            self.RAG_RETRIEVAL_DEADLINE_SECONDS,
            self.RAG_RETRIEVAL_BACKOFF_BASE_SECONDS,
            self.RAG_RETRIEVAL_BACKOFF_MAX_SECONDS,
            self.RAG_RETRIEVAL_MAX_ATTEMPTS,
            reason,
            "重试实际已禁用：请调大 RAG_RETRIEVAL_DEADLINE_SECONDS，"
            "或调小 RAG_RETRIEVAL_BACKOFF_BASE_SECONDS",
        )
        return self


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    """返回全局配置单例（带缓存）。"""
    return Settings()


# 全局配置实例，业务模块直接导入使用。
settings = get_settings()

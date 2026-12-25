"""语义重排：对已截断的混合检索候选按稠密相似度重排。

只改变顺序，不增删条目，不扩大候选池，不新增模型或嵌入调用。
排序键是命中上的稠密余弦相似度；同分保持原次序（稳定）。
生产开关默认关闭；开启后按租户百分比灰度，桶位由租户 ID 哈希确定，
同一租户在相同配置下结果可复现。
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Protocol, TypeVar

from app.core.config import settings


class _HasSimilarity(Protocol):
    similarity: float


T = TypeVar("T", bound=_HasSimilarity)


def rerank_by_semantic_similarity(chunks: Sequence[T]) -> list[T]:
    """按稠密语义相似度重排已经截断的命中。

    作用：不增删条目。相似度高的在前；相似度相同则保持原来的次序。
    入参：chunks 为已截断列表，元素需有 similarity 属性。
    出参：新的列表。原列表不被就地修改。
    """
    indexed = list(enumerate(chunks))
    indexed.sort(key=lambda item: (-float(item[1].similarity), item[0]))
    return [item[1] for item in indexed]


def tenant_gray_bucket(tenant_id: str) -> int:
    """租户灰度桶位（0-99）：SHA-256 前 8 位十六进制对 100 取模，确定性可复现。"""
    digest = hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()[:8]
    return int(digest, 16) % 100


def semantic_rerank_active(tenant_id: str) -> bool:
    """当前租户是否启用语义重排：总开关开启且桶位落在灰度百分比内。

    百分比 <=0 等同关闭；>=100 等同全量。每次调用读取当前配置，
    配置变更后无需重启即对后续检索生效（与限流单例不同，这里无缓存）。
    """
    if not settings.RAG_SEMANTIC_RERANK_ENABLED:
        return False
    percent = settings.RAG_SEMANTIC_RERANK_GRAY_PERCENT
    if percent <= 0:
        return False
    if percent >= 100:
        return True
    return tenant_gray_bucket(tenant_id) < percent

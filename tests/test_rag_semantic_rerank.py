"""语义重排生产路径：纯函数排序契约、租户灰度与检索器接入。"""

import pytest

from app.core.config import settings
from app.rag.retriever import HybridRetriever
from app.rag.semantic_rerank import (
    rerank_by_semantic_similarity,
    semantic_rerank_active,
    tenant_gray_bucket,
)
from app.rag.vectorstore.base import ChunkResult


class _FakeBackend:
    def __init__(self, hits: list[ChunkResult]) -> None:
        self._hits = hits

    async def retrieve(
        self,
        query: str,
        *,
        tenant_id: str,
        top_k: int,
        read_scope: object = None,
    ) -> list[ChunkResult]:
        return self._hits


def _hit(similarity: float, content: str) -> ChunkResult:
    return ChunkResult(
        id=content,
        content=content,
        source="doc-1",
        document_id="doc-1",
        score=0.01,
        similarity=similarity,
    )


def test_rerank_orders_by_similarity_desc() -> None:
    hits = [_hit(0.5, "a"), _hit(0.9, "b"), _hit(0.7, "c")]
    assert [h.id for h in rerank_by_semantic_similarity(hits)] == ["b", "c", "a"]


def test_rerank_stable_on_ties_and_no_mutation() -> None:
    hits = [_hit(0.8, "a"), _hit(0.8, "b"), _hit(0.9, "c")]
    original = list(hits)
    out = rerank_by_semantic_similarity(hits)
    assert [h.id for h in out] == ["c", "a", "b"]
    assert hits == original
    assert len(out) == len(hits)
    assert set(h.id for h in out) == set(h.id for h in hits)


def test_rerank_empty() -> None:
    assert rerank_by_semantic_similarity([]) == []


def test_gray_bucket_deterministic_and_bounded() -> None:
    for tenant in ("t1", "t2", "tenant-a", "租户"):
        bucket = tenant_gray_bucket(tenant)
        assert 0 <= bucket <= 99
        assert bucket == tenant_gray_bucket(tenant)


def test_active_requires_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RAG_SEMANTIC_RERANK_ENABLED", False)
    monkeypatch.setattr(settings, "RAG_SEMANTIC_RERANK_GRAY_PERCENT", 100)
    assert semantic_rerank_active("t") is False


def test_active_full_and_zero_percent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RAG_SEMANTIC_RERANK_ENABLED", True)
    monkeypatch.setattr(settings, "RAG_SEMANTIC_RERANK_GRAY_PERCENT", 100)
    assert semantic_rerank_active("t") is True
    monkeypatch.setattr(settings, "RAG_SEMANTIC_RERANK_GRAY_PERCENT", 0)
    assert semantic_rerank_active("t") is False


def test_active_partial_percent_follows_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RAG_SEMANTIC_RERANK_ENABLED", True)
    monkeypatch.setattr(settings, "RAG_SEMANTIC_RERANK_GRAY_PERCENT", 50)
    for tenant in ("t1", "t2", "tenant-a", "tenant-b"):
        expected = tenant_gray_bucket(tenant) < 50
        assert semantic_rerank_active(tenant) is expected


async def test_retriever_disabled_keeps_fusion_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RAG_SEMANTIC_RERANK_ENABLED", False)
    hits = [_hit(0.5, "a"), _hit(0.9, "b"), _hit(0.7, "c")]
    r = HybridRetriever(_FakeBackend(hits), tenant_id="t", top_k=5)
    await r.retrieve("q", "")
    assert [h.id for h in r.last_hits] == ["a", "b", "c"]


async def test_retriever_enabled_reorders(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RAG_SEMANTIC_RERANK_ENABLED", True)
    monkeypatch.setattr(settings, "RAG_SEMANTIC_RERANK_GRAY_PERCENT", 100)
    hits = [_hit(0.5, "a"), _hit(0.9, "b"), _hit(0.7, "c")]
    r = HybridRetriever(_FakeBackend(hits), tenant_id="t", top_k=5)
    out = await r.retrieve("q", "")
    assert [h.id for h in r.last_hits] == ["b", "c", "a"]
    first_block = out.split("[资料 1]")[1].split("[资料 2]")[0]
    assert "b" in first_block


async def test_retriever_rerank_does_not_bypass_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RAG_SEMANTIC_RERANK_ENABLED", True)
    monkeypatch.setattr(settings, "RAG_SEMANTIC_RERANK_GRAY_PERCENT", 100)
    hits = [_hit(0.2, "low"), _hit(0.9, "high")]
    r = HybridRetriever(_FakeBackend(hits), tenant_id="t", top_k=5)
    out = await r.retrieve("q", "")
    assert [h.id for h in r.last_hits] == ["high"]
    assert "low" not in out


async def test_retriever_gray_zero_keeps_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RAG_SEMANTIC_RERANK_ENABLED", True)
    monkeypatch.setattr(settings, "RAG_SEMANTIC_RERANK_GRAY_PERCENT", 0)
    hits = [_hit(0.5, "a"), _hit(0.9, "b")]
    r = HybridRetriever(_FakeBackend(hits), tenant_id="t", top_k=5)
    await r.retrieve("q", "")
    assert [h.id for h in r.last_hits] == ["a", "b"]


async def test_retriever_empty_with_rerank_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RAG_SEMANTIC_RERANK_ENABLED", True)
    monkeypatch.setattr(settings, "RAG_SEMANTIC_RERANK_GRAY_PERCENT", 100)
    r = HybridRetriever(_FakeBackend([]), tenant_id="t", top_k=5)
    out = await r.retrieve("q", "")
    assert out == ""
    assert r.last_hits == []

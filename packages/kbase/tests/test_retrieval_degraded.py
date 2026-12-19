"""A model server that is down (issue #131): the search answers with what is left and says
which strategy really ran. The database and the searches are stubbed; the real ones are in
`test_retrieval_hybrid.py` (integration)."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Literal

import pytest
from corelib.errors import DependencyError
from kbase.embeddings.http import HttpEmbedder
from kbase.retrieval import hybrid
from kbase.retrieval.fusion import RankedHit
from kbase.retrieval.hybrid import HybridRetriever
from kbase.retrieval.query import RetrievalQuery, RetrievalResult
from kbase.retrieval.rerank import HttpReranker, LexicalOverlapReranker, Reranker
from kbase.schemas import Chunk, Citation, RetrievedChunk

# Nothing listens on port 1 of the loopback: the connection is refused at once.
_NOBODY = "http://127.0.0.1:1/v1"


def _chunk(chunk_id: str) -> Chunk:
    return Chunk(
        chunk_id=chunk_id, document_version_id="dv", section_id=None, ordinal=0, kind="text",
        content=f"passage {chunk_id}", n_tokens=2, page_start=1, page_end=1,
        has_equations=False, valid_from=None, valid_until=None, sha256="x",
    )  # fmt: skip


def _citation(chunk: Chunk, _meta: Any) -> Citation:
    return Citation(
        document="Doc", authors=["A"], year=2024, section="1", page=1, equation_number=None,
        source_url=None, sha256="x", doc_key=f"doc-{chunk.chunk_id}",
        ingested_at=datetime(2024, 1, 1, tzinfo=UTC),
    )  # fmt: skip


@pytest.fixture
def logged(monkeypatch: pytest.MonkeyPatch) -> list[RetrievalResult]:
    """Vector search finds `v`, then `both`; lexical search finds `both`, then `l`."""
    rows: list[RetrievalResult] = []

    @contextmanager
    def no_session() -> Iterator[None]:
        yield None

    monkeypatch.setattr(hybrid, "session_scope", no_session)
    monkeypatch.setattr(
        hybrid.vector, "search", lambda *a, **k: [RankedHit("v", 0.9), RankedHit("both", 0.8)]
    )
    monkeypatch.setattr(
        hybrid.lexical, "search", lambda *a, **k: [RankedHit("both", 0.7), RankedHit("l", 0.6)]
    )
    monkeypatch.setattr(
        hybrid.store, "load_candidates", lambda _s, ids: {i: (_chunk(i), None) for i in ids}
    )
    monkeypatch.setattr(hybrid.store, "load_section_paths", lambda _s, _ids: {})
    monkeypatch.setattr(hybrid, "build_citation", _citation)
    monkeypatch.setattr(hybrid.logs, "record", lambda _s, result: rows.append(result))
    return rows


class _Embedder:
    model_name = "up"
    model_version = "1"
    dim = 2

    def embed_documents(self, texts: Sequence[str]) -> list[Sequence[float]]:
        return [[1.0, 0.0] for _ in texts]

    def embed_query(self, text: str) -> Sequence[float]:
        return [1.0, 0.0]


def _down_embedder() -> HttpEmbedder:
    return HttpEmbedder(
        base_url=_NOBODY, model_name="bge-m3", model_version="1", dim=2, normalize=True,
        batch_size=1, timeout_s=5,
    )  # fmt: skip


def _search(
    strategy: Literal["hybrid", "vector", "lexical"],
    *,
    embedder: Any = None,
    reranker: Reranker | None = None,
) -> RetrievalResult:
    retriever = HybridRetriever(
        embedder=embedder or _Embedder(), reranker=reranker, candidates_vector=10,
        candidates_lexical=10, rrf_k=60, fts_config="simple", min_score=0.0, rerank_top_k=10,
        require_page=False, require_section=False,
    )  # fmt: skip
    return retriever.retrieve(RetrievalQuery(text="passage l", k=5, strategy=strategy))


def _ids(chunks: list[RetrievedChunk]) -> list[str]:
    return [c.chunk.chunk_id for c in chunks]


def test_with_every_server_up_nothing_is_flagged(logged: list[RetrievalResult]) -> None:
    result = _search("hybrid", reranker=LexicalOverlapReranker())

    assert set(_ids(result.chunks)) == {"v", "both", "l"}
    assert (result.strategy_used, result.degraded, result.warnings) == ("hybrid", [], [])


def test_hybrid_without_the_embedder_is_lexical_and_says_so(logged: list[RetrievalResult]) -> None:
    result = _search("hybrid", embedder=_down_embedder())

    assert _ids(result.chunks) == _ids(_search("lexical").chunks) == ["both", "l"]
    assert result.strategy_used == "lexical" and result.query.strategy == "hybrid"
    assert result.degraded == ["embedder"]
    (warning,) = result.warnings
    assert "embedder unavailable" in warning and "Connection refused" in warning
    assert "LEXICAL SEARCH ONLY" in warning
    assert logged[0].strategy_used == "lexical"  # what kb.retrieval_logs keeps


def test_a_vector_search_without_the_embedder_fails_and_names_the_way_out(
    logged: list[RetrievalResult],
) -> None:
    with pytest.raises(DependencyError, match="embedder unavailable.*'lexical'"):
        _search("vector", embedder=_down_embedder())
    assert logged == []


def test_without_the_reranker_the_ranking_is_named(logged: list[RetrievalResult]) -> None:
    down = HttpReranker(base_url=_NOBODY, model_name="bge-reranker", timeout_s=5)

    result = _search("hybrid", reranker=down)

    assert _ids(result.chunks)[0] == "both"  # found by the two searches: first once fused
    assert result.strategy_used == "hybrid" and result.degraded == ["reranker"]
    (warning,) = result.warnings
    assert "reranker unavailable" in warning and "the hybrid ranking" in warning


def test_without_either_server_both_are_reported(logged: list[RetrievalResult]) -> None:
    down = HttpReranker(base_url=_NOBODY, model_name="bge-reranker", timeout_s=5)

    result = _search("hybrid", embedder=_down_embedder(), reranker=down)

    assert _ids(result.chunks) == ["both", "l"]
    assert result.degraded == ["embedder", "reranker"]
    assert len(result.warnings) == 2 and "the lexical ranking" in result.warnings[1]

"""`HybridRetriever`: the sole public entry point for WP05 (blueprint 03-INTERFACES.md
§3.5, 05-SEQUENCES.md §9). Orchestrates filters -> vector/lexical search -> RRF fusion
-> provenance -> optional reranking -> `kb.retrieval_logs`.

A model server that is down degrades a hybrid search, never silently: without the
embedder it is lexical only, without the reranker the fused order stands, and the result
carries a warning, `strategy_used` and `degraded` (issue #131).
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Literal

from corelib.db import session_scope
from corelib.errors import DependencyError
from corelib.ids import new_id
from corelib.logging import get_logger
from sqlalchemy import text
from sqlalchemy.orm import Session

from kbase.contextual import PATH_SEPARATOR
from kbase.embeddings.base import Embedder
from kbase.provenance import assert_complete, build_citation
from kbase.regulatory import normalize_paragraph_refs
from kbase.retrieval import fusion, lexical, logs, store, vector
from kbase.retrieval.filters import to_sql_predicate
from kbase.retrieval.query import RetrievalQuery, RetrievalResult
from kbase.retrieval.rerank import Reranker
from kbase.schemas import RetrievedChunk

logger = get_logger(__name__)

# First pgvector release with `hnsw.iterative_scan`.
_ITERATIVE_SCAN_SINCE = (0, 8)


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split(".") if part.isdigit())


class HybridRetriever:
    def __init__(
        self,
        *,
        embedder: Embedder,
        reranker: Reranker | None,
        candidates_vector: int,
        candidates_lexical: int,
        rrf_k: int,
        fts_config: str,
        min_score: float,
        rerank_top_k: int,
        require_page: bool,
        require_section: bool,
        lexical_fallback: bool = False,
        max_chunks_per_document: int | None = None,
        hnsw_ef_search: int | None = None,
        hnsw_iterative_scan: str | None = None,
        hnsw_max_scan_tuples: int | None = None,
        rerank_pool_by_collection: dict[str, int] | None = None,
    ) -> None:
        self._rerank_pool_by_collection = dict(rerank_pool_by_collection or {})
        self._max_per_document = max_chunks_per_document
        self._hnsw_ef_search = hnsw_ef_search
        self._hnsw_iterative_scan = hnsw_iterative_scan
        self._hnsw_max_scan_tuples = hnsw_max_scan_tuples
        self._iterative_scan_supported: bool | None = None  # probed on first use
        self._embedder = embedder
        self._reranker = reranker
        self._candidates_vector = candidates_vector
        self._candidates_lexical = candidates_lexical
        self._rrf_k = rrf_k
        self._fts_config = fts_config
        self._min_score = min_score
        self._rerank_top_k = rerank_top_k
        self._require_page = require_page
        self._require_section = require_section
        self._lexical_fallback = lexical_fallback

    def rerank_pool(self, query: RetrievalQuery) -> int:
        """Candidates the cross-encoder reorders: the collections' own pool when every
        searched collection has one (the largest of them), else the default."""
        collections = query.filters.collections or []
        pools = [self._rerank_pool_by_collection.get(c) for c in collections]
        if collections and all(p is not None for p in pools):
            return max(p for p in pools if p is not None)
        return self._rerank_top_k

    def retrieve(self, query: RetrievalQuery) -> RetrievalResult:
        started = time.monotonic()
        correlation_id = new_id()
        predicate_sql, predicate_params = to_sql_predicate(query.filters)
        warnings: list[str] = []
        degraded: list[Literal["embedder", "reranker"]] = []
        strategy: Literal["hybrid", "vector", "lexical"] = query.strategy

        with session_scope() as session:
            vector_hits: list[fusion.RankedHit] = []
            lexical_hits: list[fusion.RankedHit] = []

            embedding: Sequence[float] | None = None
            if strategy != "lexical":
                try:
                    embedding = self._embedder.embed_query(query.text)
                except Exception as exc:
                    if strategy == "vector":
                        # The caller asked for meaning only: exact words are another
                        # question, so it is told, not served something else.
                        raise DependencyError(
                            f"embedder unavailable: {exc}; strategy 'lexical' does not need it",
                            details={"strategy": strategy},
                        ) from exc
                    # `hybrid` keeps its other half, and the result says so (issue #131).
                    logger.warning("embedder %s unavailable: %s", self._embedder.model_name, exc)
                    warnings.append(
                        f"embedder unavailable ({exc}): LEXICAL SEARCH ONLY, not hybrid; "
                        "passages that use other words than the query are missed"
                    )
                    degraded.append("embedder")
                    strategy = "lexical"

            if embedding is not None:
                if self._hnsw_ef_search:
                    # SET cannot take a bind parameter; the value is a validated int.
                    session.execute(text(f"SET LOCAL hnsw.ef_search = {int(self._hnsw_ef_search)}"))
                if predicate_sql:
                    warning = self._enable_iterative_scan(session)
                    if warning:
                        warnings.append(warning)
                vector_hits = vector.search(
                    session,
                    embedding=embedding,
                    model_name=self._embedder.model_name,
                    model_version=self._embedder.model_version,
                    predicate_sql=predicate_sql,
                    predicate_params=predicate_params,
                    candidates_n=self._candidates_vector,
                )

            if strategy != "vector":
                # `paragraph 21.4 of MAR` -> `MAR21.4`, the token regulatory chunks carry.
                lexical_text = normalize_paragraph_refs(query.text)
                lexical_hits = lexical.search(
                    session,
                    query_text=lexical_text,
                    fts_config=self._fts_config,
                    predicate_sql=predicate_sql,
                    predicate_params=predicate_params,
                    candidates_n=self._candidates_lexical,
                )
                if self._lexical_fallback and len(lexical_hits) < self._candidates_lexical:
                    seen = {hit.chunk_id for hit in lexical_hits}
                    lexical_hits += [
                        hit
                        for hit in lexical.search(
                            session,
                            query_text=lexical_text,
                            fts_config=self._fts_config,
                            predicate_sql=predicate_sql,
                            predicate_params=predicate_params,
                            candidates_n=self._candidates_lexical,
                            any_term=True,
                        )
                        if hit.chunk_id not in seen
                    ][: self._candidates_lexical - len(lexical_hits)]

            if strategy == "hybrid":
                fused = fusion.reciprocal_rank_fusion(vector_hits, lexical_hits, rrf_k=self._rrf_k)
            elif strategy == "vector":
                fused = fusion.rank_single_branch(vector_hits, "vector")
            else:
                fused = fusion.rank_single_branch(lexical_hits, "lexical")

            ranked_ids = sorted(fused, key=lambda cid: fused[cid]["fused"], reverse=True)
            ranked_ids = [cid for cid in ranked_ids if fused[cid]["fused"] >= self._min_score]

            pool_size = query.k
            if query.rerank and self._reranker is not None:
                pool_size = max(query.k, self.rerank_pool(query))
            candidate_ids = ranked_ids[:pool_size]

            candidates = store.load_candidates(session, candidate_ids)
            paths = store.load_section_paths(
                session, [c.section_id for c, _ in candidates.values() if c.section_id]
            )
            retrieved: list[RetrievedChunk] = []
            for rank, chunk_id in enumerate(candidate_ids, start=1):
                if chunk_id not in candidates:
                    continue
                chunk, meta = candidates[chunk_id]
                citation = build_citation(chunk, meta)
                path = paths.get(chunk.section_id or "")
                if path:
                    citation.section_path = PATH_SEPARATOR.join(path)
                assert_complete(
                    citation,
                    require_page=self._require_page,
                    require_section=self._require_section,
                )
                retrieved.append(
                    RetrievedChunk(
                        chunk=chunk, citation=citation, scores=dict(fused[chunk_id]), rank=rank
                    )
                )

        if query.rerank and self._reranker is not None and retrieved:
            try:
                retrieved = self._reranker.rerank(query.text, retrieved, top_k=len(retrieved))
            except Exception as exc:
                logger.warning("reranker %s unavailable: %s", self._reranker.model_name, exc)
                warnings.append(f"reranker unavailable ({exc}); returning the {strategy} ranking")
                degraded.append("reranker")
        retrieved = self._diversify(retrieved, query.k)

        result = RetrievalResult(
            query=query,
            chunks=retrieved,
            total_candidates=len(ranked_ids),
            strategy_used=strategy,
            degraded=degraded,
            latency_ms=int((time.monotonic() - started) * 1000),
            correlation_id=correlation_id,
            warnings=warnings,
        )

        with session_scope() as session:
            logs.record(session, result)

        return result

    def _enable_iterative_scan(self, session: Session) -> str | None:
        """Turns on pgvector's iterative HNSW scan for this transaction when configured
        and supported; returns a warning when it is configured but cannot be used."""
        if not self._hnsw_iterative_scan:
            return None
        if self._iterative_scan_supported is None:
            version = session.execute(
                text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
            ).scalar_one_or_none()
            self._iterative_scan_supported = (
                version is not None and _version_tuple(version) >= _ITERATIVE_SCAN_SINCE
            )
            if not self._iterative_scan_supported:
                logger.warning(
                    "pgvector %s has no hnsw.iterative_scan: filtered vector search may miss "
                    "results until pgvector is upgraded to 0.8",
                    version,
                )
        if not self._iterative_scan_supported:
            return (
                "pgvector < 0.8: filtered vector search may miss results "
                "(hnsw.iterative_scan unavailable)"
            )
        # Validated values only: a Literal from the config and an int.
        session.execute(text(f"SET LOCAL hnsw.iterative_scan = {self._hnsw_iterative_scan}"))
        if self._hnsw_max_scan_tuples:
            session.execute(
                text(f"SET LOCAL hnsw.max_scan_tuples = {int(self._hnsw_max_scan_tuples)}")
            )
        return None

    def _diversify(self, ranked: list[RetrievedChunk], k: int) -> list[RetrievedChunk]:
        """The top `k`, with at most `max_chunks_per_document` from any one document;
        chunks set aside by the cap only come back if too few others remain."""
        if not self._max_per_document:
            kept = ranked[:k]
        else:
            per_doc: dict[str, int] = {}
            kept, overflow = [], []
            for candidate in ranked:
                count = per_doc.get(candidate.citation.doc_key, 0)
                if count < self._max_per_document:
                    per_doc[candidate.citation.doc_key] = count + 1
                    kept.append(candidate)
                else:
                    overflow.append(candidate)
                if len(kept) == k:
                    break
            kept += overflow[: k - len(kept)]
        for rank, candidate in enumerate(kept, start=1):
            candidate.rank = rank
        return kept

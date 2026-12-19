"""Retrieval DTOs (blueprint/03-INTERFACES.md §3.4)."""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

from kbase.schemas import Collection, Jurisdiction, RetrievedChunk


class RetrievalFilters(BaseModel):
    """Allowlisted metadata filters; see `retrieval.filters.to_sql_predicate`."""

    # None searches every collection (CLI, eval); the MCP tool always names some (WP20 §4).
    collections: list[Collection] | None = None
    # Restricts regulatory documents only; other collections pass through (WP21 §3).
    jurisdictions: list[Jurisdiction] | None = None
    doc_types: list[str] | None = None
    topics: list[str] | None = None
    asset_classes: list[str] | None = None
    doc_keys: list[str] | None = None
    year_min: int | None = None
    year_max: int | None = None
    has_equations: bool | None = None
    valid_at: date | None = None
    # Not expired on that date: in force or applying later (WP21 §2.2). `valid_at` wins.
    not_expired_at: date | None = None


class RetrievalQuery(BaseModel):
    text: str
    k: int
    filters: RetrievalFilters = Field(default_factory=RetrievalFilters)
    strategy: Literal["hybrid", "vector", "lexical"] = "hybrid"
    rerank: bool = True


class RetrievalResult(BaseModel):
    query: RetrievalQuery
    chunks: list[RetrievedChunk]
    total_candidates: int
    # What really ran: `lexical` for a `hybrid` query whose embedder was unreachable
    # (a warning says why), so it may differ from `query.strategy` (issue #131).
    strategy_used: Literal["hybrid", "vector", "lexical"]
    # The model servers the query needed and could not reach; each has its warning.
    degraded: list[Literal["embedder", "reranker"]] = Field(default_factory=list)
    latency_ms: int
    correlation_id: str
    warnings: list[str] = Field(default_factory=list)

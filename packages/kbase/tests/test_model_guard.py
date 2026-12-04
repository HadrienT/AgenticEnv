"""Integration: ingestion refuses a base indexed with another embedding model."""

from __future__ import annotations

from pathlib import Path

import pytest
from corelib.db import session_scope
from corelib.errors import ConfigError
from kbase.embeddings.hashing import HashingEmbedder
from kbase.ingestion.chunking import StructuralChunker
from kbase.ingestion.parsers.markdown import MarkdownParser
from kbase.ingestion.pipeline import ingest
from kbase.ingestion.writer import assert_model_matches
from kbase.schemas import ChunkPolicy, IngestionRequest

pytestmark = pytest.mark.integration


class _OtherModel(HashingEmbedder):
    model_name = "bge-m3"
    model_version = "q8_0-cls"


def test_the_guard_accepts_the_indexed_model_and_refuses_another(golden_corpus: None) -> None:
    # The golden corpus is embedded with the test embedder (`hashing-bow:1`).
    with session_scope() as session:
        assert_model_matches(session, "hashing-bow", "1")
        with pytest.raises(ConfigError, match="indexed with hashing-bow:1"):
            assert_model_matches(session, "bge-m3", "q8_0-cls")


def test_ingestion_with_another_model_writes_nothing(
    golden_corpus: None, documents_dir: Path, unique_source_relpath: str
) -> None:
    with pytest.raises(ConfigError, match="AGX_KBASE_CONFIG"):
        ingest(
            IngestionRequest(source="path", target=unique_source_relpath),
            documents_dir=documents_dir,
            parsers=[MarkdownParser()],
            chunker=StructuralChunker(),
            embedder=_OtherModel(dim=1024),
            policy=ChunkPolicy(target_tokens=50, max_tokens=100, overlap_tokens=10),
            max_file_size_bytes=1_000_000,
            parse_timeout_s=10,
            require_page=False,
            require_section=True,
        )

"""Integration: section texts stored at ingestion, `get_section`, the document-order
section tree of `get_document`, and the backfill of versions ingested without texts
(issue #92)."""

from __future__ import annotations

import re
import uuid
from pathlib import Path

import pytest
from corelib.db import apply_migrations, session_scope
from corelib.errors import NotFoundError, ValidationError
from kbase.embeddings.hashing import HashingEmbedder
from kbase.ingestion import ops
from kbase.ingestion.backfill import backfill_section_texts
from kbase.ingestion.chunking import SectionChunker
from kbase.ingestion.parsers.markdown import MarkdownParser
from kbase.ingestion.pipeline import ingest
from kbase.lookup import get_document, get_section, read_section
from kbase.schemas import ChunkPolicy, IngestionRequest
from sqlalchemy import text

pytestmark = pytest.mark.integration

_FILLER = " ".join(
    f"Sentence {i} of the motivation explains why the calibration matters." for i in range(40)
)
_STEPS = "\n\n".join(
    f"Step {i}. Update the potential number {i} by a fixed point iteration on the grid, "
    f"then renormalise the density so that it integrates to one, and check that the "
    f"residual of step {i} is below the tolerance before moving on."
    for i in range(1, 6)
)
_SIBLINGS = "\n\n".join(f"### 2.{i}. Remark {i}\n\nShort remark {i}." for i in range(1, 12))

_PAPER = f"""# From Schrodinger bridges to volatility models

## Abstract

We build a new class of models.

## Contents

1 Introduction ..... 1

## 1. Introduction

{_FILLER}

## 2. Remarks

{_SIBLINGS}

## 3. Martingale Schrodinger bridges

The construction in three parts.

### 3.4. Multi-marginals

Two marginals only.

### 3.5. Numerical implementation

The algorithm runs as follows.

{_STEPS}

$$
f_{{1}}(x) = -\\psi_{{12}}(x)

- {{(x-X_{{0}})\\over t_{{1}}}}
$$ (3.11)

Remark 3.7. The convergence of the iteration is linear, as for Sinkhorn.

#### 3.5.1. Grid

A uniform grid of 200 points.

## 4. Conclusion

Done.
"""

_REGULATION = """# MAR99 Toy standard

## Scope

### MAR99.1

Banks must compute the toy charge.

### MAR99.2

The toy charge is the sum of the toy add-ons.

$$ K = \\sum_i A_i $$

## Definitions

### MAR99.3

An add-on is a number.
"""


def _ingest(tmp_path: Path, doc_key: str, body: str, collection: str = "quant") -> Path:
    # `document_versions.sha256` is unique across documents: make each file distinct,
    # with a line under the document title, which no test reads.
    source = tmp_path / f"{doc_key}.md"
    title, rest = body.split("\n", 1)
    source.write_text(f"{title}\n\nDocument {doc_key}.\n{rest}")
    manifest = tmp_path / f"{doc_key}.yaml"
    extra = (
        "    jurisdiction: intl\n    doc_type: standard\n"
        if collection == "regulation"
        else ("    doc_type: research_paper\n")
    )
    manifest.write_text(
        f"collection: {collection}\ndocuments:\n  - doc_key: {doc_key}\n"
        f"    path: {source.name}\n    title: A test document\n{extra}"
    )
    report = ingest(
        IngestionRequest(source="manifest", target=str(manifest), force_reparse=True),
        documents_dir=tmp_path,
        parsers=[MarkdownParser()],
        chunker=SectionChunker(),
        embedder=HashingEmbedder(dim=1024),
        # Small chunks: §3.5 spans several overlapping chunks, and the short remarks of
        # §2 are merged into shared chunks, as in production.
        policy=ChunkPolicy(
            strategy="section", target_tokens=60, max_tokens=120, min_tokens=30, overlap_tokens=20
        ),
        max_file_size_bytes=1_000_000,
        parse_timeout_s=10,
        require_page=False,
        require_section=True,
        drop_section_patterns=["(table of )?contents"],
    )
    assert report.status == "success", report.errors
    return source


@pytest.fixture(autouse=True)
def _migrated() -> None:
    apply_migrations()


def _key() -> str:
    return f"itest-section-{uuid.uuid4().hex[:8]}"


def _sentences(content: str) -> list[str]:
    prose = [line for line in content.split("\n\n") if not line.startswith(("#", "$$", "|"))]
    return [s for p in prose for s in re.split(r"(?<=[.!?])\s+", p) if s.strip()]


def test_section_by_printed_number_is_whole_and_has_no_repeated_sentence(
    tmp_path: Path,
) -> None:
    key = _key()
    _ingest(tmp_path, key, _PAPER)
    with session_scope() as session:
        chunk_overlap = session.execute(
            text(
                "SELECT count(*) FROM kb.chunks c JOIN kb.sections s ON s.id = c.section_id "
                "JOIN kb.document_versions dv ON dv.id = c.document_version_id "
                "JOIN kb.documents d ON d.id = dv.document_id "
                "WHERE d.doc_key = :k AND s.title = '3.5. Numerical implementation'"
            ),
            {"k": key},
        ).scalar_one()
        section = get_section(session, doc_key=key, section_number="3.5")
    assert chunk_overlap > 1  # the section really is spread over overlapping chunks

    content = section.content
    assert content.startswith("### 3.5. Numerical implementation\n\nThe algorithm runs")
    for i in range(1, 6):
        assert content.count(f"Step {i}. Update the potential") == 1
    assert "Remark 3.7. The convergence of the iteration is linear" in content
    assert "$$ f_{1}(x) = -\\psi_{12}(x)\n\n- {(x-X_{0})\\over t_{1}} $$ (3.11)" in content
    assert content.endswith("#### 3.5.1. Grid\n\nA uniform grid of 200 points.")
    assert "Two marginals only" not in content and "Done." not in content
    sentences = _sentences(content)
    assert len(sentences) == len(set(sentences))

    assert section.section.number == "3.5"
    assert (
        section.section_path == "3. Martingale Schrodinger bridges › 3.5. Numerical implementation"
    )
    assert [s.title for s in section.subsections] == ["3.5.1. Grid"]
    assert section.truncated is False and section.next_offset is None
    assert section.total_chars == len(content)
    assert section.citation.doc_key == key
    assert section.citation.section == section.section.section_id
    assert section.citation.section_path == section.section_path


def test_section_by_the_id_a_search_result_cites(tmp_path: Path) -> None:
    key = _key()
    _ingest(tmp_path, key, _PAPER)
    with session_scope() as session:
        cited = session.execute(
            text(
                "SELECT c.section_id FROM kb.chunks c "
                "JOIN kb.document_versions dv ON dv.id = c.document_version_id "
                "JOIN kb.documents d ON d.id = dv.document_id "
                "WHERE d.doc_key = :k AND c.content LIKE '%Remark 3.7%'"
            ),
            {"k": key},
        ).scalar_one()
        by_id = get_section(session, section_id=str(cited))
        by_number = get_section(session, doc_key=key, section_number="3.5")
    assert by_id == by_number


def test_section_without_subsections_lists_them(tmp_path: Path) -> None:
    key = _key()
    _ingest(tmp_path, key, _PAPER)
    with session_scope() as session:
        section = get_section(session, doc_key=key, section_number="3", include_subsections=False)
        whole = get_section(session, doc_key=key, section_number="3")
    assert (
        section.content
        == "## 3. Martingale Schrodinger bridges\n\nThe construction in three parts."
    )
    assert [s.number for s in section.subsections] == ["3.4", "3.5", "3.5.1"]
    assert whole.content.index("Two marginals only") < whole.content.index("Step 1.")


def test_long_section_comes_in_parts_that_rebuild_it(tmp_path: Path) -> None:
    key = _key()
    _ingest(tmp_path, key, _PAPER)
    with session_scope() as session:
        document = read_section(session, doc_key=key, section_number="3.5")
    parts = []
    offset: int | None = 0
    while offset is not None:
        part = document.part(offset=offset, max_chars=600)
        assert len(part.content) <= 600
        assert part.truncated is (part.next_offset is not None)
        parts.append(part.content)
        offset = part.next_offset
    assert len(parts) > 2
    assert "".join(parts) == document.text
    with pytest.raises(ValidationError):
        document.part(offset=len(document.text) + 1)
    with pytest.raises(ValidationError):
        document.part(max_chars=10)


def test_regulatory_paragraph_by_number(tmp_path: Path) -> None:
    key = _key()
    _ingest(tmp_path, key, _REGULATION, collection="regulation")
    with session_scope() as session:
        paragraph = get_section(session, doc_key=key, section_number="mar99.2")
        definitions = get_section(
            session,
            section_id=next(
                s.section_id
                for s in get_document(session, doc_key=key).sections
                if s.title == "Definitions"
            ),
        )
    assert paragraph.content == (
        "### MAR99.2\n\nThe toy charge is the sum of the toy add-ons.\n\n$$ K = \\sum_i A_i $$"
    )
    assert paragraph.citation.paragraph_ids == ["MAR99.2"]
    assert paragraph.citation.collection == "regulation"
    assert paragraph.citation.jurisdiction == "intl"
    assert paragraph.subsections == []
    assert definitions.section.title == "Definitions"
    assert definitions.citation.paragraph_ids == ["MAR99.3"]
    assert definitions.content == "## Definitions\n\n### MAR99.3\n\nAn add-on is a number."


def test_errors_say_what_to_pass(tmp_path: Path) -> None:
    key = _key()
    # A bare `Chapter 3` heading next to `3. Martingale...`, as MinerU leaves in books.
    _ingest(tmp_path, key, _PAPER.replace("## 3. Martingale", "## Chapter 3\n\n## 3. Martingale"))
    with session_scope() as session:
        with pytest.raises(ValidationError, match="2 sections .* numbered '3'.*section_id"):
            get_section(session, doc_key=key, section_number="3")
        with pytest.raises(NotFoundError, match="no section numbered '9.9'"):
            get_section(session, doc_key=key, section_number="9.9")
        with pytest.raises(NotFoundError):
            get_section(session, doc_key="no-such-document", section_number="1")
        with pytest.raises(ValidationError, match="not a section id"):
            get_section(session, section_id="1.4.5")
        with pytest.raises(NotFoundError):
            get_section(session, section_id=str(uuid.uuid4()))
        with pytest.raises(ValidationError):
            get_section(session, doc_key=key)
        with pytest.raises(ValidationError):
            get_section(session, section_id=str(uuid.uuid4()), section_number="3.5")


def test_get_document_lists_sections_in_document_order(tmp_path: Path) -> None:
    key = _key()
    source = _ingest(tmp_path, key, _PAPER)
    with session_scope() as session:
        detail = get_document(session, doc_key=key)
    headings = [
        line.lstrip("#").strip()
        for line in source.read_text().splitlines()
        if line.startswith("#") and "Contents" not in line
    ]
    assert [s.title for s in detail.sections] == headings
    titles = [s.title for s in detail.sections]
    assert titles.index("2.10. Remark 10") == titles.index("2.9. Remark 9") + 1


def _clear_texts(key: str) -> None:
    with session_scope() as session:
        session.execute(
            text(
                "UPDATE kb.sections s SET content = NULL FROM kb.document_versions dv, "
                "kb.documents d WHERE s.document_version_id = dv.id "
                "AND dv.document_id = d.id AND d.doc_key = :k"
            ),
            {"k": key},
        )


def test_backfill_restores_the_texts_of_an_old_ingestion(tmp_path: Path) -> None:
    key = _key()
    _ingest(tmp_path, key, _PAPER)
    with session_scope() as session:
        before = read_section(session, doc_key=key, section_number="3")
    _clear_texts(key)
    with session_scope() as session:
        with pytest.raises(NotFoundError, match="backfill-sections"):
            get_section(session, doc_key=key, section_number="3.5")
        assert (
            ops.verify(
                session, expected_dim=1024, model_name="x", model_version="y", require_section=False
            ).sections_missing_content
            > 0
        )

    dry = backfill_section_texts(markdown=MarkdownParser(), pdf=None, doc_keys=[key], dry_run=True)
    assert (dry.versions_filled, dry.failures) == (1, [])
    with session_scope() as session, pytest.raises(NotFoundError):
        get_section(session, doc_key=key, section_number="3.5")

    report = backfill_section_texts(markdown=MarkdownParser(), pdf=None, doc_keys=[key])
    assert report.versions_seen == 1 and report.versions_filled == 1
    assert report.sections_filled > 10 and report.failures == []
    with session_scope() as session:
        after = read_section(session, doc_key=key, section_number="3")
    assert after.text == before.text

    again = backfill_section_texts(markdown=MarkdownParser(), pdf=None, doc_keys=[key])
    assert again.versions_seen == 0


def test_backfill_refuses_a_source_that_changed(tmp_path: Path) -> None:
    key = _key()
    source = _ingest(tmp_path, key, _PAPER)
    _clear_texts(key)
    source.write_text(source.read_text().replace("Step 3.", "Step three."))
    report = backfill_section_texts(markdown=MarkdownParser(), pdf=None, doc_keys=[key])
    assert report.versions_filled == 0
    assert [f.doc_key for f in report.failures] == [key]
    assert "changed since ingestion" in report.failures[0].reason
    source.unlink()
    report = backfill_section_texts(markdown=MarkdownParser(), pdf=None, doc_keys=[key])
    assert "not found" in report.failures[0].reason

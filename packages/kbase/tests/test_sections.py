from __future__ import annotations

import re
import uuid
from pathlib import Path

import pytest
from kbase.ingestion.backfill import _Mismatch, rebuild_section_texts
from kbase.ingestion.parsers.markdown import MarkdownParser
from kbase.schemas import DocumentMeta, ParsedDocument
from kbase.sections import (
    SectionNode,
    assemble,
    number_matches,
    own_texts,
    page,
    path_key,
    section_number,
)

_DOC = """Preamble before any heading.

# A Paper

## 3. Method

Intro to the method.

### 3.5. Numerical implementation

Step 1. Discretize the grid.

$$
f_{1}(x) = -\\psi(x)

+ g(x)
$$ (3.9)

Table 1 Results
| a | b |
|---|---|
| 1 | 2 |

### 3.6. Empty heading

#### 3.6.1. Child

Child text.
"""


def _parse(tmp_path: Path) -> dict[str, str]:
    source = tmp_path / "doc.md"
    source.write_text(_DOC)
    doc = MarkdownParser().parse(
        source, DocumentMeta(doc_key="d", title="A Paper", doc_type="notes")
    )
    titles = {s.section_id: s.title for s in doc.sections}
    return {titles[sid]: content for sid, content in own_texts(doc).items()}


def test_own_texts_render_blocks_like_chunks_and_leave_subsections_out(tmp_path: Path) -> None:
    texts = _parse(tmp_path)
    assert texts["3. Method"] == "Intro to the method."
    implementation = texts["3.5. Numerical implementation"]
    assert implementation.startswith("Step 1. Discretize the grid.\n\n$$ f_{1}(x)")
    assert "$$ (3.9)" in implementation
    assert implementation.endswith("Table 1 Results\n| a | b |\n|---|---|\n| 1 | 2 |")
    assert texts["3.6. Empty heading"] == ""
    assert texts["3.6.1. Child"] == "Child text."
    assert all("Preamble" not in t for t in texts.values())


def test_path_key_orders_like_the_document() -> None:
    paths = ["1.10", "1.2", "1.4.10", "1.4.9", "1", "1.4"]
    assert sorted(paths, key=path_key) == ["1", "1.2", "1.4", "1.4.9", "1.4.10", "1.10"]


@pytest.mark.parametrize(
    ("title", "number"),
    [
        ("3.5. Numerical implementation", "3.5"),
        ("12.2.5 Particle method", "12.2.5"),
        ("4 Results", "4"),
        ("Chapter 12", "12"),
        ("Section 2: Setup", "2"),
        ("A.1 Proof of Theorem 2", "A.1"),
        ("Appendix B", "B"),
        ("MAR21.4", "MAR21.4"),
        ("Article 274(2)", "Article 274(2)"),
        ("§ 217.132(a) Methodologies.", "§ 217.132(a)"),
        ("Abstract", None),
        ("A small title", None),
        ("2019 survey of local volatility", None),
        ("MAR21 Standardised approach: sensitivities-based method", "MAR21"),
        ("ANNEX II Liquid currency pairs", "ANNEX II"),
        ("SVI20 surfaces", None),
    ],
)
def test_section_number_reads_what_the_document_prints(title: str, number: str | None) -> None:
    assert section_number(title) == number


@pytest.mark.parametrize(
    ("query", "number", "expected"),
    [
        ("3.5", "3.5", True),
        ("3.5.", "3.5", True),
        ("§3.5", "3.5", True),
        ("Section 3.5", "3.5", True),
        ("3.5", "3.5.1", False),
        ("3.5", "13.5", False),
        ("mar21.4", "MAR21.4", True),
        ("MAR21.4", "MAR21.40", False),
        ("§ 217.132(a)", "§ 217.132(a)", True),
        ("§217.132(a)", "§ 217.132(a)", True),
        ("3.5", None, False),
    ],
)
def test_number_matches(query: str, number: str | None, expected: bool) -> None:
    assert number_matches(query, number) is expected


def test_assemble_puts_each_heading_before_its_text() -> None:
    nodes = [
        SectionNode("a", None, 3, "3.5. Numerical implementation", "1.2.5"),
        SectionNode("b", "a", 4, "3.5.1. Grid", "1.2.5.1"),
        SectionNode("c", "a", 8, "Deep", "1.2.5.1.1.1.1.1"),
    ]
    text = assemble(nodes, {"a": "Body.", "b": "", "c": "Deeper."})
    assert text == (
        "### 3.5. Numerical implementation\n\nBody.\n\n#### 3.5.1. Grid\n\n###### Deep\n\nDeeper."
    )


def _parts(text: str, max_chars: int) -> list[str]:
    parts: list[str] = []
    offset: int | None = 0
    while offset is not None:
        part, offset = page(text, offset, max_chars)
        parts.append(part)
    return parts


def test_page_cuts_between_blocks_and_loses_nothing() -> None:
    blocks = [f"Paragraph {i} " + "word " * 30 for i in range(20)]
    text = "\n\n".join(blocks)
    parts = _parts(text, 500)
    assert "".join(parts) == text
    assert len(parts) > 1
    assert all(len(p) <= 500 for p in parts)
    # Every part but the last ends on a block boundary.
    assert all(p.endswith("\n\n") for p in parts[:-1])


def test_page_never_cuts_inside_a_display_equation() -> None:
    equation = "$$ a = b\n\n+ c\n\n+ d $$"
    text = "x " * 100 + "\n\n" + equation + "\n\nAfter."
    for max_chars in range(210, len(text)):
        part, next_offset = page(text, 0, max_chars)
        if next_offset is not None:
            assert "$$" not in part or part.count("$$") % 2 == 0, max_chars


def test_page_cuts_an_oversized_block_at_a_space() -> None:
    text = "word " * 400
    part, next_offset = page(text, 0, 1000)
    assert next_offset is not None and next_offset <= 1000
    assert part.endswith(" ")
    assert "".join(_parts(text, 1000)) == text


def test_page_returns_the_rest_at_the_end() -> None:
    assert page("short", 2, 1000) == ("ort", None)


class _Row:
    def __init__(self, path: str, level: int, title: str) -> None:
        self.id = uuid.uuid4()
        self.path, self.level, self.title = path, level, title


def _parsed(tmp_path: Path) -> ParsedDocument:
    source = tmp_path / "doc.md"
    source.write_text(_DOC)
    return MarkdownParser().parse(
        source, DocumentMeta(doc_key="d", title="A Paper", doc_type="notes")
    )


def test_rebuild_maps_stored_sections_by_path_and_ignores_curated_ones(tmp_path: Path) -> None:
    parsed = _parsed(tmp_path)
    # §3.6 and its child were dropped by curation: not stored, so not asked for.
    rows = [
        _Row("1", 1, "A Paper"),
        _Row("1.1", 2, "3. Method"),
        _Row("1.1.1", 3, "3.5. Numerical implementation"),
    ]
    texts = rebuild_section_texts(parsed, rows, ["f_{1}(x) = -\\psi(x)\n\n+ g(x)"])
    assert texts[str(rows[1].id)] == "Intro to the method."
    assert texts[str(rows[2].id)].startswith("Step 1.")


@pytest.mark.parametrize(
    ("rows", "equations", "reason"),
    [
        ([("1.1", 2, "3. Methods")], [], "section tree differs at 1.1"),
        ([("1.1", 3, "3. Method")], [], "section tree differs at 1.1"),
        ([("1.9", 2, "9. Missing")], [], "section tree differs at 1.9"),
        ([("1.1", 2, "3. Method")], ["x^2 + y^2"], "stored equation not found"),
    ],
)
def test_rebuild_refuses_a_parse_that_is_not_the_stored_one(
    tmp_path: Path, rows: list[tuple[str, int, str]], equations: list[str], reason: str
) -> None:
    with pytest.raises(_Mismatch, match=re.escape(reason)):
        rebuild_section_texts(_parsed(tmp_path), [_Row(*r) for r in rows], equations)

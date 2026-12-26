"""The full text of a section (`kb.get_section`, issue #92).

A search returns excerpts; an agent implementing an algorithm needs the whole section.
Chunks cannot give it back exactly: consecutive chunks overlap, and the section chunker
merges short sibling sections into one chunk. So ingestion keeps each section's own text
(`kb.sections.content`): its blocks in reading order, rendered as chunks render them
(prose as is, `$$ latex $$ (n)` for a display equation, a table with its caption),
without its heading and without its subsections. A section is read back by rebuilding
the Markdown of its subtree: headings and texts in document order.

Pure functions only: the database side is in `kbase.lookup` and the backfill of
documents ingested before the column existed in `kbase.ingestion.backfill`.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from kbase.ingestion.chunking import render_block
from kbase.regulatory import BASEL_STANDARDS, paragraph_id
from kbase.schemas import ParsedDocument

# Characters returned by one call when the caller does not say (~10,000 tokens).
DEFAULT_MAX_CHARS = 40_000
MIN_MAX_CHARS = 500


def own_texts(doc: ParsedDocument) -> dict[str, str]:
    """Section id -> the section's own text, `""` for a section with none (a heading
    directly followed by a subsection). Blocks outside any section (before the first
    heading) belong to no section and are left out."""
    parts: dict[str, list[str]] = {s.section_id: [] for s in doc.sections}
    for block in doc.blocks:
        if block.section_id is None or block.section_id not in parts:
            continue
        rendered = render_block(block)
        if rendered.strip():
            parts[block.section_id].append(rendered)
    return {section_id: "\n\n".join(texts) for section_id, texts in parts.items()}


def path_key(path: str) -> tuple[tuple[int, int | str], ...]:
    """Sort key putting tree paths (`1.4.10` after `1.4.9`) in document order."""
    return tuple((0, int(c)) if c.isdigit() else (1, c) for c in path.split("."))


# `3.5. Numerical implementation`, `12.2.5 Particle method`, `Chapter 12`, `A.1 Proofs`,
# `Appendix B`. At most three digits per component: a year opening a title is no number.
_NUMBER_RE = re.compile(
    r"^(?:(?:chapter|section|part)\s+)?(?P<number>\d{1,3}(?:\.\d{1,3})*)\.?(?=\s|$|:)"
    r"|^appendix\s+(?P<appendix>[A-Z](?:\.\d{1,3})*)\.?(?=\s|$|:)"
    r"|^(?P<lettered>[A-Z](?:\.\d{1,3})+)\.?(?=\s|$|:)",
    re.IGNORECASE,
)
_QUERY_PREFIX_RE = re.compile(r"^(?:§+|(?:chapter|section|part|appendix)\b)\s*", re.IGNORECASE)


# What a whole regulatory text or annex is called: `MAR21 Standardised approach: …`,
# `ANNEX II Liquid currency pairs`.
_CHAPTER_RE = re.compile(
    rf"^(?:(?:{'|'.join(BASEL_STANDARDS)})\d{{1,3}}|ANNEX(?:\s+(?:[IVXLC]+|\d+)[A-Z]?)?)(?=\s|$)"
)


def section_number(title: str) -> str | None:
    """The number a document prints for a section (`3.5`, `12.2.5`, `A.1`), or the
    regulatory paragraph, chapter or annex the section is (`MAR21.4`, `Article 274(2)`,
    `MAR21`, `ANNEX I`), else None."""
    pid = paragraph_id(title)
    if pid is not None:
        return pid
    chapter = _CHAPTER_RE.match(title.strip())
    if chapter is not None:
        return chapter.group(0)
    match = _NUMBER_RE.match(title.strip())
    if match is None:
        return None
    return match.group("number") or match.group("appendix") or match.group("lettered")


def _key(value: str) -> str:
    return re.sub(r"\s+", "", value).rstrip(".").lower()


def number_matches(query: str, number: str | None) -> bool:
    """Whether a number the caller wrote (`3.5`, `§3.5`, `Section 3.5.`, `mar21.4`,
    `§ 217.132(a)`) names a section numbered `number`. Case, spaces and a trailing
    dot are ignored."""
    if number is None:
        return False
    wanted = {_key(query), _key(_QUERY_PREFIX_RE.sub("", query.strip()))}
    return _key(number) in wanted


@dataclass(frozen=True)
class SectionNode:
    section_id: str
    parent_id: str | None
    level: int
    title: str
    path: str


def heading(node: SectionNode) -> str:
    return f"{'#' * min(max(node.level, 1), 6)} {node.title}"


def assemble(nodes: Sequence[SectionNode], contents: dict[str, str]) -> str:
    """The Markdown of `nodes` (already in document order): each section's heading then
    its own text, blank lines between blocks."""
    parts: list[str] = []
    for node in nodes:
        parts.append(heading(node))
        text = contents.get(node.section_id, "")
        if text.strip():
            parts.append(text)
    return "\n\n".join(parts)


_DISPLAY_EQUATION_RE = re.compile(r"\$\$.*?\$\$", re.DOTALL)


def _break_points(text: str) -> list[int]:
    """Offsets where a part may start: after a blank line, never inside a display
    equation (LaTeX can hold blank lines of its own)."""
    inside = [(m.start(), m.end()) for m in _DISPLAY_EQUATION_RE.finditer(text)]
    points: list[int] = []
    j = 0
    for match in re.finditer(r"\n\n+", text):
        cut = match.end()
        while j < len(inside) and inside[j][1] <= cut:
            j += 1
        if j < len(inside) and inside[j][0] < cut:
            continue
        points.append(cut)
    return points


def page(text: str, offset: int, max_chars: int) -> tuple[str, int | None]:
    """The part of `text` starting at `offset`, at most `max_chars` long, and where the
    next part starts (None at the end). A part ends between blocks when one fits, so a
    paragraph, an equation or a table is never cut; a single block longer than
    `max_chars` is cut at a space."""
    end = offset + max_chars
    if end >= len(text):
        return text[offset:], None
    cut = max((p for p in _break_points(text) if offset < p <= end), default=None)
    if cut is None:
        space = text.rfind(" ", offset + 1, end)
        cut = space + 1 if space > offset else end
    return text[offset:cut], cut

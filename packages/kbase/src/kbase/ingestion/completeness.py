"""What a conversion lost: the harvested source against its Markdown (issue #142).

A capital rule copied from a Markdown that dropped a formula, a list or an annex is wrong
in silence. Each harvested document keeps its source file; this module reads the source on
its own (it shares no code with the converters, so a converter's blind spot is not its
own) and reports what the Markdown does not hold:

- a formula image still written `[formula: <image>]`, which nobody has read yet;
- a formula of the source with no counterpart in the text;
- a blank left in a Basel footnote or FAQ: bis.org itself drops their formulas
  ("is determined by   , where"), so only the PDF has them;
- an annex, article or numbered paragraph with no heading;
- in Basel paragraphs and EU annexes, a passage (list item, table cell) that is absent.

Counts are made per unit (paragraph, article, annex), so a formula too many in one does
not hide one missing in another; eCFR and PRA documents are one single unit. What it does
not see: a formula that was read, but read wrong.
"""

from __future__ import annotations

import re
import warnings
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning
from bs4.element import Comment, NavigableString, PageElement, Tag

from kbase.regulatory import BASEL_STANDARDS, matches_prefix, paragraph_id
from kbase.schemas import ConversionIssue, SourceFile, SourceFormat

WHOLE = ""  # the unit of a document read as a whole

# ------------------------------------------------------------------------- Markdown side

_PLACEHOLDER_RE = re.compile(r"\[formula(?:: [^\]]*)?\]")
# An opening `$` touches what follows it, a closing one what precedes it and no digit: two
# amounts (`$100/day or $200/day`) are not a formula. The PRA's own `\[…\]` stays as is when
# it sits inside a sentence.
_FORMULA_RE = re.compile(
    r"\\\[.+?\\\]|\$\$.+?\$\$|\$(?![\s$])(?:(?:[^$\n]|\n(?!\n))*[^\s$])?\$(?!\d)", re.DOTALL
)
# A table, prose or a diagram read from an image (`harvest.readings`): one image, whatever
# formulas it holds.
_IMAGE_TEXT_RE = re.compile(r"\[read from image ([^\]]+)\].*?\[end of image \1\]", re.DOTALL)
# PDF formulas `basel_formulas` could not place: listed after the paragraph, on top of the
# placeholders they may belong to.
_LISTED_RE = re.compile(r"^Formulas of this paragraph \(from the PDF\):.*$", re.MULTILINE)
_NOTE_MARK_RE = re.compile(r"\[\^[^\]]+\]")
_ANNEX_RE = re.compile(r"^(ANNEX(?:\s+(?:[IVXLC]+|\d+)[A-Z]?)?)(?=\s|$)", re.IGNORECASE)
_UNIT_HEADING_RE = re.compile(
    rf"^(?:#{{2,3}}\s+(?P<division>.*)|####\s+(?P<basel>(?:{'|'.join(BASEL_STANDARDS)})"
    r"\d{1,3}\.\d{1,3}[a-z]?))\s*$",
    re.MULTILINE,
)
_ARTICLE_RE = re.compile(r"^Article\s+(\d{1,4}[a-z]*)(?=\s|$)")


def _annex_label(text: str) -> str | None:
    match = _ANNEX_RE.match(text)
    return " ".join(match.group(1).upper().split()) if match else None


@dataclass
class _Text:
    unread: int = 0  # placeholders
    formulas: int = 0
    words: str = ""  # letters and digits only, formulas left out


def _squash(text: str) -> str:
    return re.sub(r"[\W_]+", "", text).lower()


def _read(text: str) -> _Text:
    text, images = _IMAGE_TEXT_RE.subn(" ", _LISTED_RE.sub("", text))
    unread = len(_PLACEHOLDER_RE.findall(text))
    text, formulas = _FORMULA_RE.subn(" ", _PLACEHOLDER_RE.sub(" ", text))
    return _Text(unread, images + formulas, _squash(_NOTE_MARK_RE.sub(" ", text)))


def _markdown_units(markdown: str) -> dict[str, str]:
    """Unit label -> its Markdown, up to the next paragraph, article, annex or division."""
    marks = list(_UNIT_HEADING_RE.finditer(markdown))
    units: dict[str, str] = {}
    for i, mark in enumerate(marks):
        label = mark.group("basel")
        if label is None:
            title = mark.group("division")
            article = _ARTICLE_RE.match(title)
            label = f"Article {article.group(1)}" if article else _annex_label(title)
        if label is None:
            continue
        end = marks[i + 1].start() if i + 1 < len(marks) else len(markdown)
        units[label] = units.get(label, "") + markdown[mark.start() : end]
    return units


# --------------------------------------------------------------------------- source side


@dataclass
class _Unit:
    formulas: int = 0
    gaps: int = 0
    passages: list[str] = field(default_factory=list)  # texts the Markdown must hold


_SILENT = frozenset({"script", "style", "button", "svg", "summary"})
_NOTE_CLASSES = frozenset(
    {"footnote__citations-wrapper", "footnote-link", "footnote", "modref", "arrow"}
)
_BREAKS = frozenset(
    {"p", "li", "td", "th", "tr", "div", "ol", "ul", "table", "details", "br", "h4", "h5"}
)
_AMENDMENT_RE = re.compile(r"[▼►◄]\s*[A-Z]\d*")
# Shorter passages (`(a)`, `1.7%`) are found anywhere: they prove nothing.
_MIN_PASSAGE = 4


def _classes(node: Tag) -> set[str]:
    value = node.get("class")
    return set(value.split()) if isinstance(value, str) else set(value or [])


def _passages(root: Tag) -> list[str]:
    """The texts between two block limits, formulas or note marks, in order."""
    out: list[str] = []
    buffer: list[str] = []

    def flush() -> None:
        text = " ".join(_AMENDMENT_RE.sub("", "".join(buffer)).split())
        buffer.clear()
        if len(_squash(text)) >= _MIN_PASSAGE:
            out.append(text)

    def walk(node: PageElement) -> None:
        if isinstance(node, NavigableString):
            if not isinstance(node, Comment):
                buffer.append(str(node))
            return
        if not isinstance(node, Tag) or node.name in _SILENT:
            return
        if node.name in {"img", "math"} or _classes(node) & _NOTE_CLASSES:
            flush()
            return
        limit = node.name in _BREAKS
        if limit:
            flush()
        for child in node.children:
            walk(child)
        if limit:
            flush()

    walk(root)
    flush()
    return out


# `( )`, several spaces inside a sentence, or before a punctuation mark (`would be:   .`).
_GAP_RE = re.compile(r"\(\s+\)|(?<=[^\s.:;?!]) {2,}(?=\S)|(?<=[:;]) {2,}(?=[.,;])")


def _note_gaps(body: Tag) -> int:
    texts = [t for note in body.select("table.footnote-list") for t in note.find_all(string=True)]
    return sum(len(_GAP_RE.findall(str(t))) for t in texts)


def _formula_count(root: Tag) -> int:
    return len(root.find_all(["img", "math"]))


def _basel(soup: BeautifulSoup) -> dict[str, _Unit]:
    units: dict[str, _Unit] = {}
    # The page's title, `MAR21 Standardised approach: …`, names the standard.
    card = soup.select_one("div.card-summary")
    standard = re.search(rf"\b({'|'.join(BASEL_STANDARDS)})\d{{1,3}}\b", card.text if card else "")
    for item in soup.select("div.chapters-content div.framework-paragraph"):
        number = str(item.get("id") or "")
        body = item.select_one("div.paragraph-body")
        if standard is None or body is None or not re.fullmatch(r"\d+\.\d+[a-z]?", number):
            continue
        units[standard.group(1) + number] = _Unit(
            _formula_count(body), _note_gaps(body), _passages(body)
        )
    return units


def _eu(soup: BeautifulSoup) -> dict[str, _Unit]:
    units: dict[str, _Unit] = {}
    for div in soup.find_all("div", id=re.compile(r"^art_\d{1,4}[a-z]*$")):
        if isinstance(div, Tag):
            units[f"Article {str(div['id'])[4:]}"] = _Unit(_formula_count(div))
    annexes = [
        div
        for div in soup.find_all("div", id=re.compile(r"^anx_"))
        if isinstance(div, Tag) and div.find_parent("div", id=re.compile(r"^anx_")) is None
    ]
    for div in annexes:
        label = next((a for a in map(_annex_label, _passages(div)[:1]) if a), None)
        label = label or f"ANNEX {str(div['id'])[4:]}".upper()
        units[label] = _Unit(_formula_count(div), passages=_passages(div))
    # A heading outside any `anx_` block: older pages have no container.
    for p in soup.find_all("p"):
        if p.find_parent("div", id=re.compile(r"^anx_")) is not None:
            continue
        text = " ".join(_AMENDMENT_RE.sub("", p.get_text(" ")).split())
        label = _annex_label(text)
        if label and len(label) == len(text) and p.find_parent(["td", "li"]) is None:
            units.setdefault(label, _Unit())
    return units


def _leg(soup: BeautifulSoup) -> dict[str, _Unit]:
    """legislation.gov.uk (CLML): MathML formulas, or images."""
    units: dict[str, _Unit] = {}
    outside = ["versions", "resources", "commentaries", "footnotes", "ukm:metadata"]
    for block in soup.find_all(["p1", "schedule"]):
        if not isinstance(block, Tag) or block.find_parent(outside) is not None:
            continue
        number = block.find("pnumber" if block.name == "p1" else "number")
        title = " ".join(number.get_text(" ").split()) if isinstance(number, Tag) else ""
        article = _ARTICLE_RE.match(title)
        label = f"Article {article.group(1)}" if article else _annex_label(title)
        if label is None:
            continue
        formulas = [
            f
            for f in block.find_all(["math", "m:math", "mml:math", "image"])
            if f.find_parent(outside) is None
        ]
        units.setdefault(label, _Unit()).formulas += len(formulas)
    return units


def _ecfr(soup: BeautifulSoup) -> dict[str, _Unit]:
    count = 0
    for section in soup.find_all("div8"):
        images = [i for i in section.find_all("img") if i.find_parent(["cita", "ednote"]) is None]
        bare = [
            m for m in section.find_all(["math", "gph"]) if m.find(["img", "math", "gph"]) is None
        ]
        count += len(images) + len(bare)
    return {WHOLE: _Unit(count)}


def _pra(soup: BeautifulSoup) -> dict[str, _Unit]:
    count = 0
    for block in soup.select("div.row-block div.div-row__col-2"):
        count += _formula_count(block) + len(re.findall(r"\\\[.+?\\\]", block.get_text(), re.S))
    return {WHOLE: _Unit(count)}


_READERS = {"basel": _basel, "eu": _eu, "leg": _leg, "ecfr": _ecfr, "pra": _pra}


@lru_cache(maxsize=2)
def _source_units(path: Path, kind: SourceFormat, _mtime_ns: int) -> dict[str, _Unit]:
    """Cached: a dozen documents are cut from the one consolidated CRR page."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
        soup = BeautifulSoup(path.read_text(encoding="utf-8", errors="replace"), "html.parser")
    return _READERS[kind](soup)


# ---------------------------------------------------------------------------- comparison


def _compare(where: str, source: _Unit, markdown: str) -> list[ConversionIssue]:
    text = _read(markdown)
    issues: list[ConversionIssue] = []
    missing = source.formulas - text.unread - text.formulas
    if missing > 0:
        issues.append(ConversionIssue(kind="missing_formula", where=where, count=missing))
    # Formulas beyond those of the page fill its blanks (`harvest.readings.fill_notes`).
    gaps = source.gaps - max(0, -missing)
    if gaps > 0:
        issues.append(ConversionIssue(kind="source_gap", where=where, count=gaps))
    absent = [p for p in source.passages if _squash(p) not in text.words]
    if not absent and where.startswith("ANNEX") and text.words == _squash(where):
        absent = [f"{where}: a heading and nothing under it"]
    if absent:
        issues.append(
            ConversionIssue(
                kind="missing_text", where=where, count=len(absent), detail=absent[0][:160]
            )
        )
    return issues


def _unread(markdown: str, units: dict[str, str]) -> list[ConversionIssue]:
    """Placeholders by unit, those outside any unit on the whole document."""
    counts = Counter({label: _read(text).unread for label, text in units.items()})
    counts[WHOLE] += _read(markdown).unread - sum(counts.values())
    return [
        ConversionIssue(kind="unread_formula", where=label, count=count)
        for label, count in counts.items()
        if count > 0
    ]


def _absent_unit(label: str, source: SourceFile) -> ConversionIssue | None:
    if label.startswith("ANNEX"):
        return ConversionIssue(kind="missing_annex", where=label) if source.whole else None
    if label.startswith("Article"):
        return ConversionIssue(kind="missing_article", where=label) if source.whole else None
    return ConversionIssue(kind="missing_paragraph", where=label)


def check(markdown: str, source: SourceFile | None) -> list[ConversionIssue]:
    """What `markdown` lacks. Without a source, only the unread formulas are known."""
    units = _markdown_units(markdown)
    issues = _unread(markdown, units)
    if source is None:
        return issues
    path = Path(source.path)
    expected = _source_units(path, source.format, path.stat().st_mtime_ns) if path.is_file() else {}
    if not expected:  # gone, or a page in which nothing was recognised
        return [*issues, ConversionIssue(kind="unchecked", where=WHOLE, detail=path.name)]
    for label, unit in expected.items():
        if label == WHOLE:
            issues += _compare(label, unit, markdown)
        elif label in units:
            issues += _compare(label, unit, units[label])
        elif (absent := _absent_unit(label, source)) is not None:
            issues.append(absent)
    return issues


def check_file(markdown_path: Path, source: SourceFile | None) -> list[ConversionIssue] | None:
    """`check` on a manifest entry's file. None when nothing can be said: a PDF, or a text
    with no source file and no formula left unread. A source that cannot be read is an
    issue, never an exception: the document itself is still good to ingest."""
    if markdown_path.suffix.lower() not in {".md", ".markdown"}:
        return None
    try:
        issues = check(markdown_path.read_text(encoding="utf-8"), source)
    except (OSError, ValueError, AssertionError, RecursionError) as exc:
        return [ConversionIssue(kind="unchecked", where=WHOLE, detail=str(exc)[:160])]
    return issues if issues or source is not None else None


def concerning(issues: list[ConversionIssue], paragraphs: list[str]) -> list[ConversionIssue]:
    """The issues a reader of `paragraphs` must know: those on these paragraphs, their
    parents or children, and those not tied to a paragraph (an annex, the document)."""
    return [
        issue
        for issue in issues
        if (where := paragraph_id(issue.where)) is None
        or any(matches_prefix(p, where) or matches_prefix(where, p) for p in paragraphs)
    ]

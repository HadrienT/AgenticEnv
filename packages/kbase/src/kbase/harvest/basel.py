"""Basel Framework chapter pages (bis.org) → the Markdown dialect `MarkdownParser` reads
(WP20 §5.1, §6.1).

Each numbered paragraph becomes its own heading (`#### MAR21.4`), so its chunks carry
the id (`kbase.regulatory.paragraph_id`). The chapter's headings (`h4`) and sub-headings
(muted lines) become `##` / `###`. Footnotes and FAQs are written inside the paragraph
that holds them. Formulas are SVG glyph outlines with no text: they become a
`[formula: <image name>]` placeholder, never guessed.

Fetching follows bis.org's robots.txt: chapter pages only (the standard index pages and
`/sites/default/files/`, where the formula images live, are disallowed). Any chapter
page lists every chapter of the framework, so discovery starts from one.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import Protocol

import yaml
from bs4 import BeautifulSoup
from bs4.element import NavigableString, PageElement, Tag
from corelib.errors import AppError, DependencyError
from pydantic import BaseModel

from kbase.harvest.basel_formulas import merge_formulas
from kbase.harvest.http import RawResponse
from kbase.harvest.readings import Readings, fill_notes, place

BIS_ROOT = "https://www.bis.org"
_CHAPTER_HREF_RE = re.compile(
    r"^/committees/bcbs/basel-framework/standard/(?P<std>[a-z]+)/(?P<num>\d+)"
    r"/inforce/(?P<inforce>\d{4}-\d{2}-\d{2})/published/(?P<published>\d{4}-\d{2}-\d{2})$"
)
_PARAGRAPH_ID_RE = re.compile(r"^\d{1,3}\.\d{1,3}[a-z]?$")
_EFFECTIVE_RE = re.compile(r"Effective as of:\s*(\d{1,2} \w{3} \d{4})")
_BARE_LABEL_RE = re.compile(r"^(?:[-•–]|\([a-z0-9]{1,4}\))$")
_WS_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class ChapterRef:
    code: str  # MAR21
    standard: str  # MAR
    title: str
    url: str
    in_force: date
    published: date


@dataclass(frozen=True)
class ChapterConversion:
    markdown: str
    code: str
    title: str
    summary: str
    effective: date | None
    paragraphs: int
    formulas: int
    tables: int
    footnotes: int
    faqs: int


def _list_label(depth: int, index: int) -> str:
    """BIS numbering: (1), then (a), then (i)."""
    if depth == 0 or index > 26:
        return f"({index})"
    if depth == 1:
        return f"({chr(ord('a') + index - 1)})"
    return f"({_roman(index)})"


def _roman(n: int) -> str:
    numerals = [(10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")]
    out = ""
    for value, symbol in numerals:
        while n >= value:
            out += symbol
            n -= value
    return out


def _clean(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _classes(el: Tag) -> set[str]:
    value = el.get("class")
    if isinstance(value, str):
        return {value}
    return set(value or [])


def chapter_refs(html: str) -> list[ChapterRef]:
    """Every chapter a Basel Framework page links to, in page order, once each. A page
    may link two publications of the same chapter (CAP10: 2019-12-15 and a corrected
    2020-06-05): the latest one is kept, so the result does not depend on the page."""
    soup = BeautifulSoup(html, "html.parser")
    refs: dict[str, ChapterRef] = {}
    for anchor in soup.find_all("a", href=True):
        if not isinstance(anchor, Tag):
            continue
        match = _CHAPTER_HREF_RE.match(str(anchor["href"]))
        if not match:
            continue
        code = f"{match['std'].upper()}{match['num']}"
        label = anchor.select_one(".accordion-subitem__label")
        published = date.fromisoformat(match["published"])
        if label is None or (code in refs and refs[code].published >= published):
            continue
        refs[code] = ChapterRef(
            code=code,
            standard=match["std"].upper(),
            title=_clean(label.get_text(" ")),
            url=BIS_ROOT + str(anchor["href"]),
            in_force=date.fromisoformat(match["inforce"]),
            published=published,
        )
    return list(refs.values())


class _Converter:
    def __init__(self, page_url: str) -> None:
        self.page_url = page_url
        self.formulas = 0
        self.tables = 0
        self.footnotes = 0
        self.faqs = 0

    # -- inline -----------------------------------------------------------------
    def inline(self, node: PageElement) -> str:
        if isinstance(node, NavigableString):
            return str(node)
        if not isinstance(node, Tag):
            return ""
        if node.name == "img":
            self.formulas += 1
            src = node.get("src")
            name = str(src).rsplit("/", 1)[-1] if src else ""
            return f" [formula: {name}] " if name else " [formula] "
        if node.name == "br":
            return " "
        if node.name in {"script", "style", "button", "svg"}:
            return ""
        if "footnote__citations-wrapper" in _classes(node):
            marks = [_clean(a.get_text()) for a in node.find_all("a")]
            return "".join(f"[^{m}]" for m in marks if m)
        if node.name in {"sup"} and node.find("a", class_="footnote-link"):
            return "".join(f"[^{_clean(a.get_text())}]" for a in node.find_all("a"))
        if node.name in {"sub", "sup"}:
            inner = _clean("".join(self.inline(c) for c in node.children))
            return f"{'_' if node.name == 'sub' else '^'}{{{inner}}}" if inner else ""
        inner = "".join(self.inline(child) for child in node.children)
        return f" {inner} " if node.name in {"p", "li", "div"} else inner

    # -- blocks -----------------------------------------------------------------
    def table(self, table: Tag) -> str | None:
        rows: list[list[str]] = []
        for row in table.find_all("tr"):
            if not isinstance(row, Tag):
                continue
            cells: list[str] = []
            for cell in row.find_all(["td", "th"], recursive=False):
                if not isinstance(cell, Tag):
                    continue
                text = _clean(self.inline(cell)).replace("|", "\\|")
                span = cell.get("colspan")
                cells.append(text)
                if isinstance(span, str) and span.isdigit():
                    cells.extend([""] * (int(span) - 1))
            if any(cells):
                rows.append(cells)
        if len(rows) < 2:  # one row is layout, not a table
            text = _clean(" ".join(c for row in rows for c in row))
            return _escape(text) if text else None
        self.tables += 1
        width = max(len(r) for r in rows)
        padded = [r + [""] * (width - len(r)) for r in rows]
        lines = ["| " + " | ".join(padded[0]) + " |", "|" + "---|" * width]
        lines += ["| " + " | ".join(r) + " |" for r in padded[1:]]
        return "\n".join(lines)

    def list_items(self, el: Tag, depth: int, out: list[str]) -> None:
        ordered = el.name == "ol"
        for index, item in enumerate(el.find_all("li", recursive=False), start=1):
            if not isinstance(item, Tag):
                continue
            own = "".join(
                self.inline(c)
                for c in item.children
                if not (isinstance(c, Tag) and c.name in {"ol", "ul", "table", "details"})
            )
            prefix = _list_label(depth, index) if ordered else "-"
            text = _clean(own)
            if text:
                out.append(_escape(f"{prefix} {text}"))
            for child in item.children:
                if isinstance(child, Tag) and child.name in {"ol", "ul"}:
                    self.list_items(child, depth + 1, out)
                elif isinstance(child, Tag) and child.name == "table":
                    md = self.table(child)
                    if md:
                        out.append(md)
                elif isinstance(child, Tag) and child.name == "details":
                    out.extend(self.notes(child))

    def notes(self, details: Tag) -> list[str]:
        """Footnotes (`[^1]: …`) and FAQs (`FAQ1: …`) of one paragraph."""
        out: list[str] = []
        is_faq = "faq" in _clean(details.summary.get_text()).lower() if details.summary else False
        tables = details.select("table.footnote-list")
        if not tables:
            return self.body(details)
        for table in tables:
            if not isinstance(table, Tag):
                continue
            for row in table.find_all("tr"):
                if isinstance(row, Tag) and row.find_parent("table") is table:
                    out.extend(self.note(row, is_faq))
        return out

    def note(self, row: Tag, is_faq: bool) -> list[str]:
        """One footnote or FAQ, its lists and tables included. A row with a single cell
        continues the note above it."""
        cells = [c for c in row.find_all("td", recursive=False) if isinstance(c, Tag)]
        parts = [part for cell in (cells[1:] or cells) for part in self.body(cell)]
        if len(cells) < 2:
            return parts
        ident = _clean(cells[0].get_text())
        if is_faq:
            self.faqs += 1
            return [f"{ident}: {parts[0]}" if parts else f"{ident}:", *parts[1:]]
        self.footnotes += 1
        if any("\n" in part for part in parts):  # a table stays a block of its own
            return [f"[^{ident}]:", *parts]
        return [f"[^{ident}]: {' '.join(parts)}"]

    def body(self, body: Tag) -> list[str]:
        """Text, lists and tables in order, then the notes. A wrapper (`div`, `span`) that
        holds blocks is walked into, so nothing inside it is dropped or run together."""
        out: list[str] = []
        notes: list[str] = []
        run: list[str] = []

        def flush() -> None:
            text = _clean("".join(run))
            run.clear()
            if text and out and _BARE_LABEL_RE.match(out[-1]):
                out[-1] += f" {text}"  # `(i)` or `-` alone, its text in the next block
            elif text:
                out.append(_escape(text))

        def walk(node: Tag) -> None:
            for child in node.children:
                if not isinstance(child, Tag):
                    run.append(self.inline(child))
                elif child.name == "summary":
                    continue
                elif child.name == "details":
                    flush()
                    notes.extend(self.notes(child))
                elif child.name in {"ol", "ul"}:
                    flush()
                    self.list_items(child, 0, out)
                elif child.name == "table":
                    flush()
                    md = self.table(child)
                    if md:
                        out.append(md)
                elif child.find(["p", "ol", "ul", "table", "details"]):
                    flush()
                    walk(child)
                    flush()
                elif child.name in {"p", "div"}:
                    flush()
                    run.append(self.inline(child))
                    flush()
                else:
                    run.append(self.inline(child))

        walk(body)
        flush()
        return out + notes


def _escape(line: str) -> str:
    """A line starting with these would be re-read as structure by `MarkdownParser`."""
    return "\\" + line if line.startswith(("#", "$$", "|", "<!--")) else line


def _effective(text: str) -> date | None:
    match = _EFFECTIVE_RE.search(text)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%d %b %Y").date()
    except ValueError:
        return None


def convert_chapter(html: str, code: str, page_url: str = BIS_ROOT) -> ChapterConversion:
    """One chapter page → Markdown with a heading per numbered paragraph."""
    soup = BeautifulSoup(html, "html.parser")
    content = soup.select_one("div.chapters-content")
    if content is None:
        raise ValueError(f"{code}: no chapters-content block, not a Basel Framework chapter page")

    card = soup.select_one("div.card-summary")
    card_text = _clean(card.get_text(" ")) if card else ""
    title = code
    summary = ""
    if card is not None:
        heading = card.find(["h1", "h2", "h3"])
        heading_text = _clean(heading.get_text(" ")) if isinstance(heading, Tag) else ""
        title = heading_text or code
        para = card.find("p")
        summary = _clean(para.get_text(" ")) if isinstance(para, Tag) else ""
    if not title.startswith(code):
        title = f"{code} {title}".strip()

    converter = _Converter(page_url)
    blocks: list[str] = [f"# {title}"]
    if summary:
        blocks.append(_escape(summary))
    paragraphs = 0
    for item in content.select("div.framework-paragraph"):
        pid = str(item.get("id") or "")
        if _PARAGRAPH_ID_RE.match(pid):
            paragraphs += 1
            blocks.append(f"#### {code.rstrip('0123456789')}{pid}")
            body = item.select_one("div.paragraph-body")
            if body is not None:
                blocks.extend(converter.body(body))
            continue
        h4 = item.find("h4")
        if isinstance(h4, Tag):
            text = _clean(h4.get_text(" "))
            if text:
                blocks.append(f"## {text}")
            continue
        muted = item.select_one(".text-muted")
        if isinstance(muted, Tag):
            text = _clean(muted.get_text(" "))
            if text:
                blocks.append(f"### {text}")

    return ChapterConversion(
        markdown="\n\n".join(blocks) + "\n",
        code=code,
        title=title,
        summary=summary,
        effective=_effective(card_text),
        paragraphs=paragraphs,
        formulas=converter.formulas,
        tables=converter.tables,
        footnotes=converter.footnotes,
        faqs=converter.faqs,
    )


# Topic of each chapter (WP20 §5.2); a chapter not listed takes its standard's default.
_STANDARD_TOPICS = {
    "SCO": "reg-scope", "CAP": "reg-capital-definition", "RBC": "reg-capital-requirements",
    "CRE": "reg-credit-risk", "MAR": "reg-market-risk", "OPE": "reg-op-risk",
    "LEV": "reg-leverage", "LEX": "reg-large-exposures", "LCR": "reg-liquidity",
    "NSF": "reg-liquidity", "SRP": "reg-supervisory-review", "DIS": "reg-disclosure",
    "BCP": "reg-core-principles", "MGN": "reg-margin-requirements",
}  # fmt: skip
_CHAPTER_TOPICS = {
    **{f"CRE{n}": "reg-credit-sa" for n in (20, 21, 22)},
    **{f"CRE{n}": "reg-irb" for n in (30, 31, 32, 33, 34, 35, 36)},
    **{f"CRE{n}": "reg-securitisation" for n in (40, 41, 42, 43, 44, 45)},
    "CRE50": "reg-ccr", "CRE51": "reg-ccr", "CRE52": "reg-ccr-sa-ccr", "CRE53": "reg-ccr-imm",
    "CRE54": "reg-ccr-ccp", "CRE55": "reg-ccr", "CRE56": "reg-ccr",
    **{f"MAR{n}": "reg-frtb-scope" for n in (10, 11, 12)},
    **{f"MAR{n}": "reg-frtb-sa" for n in (20, 21, 22, 23)},
    **{f"MAR{n}": "reg-frtb-ima" for n in (30, 31, 32, 33)},
    "MAR40": "reg-frtb-simplified", "MAR50": "reg-cva-capital",
    "RBC20": "reg-capital-requirements", "RBC40": "reg-gsib",
}  # fmt: skip
_MANIFEST_HEADER = (
    "# Generated by `kbase harvest-basel` (WP20), then read by `kbase ingest`. Paths are\n"
    "# relative to AGX_PATHS_DOCUMENTS_DIR. Basel Framework chapters, one document per\n"
    "# chapter, the version in force; re-running replaces an entry by its doc_key.\n"
)
LICENSE = (
    "(c) Bank for International Settlements; excerpts may be reproduced with the source "
    "stated. Kept local, not redistributed."
)


def topic_for(code: str, standard: str) -> str:
    return _CHAPTER_TOPICS.get(code, _STANDARD_TOPICS.get(standard, "reg-other"))


def doc_key_for(code: str) -> str:
    return f"bcbs-{code.lower()}"


def manifest_entry(
    ref: ChapterRef, conversion: ChapterConversion, md_path: str, html_path: str
) -> dict[str, object]:
    return {
        "doc_key": doc_key_for(ref.code),
        "path": md_path,
        "source": {"path": html_path, "format": "basel"},
        "title": conversion.title,
        "authors": ["Basel Committee on Banking Supervision"],
        "year": ref.published.year,
        "doc_type": "standard",
        "topic": topic_for(ref.code, ref.standard),
        "source_url": ref.url,
        "license": LICENSE,
        "valid_from": (conversion.effective or ref.in_force).isoformat(),
    }


def upsert_manifest(path: Path, entries: list[dict[str, object]]) -> tuple[int, int]:
    """Writes `entries` into the regulation manifest, replacing those with the same
    doc_key; returns (added, replaced). Other entries are kept in their order."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else None
    documents: list[dict[str, object]] = []
    if isinstance(raw, dict):
        documents = [d for d in raw.get("documents") or [] if isinstance(d, dict)]
    index = {d.get("doc_key"): i for i, d in enumerate(documents)}
    added = replaced = 0
    for entry in entries:
        position = index.get(entry["doc_key"])
        if position is None:
            index[entry["doc_key"]] = len(documents)
            documents.append(entry)
            added += 1
        else:
            documents[position] = entry
            replaced += 1
    path.parent.mkdir(parents=True, exist_ok=True)
    body = yaml.safe_dump(
        {"collection": "regulation", "jurisdiction": "intl", "documents": documents},
        sort_keys=False,
        allow_unicode=True,
        width=100,
    )
    path.write_text(_MANIFEST_HEADER + "\n" + body, encoding="utf-8")
    return added, replaced


class BaselReport(BaseModel):
    chapters_found: int
    chapters_selected: list[str]
    converted: list[str] = []
    failed: dict[str, str] = {}
    # Chapters with no numbered paragraph (SCO95): nothing to cite, left out on purpose.
    skipped: dict[str, str] = {}
    paragraphs: int = 0
    formulas: int = 0
    manifest_added: int = 0
    manifest_replaced: int = 0
    requests: int = 0


class _Getter(Protocol):
    requests_made: int

    def get(self, url: str) -> RawResponse: ...


def _known_urls(manifest: Path) -> dict[str, str]:
    """doc_key -> address of the publication the manifest holds."""
    raw = yaml.safe_load(manifest.read_text(encoding="utf-8")) if manifest.is_file() else None
    documents = (raw.get("documents") or []) if isinstance(raw, dict) else []
    return {d["doc_key"]: str(d.get("source_url", "")) for d in documents if isinstance(d, dict)}


def _latest_known(ref: ChapterRef, known_url: str) -> ChapterRef:
    """`ref`, or the later publication of the same version that the manifest holds: bis.org's
    navigation links CAP10's of 2020-06-05 on some days and 2019-12-15's on others, and going
    back would lose an FAQ, then rewrite the entry at the next refresh."""
    match = _CHAPTER_HREF_RE.match(known_url.removeprefix(BIS_ROOT))
    if match is None or match["inforce"] != ref.in_force.isoformat():
        return ref
    published = date.fromisoformat(match["published"])
    return replace(ref, url=known_url, published=published) if published > ref.published else ref


# A dead site costs up to 5 minutes a chapter in retries: give up on it, not on the run.
_MAX_UNANSWERED = 3


def _fetch_chapter(client: _Getter, ref: ChapterRef) -> tuple[ChapterRef, str] | int:
    """The chapter's page and the publication it is, or the HTTP status of a refusal."""
    response = client.get(ref.url)
    if response.status != 200:
        return response.status
    html = response.body.decode("utf-8", errors="replace")
    # The seed may link an older publication of the chapter than the chapter's own
    # page does (CAP10: 2019-12-15 on the seed, 2020-06-05 on its page).
    newer = next(
        (r for r in chapter_refs(html) if r.code == ref.code and r.published > ref.published),
        None,
    )
    if newer is not None and newer.in_force <= date.today():
        again = client.get(newer.url)
        if again.status == 200:
            return newer, again.body.decode("utf-8", errors="replace")
    return ref, html


def harvest_basel(
    client: _Getter,
    *,
    seed_url: str,
    standards: list[str],
    chapters: list[str],
    documents_dir: Path,
    html_dir: str,
    md_dir: str,
    manifest: Path,
    dry_run: bool = False,
) -> BaselReport:
    """Fetches the selected chapters (by standard, or by code), converts them, and
    upserts their manifest entries. `dry_run` only lists what would be fetched."""
    seed = client.get(seed_url)
    if seed.status != 200:
        raise DependencyError(
            f"Basel Framework seed page returned HTTP {seed.status}: {seed_url}",
            details={"url": seed_url, "status": seed.status},
        )
    refs = chapter_refs(seed.body.decode("utf-8", errors="replace"))
    wanted_std = {s.upper() for s in standards}
    wanted_codes = {c.upper() for c in chapters}
    selected = [r for r in refs if r.standard in wanted_std or r.code in wanted_codes]
    report = BaselReport(chapters_found=len(refs), chapters_selected=[r.code for r in selected])
    if dry_run:
        report.requests = client.requests_made
        return report

    known = _known_urls(manifest)
    entries: list[dict[str, object]] = []
    unanswered = 0  # chapters in a row bis.org did not answer for, every retry used
    for ref in selected:
        if unanswered >= _MAX_UNANSWERED:
            report.failed[ref.code] = "not asked: bis.org stopped answering"
            continue
        try:
            latest = _latest_known(ref, known.get(doc_key_for(ref.code), ""))
            fetched = _fetch_chapter(client, latest)
            if isinstance(fetched, int) and latest != ref:  # withdrawn since
                fetched = _fetch_chapter(client, ref)
        except DependencyError as exc:
            unanswered += 1
            report.failed[ref.code] = exc.message
            continue
        unanswered = 0
        if isinstance(fetched, int):
            report.failed[ref.code] = f"HTTP {fetched}"
            continue
        ref, html = fetched
        try:
            conversion = convert_chapter(html, ref.code, ref.url)
        except ValueError as exc:
            report.failed[ref.code] = str(exc)
            continue
        if conversion.paragraphs == 0:
            report.skipped[ref.code] = "no numbered paragraph"
            continue
        html_rel = f"{html_dir.rstrip('/')}/{ref.code}.html"
        html_path = documents_dir / html_rel
        md_rel = f"{md_dir.rstrip('/')}/{ref.code}.md"
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(html, encoding="utf-8")
        (documents_dir / md_rel).parent.mkdir(parents=True, exist_ok=True)
        (documents_dir / md_rel).write_text(conversion.markdown, encoding="utf-8")
        entries.append(manifest_entry(ref, conversion, md_rel, html_rel))
        report.converted.append(ref.code)
        report.paragraphs += conversion.paragraphs
        report.formulas += conversion.formulas
    report.manifest_added, report.manifest_replaced = upsert_manifest(manifest, entries)
    report.requests = client.requests_made
    return report


_PDF_HREF_RE = re.compile(
    r'href="(/committees/bcbs/basel-framework/\d+/chapter-no-footnotes\.pdf)"'
)
_PLACEHOLDER = "[formula"
_NAMED_PLACEHOLDER_RE = re.compile(r"\[formula: ([^\]]+)\]")


class FormulaReport(BaseModel):
    chapters_with_formulas: list[str] = []
    pdfs_fetched: list[str] = []
    merged: dict[str, str] = {}  # code -> "placed/placeholders (listed)", from the PDF
    read: dict[str, int] = {}  # code -> formulas that had a kept reading
    notes_filled: dict[str, int] = {}  # code -> blanks of the notes filled
    # Notes whose passage is no longer in the page: their fills are to be looked at.
    notes_not_found: list[str] = []
    failed: dict[str, str] = {}
    requests: int = 0


def chapter_pdf_url(html: str) -> str | None:
    """The chapter's PDF without footnotes and FAQs: the HTML keeps those, and a PDF
    without them lines up better with the paragraphs."""
    match = _PDF_HREF_RE.search(html)
    return BIS_ROOT + match.group(1) if match else None


def chapters_with_formulas(documents_dir: Path, md_dir: str) -> list[str]:
    folder = documents_dir / md_dir
    return sorted(p.stem for p in folder.glob("*.md") if _PLACEHOLDER in p.read_text("utf-8"))


def _apply_readings(markdown: str, readings: Readings) -> tuple[str, int]:
    return place(markdown, _NAMED_PLACEHOLDER_RE, readings.images.get)


def chapters_needing_pdf(
    documents_dir: Path, md_dir: str, codes: list[str], readings: Readings
) -> list[str]:
    """Those with a formula that has no kept reading: a new or changed one."""
    out: list[str] = []
    for code in codes:
        path = documents_dir / md_dir / f"{code}.md"
        text = path.read_text("utf-8") if path.is_file() else _PLACEHOLDER
        if _PLACEHOLDER in _apply_readings(text, readings)[0]:
            out.append(code)
    return out


def fetch_chapter_pdfs(
    client: _Getter, *, documents_dir: Path, html_dir: str, pdf_dir: str, codes: list[str]
) -> FormulaReport:
    """Downloads the PDF of each chapter in `codes` not downloaded yet."""
    report = FormulaReport(chapters_with_formulas=codes)
    for code in codes:
        target = documents_dir / pdf_dir / f"{code}.pdf"
        if target.is_file():
            continue
        html_path = documents_dir / html_dir / f"{code}.html"
        url = chapter_pdf_url(html_path.read_text("utf-8")) if html_path.is_file() else None
        if url is None:
            report.failed[code] = "no PDF link in the saved chapter page"
            continue
        try:
            response = client.get(url)
        except DependencyError as exc:
            report.failed[code] = exc.message
            continue
        if response.status != 200 or not response.body.startswith(b"%PDF"):
            report.failed[code] = f"HTTP {response.status} for {url}"
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(response.body)
        report.pdfs_fetched.append(code)
    report.requests = client.requests_made
    return report


def apply_formulas(
    *,
    documents_dir: Path,
    html_dir: str,
    md_dir: str,
    pdf_dir: str,
    codes: list[str],
    to_markdown: Callable[[Path], Path],
    report: FormulaReport,
    readings: Readings | None = None,
) -> FormulaReport:
    """Rebuilds each chapter's Markdown from its saved page, puts in the kept readings,
    and fills in what they lack from its PDF (MinerU). Always starts from the page, so
    running it twice is safe."""
    readings = readings or Readings()

    for code in codes:
        html_path = documents_dir / html_dir / f"{code}.html"
        pdf_path = documents_dir / pdf_dir / f"{code}.pdf"
        if not html_path.is_file():
            report.failed.setdefault(code, "page missing")
            continue
        try:
            markdown = convert_chapter(html_path.read_text("utf-8"), code).markdown
        except (ValueError, AppError) as exc:
            report.failed[code] = str(exc)
            continue
        markdown, report.read[code] = _apply_readings(markdown, readings)
        markdown, fills = fill_notes(markdown, readings.notes)
        if fills.filled:
            report.notes_filled[code] = fills.filled
        report.notes_not_found += [f"{p}: {n}" for p, n in fills.not_found.items()]
        if _PLACEHOLDER in markdown:
            # Whatever the PDF gives, the kept readings are written.
            try:
                if not pdf_path.is_file():
                    raise ValueError("PDF missing")
                pdf_markdown = to_markdown(pdf_path).read_text("utf-8")
            except (ValueError, AppError) as exc:
                report.failed.setdefault(code, str(exc))
            else:
                markdown, stats = merge_formulas(markdown, pdf_markdown)
                report.merged[code] = f"{stats.placed}/{stats.placeholders} ({stats.listed} listed)"
        (documents_dir / md_dir / f"{code}.md").write_text(markdown, encoding="utf-8")
    return report

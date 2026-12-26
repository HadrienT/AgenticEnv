"""Single-item lookups backing `kb.get_document` / `kb.get_equation` / `kb.get_section` /
`kb.list_topics` (blueprint/wp/WP06-kbase-mcp.md §1, issue #92). Fixed queries only — no
dynamic filter ever reaches SQL here, so there is no allowlist to enforce (unlike
`retrieval.filters`)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from corelib.errors import NotFoundError, ValidationError
from corelib.hashing import sha256_obj
from corelib.time import utc_now
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from kbase.contextual import PATH_SEPARATOR
from kbase.ingestion.completeness import concerning
from kbase.regulatory import matches_prefix, paragraph_id
from kbase.retrieval.store import load_section_paths
from kbase.schemas import Citation, ConversionIssue, DocumentMeta, Equation, Section
from kbase.sections import (
    DEFAULT_MAX_CHARS,
    MIN_MAX_CHARS,
    SectionNode,
    assemble,
    number_matches,
    page,
    path_key,
)
from kbase.sections import (
    section_number as number_of,
)


class DocumentDetail(BaseModel):
    meta: DocumentMeta
    document_version_id: str
    version: str
    sha256: str
    page_count: int | None
    ingestion_date: datetime
    sections: list[Section]
    # What the text lacks of its source; None when it was never checked.
    conversion_issues: list[ConversionIssue] | None = None


class EquationDetail(BaseModel):
    chunk_id: str
    equation: Equation
    context_before: str | None
    context_after: str | None
    citation: Citation


class JurisdictionSummary(BaseModel):
    description: str | None
    document_count: int
    topics: dict[str, int]  # topic -> document count
    doc_types: dict[str, int]  # doc_type -> document count (law, guidance, ...)


class CollectionSummary(BaseModel):
    description: str | None
    document_count: int
    topics: dict[str, int]  # topic -> document count
    doc_types: list[str]
    year_min: int | None
    year_max: int | None
    # Regulatory collection only (WP21 §3).
    jurisdictions: dict[str, JurisdictionSummary] = {}


class DocumentEntry(BaseModel):
    doc_key: str
    title: str
    doc_type: str
    topic: str | None
    jurisdiction: str | None
    year: int | None
    valid_from: date | None
    valid_until: date | None


class DocumentListing(BaseModel):
    documents: list[DocumentEntry]
    truncated: bool = False


class TopicsSummary(BaseModel):
    topics: list[str]
    asset_classes: list[str]
    doc_types: list[str]
    year_min: int | None
    year_max: int | None
    document_count: int
    collections: dict[str, CollectionSummary] = {}


class ParagraphEntry(BaseModel):
    paragraph_id: str
    section_path: str
    first_line: str


class ParagraphText(BaseModel):
    paragraph_ids: list[str]
    section_path: str
    content: str


class ParagraphListing(BaseModel):
    """Every regulatory paragraph of one document, in reading order (WP20 §6.3).
    `texts` holds the chunks of the paragraphs matching `prefix`, when one is given."""

    doc_key: str
    title: str
    collection: str
    valid_from: date | None
    valid_until: date | None
    paragraphs: list[ParagraphEntry]
    texts: list[ParagraphText] = []
    truncated: bool = False


# Read through JSON so that a server started before migration 0014 answers None.
_CONVERSION_ISSUES = "to_jsonb(dv) -> 'conversion_issues' AS conversion_issues"


def _issues(raw: list[dict[str, Any]] | None) -> list[ConversionIssue] | None:
    return None if raw is None else [ConversionIssue.model_validate(i) for i in raw]


def get_document(
    session: Session, *, doc_key: str | None = None, document_version_id: str | None = None
) -> DocumentDetail:
    """Metadata + section tree. Exactly one of `doc_key` (latest version) or
    `document_version_id` (a specific version) must be given."""
    if (doc_key is None) == (document_version_id is None):
        raise ValidationError(
            "exactly one of doc_key or document_version_id is required",
            details={"doc_key": doc_key, "document_version_id": document_version_id},
        )

    base_query = (
        "SELECT dv.id, dv.version, dv.sha256, dv.page_count, dv.ingestion_date, "
        f" {_CONVERSION_ISSUES}, "
        " d.doc_key, d.title, d.authors, d.year, d.doc_type, d.source_url, d.license, "
        " d.topic, d.asset_class, d.collection, d.jurisdiction "
        "FROM kb.document_versions dv JOIN kb.documents d ON d.id = dv.document_id "
    )
    if document_version_id is not None:
        row = session.execute(
            text(base_query + "WHERE dv.id = :id"), {"id": document_version_id}
        ).first()
    else:
        row = session.execute(
            text(base_query + "WHERE d.doc_key = :doc_key ORDER BY dv.ingestion_date DESC LIMIT 1"),
            {"doc_key": doc_key},
        ).first()

    if row is None:
        raise NotFoundError(
            "document not found",
            details={"doc_key": doc_key, "document_version_id": document_version_id},
        )

    section_rows = session.execute(
        text(
            "SELECT id, parent_id, level, ordinal, title, page_start, page_end, path "
            "FROM kb.sections WHERE document_version_id = :dv_id"
        ),
        {"dv_id": row.id},
    ).all()
    # `ordinal` is the rank among siblings: the tree path gives document order.
    section_rows = sorted(section_rows, key=lambda r: path_key(r.path))
    sections = [
        Section(
            section_id=str(r.id),
            parent_id=str(r.parent_id) if r.parent_id else None,
            level=r.level,
            ordinal=r.ordinal,
            title=r.title,
            page_start=r.page_start,
            page_end=r.page_end,
            path=r.path,
        )
        for r in section_rows
    ]

    meta = DocumentMeta(
        doc_key=row.doc_key,
        title=row.title,
        authors=list(row.authors) if row.authors else [],
        year=row.year,
        doc_type=row.doc_type,
        source_url=row.source_url,
        license=row.license,
        topic=row.topic,
        asset_class=row.asset_class,
        collection=row.collection,
        jurisdiction=row.jurisdiction,
    )
    return DocumentDetail(
        meta=meta,
        document_version_id=str(row.id),
        version=row.version,
        sha256=row.sha256,
        page_count=row.page_count,
        ingestion_date=row.ingestion_date,
        sections=sections,
        conversion_issues=_issues(row.conversion_issues),
    )


def get_equation(
    session: Session,
    *,
    doc_key: str | None = None,
    equation_number: str | None = None,
    chunk_id: str | None = None,
) -> EquationDetail:
    """Equation + context + citation, identified by `chunk_id` alone, or by
    `doc_key` + `equation_number` together."""
    base_query = (
        "SELECT eq.chunk_id, eq.latex, eq.equation_number, eq.page, eq.symbols, "
        " eq.context_before, eq.context_after, c.sha256, c.section_id, "
        " d.doc_key, d.title, d.authors, d.year, d.source_url "
        "FROM kb.equations eq "
        "JOIN kb.chunks c ON c.id = eq.chunk_id "
        "JOIN kb.document_versions dv ON dv.id = eq.document_version_id "
        "JOIN kb.documents d ON d.id = dv.document_id "
    )
    if chunk_id is not None:
        if doc_key is not None or equation_number is not None:
            raise ValidationError(
                "chunk_id is exclusive of doc_key/equation_number", details={"chunk_id": chunk_id}
            )
        row = session.execute(
            text(base_query + "WHERE eq.chunk_id = :chunk_id"), {"chunk_id": chunk_id}
        ).first()
    elif doc_key is not None and equation_number is not None:
        row = session.execute(
            text(
                base_query + "WHERE d.doc_key = :doc_key AND eq.equation_number = :equation_number "
                "ORDER BY dv.ingestion_date DESC LIMIT 1"
            ),
            {"doc_key": doc_key, "equation_number": equation_number},
        ).first()
    else:
        raise ValidationError(
            "either chunk_id, or both doc_key and equation_number, is required",
            details={"doc_key": doc_key, "equation_number": equation_number, "chunk_id": chunk_id},
        )

    if row is None:
        raise NotFoundError(
            "equation not found",
            details={"doc_key": doc_key, "equation_number": equation_number, "chunk_id": chunk_id},
        )

    section_title = None
    if row.section_id is not None:
        section_title = session.execute(
            text("SELECT title FROM kb.sections WHERE id = :id"), {"id": row.section_id}
        ).scalar_one_or_none()

    equation = Equation(
        latex=row.latex,
        equation_number=row.equation_number,
        page=row.page,
        symbols=list(row.symbols) if row.symbols else [],
    )
    citation = Citation(
        document=row.title,
        authors=list(row.authors) if row.authors else [],
        year=row.year,
        section=section_title,
        page=row.page,
        equation_number=row.equation_number,
        source_url=row.source_url,
        sha256=row.sha256,
        doc_key=row.doc_key,
        ingested_at=utc_now(),
    )
    return EquationDetail(
        chunk_id=str(row.chunk_id),
        equation=equation,
        context_before=row.context_before,
        context_after=row.context_after,
        citation=citation,
    )


def list_topics(
    session: Session,
    *,
    descriptions: dict[str, str] | None = None,
    jurisdiction_descriptions: dict[str, str] | None = None,
) -> TopicsSummary:
    """Lets the caller discover what the base contains before searching (WP06 §1),
    collection by collection (WP20 §4), and jurisdiction by jurisdiction inside the
    regulatory collection (WP21 §3); descriptions come from the kbase config."""
    topics = (
        session.execute(
            text("SELECT DISTINCT topic FROM kb.documents WHERE topic IS NOT NULL ORDER BY topic")
        )
        .scalars()
        .all()
    )
    asset_classes = (
        session.execute(
            text(
                "SELECT DISTINCT asset_class FROM kb.documents "
                "WHERE asset_class IS NOT NULL ORDER BY asset_class"
            )
        )
        .scalars()
        .all()
    )
    doc_types = (
        session.execute(text("SELECT DISTINCT doc_type FROM kb.documents ORDER BY doc_type"))
        .scalars()
        .all()
    )
    row = session.execute(text("SELECT min(year), max(year), count(*) FROM kb.documents")).one()

    collections: dict[str, CollectionSummary] = {}
    for name, count, doc_type_list, year_min, year_max in session.execute(
        text(
            "SELECT collection, count(*), array_agg(DISTINCT doc_type ORDER BY doc_type), "
            " min(year), max(year) FROM kb.documents GROUP BY collection ORDER BY collection"
        )
    ).all():
        collections[name] = CollectionSummary(
            description=(descriptions or {}).get(name),
            document_count=count,
            topics={},
            doc_types=list(doc_type_list),
            year_min=year_min,
            year_max=year_max,
        )
    for name, topic, count in session.execute(
        text(
            "SELECT collection, topic, count(*) FROM kb.documents WHERE topic IS NOT NULL "
            "GROUP BY collection, topic ORDER BY collection, topic"
        )
    ).all():
        collections[name].topics[topic] = count
    regulation = collections.get("regulation")
    if regulation is not None:
        for jurisdiction, topic, doc_type, count in session.execute(
            text(
                "SELECT jurisdiction, topic, doc_type, count(*) FROM kb.documents "
                "WHERE collection = 'regulation' AND jurisdiction IS NOT NULL "
                "GROUP BY jurisdiction, topic, doc_type ORDER BY 1, 2, 3"
            )
        ).all():
            summary = regulation.jurisdictions.setdefault(
                jurisdiction,
                JurisdictionSummary(
                    description=(jurisdiction_descriptions or {}).get(jurisdiction),
                    document_count=0,
                    topics={},
                    doc_types={},
                ),
            )
            summary.document_count += count
            summary.doc_types[doc_type] = summary.doc_types.get(doc_type, 0) + count
            if topic is not None:
                summary.topics[topic] = summary.topics.get(topic, 0) + count
    for name, description in (descriptions or {}).items():
        collections.setdefault(
            name,
            CollectionSummary(
                description=description,
                document_count=0,
                topics={},
                doc_types=[],
                year_min=None,
                year_max=None,
            ),
        )

    return TopicsSummary(
        collections=collections,
        topics=list(topics),
        asset_classes=list(asset_classes),
        doc_types=list(doc_types),
        year_min=row[0],
        year_max=row[1],
        document_count=row[2],
    )


_MAX_PARAGRAPH_TEXTS = 40


def list_paragraphs(
    session: Session, *, doc_key: str, prefix: str | None = None
) -> ParagraphListing:
    """Every paragraph id of the latest version of `doc_key`, in reading order, with
    its section path and first line. With `prefix` (`MAR21.4`, or `MAR21` for a whole
    chapter), also the full text of the chunks holding the matching paragraphs. A
    review needs the whole list: a search only returns its top k (WP20 §6.3, §7)."""
    head = session.execute(
        text(
            "SELECT dv.id, d.title, d.collection FROM kb.document_versions dv "
            "JOIN kb.documents d ON d.id = dv.document_id WHERE d.doc_key = :doc_key "
            "ORDER BY dv.ingestion_date DESC LIMIT 1"
        ),
        {"doc_key": doc_key},
    ).first()
    if head is None:
        raise NotFoundError("document not found", details={"doc_key": doc_key})

    rows = session.execute(
        text(
            "SELECT c.ordinal, c.paragraph_ids, c.content, c.section_id, c.valid_from, "
            " c.valid_until FROM kb.chunks c WHERE c.document_version_id = :dv_id "
            "ORDER BY c.ordinal"
        ),
        {"dv_id": head.id},
    ).all()

    paths = load_section_paths(session, [str(r.section_id) for r in rows if r.section_id])

    def path_of(section_id: object) -> str:
        return PATH_SEPARATOR.join(paths.get(str(section_id), [])) if section_id else ""

    paragraphs: list[ParagraphEntry] = []
    seen: set[str] = set()
    texts: list[ParagraphText] = []
    truncated = False
    for row in rows:
        ids = list(row.paragraph_ids or [])
        for pid in ids:
            if pid in seen:
                continue
            seen.add(pid)
            paragraphs.append(
                ParagraphEntry(
                    paragraph_id=pid,
                    section_path=path_of(row.section_id),
                    first_line=_first_line_after(row.content, pid),
                )
            )
        if prefix and any(matches_prefix(pid, prefix) for pid in ids):
            if len(texts) < _MAX_PARAGRAPH_TEXTS:
                texts.append(
                    ParagraphText(
                        paragraph_ids=ids, section_path=path_of(row.section_id), content=row.content
                    )
                )
            else:
                truncated = True

    if prefix and not texts:
        raise NotFoundError(
            f"no paragraph matching {prefix!r} in {doc_key}",
            details={"doc_key": doc_key, "prefix": prefix},
        )
    return ParagraphListing(
        doc_key=doc_key,
        title=head.title,
        collection=head.collection,
        valid_from=rows[0].valid_from if rows else None,
        valid_until=rows[0].valid_until if rows else None,
        paragraphs=paragraphs,
        texts=texts,
        truncated=truncated,
    )


def _first_line_after(content: str, paragraph: str, limit: int = 160) -> str:
    """The first line of prose under the paragraph's heading in a chunk."""
    lines = content.splitlines()
    start = 0
    for i, line in enumerate(lines):
        if line.lstrip("#").strip() == paragraph:
            start = i + 1
            break
    for line in lines[start:]:
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return stripped if len(stripped) <= limit else stripped[: limit - 1] + "…"
    return ""


_LIST_DOCUMENTS_LIMIT = 300


def list_documents(
    session: Session,
    *,
    collection: str,
    jurisdiction: str | None = None,
    topic: str | None = None,
    doc_type: str | None = None,
) -> DocumentListing:
    """The documents of a collection, optionally narrowed, with their validity (WP21 §3):
    how the caller learns the doc_keys `list_paragraphs` and `doc_keys` filters take."""
    rows = session.execute(
        text(
            "SELECT d.doc_key, d.title, d.doc_type, d.topic, d.jurisdiction, d.year, "
            " min(c.valid_from) AS valid_from, max(c.valid_until) AS valid_until "
            "FROM kb.documents d "
            "LEFT JOIN kb.document_versions dv ON dv.document_id = d.id "
            "LEFT JOIN kb.chunks c ON c.document_version_id = dv.id "
            "WHERE d.collection = :collection "
            " AND (CAST(:jurisdiction AS text) IS NULL OR d.jurisdiction = :jurisdiction) "
            " AND (CAST(:topic AS text) IS NULL OR d.topic = :topic) "
            " AND (CAST(:doc_type AS text) IS NULL OR d.doc_type = :doc_type) "
            "GROUP BY d.id ORDER BY d.jurisdiction NULLS FIRST, d.doc_key LIMIT :limit"
        ),
        {
            "collection": collection,
            "jurisdiction": jurisdiction,
            "topic": topic,
            "doc_type": doc_type,
            "limit": _LIST_DOCUMENTS_LIMIT + 1,
        },
    ).all()
    entries = [
        DocumentEntry(
            doc_key=r.doc_key,
            title=r.title,
            doc_type=r.doc_type,
            topic=r.topic,
            jurisdiction=r.jurisdiction,
            year=r.year,
            valid_from=r.valid_from,
            valid_until=r.valid_until,
        )
        for r in rows[:_LIST_DOCUMENTS_LIMIT]
    ]
    return DocumentListing(documents=entries, truncated=len(rows) > _LIST_DOCUMENTS_LIMIT)


class SectionRef(BaseModel):
    section_id: str
    path: str  # position in the section tree (`1.4.5`), not the printed number
    number: str | None  # what the document prints (`3.5`, `12.2.5`, `MAR21.4`)
    title: str
    level: int


class SectionText(BaseModel):
    """One part of a section's text (`kb.get_section`, issue #92). `content` starts at
    `offset` in the whole text (`total_chars` long); `next_offset` is where the next
    part starts, None once the end is reached."""

    doc_key: str
    document_version_id: str
    section: SectionRef
    section_path: str
    include_subsections: bool
    subsections: list[SectionRef]
    page_start: int | None
    page_end: int | None
    content: str
    offset: int
    next_offset: int | None
    total_chars: int
    truncated: bool
    citation: Citation
    # What this section lacks of its source: read the source before relying on it. None
    # when the document was never checked.
    conversion_issues: list[ConversionIssue] | None = None


class SectionDocument(BaseModel):
    """A section's whole text and what describes it; `part` cuts it to one response."""

    doc_key: str
    document_version_id: str
    section: SectionRef
    section_path: str
    include_subsections: bool
    subsections: list[SectionRef]
    page_start: int | None
    page_end: int | None
    text: str
    citation: Citation
    # What this section lacks of its source: read the source before relying on it. None
    # when the document was never checked.
    conversion_issues: list[ConversionIssue] | None = None

    def part(self, *, offset: int = 0, max_chars: int = DEFAULT_MAX_CHARS) -> SectionText:
        if not 0 <= offset <= len(self.text):
            raise ValidationError(
                f"offset must be between 0 and {len(self.text)}, the section's length",
                details={"offset": offset, "total_chars": len(self.text)},
            )
        if max_chars < MIN_MAX_CHARS:
            raise ValidationError(
                f"max_chars must be at least {MIN_MAX_CHARS}", details={"max_chars": max_chars}
            )
        content, next_offset = page(self.text, offset, max_chars)
        return SectionText(
            **self.model_dump(exclude={"text"}),
            content=content,
            offset=offset,
            next_offset=next_offset,
            total_chars=len(self.text),
            truncated=next_offset is not None,
        )


_MAX_LISTED_CANDIDATES = 10


def read_section(
    session: Session,
    *,
    section_id: str | None = None,
    doc_key: str | None = None,
    section_number: str | None = None,
    include_subsections: bool = True,
) -> SectionDocument:
    """The full text of one section, its subsections included unless told otherwise,
    with its equations and tables inline. Identified by `section_id` (a search result's
    `citation.section`, or `get_document`), or by `doc_key` + the number the document
    prints for it (`3.5`, `12.2.5`, `MAR21.4`) in the latest version."""
    if section_id is not None:
        if section_number is not None:
            raise ValidationError(
                "give section_id, or doc_key with section_number, not both",
                details={"section_id": section_id, "section_number": section_number},
            )
        try:
            section_id = str(uuid.UUID(section_id))
        except ValueError as exc:
            raise ValidationError(
                f"{section_id!r} is not a section id: take citation.section from a search "
                "result or section_id from kb.get_document, or give doc_key + section_number",
                details={"section_id": section_id},
            ) from exc
        dv_id = session.execute(
            text("SELECT document_version_id FROM kb.sections WHERE id = CAST(:id AS uuid)"),
            {"id": section_id},
        ).scalar_one_or_none()
        if dv_id is None:
            raise NotFoundError(
                "section not found (a re-ingested document gets new section ids: search "
                "again or use doc_key + section_number)",
                details={"section_id": section_id},
            )
    elif doc_key is not None and section_number is not None:
        dv_id = session.execute(
            text(
                "SELECT dv.id FROM kb.document_versions dv "
                "JOIN kb.documents d ON d.id = dv.document_id WHERE d.doc_key = :doc_key "
                "ORDER BY dv.ingestion_date DESC LIMIT 1"
            ),
            {"doc_key": doc_key},
        ).scalar_one_or_none()
        if dv_id is None:
            raise NotFoundError("document not found", details={"doc_key": doc_key})
    else:
        raise ValidationError(
            "either section_id, or doc_key and section_number together, is required",
            details={
                "section_id": section_id,
                "doc_key": doc_key,
                "section_number": section_number,
            },
        )

    head = session.execute(
        text(
            f"SELECT dv.id, dv.ingestion_date, {_CONVERSION_ISSUES}, "
            " d.doc_key, d.title, d.authors, d.year, "
            " d.doc_type, d.source_url, d.collection, d.jurisdiction "
            "FROM kb.document_versions dv JOIN kb.documents d ON d.id = dv.document_id "
            "WHERE dv.id = :dv_id"
        ),
        {"dv_id": dv_id},
    ).one()
    if doc_key is not None and head.doc_key != doc_key:
        raise ValidationError(
            f"section {section_id} belongs to {head.doc_key}, not {doc_key}",
            details={"section_id": section_id, "doc_key": doc_key},
        )

    rows = session.execute(
        text(
            "SELECT id, parent_id, level, title, path, page_start, page_end "
            "FROM kb.sections WHERE document_version_id = :dv_id"
        ),
        {"dv_id": dv_id},
    ).all()
    nodes = {
        str(r.id): SectionNode(
            section_id=str(r.id),
            parent_id=str(r.parent_id) if r.parent_id else None,
            level=r.level,
            title=r.title,
            path=r.path,
        )
        for r in rows
    }
    pages = {str(r.id): (r.page_start, r.page_end) for r in rows}

    if section_id is not None:
        root = nodes[section_id]
    else:
        assert section_number is not None
        matches = sorted(
            (n for n in nodes.values() if number_matches(section_number, number_of(n.title))),
            key=lambda n: path_key(n.path),
        )
        if not matches:
            raise NotFoundError(
                f"no section numbered {section_number!r} in {head.doc_key}: kb.get_document "
                "lists its section titles and ids",
                details={"doc_key": head.doc_key, "section_number": section_number},
            )
        if len(matches) > 1:
            listed = "; ".join(
                f"{n.title} (section_id {n.section_id})" for n in matches[:_MAX_LISTED_CANDIDATES]
            )
            raise ValidationError(
                f"{len(matches)} sections of {head.doc_key} are numbered {section_number!r}, "
                f"pass the section_id of the one wanted: {listed}",
                details={"doc_key": head.doc_key, "section_number": section_number},
            )
        root = matches[0]

    # By path, not `parent_id`: a paragraph right under a chapter title (`####` after `##`)
    # skips a level, and has no parent row (`1.2.0.4` under `1.2`).
    descendants = sorted(
        (n for n in nodes.values() if n.path.startswith(f"{root.path}.")),
        key=lambda n: path_key(n.path),
    )
    included = [root, *descendants] if include_subsections else [root]

    contents: dict[str, str | None] = {
        str(r.id): r.content
        for r in session.execute(
            text("SELECT id, content FROM kb.sections WHERE id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": [n.section_id for n in included]},
        ).all()
    }
    if any(contents.get(n.section_id) is None for n in included):
        raise NotFoundError(
            f"the section texts of {head.doc_key} are not stored: it was ingested before "
            "they were kept (an operator runs `kbase backfill-sections`)",
            details={"doc_key": head.doc_key, "section_id": root.section_id},
        )
    full_text = assemble(included, {k: v for k, v in contents.items() if v is not None})

    ancestors = [n for n in nodes.values() if f"{root.path}.".startswith(f"{n.path}.")]
    titles = [n.title for n in sorted(ancestors, key=lambda n: n.level) if n.level > 1]
    section_path = PATH_SEPARATOR.join(titles)

    page_starts = [p for n in included if (p := pages[n.section_id][0]) is not None]
    page_ends = [p for n in included if (p := pages[n.section_id][1]) is not None]
    validity = session.execute(
        text(
            "SELECT valid_from, valid_until FROM kb.chunks "
            "WHERE document_version_id = :dv_id ORDER BY ordinal LIMIT 1"
        ),
        {"dv_id": dv_id},
    ).first()

    def ref(node: SectionNode) -> SectionRef:
        return SectionRef(
            section_id=node.section_id,
            path=node.path,
            number=number_of(node.title),
            title=node.title,
            level=node.level,
        )

    citation = Citation(
        document=head.title,
        authors=list(head.authors) if head.authors else [],
        year=head.year,
        section=root.section_id,
        page=min(page_starts) if page_starts else None,
        equation_number=None,
        source_url=head.source_url,
        sha256=sha256_obj(full_text),
        doc_key=head.doc_key,
        ingested_at=head.ingestion_date,
        section_path=section_path or None,
        paragraph_ids=[pid for n in included if (pid := paragraph_id(n.title)) is not None],
        collection=head.collection,
        jurisdiction=head.jurisdiction,
        doc_type=head.doc_type,
        valid_from=validity.valid_from if validity else None,
        valid_until=validity.valid_until if validity else None,
    )
    issues = _issues(head.conversion_issues)
    return SectionDocument(
        doc_key=head.doc_key,
        document_version_id=str(head.id),
        section=ref(root),
        section_path=section_path,
        include_subsections=include_subsections,
        subsections=[ref(n) for n in descendants],
        page_start=min(page_starts) if page_starts else None,
        page_end=max(page_ends) if page_ends else None,
        text=full_text,
        citation=citation,
        conversion_issues=(None if issues is None else concerning(issues, citation.paragraph_ids)),
    )


def get_section(
    session: Session,
    *,
    section_id: str | None = None,
    doc_key: str | None = None,
    section_number: str | None = None,
    include_subsections: bool = True,
    offset: int = 0,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> SectionText:
    """`read_section`, cut to the part starting at `offset` (see `SectionDocument.part`)."""
    return read_section(
        session,
        section_id=section_id,
        doc_key=doc_key,
        section_number=section_number,
        include_subsections=include_subsections,
    ).part(offset=offset, max_chars=max_chars)

"""Domain schemas for kbase (blueprint/03-INTERFACES.md §3.1)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from corelib.errors import ErrorDTO
from pydantic import BaseModel, Field

# `standard`: international standard (Basel); `law`: binding rules; `guidance`: supervisory
# expectations; `proposal`: consultation or proposed rule, not in force (WP21 §2.1).
DocType = Literal[
    "research_paper", "book", "documentation", "standard", "notes", "law", "guidance", "proposal"
]
ChunkKind = Literal["text", "equation", "table", "caption"]
# Separate corpora the agent picks from when it searches (WP20 §2). Adding one means a
# value here, a description under `collections:` in the kbase config, and a manifest.
# A new value also needs the `documents_collection_check` constraint widened (migrations).
Collection = Literal["quant", "regulation", "ir"]
COLLECTIONS: tuple[Collection, ...] = ("quant", "regulation", "ir")
# Whose text a regulatory document is (WP21 §2): `intl` for BCBS and other international
# standards. Required in the `regulation` collection, absent elsewhere.
Jurisdiction = Literal["intl", "eu", "us", "uk"]
JURISDICTIONS: tuple[Jurisdiction, ...] = ("intl", "eu", "us", "uk")


class DocumentMeta(BaseModel):
    doc_key: str
    title: str
    authors: list[str] = Field(default_factory=list)
    year: int | None = None
    doc_type: DocType
    source_url: str | None = None
    license: str | None = None
    topic: str | None = None
    asset_class: str | None = None
    # Manifests must state it (`sources.resolve`); the default only serves ad hoc paths.
    collection: Collection = "quant"
    jurisdiction: Jurisdiction | None = None


class Section(BaseModel):
    section_id: str
    parent_id: str | None
    level: int
    ordinal: int
    title: str
    page_start: int | None = None
    page_end: int | None = None
    path: str


class Equation(BaseModel):
    latex: str
    equation_number: str | None = None
    page: int | None = None
    symbols: list[str] = Field(default_factory=list)


class ContentBlock(BaseModel):
    """Ordered unit produced by a `Parser`; the atom `Chunker` groups or never splits."""

    kind: ChunkKind
    text: str
    section_id: str | None
    page_start: int | None = None
    page_end: int | None = None
    equation: Equation | None = None  # set only when kind == "equation"
    context_before: str | None = None  # equation-only, see WP04 §5
    context_after: str | None = None  # equation-only, see WP04 §5
    table_caption: str | None = None  # set only when kind == "table"
    table_content_md: str | None = None  # set only when kind == "table"


class ParsedDocument(BaseModel):
    meta: DocumentMeta
    version: str
    sha256: str
    page_count: int | None
    sections: list[Section]
    blocks: list[ContentBlock]
    parser_name: str
    parser_version: str


class ChunkEquation(BaseModel):
    """An equation written inside a text chunk (`section` chunking): still recorded in
    `kb.equations`, so `kb.get_equation` finds it by number."""

    equation: Equation
    context_before: str | None = None
    context_after: str | None = None


class Chunk(BaseModel):
    chunk_id: str
    document_version_id: str
    section_id: str | None
    ordinal: int
    kind: ChunkKind
    content: str
    n_tokens: int
    page_start: int | None
    page_end: int | None
    has_equations: bool
    valid_from: date | None
    valid_until: date | None
    sha256: str
    equation: Equation | None = None  # populated only when kind == "equation"
    table_caption: str | None = None  # populated only when kind == "table"
    table_content_md: str | None = None  # populated only when kind == "table"
    equation_context_before: str | None = None
    equation_context_after: str | None = None
    equations: list[ChunkEquation] = Field(default_factory=list)
    # Regulatory paragraph ids the chunk covers (`MAR21.4`), from its section titles.
    paragraph_ids: list[str] = Field(default_factory=list)


class Citation(BaseModel):
    document: str
    authors: list[str]
    year: int | None
    section: str | None
    page: int | None
    equation_number: str | None
    source_url: str | None
    sha256: str
    doc_key: str
    ingested_at: datetime
    # Readable section titles, outermost first (`section` holds the section's id).
    section_path: str | None = None
    # Regulatory paragraph ids (`MAR21.4`): stable across re-ingestion, unlike `section`.
    paragraph_ids: list[str] = Field(default_factory=list)
    collection: Collection = "quant"
    jurisdiction: Jurisdiction | None = None
    doc_type: DocType | None = None
    valid_from: date | None = None
    valid_until: date | None = None


class RetrievedChunk(BaseModel):
    chunk: Chunk
    citation: Citation
    scores: dict[str, float] = Field(default_factory=dict)
    rank: int


class ChunkPolicy(BaseModel):
    strategy: Literal["structural", "section"] = "structural"
    target_tokens: int
    max_tokens: int
    overlap_tokens: int
    min_tokens: int = 0  # `section`: a chunk this small absorbs the next sibling section
    keep_equation_with_context: bool = True
    never_split_within: list[str] = Field(default_factory=lambda: ["equation", "table"])


SourceFormat = Literal["basel", "eu", "leg", "ecfr", "pra"]


class SourceFile(BaseModel):
    """The harvested file a Markdown was converted from (`ingestion.completeness`)."""

    path: str
    format: SourceFormat
    # False: the Markdown is an excerpt on purpose, without the other articles and annexes.
    whole: bool = True


class ConversionIssue(BaseModel):
    """Something of the source that the converted text does not hold (issue #142)."""

    kind: Literal[
        "unread_formula",  # still a `[formula: <image>]` placeholder
        "missing_formula",  # absent, or read as plain text
        "source_gap",  # a blank where the source page itself lost a formula
        "missing_text",
        "missing_paragraph",
        "missing_article",
        "missing_annex",
        "unchecked",  # the source the manifest names could not be read
    ]
    where: str  # `MAR21.4`, `Article 274`, `ANNEX I`; "" for the whole document
    count: int = 1
    detail: str | None = None  # start of the first absent passage


class IncompleteDocument(BaseModel):
    doc_key: str
    issues: list[ConversionIssue]


class SourceItem(BaseModel):
    """One resolved manifest entry: metadata + a path confined to `paths.documents_dir`."""

    meta: DocumentMeta
    resolved_path: str
    source: SourceFile | None = None
    exclude_sections: list[str] = Field(default_factory=list)
    valid_from: date | None = None
    valid_until: date | None = None


class IngestionRequest(BaseModel):
    source: Literal["manifest", "path"]
    target: str
    force_reparse: bool = False
    dry_run: bool = False


class IngestionReport(BaseModel):
    run_id: str
    documents_seen: int
    documents_ingested: int
    documents_skipped: int
    chunks_written: int
    equations_written: int
    errors: list[ErrorDTO]
    # Documents whose text lacks something of their source, unchanged ones included.
    incomplete: list[IncompleteDocument] = Field(default_factory=list)
    duration_ms: int
    status: Literal["success", "partial", "failed"]

"""`kbase backfill-sections`: stores the section texts (`kb.sections.content`, issue #92)
of document versions ingested before they were kept, without re-chunking or
re-embedding anything.

The source file is parsed again, and the texts are written only when that parse is the
one the stored version came from: the file still has the version's sha256, the parser
and its version are the same, the section tree (path, level, title) is the same, and
every equation the version holds is found in the parsed text. A document that fails a
check is reported and left as it was; re-ingesting it (`kbase ingest --force-reparse`)
stores its texts along with everything else. One transaction per document.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from corelib.db import session_scope
from corelib.errors import AppError
from corelib.hashing import sha256_file
from pydantic import BaseModel
from sqlalchemy import text

from kbase.ingestion.chunking import render_block
from kbase.ingestion.parsers.markdown import MarkdownParser
from kbase.ingestion.parsers.pdf import PdfParser
from kbase.schemas import DocumentMeta, ParsedDocument
from kbase.sections import own_texts


class BackfillFailure(BaseModel):
    doc_key: str
    reason: str


class BackfillReport(BaseModel):
    dry_run: bool
    versions_seen: int
    versions_filled: int
    sections_filled: int
    failures: list[BackfillFailure]


class _Mismatch(Exception):
    """The source parsed today is not the one the stored version came from."""


def _parse_source(version: Any, markdown: MarkdownParser, pdf: PdfParser | None) -> ParsedDocument:
    path = Path(version.file_path)
    if not path.is_file():
        raise _Mismatch(f"source file not found: {path}")
    if sha256_file(path) != version.sha256:
        raise _Mismatch(f"source file changed since ingestion: {path}")
    meta = DocumentMeta(
        doc_key=version.doc_key,
        title=version.title,
        doc_type=version.doc_type,
        collection=version.collection,
        jurisdiction=version.jurisdiction,
    )
    if version.parser_name == markdown.name:
        if version.parser_version != markdown.version:
            raise _Mismatch(
                f"ingested with markdown parser v{version.parser_version}, "
                f"the current one is v{markdown.version}"
            )
        return markdown.parse(path, meta)
    if pdf is not None and version.parser_name == pdf.name:
        if version.parser_version != pdf.version:
            raise _Mismatch(
                f"ingested with {pdf.name} v{version.parser_version}, "
                f"the current one is v{pdf.version}"
            )
        cached = pdf.cached_markdown(path)
        if cached is None:
            raise _Mismatch(f"no cached MinerU output for {path.name}")
        return markdown.parse(cached, meta)
    raise _Mismatch(f"no parser for {version.parser_name!r}")


def rebuild_section_texts(
    parsed: ParsedDocument, sections: Sequence[Any], equations: Sequence[str]
) -> dict[str, str]:
    """Stored section id -> its text, from a fresh parse of the version's source.
    `sections` are the stored rows (id, path, level, title), `equations` the LaTeX of
    the version's stored equations. Raises `_Mismatch` when the parse is not the
    stored one: curation may have dropped sections (they are not stored, so extra
    parsed ones are fine), but every stored section must be parsed identically."""
    by_path = {s.path: s for s in parsed.sections}
    texts = own_texts(parsed)
    result: dict[str, str] = {}
    for row in sections:
        section = by_path.get(row.path)
        if section is None or section.title != row.title or section.level != row.level:
            raise _Mismatch(f"section tree differs at {row.path} ({row.title!r})")
        result[str(row.id)] = texts[section.section_id]
    kept = {by_path[row.path].section_id for row in sections}
    rendered = "\n".join(
        render_block(b) for b in parsed.blocks if b.section_id is None or b.section_id in kept
    )
    for latex in equations:
        if latex not in rendered:
            raise _Mismatch(f"stored equation not found in the parsed text: {latex[:80]!r}")
    return result


def backfill_section_texts(
    *,
    markdown: MarkdownParser,
    pdf: PdfParser | None,
    doc_keys: Sequence[str] | None = None,
    dry_run: bool = False,
) -> BackfillReport:
    """Fills `kb.sections.content` for every version that has a section without it
    (only those of `doc_keys` when given)."""
    with session_scope() as session:
        versions = session.execute(
            text(
                "SELECT dv.id, dv.file_path, dv.sha256, dv.parser_name, dv.parser_version, "
                " d.doc_key, d.title, d.doc_type, d.collection, d.jurisdiction "
                "FROM kb.document_versions dv JOIN kb.documents d ON d.id = dv.document_id "
                "WHERE EXISTS (SELECT 1 FROM kb.sections s "
                "  WHERE s.document_version_id = dv.id AND s.content IS NULL) "
                " AND (CAST(:doc_keys AS text[]) IS NULL OR d.doc_key = ANY(:doc_keys)) "
                "ORDER BY d.doc_key"
            ),
            {"doc_keys": list(doc_keys) if doc_keys else None},
        ).all()

    filled = 0
    sections_filled = 0
    failures: list[BackfillFailure] = []
    for version in versions:
        try:
            parsed = _parse_source(version, markdown, pdf)
            with session_scope() as session:
                sections = session.execute(
                    text(
                        "SELECT id, path, level, title FROM kb.sections "
                        "WHERE document_version_id = :dv_id"
                    ),
                    {"dv_id": version.id},
                ).all()
                equations = (
                    session.execute(
                        text("SELECT latex FROM kb.equations WHERE document_version_id = :dv_id"),
                        {"dv_id": version.id},
                    )
                    .scalars()
                    .all()
                )
                texts = rebuild_section_texts(parsed, sections, equations)
                if not dry_run:
                    session.execute(
                        text("UPDATE kb.sections SET content = :content WHERE id = :id"),
                        [{"id": sid, "content": content} for sid, content in texts.items()],
                    )
        except _Mismatch as exc:
            failures.append(BackfillFailure(doc_key=version.doc_key, reason=str(exc)))
            continue
        except AppError as exc:
            failures.append(BackfillFailure(doc_key=version.doc_key, reason=exc.message))
            continue
        filled += 1
        sections_filled += len(texts)

    return BackfillReport(
        dry_run=dry_run,
        versions_seen=len(versions),
        versions_filled=filled,
        sections_filled=sections_filled,
        failures=failures,
    )

from __future__ import annotations

from typing import Annotated, Any

from corelib.db import session_scope
from kbase.lookup import get_document as run_get_document
from pydantic import Field

from kbase_mcp.tools.dispatch import call_args, dispatch


def get_document(
    doc_key: Annotated[
        str | None, Field(description="The document's key, as a search result's citation gives it.")
    ] = None,
    document_version_id: Annotated[
        str | None, Field(description="A specific version instead of the latest (rarely needed).")
    ] = None,
) -> dict[str, Any]:
    """Metadata + section tree of one document. Give either `doc_key` (latest version)
    or `document_version_id` (a specific version), never both.
    `conversion_issues` lists what the text lacks of its source."""

    args = call_args(locals())

    def _run(timeout_s: int) -> tuple[dict[str, Any], dict[str, Any]]:
        with session_scope() as session:
            detail = run_get_document(
                session, doc_key=doc_key, document_version_id=document_version_id
            )
        return detail.model_dump(mode="json"), {}

    return dispatch("kb.get_document", _run, args=args)

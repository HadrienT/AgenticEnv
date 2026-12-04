from __future__ import annotations

from typing import Any


def hover_to_signature_and_doc(hover: dict[str, Any] | None) -> tuple[str | None, str | None]:
    """clangd's hover text is a fenced code block (the signature) followed by prose (the doc)."""
    if hover is None:
        return None, None
    value = _hover_text(hover.get("contents"))
    if value is None:
        return None, None
    return _split_signature_and_doc(value)


def _hover_text(contents: Any) -> str | None:
    if isinstance(contents, dict):
        value = contents.get("value")
        return str(value) if value is not None else None
    if isinstance(contents, str):
        return contents
    if isinstance(contents, list):
        parts = [c.get("value") if isinstance(c, dict) else c for c in contents]
        joined = "\n".join(str(p) for p in parts if p)
        return joined or None
    return None


def _split_signature_and_doc(value: str) -> tuple[str | None, str | None]:
    """The signature is the last fenced code block; the doc is the prose around it.

    clangd's markdown hover is a `### kind `name`` title, `---`, the return type,
    parameters and doc comment, `---`, then the declaration as a ```cpp block, whose
    first lines may be scope comments (`// In namespace quantModeling`). Older layouts put
    the fenced block first; both are handled the same way.
    """
    lines = value.splitlines()
    fence = _last_fenced_block(lines)
    if fence is None:
        return None, _clean_doc(lines)
    start, end = fence
    body = lines[start + 1 : end]
    while body and body[0].lstrip().startswith("//"):
        body = body[1:]
    signature = "\n".join(body).strip() or None
    return signature, _clean_doc([*lines[:start], *lines[end + 1 :]])


def _last_fenced_block(lines: list[str]) -> tuple[int, int] | None:
    """(opening, closing) line indexes of the last ``` block; an unclosed one runs to the end."""
    opening: int | None = None
    last: tuple[int, int] | None = None
    for i, line in enumerate(lines):
        if not line.startswith("```"):
            continue
        if opening is None:
            opening = i
        else:
            last = (opening, i)
            opening = None
    if opening is not None:
        last = (opening, len(lines))
    return last


def _clean_doc(lines: list[str]) -> str | None:
    """Drops the markdown title and `---` rules; keeps return type, parameters and doc."""
    kept = [line for line in lines if line.strip() != "---" and not line.startswith("### ")]
    return "\n".join(kept).strip() or None

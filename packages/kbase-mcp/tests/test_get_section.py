from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from corelib.errors import NotFoundError
from kbase.lookup import SectionDocument, SectionRef
from kbase.schemas import Citation
from kbase_mcp.schemas import McpServerConfig
from kbase_mcp.tools import dispatch as dispatch_mod
from kbase_mcp.tools import get_section as tool_mod
from mcp.server.mcpserver.exceptions import ToolError

# LaTeX and non-ASCII text: JSON escapes each backslash and each `ψ`, so a part weighs
# more bytes than it has characters.
_BLOCK = "$$ f_{1}(x) = -\\psi_{12}(x) - {(x-X_{0})\\over t_{1}} $$ (3.11) ψ ψ ψ ψ"
_TEXT = "### 3.5. Numerical implementation\n\n" + "\n\n".join([_BLOCK] * 800)


def _document() -> SectionDocument:
    ref = SectionRef(section_id="s1", path="1.4.5", number="3.5", title="3.5. X", level=3)
    return SectionDocument(
        doc_key="arxiv-1904.04554",
        document_version_id="v1",
        section=ref,
        section_path="3. Y › 3.5. X",
        include_subsections=True,
        subsections=[],
        page_start=None,
        page_end=None,
        text=_TEXT,
        citation=Citation(
            document="Paper",
            authors=[],
            year=2019,
            section="s1",
            page=None,
            equation_number=None,
            source_url=None,
            sha256="0" * 64,
            doc_key="arxiv-1904.04554",
            ingested_at=datetime(2026, 12, 1, tzinfo=UTC),
        ),
    )


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []
    recorded: list[Any] = []

    @contextlib.contextmanager
    def _session() -> Iterator[None]:
        yield None

    def _read(session: Any, **kwargs: Any) -> SectionDocument:
        seen.append(kwargs)
        if kwargs.get("section_number") == "9.9":
            raise NotFoundError("no section numbered '9.9'", details={})
        return _document()

    monkeypatch.setattr(tool_mod, "session_scope", _session)
    monkeypatch.setattr(tool_mod, "read_section", _read)
    monkeypatch.setattr(dispatch_mod, "record_tool_invocation", recorded.append)
    return seen


def _init(max_result_bytes: int) -> None:
    dispatch_mod.init(
        McpServerConfig.model_validate(
            {
                "name": "kbase",
                "tools_allowlist": ["kb.get_section"],
                "max_result_bytes": max_result_bytes,
            }
        )
    )


def test_returns_the_section_with_its_provenance(calls: list[dict[str, Any]]) -> None:
    _init(10_000_000)
    result = tool_mod.get_section(doc_key="arxiv-1904.04554", section_number="3.5")
    assert calls == [
        {
            "section_id": None,
            "doc_key": "arxiv-1904.04554",
            "section_number": "3.5",
            "include_subsections": True,
        }
    ]
    assert result["meta"] == {"truncated": False, "provenance": ["arxiv-1904.04554"]}
    data = result["data"]
    assert data["content"].startswith("### 3.5. Numerical implementation")
    assert data["truncated"] is True  # 40,000 characters by default
    assert len(data["content"]) <= 40_000


def test_shrinks_a_part_until_the_response_fits(calls: list[dict[str, Any]]) -> None:
    budget = 20_000
    _init(budget)
    data = tool_mod.get_section(section_id="s1", max_chars=50_000)["data"]
    assert "content" in data, "the response was replaced by a truncation marker"
    assert len(json.dumps(data).encode()) <= budget
    assert data["truncated"] is True and data["next_offset"] == len(data["content"])

    # Reading on from next_offset, part after part, gives the whole text back.
    parts = [data["content"]]
    while data["next_offset"] is not None:
        data = tool_mod.get_section(section_id="s1", offset=data["next_offset"])["data"]
        assert len(json.dumps(data).encode()) <= budget
        parts.append(data["content"])
    assert "".join(parts) == _TEXT


def test_a_lookup_error_reaches_the_agent(calls: list[dict[str, Any]]) -> None:
    _init(10_000_000)
    with pytest.raises(ToolError, match="no section numbered '9.9'"):
        tool_mod.get_section(doc_key="arxiv-1904.04554", section_number="9.9")

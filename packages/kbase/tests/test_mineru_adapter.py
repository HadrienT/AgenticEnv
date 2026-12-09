"""`documents/mineru_adapter.py`: MinerU tables keep every value under its header."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

_ADAPTER = Path(__file__).resolve().parents[3] / "documents" / "mineru_adapter.py"


def _adapter() -> ModuleType:
    spec = importlib.util.spec_from_file_location("mineru_adapter", _ADAPTER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_rowspan_is_repeated_so_values_stay_under_their_header() -> None:
    # Shape of Broadie-Detemple (1996) Table 2 as MinerU's VLM emits it.
    html = (
        "<table><tr><td>Option param</td><td>Asset price</td><td>True value</td></tr>"
        '<tr><td rowspan="2">r = 0.03, σ = 0.20</td><td>80</td><td>2.580</td></tr>'
        "<tr><td>90</td><td>5.167</td></tr></table>"
    )

    rows = _adapter().html_table_to_gfm(html).splitlines()

    assert rows[2] == "| r = 0.03, σ = 0.20 | 80 | 2.580 |"
    assert rows[3] == "| r = 0.03, σ = 0.20 | 90 | 5.167 |"


def test_colspan_fills_every_covered_column_and_pipes_are_escaped() -> None:
    html = (
        '<table><tr><td></td><td colspan="2">Call</td></tr>'
        "<tr><td>K</td><td>a|b</td><td>c</td></tr></table>"
    )

    rows = _adapter().html_table_to_gfm(html).splitlines()

    assert rows[0] == "|  | Call | Call |"
    assert rows[2] == "| K | a\\|b | c |"


def test_table_notes_are_kept_after_the_table(tmp_path: Path) -> None:
    import json

    block = {
        "type": "table",
        "content": {
            "table_caption": [{"type": "text", "content": "Table 1 Values"}],
            "html": (
                "<table><tr><td>S</td><td>V</td></tr><tr><td>80</td><td>0.219</td></tr></table>"
            ),
            "table_footnote": [
                {"type": "text", "content": "All options have "},
                {"type": "equation_inline", "content": "K = 100"},
            ],
        },
    }
    source = tmp_path / "c.json"
    source.write_text(
        json.dumps(
            [
                [
                    {
                        "type": "title",
                        "content": {
                            "level": 1,
                            "title_content": [{"type": "text", "content": "T"}],
                        },
                    },
                    block,
                ]
            ]
        )
    )
    out = tmp_path / "o.md"

    _adapter().convert(source, out)

    text = out.read_text()
    assert "Table: Table 1 Values\n| S | V |" in text
    assert text.rstrip().endswith("Table notes: All options have $K = 100$")

"""Issue #142: formulas read once and kept in the repository come before MinerU."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest
from kbase.harvest.basel import FormulaReport, apply_formulas, chapters_needing_pdf
from kbase.harvest.readings import NoteFill, Reading, Readings, fill_notes, load_readings
from kbase.harvest.regulation import apply_image_formulas, convert_pra, pending_images
from kbase.ingestion.completeness import check
from kbase.ingestion.parsers.markdown import MarkdownParser
from kbase.schemas import DocumentMeta, SourceFile
from pydantic import ValidationError

_PAGE = """<html><body>
<div class="card-summary"><h2>MAR21 Standardised approach: sensitivities-based method</h2></div>
<div class="chapters-content">
<div id="21.5" class="framework-paragraph"><h5>21.5</h5><div class="paragraph-body">
  <p>The risk charge is <img src="/images/MAR21_1.svg"> for each bucket.</p>
  <details><summary>1 Footnotes</summary><table class="footnote-list"><tbody>
    <tr><td>13</td><td>It is determined by   , where the correlation   is set at 3%.</td></tr>
  </tbody></table></details>
</div></div></div></body></html>"""

_READINGS = Readings(
    images={"MAR21_1.svg": Reading(latex="K_b")},
    notes=[
        NoteFill(
            paragraph="MAR21.5",
            find="determined by , where",
            replace="determined by $\\rho$ , where",
            source="d457",
        ),
        NoteFill(
            paragraph="MAR21.5",
            find="$\\rho$ , where the correlation is",
            replace="$\\rho$ , where the correlation $\\theta$ is",
            source="d457",
        ),
    ],
)


def _chapter(tmp_path: Path, readings: Readings) -> tuple[str, FormulaReport]:
    (tmp_path / "html").mkdir()
    (tmp_path / "md").mkdir()
    (tmp_path / "html/MAR21.html").write_text(_PAGE)

    def _no_pdf(path: Path) -> Path:
        raise AssertionError("MinerU must not run")

    report = apply_formulas(
        documents_dir=tmp_path,
        html_dir="html",
        md_dir="md",
        pdf_dir="pdf",
        codes=["MAR21"],
        to_markdown=_no_pdf,
        report=FormulaReport(),
        readings=readings,
    )
    return (tmp_path / "md/MAR21.md").read_text(), report


def test_a_chapter_whose_formulas_are_all_read_needs_no_pdf(tmp_path: Path) -> None:
    markdown, report = _chapter(tmp_path, _READINGS)
    assert "The risk charge is $K_b$ for each bucket." in markdown
    assert "determined by $\\rho$ , where the correlation $\\theta$ is set at 3%." in markdown
    assert (report.read, report.notes_filled, report.failed) == ({"MAR21": 1}, {"MAR21": 2}, {})
    source = SourceFile(path=str(tmp_path / "html/MAR21.html"), format="basel")
    assert check(markdown, source) == []


def test_without_its_pdf_a_chapter_keeps_its_readings_and_fails(tmp_path: Path) -> None:
    readings = _READINGS.model_copy(update={"images": {}})
    markdown, report = _chapter(tmp_path, readings)
    assert "[formula: MAR21_1.svg]" in markdown and "$\\theta$" in markdown
    assert report.failed == {"MAR21": "PDF missing"}
    assert chapters_needing_pdf(tmp_path, "md", ["MAR21"], readings) == ["MAR21"]
    assert chapters_needing_pdf(tmp_path, "md", ["MAR21"], _READINGS) == []


def test_a_blank_that_is_not_filled_is_still_reported(tmp_path: Path) -> None:
    readings = _READINGS.model_copy(update={"notes": _READINGS.notes[:1]})
    markdown, _ = _chapter(tmp_path, readings)
    source = SourceFile(path=str(tmp_path / "html/MAR21.html"), format="basel")
    assert [(i.kind, i.count) for i in check(markdown, source)] == [("source_gap", 1)]


def test_a_note_bis_org_changed_is_left_alone_and_said() -> None:
    markdown = "#### MAR21.5\n\ndetermined by $x$, where\n\n#### MAR21.6\n\ndetermined by , where\n"
    text, report = fill_notes(markdown, _READINGS.notes[:1])
    assert text == markdown  # the same words in another paragraph are not its own
    assert report.not_found == {"MAR21.5": 1}


def test_an_eu_image_is_known_by_its_bytes_not_by_its_name(tmp_path: Path) -> None:
    (tmp_path / "eu-x-001.jpg").write_bytes(b"new image")
    (tmp_path / "eu-x-002.jpg").write_bytes(b"known image")
    key = hashlib.sha256(b"known image").hexdigest()
    readings = Readings(images={key: Reading(latex="S_c", image="eu-x-001.jpg", warning="a slip")})
    assert [p.name for p in pending_images(tmp_path, readings)] == ["eu-x-001.jpg"]
    (tmp_path / "eu-x-002.jpg.tex").write_text("wrong\n")  # MinerU's comes second
    text, placed, total = apply_image_formulas(
        "[formula: eu-x-001.jpg] and [formula: eu-x-002.jpg]", tmp_path, readings
    )
    assert text == "[formula: eu-x-001.jpg] and $S_c$ [note on the print: a slip]"
    assert (placed, total) == (1, 2)


def test_a_table_read_from_an_image_is_a_table_and_counts_for_one_image(tmp_path: Path) -> None:
    table = "Table 1—Weights\n\n| Bucket | Weight |\n|---|---|\n| $b$ | $w_b$ |"
    readings = Readings(images={"g.png": Reading(text=table)})
    text, placed, _ = apply_image_formulas("Before [formula: g.png] after", tmp_path, readings)
    assert placed == 1
    path = tmp_path / "x.md"
    path.write_text(text)
    parsed = MarkdownParser().parse(
        path, DocumentMeta(doc_key="x", title="x", doc_type="law", collection="regulation")
    )
    assert [b.kind for b in parsed.blocks].count("table") == 1

    source = tmp_path / "x.xml"
    source.write_text('<DIV8 N="1"><P><img src="a"/><img src="b"/></P></DIV8>')
    issues = check(text, SourceFile(path=str(source), format="ecfr"))
    assert [(i.kind, i.count) for i in issues] == [("missing_formula", 1)]


def test_a_bar_does_not_cut_a_table_cell(tmp_path: Path) -> None:
    readings = Readings(images={"g.png": Reading(latex="|x| + \\|y\\|")})
    text, _, _ = apply_image_formulas("| a | [formula: g.png] |", tmp_path, readings)
    assert text == "| a | $\\vert x\\vert  + \\Vert y\\Vert $ |"


@pytest.mark.parametrize("bad", [{}, {"latex": "x", "text": "y"}, {"latex": "$x$"}])
def test_a_reading_holds_one_content(bad: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        Reading.model_validate(bad)


@pytest.mark.parametrize("name", ["eu", "uk", "us", "basel"])
def test_the_kept_readings_load_and_cannot_break_the_markdown(name: str) -> None:
    readings = load_readings(name)
    assert readings.images
    for key, reading in readings.images.items():
        assert name not in {"eu", "uk"} or re.fullmatch(r"[0-9a-f]{64}", key), key
        latex = (reading.latex or "").replace("\\{", "").replace("\\}", "")
        assert latex.count("{") == latex.count("}"), key
        # A heading inside a reading would cut the paragraph it stands in.
        assert not re.search(r"^#", reading.text or "", re.MULTILINE), key
    for note in readings.notes:
        assert note.find != note.replace and note.replace.count("$") % 2 == 0, note.paragraph


def test_a_pra_rule_that_is_only_an_image_is_kept(tmp_path: Path) -> None:
    """The decision trees of the credit risk mitigation part were dropped with their block."""
    page = """<div class="row-block"><div class="div-row"><div class="div-row__col-2">
    <p><img src="-/media/50726aac86d143a6926c4ee3ea8bd45f.ashx" alt="diagram"></p></div></div></div>"""
    conversion = convert_pra(page, title="CRM")
    assert "[formula: pra-50726aac86d143a6926c4ee3ea8bd45f.jpg]" in conversion.markdown
    assert "pra-50726aac86d143a6926c4ee3ea8bd45f.jpg" in conversion.image_urls

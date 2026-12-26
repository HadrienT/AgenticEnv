# ruff: noqa: E501  (HTML shaped like the sources)
"""Issue #142: what a conversion loses is kept by the converters, else reported."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
import yaml
from corelib.db import apply_migrations, session_scope
from kbase.embeddings.hashing import HashingEmbedder
from kbase.harvest.basel import convert_chapter
from kbase.harvest.legislation import convert_legislation
from kbase.harvest.regulation import convert_ecfr, convert_eu, convert_pra
from kbase.ingestion import ops
from kbase.ingestion.chunking import SectionChunker
from kbase.ingestion.completeness import check, check_file, concerning
from kbase.ingestion.parsers.markdown import MarkdownParser
from kbase.ingestion.pipeline import ingest
from kbase.lookup import get_document, get_section
from kbase.schemas import (
    ChunkPolicy,
    ConversionIssue,
    IngestionReport,
    IngestionRequest,
    SourceFile,
    SourceFormat,
)

_BASEL = """<html><body>
<div class="card-summary"><h2>MAR21 Standardised approach: sensitivities-based method</h2></div>
<div class="chapters-content">
<div id="21.5" class="framework-paragraph"><h5>21.5</h5><div class="paragraph-body">
  <p>The curvature risk charge costs at least $10 million or $20 million, and is
    <img src="/images/MAR21_54.svg"> for each bucket.<span class="footnote__citations-wrapper"><sup><a class="footnote-link">13</a></sup></span></p>
  <div><p>The bank floors the result</p><table><tr><td>Bucket</td><td>Weight</td></tr><tr><td>One</td><td>30%</td></tr></table></div>
  <details><summary>1 Footnotes</summary><table class="footnote-list"><tbody>
    <tr><td>13</td><td>For example, the result is <img src="/images/MAR21_55.svg"><p>for a portfolio of two options.</p></td></tr>
  </tbody></table></details>
</div></div>
<div id="21.94" class="framework-paragraph"><h5>21.94</h5><div class="paragraph-body">
  <p>Vega risk weights are capped.</p>
  <details><summary>1 FAQs</summary><table class="footnote-list faq-list"><tbody>
    <tr><td>FAQ1</td><td><p>Which maturities apply to vega risk?</p>
      <div><ol><li>the maturity of the option;</li><li>the residual maturity of the underlying.</li></ol></div></td></tr>
    <tr><td colspan="2"><ul><li>Banks may not combine both.</li></ul></td></tr>
  </tbody></table></details>
</div></div>
</div></body></html>"""

_IMG = '<img src="data:image/jpg;base64,/9j/"/>'
_EU = f"""<html><body>
<div class="eli-subdivision" id="art_1"><p class="oj-ti-art">Article 1</p>
  <p class="oj-normal">The liquid currencies are listed in Annex I, with factor {_IMG}.</p></div>
<div class="eli-container" id="anx_I"><p class="oj-doc-ti">ANNEX I</p><p class="oj-doc-ti">Liquid currencies</p>
  <table><tr><td>Code</td><td>Currency</td></tr><tr><td>EUR</td><td>Euro area</td></tr></table></div>
<div class="eli-container" id="anx_II"><p class="oj-doc-ti">ANNEX II</p><p class="oj-doc-ti">Liquid pairs</p>
  <p class="oj-normal">EUR/USD and every pair formed by triangulation.</p></div>
</body></html>"""


def _source(tmp_path: Path, content: str, kind: SourceFormat, whole: bool = True) -> SourceFile:
    path = tmp_path / f"{uuid.uuid4().hex}.source"
    path.write_text(content, encoding="utf-8")
    return SourceFile(path=str(path), format=kind, whole=whole)


def _found(issues: list[ConversionIssue]) -> set[tuple[str, str, int]]:
    return {(i.kind, i.where, i.count) for i in issues}


def test_basel_notes_keep_their_lists_images_and_continuation_rows() -> None:
    md = convert_chapter(_BASEL, "MAR21").markdown
    assert "FAQ1: Which maturities apply to vega risk?" in md
    assert "(1) the maturity of the option;" in md
    assert "(2) the residual maturity of the underlying." in md
    assert "- Banks may not combine both." in md
    assert "The bank floors the result" in md and "| One | 30% |" in md
    assert (
        "[^13]: For example, the result is [formula: MAR21_55.svg] for a portfolio of two options."
        in md
    )


def test_a_faithful_basel_text_only_reports_its_unread_formulas(tmp_path: Path) -> None:
    source = _source(tmp_path, _BASEL, "basel")
    md = convert_chapter(_BASEL, "MAR21").markdown
    assert _found(check(md, source)) == {("unread_formula", "MAR21.5", 2)}
    read = md.replace("[formula: MAR21_54.svg]", "$K_{b}$").replace(
        "[formula: MAR21_55.svg]", "$1.5 \\times 2$"
    )
    assert check(read, source) == []


def test_lost_formulas_lists_and_paragraphs_are_reported_where_they_are(tmp_path: Path) -> None:
    source = _source(tmp_path, _BASEL, "basel")
    md = convert_chapter(_BASEL, "MAR21").markdown
    lost = md.replace("[formula: MAR21_54.svg]", "").replace(
        "(2) the residual maturity of the underlying.", ""
    )
    issues = check(lost, source)
    assert _found(issues) == {
        ("unread_formula", "MAR21.5", 1),
        ("missing_formula", "MAR21.5", 1),
        ("missing_text", "MAR21.94", 1),
    }
    assert "the residual maturity of the underlying." in {i.detail for i in issues}
    shorter = md[: md.index("#### MAR21.94")]
    assert ("missing_paragraph", "MAR21.94", 1) in _found(check(shorter, source))


def test_formulas_bis_org_dropped_from_a_note_are_reported(tmp_path: Path) -> None:
    # As on the page of MAR21.46 and LCR40.5: blanks, and a label outside its paragraph.
    page = _BASEL.replace(
        "for a portfolio of two options.",
        "correlation (   ) is determined by   , where the curve is:   .  A sentence.",
    ).replace("<li>Banks may not combine both.</li></ul>", "</ul>- <p>the loan matures;</p>")
    md = convert_chapter(page, "MAR21").markdown
    issues = _found(check(md, _source(tmp_path, page, "basel")))
    assert ("source_gap", "MAR21.5", 3) in issues
    assert "\n- the loan matures;\n" in md


def test_eu_annexes_are_converted_or_reported(tmp_path: Path) -> None:
    source = _source(tmp_path, _EU, "eu")
    md = convert_eu(_EU, title="RTS", doc_key="eu-x", articles=["1-20"]).markdown
    assert "## ANNEX I Liquid currencies" in md and "| EUR | Euro area |" in md
    assert "## ANNEX II Liquid pairs" in md and "every pair formed by triangulation" in md
    assert _found(check(md, source)) == {("unread_formula", "Article 1", 1)}

    # What the converter wrote before: the articles alone.
    without = convert_eu(_EU, title="RTS", doc_key="eu-x", articles=["1"], annexes=False).markdown
    assert "ANNEX" not in without
    assert _found(check(without, source)) == {
        ("unread_formula", "Article 1", 1),
        ("missing_annex", "ANNEX I", 1),
        ("missing_annex", "ANNEX II", 1),
    }
    excerpt = source.model_copy(update={"whole": False})
    assert _found(check(without, excerpt)) == {("unread_formula", "Article 1", 1)}

    cut = md.replace("| EUR | Euro area |", "")
    assert ("missing_text", "ANNEX I", 1) in _found(check(cut, source))


def test_eu_annexes_without_a_container_run_to_the_next_heading(tmp_path: Path) -> None:
    page = """<div class="eli-subdivision" id="art_1"><p>Article 1</p><p>See the annexes.</p></div>
    <p class="doc-ti">ANNEX I</p><p class="doc-ti">First</p><p>Content one.</p>
    <p class="doc-ti">ANNEX II</p><p>Content two.</p>"""
    md = convert_eu(page, title="RTS", doc_key="eu-x", articles=["1"]).markdown
    assert "## ANNEX I First\n\nContent one.\n\n## ANNEX II\n\nContent two." in md
    source = _source(tmp_path, page, "eu")
    assert check(md, source) == []
    emptied = md.replace("Content two.", "")
    assert _found(check(emptied, source)) == {("missing_text", "ANNEX II", 1)}


def test_an_annex_keeps_its_text_whatever_wraps_its_heading(tmp_path: Path) -> None:
    page = """<div class="eli-subdivision" id="art_1"><p>Article 1</p><p>See the annexes.</p></div>
    <div id="anx_I"><p>ANNEX I – Liquid</p><p>Body words</p><p>ANNEX II</p><p>more words</p></div>
    <div id="anx_III"><div><div><p>ANNEX III</p></div></div><table><tr><td>Code</td><td>Area</td></tr><tr><td>EUR</td><td><p>Euro</p><p>area</p></td></tr></table></div>"""
    md = convert_eu(page, title="RTS", doc_key="eu-x", articles=["1"]).markdown
    assert "## ANNEX I – Liquid\n\nBody words\n\nANNEX II\n\nmore words" in md
    assert "## ANNEX III" in md and "| EUR | Euro area |" in md
    assert check(md, _source(tmp_path, page, "eu")) == []


@pytest.mark.parametrize(
    ("text", "formulas"),
    [
        ("Pay $100/day or $200/day.", 0),
        ("The gain is $100 - $50 = $50 for the bank.", 0),
        ("Between US$10 and US$20, in $.", 0),
        ("The weight $1.5 K$ times $x$, or $12.5$ for $10 million.", 3),
        ("$$\na = b\n$$ and $8\\%$", 2),
    ],
)
def test_amounts_are_not_formulas(tmp_path: Path, text: str, formulas: int) -> None:
    images = '<img src="/graphics/a.gif">' * (formulas + 1)
    source = _source(tmp_path, f'<DIV8 N="1.1"><P>{images}</P></DIV8>', "ecfr")
    assert _found(check(text, source)) == {("missing_formula", "", 1)}


def test_latex_read_from_a_replaced_image_is_dropped(tmp_path: Path) -> None:
    from kbase.harvest.regulation import _write_image

    image, sidecar = tmp_path / "eu-x-001.jpg", tmp_path / "eu-x-001.jpg.tex"
    _write_image(image, b"old")
    sidecar.write_text("x")
    _write_image(image, b"old")
    assert sidecar.is_file()
    _write_image(image, b"new")
    assert not sidecar.exists() and image.read_bytes() == b"new"


def test_other_sources_compare_their_formula_counts(tmp_path: Path) -> None:
    ecfr = """<DIV8 N="217.1"><HEAD>§ 217.1 Purpose.</HEAD><P>(a) A fee of $5 or $6 applies.</P>
      <P>(b) Equals <img src="/graphics/er24ja20.025.gif"></P></DIV8>"""
    md = convert_ecfr(ecfr, title="12 CFR 217.1").markdown
    source = _source(tmp_path, ecfr, "ecfr")
    assert _found(check(md, source)) == {("unread_formula", "", 1)}
    lost = md.replace("[formula: er24ja20.025.png]", "")
    assert _found(check(lost, source)) == {("missing_formula", "", 1)}

    pra = """<div class="row-block"><div class="div-row"><span class="rule-number">2.1</span>
      <div class="div-row__col-2"><p>\\[K = 1\\]</p><p>where \\[c\\] is a cap</p>
      <p>\\[A\\]<br> \\[B\\]</p></div></div></div>"""
    md = convert_pra(pra, title="PRA").markdown
    assert "$$\nA\n$$" in md and "$$\nB\n$$" in md  # two formulas in one paragraph stay apart
    mixed = pra.replace("\\[A\\]<br>", "\\[A\\] where the cap is c and")
    assert "where the cap is c and" in convert_pra(mixed, title="PRA").markdown
    source = _source(tmp_path, pra, "pra")
    assert check(md, source) == []
    assert _found(check(md.replace("$$", ""), source)) == {("missing_formula", "", 3)}

    leg = """<Legislation><EUBody><P1group><Title>Scope</Title><P1><Pnumber>Article 1</Pnumber>
      <P1para><Text>With <math><mi>x</mi></math> and</Text><Figure><Image ResourceRef="i1"/></Figure>
      <Formula><math><mi>y</mi></math></Formula>
      </P1para></P1></P1group></EUBody></Legislation>"""
    md = convert_legislation(leg, title="UK", articles=None).markdown
    source = _source(tmp_path, leg, "leg")
    assert "$x$" in md and "$y$" in md and "[formula: image]" in md
    assert _found(check(md, source)) == {("unread_formula", "Article 1", 1)}
    lost = md.replace("$x$", "")
    assert ("missing_formula", "Article 1", 1) in _found(check(lost, source))


def test_a_source_that_is_gone_or_unrecognised_is_said_not_ignored(tmp_path: Path) -> None:
    path = tmp_path / "x.md"
    path.write_text("# X\n\nText.\n")
    gone = SourceFile(path=str(tmp_path / "gone.html"), format="basel")
    assert _found(check_file(path, gone) or []) == {("unchecked", "", 1)}
    other = _source(tmp_path, "<html><body>maintenance</body></html>", "basel")
    assert _found(check_file(path, other) or []) == {("unchecked", "", 1)}
    assert check_file(path, None) is None  # nothing to compare with: not "complete"
    assert check_file(tmp_path / "x.pdf", None) is None


def test_a_section_only_carries_the_issues_that_concern_it() -> None:
    issues = [
        ConversionIssue(kind="missing_formula", where="MAR21.5"),
        ConversionIssue(kind="missing_formula", where="Article 274"),
        ConversionIssue(kind="missing_annex", where="ANNEX I"),
    ]
    assert [i.where for i in concerning(issues, ["MAR21.5"])] == ["MAR21.5", "ANNEX I"]
    assert [i.where for i in concerning(issues, ["Article 274(2)"])] == ["Article 274", "ANNEX I"]


def _manifest(tmp_path: Path, doc_key: str, body: str) -> Path:
    (tmp_path / "x.md").write_text(f"{body}\n\nDocument {doc_key}.\n")
    (tmp_path / "x.html").write_text(_BASEL)
    manifest = tmp_path / "m.yaml"
    entry = {
        "doc_key": doc_key, "path": "x.md", "title": "MAR21", "doc_type": "standard",
        "source": {"path": "x.html", "format": "basel"},
    }  # fmt: skip
    manifest.write_text(
        yaml.safe_dump({"collection": "regulation", "jurisdiction": "intl", "documents": [entry]})
    )
    return manifest


def test_check_sources_command_fails_on_an_incomplete_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from types import SimpleNamespace

    from kbase import cli

    settings = SimpleNamespace(paths=SimpleNamespace(documents_dir=tmp_path))
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    md = convert_chapter(_BASEL, "MAR21").markdown
    manifest = _manifest(tmp_path, "bcbs-x", md)
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["check-sources", "--target", str(manifest)])
    assert exit_info.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["checked"] == 1 and report["incomplete"][0]["doc_key"] == "bcbs-x"

    with pytest.raises(SystemExit):
        cli.main(["check-sources", "--summary", "--target", str(manifest)])
    assert capsys.readouterr().out == "1 incomplete of 1 checked (unread_formula 2)\n"

    _manifest(tmp_path, "bcbs-x", md.replace("[formula: ", "$x$ (").replace(".svg]", ")"))
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["check-sources", "--summary", "--target", str(manifest)])
    assert exit_info.value.code == 0


@pytest.mark.integration
def test_ingestion_flags_the_document_and_readers_see_it(tmp_path: Path) -> None:
    apply_migrations()
    doc_key = f"itest-{uuid.uuid4().hex[:8]}"
    manifest = _manifest(tmp_path, doc_key, convert_chapter(_BASEL, "MAR21").markdown)

    def run() -> IngestionReport:
        return ingest(
            IngestionRequest(source="manifest", target=str(manifest)),
            documents_dir=tmp_path,
            parsers=[MarkdownParser()],
            chunker=SectionChunker(),
            embedder=HashingEmbedder(dim=1024),
            policy=ChunkPolicy(
                strategy="section", target_tokens=60, max_tokens=200, min_tokens=5, overlap_tokens=0
            ),
            max_file_size_bytes=1_000_000,
            parse_timeout_s=10,
            require_page=False,
            require_section=True,
        )

    try:
        report = run()
        assert report.status == "success" and [d.doc_key for d in report.incomplete] == [doc_key]
        with session_scope() as session:
            detail = get_document(session, doc_key=doc_key)
            hit = get_section(session, doc_key=doc_key, section_number="MAR21.5")
            clean = get_section(session, doc_key=doc_key, section_number="MAR21.94")
            whole = get_section(session, doc_key=doc_key, section_number="MAR21")
        expected = [ConversionIssue(kind="unread_formula", where="MAR21.5", count=2)]
        assert detail.conversion_issues == expected and hit.conversion_issues == expected
        assert clean.conversion_issues == []
        # The chapter itself can be asked for, with every paragraph in it.
        assert "#### MAR21.5" in whole.content and "#### MAR21.94" in whole.content
        assert whole.conversion_issues == expected

        # An unchanged document is skipped, but its flag follows the source.
        (tmp_path / "x.html").unlink()
        again = run()
        assert again.documents_skipped == 1 and len(again.incomplete) == 1
        with session_scope() as session:
            issues = get_document(session, doc_key=doc_key).conversion_issues
        assert issues is not None and "unchecked" in {i.kind for i in issues}
    finally:
        with session_scope() as session:
            ops.delete_documents(session, [doc_key])

from __future__ import annotations

from pathlib import Path

import pytest
from corelib.config import repo_root
from qmharness.config import load_qmharness_config
from qmharness.errors import CaseValidationError
from qmharness.loader import (
    discover_case_files,
    discover_golden_files,
    load_cases,
    load_cases_from_file,
)


def test_load_cases_from_file_parses_valid_yaml(tmp_path: Path) -> None:
    path = tmp_path / "cases.yaml"
    path.write_text(
        """
- id: bs_call_atm_1y
  family: golden
  instrument: EquityEuropeanOption
  model: black_scholes
  method: analytic
  engine: analytic
  inputs: {spot: 100.0, strike: 100.0, rate: 0.03, vol: 0.20, maturity_years: 1.0}
  expected: {price: 10.4506}
  tolerance: {abs: 1.0e-4}
  source: "Hull 11th ed., closed-form Black-Scholes-Merton"
""",
        encoding="utf-8",
    )
    cases = load_cases_from_file(path)
    assert len(cases) == 1
    assert cases[0].id == "bs_call_atm_1y"
    assert cases[0].expected == {"price": 10.4506}


def test_load_cases_from_file_rejects_non_list(tmp_path: Path) -> None:
    path = tmp_path / "cases.yaml"
    path.write_text("id: not_a_list\n", encoding="utf-8")
    with pytest.raises(CaseValidationError):
        load_cases_from_file(path)


def test_load_cases_from_file_rejects_malformed_case(tmp_path: Path) -> None:
    path = tmp_path / "cases.yaml"
    path.write_text("- id: missing_required_fields\n", encoding="utf-8")
    with pytest.raises(CaseValidationError):
        load_cases_from_file(path)


def test_load_cases_from_file_rejects_invalid_yaml(tmp_path: Path) -> None:
    path = tmp_path / "cases.yaml"
    path.write_text("- id: [unterminated\n", encoding="utf-8")
    with pytest.raises(CaseValidationError):
        load_cases_from_file(path)


def test_discover_golden_files_globs_yaml(tmp_path: Path) -> None:
    (tmp_path / "a.yaml").write_text("- {}\n", encoding="utf-8")
    (tmp_path / "b.yaml").write_text("- {}\n", encoding="utf-8")
    (tmp_path / "readme.md").write_text("not a case file\n", encoding="utf-8")
    found = discover_golden_files(tmp_path)
    assert [p.name for p in found] == ["a.yaml", "b.yaml"]


def test_load_cases_concatenates_all_files(tmp_path: Path) -> None:
    (tmp_path / "a.yaml").write_text(
        "- {id: a, family: golden, instrument: X, model: m, method: me, engine: e}\n",
        encoding="utf-8",
    )
    (tmp_path / "b.yaml").write_text(
        "- {id: b, family: golden, instrument: X, model: m, method: me, engine: e}\n",
        encoding="utf-8",
    )
    cases = load_cases(discover_golden_files(tmp_path))
    assert [c.id for c in cases] == ["a", "b"]


def test_a_chain_file_is_read_into_the_market(tmp_path: Path) -> None:
    (tmp_path / "markets").mkdir()
    (tmp_path / "markets" / "m.json").write_text('{"spot": 100.0, "rows": []}')
    (tmp_path / "cases.yaml").write_text(
        """
- id: a
  family: golden
  instrument: european-call
  model: heston
  method: production
  engine: price_scripted_product
  inputs: {market: {chain_file: markets/m.json}}
  expected: {price: 1.0}
"""
    )

    (case,) = load_cases_from_file(tmp_path / "cases.yaml")

    assert case.inputs["market"] == {"chain": {"spot": 100.0, "rows": []}}


def test_a_missing_chain_file_is_a_case_error(tmp_path: Path) -> None:
    (tmp_path / "cases.yaml").write_text(
        """
- id: a
  family: golden
  instrument: european-call
  model: heston
  method: production
  engine: price_scripted_product
  inputs: {market: {chain_file: markets/none.json}}
  expected: {price: 1.0}
"""
    )

    with pytest.raises(CaseValidationError, match="cannot read markets/none.json"):
        load_cases_from_file(tmp_path / "cases.yaml")


def test_sources_yaml_is_not_a_case_file(tmp_path: Path) -> None:
    (tmp_path / "a.yaml").write_text("- {}\n", encoding="utf-8")
    (tmp_path / "sources.yaml").write_text("sources: []\n", encoding="utf-8")
    assert [p.name for p in discover_golden_files(tmp_path)] == ["a.yaml"]


def test_case_files_add_the_literature_corpus_when_it_exists(tmp_path: Path) -> None:
    golden = tmp_path / "golden"
    literature = tmp_path / "literature"
    golden.mkdir()
    literature.mkdir()
    (golden / "prod.yaml").write_text("- {}\n", encoding="utf-8")
    (literature / "hull.yaml").write_text("- {}\n", encoding="utf-8")
    (literature / "sources.yaml").write_text("sources: []\n", encoding="utf-8")
    assert [p.name for p in discover_case_files(golden, literature)] == ["prod.yaml", "hull.yaml"]
    assert [p.name for p in discover_case_files(golden, tmp_path / "absent")] == ["prod.yaml"]
    assert [p.name for p in discover_case_files(golden, None)] == ["prod.yaml"]


def test_a_provenance_block_is_accepted(tmp_path: Path) -> None:
    (tmp_path / "a.yaml").write_text(
        "- {id: a, family: golden, instrument: X, model: m, method: me, engine: e,\n"
        "   provenance: {doc_key: k, locator: 'Table 1', status: IND, checked: pdf}}\n",
        encoding="utf-8",
    )
    assert [c.id for c in load_cases(discover_golden_files(tmp_path))] == ["a"]


def test_the_shipped_slow_cases_have_a_budget_above_their_measured_time() -> None:
    """137 s alone for case II, the slower one (AgenticEnv#114)."""
    golden = repo_root() / load_qmharness_config().golden_dir
    cases = {c.id: c for c in load_cases([golden / "production_heston.yaml"])}

    asked = {name: c.timeout_s for name, c in cases.items() if c.timeout_s is not None}

    assert asked == {
        "prod_european-call_slv_andersen_case_i": 300.0,
        "prod_european-call_slv_andersen_case_ii": 300.0,
    }


def test_a_timeout_must_be_positive(tmp_path: Path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text(
        "- {id: a, family: golden, instrument: i, model: m, method: x, engine: e, timeout_s: 0}\n"
    )

    with pytest.raises(CaseValidationError):
        load_cases([path])

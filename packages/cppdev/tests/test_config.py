from __future__ import annotations

import pytest
import yaml
from corelib.config import repo_root
from cppdev.config import CppdevConfig
from pydantic import ValidationError


def _shipped() -> CppdevConfig:
    path = repo_root() / "configs" / "cppdev.yaml"
    return CppdevConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def test_shipped_config_bounds_builds_to_the_host_rule() -> None:
    config = _shipped()

    assert config.build.parallelism_max == 24
    assert config.build.nice == 15


def test_shipped_config_runs_tests_at_j16_and_gpu_tests_serially() -> None:
    config = _shipped()

    assert config.test.jobs_default == 16
    assert config.test.serial_labels == ["gpu"]


def test_shipped_config_prefers_quant_modelings_build_cuda_tree() -> None:
    assert _shipped().build.preferred_build_dirs == ["build-cuda"]


def test_a_misspelt_key_is_rejected_rather_than_leaving_builds_unbounded() -> None:
    with pytest.raises(ValidationError):
        CppdevConfig.model_validate({"build": {"paralellism_max": 24}})


@pytest.mark.parametrize("nice", [-1, 20])
def test_nice_outside_the_unprivileged_range_is_rejected(nice: int) -> None:
    with pytest.raises(ValidationError):
        CppdevConfig.model_validate({"build": {"nice": nice}})


@pytest.mark.parametrize("label", ["gpu|cpu", "gpu.x", "(gpu)"])
def test_a_serial_label_that_would_change_the_ctest_regex_is_rejected(label: str) -> None:
    with pytest.raises(ValidationError):
        CppdevConfig.model_validate({"test": {"serial_labels": [label]}})


def test_defaults_leave_the_legacy_unbounded_behaviour() -> None:
    config = CppdevConfig()

    assert config.build.parallelism_max is None
    assert config.build.nice is None
    assert config.test.serial_labels == []

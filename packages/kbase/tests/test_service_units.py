"""Issue #140: the services search needs come back after earlyoom's SIGTERM."""

from __future__ import annotations

import configparser

import pytest
from corelib.config import repo_root


@pytest.mark.parametrize(
    "name", ["agenticenv-embed@", "agenticenv-mcp@", "agenticenv-kbase-remote"]
)
def test_search_services_restart_after_a_clean_exit(name: str) -> None:
    unit = configparser.ConfigParser(strict=False, interpolation=None)
    unit.optionxform = str  # type: ignore[assignment,method-assign]
    unit.read(repo_root() / "infra" / "systemd" / f"{name}.service")
    # systemd counts an exit on SIGTERM as clean: `on-failure` leaves the unit stopped.
    assert unit["Service"]["Restart"] == "always"
    assert int(unit["Service"]["RestartSec"]) >= 30
    assert unit["Unit"]["StartLimitIntervalSec"] == "0"  # a long shortage: never give up
    # Below the 200 of user services; under 100 (the user manager's) is not allowed.
    assert unit["Service"]["OOMScoreAdjust"] == "100"

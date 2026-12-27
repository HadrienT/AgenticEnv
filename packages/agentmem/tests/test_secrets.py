from __future__ import annotations

import pytest
from agentmem.secrets import redact, redact_value

_PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIBhunter2\nMIIC\n"


@pytest.mark.parametrize(
    "text",
    [
        "calibrated Heston with RMSE 0.01",
        "max_tokens=500, tokenizer: bge-m3",
        "root-finding in src/root-finding/brent.cpp",
        "the risk-adjusted return of a book",
        "see https://example.com:8080/a@b",
    ],
)
def test_clean_text_is_left_alone(text: str) -> None:
    assert redact(text) == text


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("key is AKIAABCDEFGHIJKLMNOP", "ABCDEFGHIJKLMNOP"),
        (_PEM + "-----END RSA PRIVATE KEY-----", "MII"),
        (_PEM, "MII"),  # cut before its end
        ("api_key=sk-abcdefghijklmnopqrstuvwx", "abcdefgh"),
        ("sk-ant-api03-abcdefghijklmnop_qrstuvwx", "abcdefgh"),
        ("ghp_abcdefghijklmnopqrstuvwx", "abcdefgh"),
        ("github_pat_abcdefghijkl_mnopqrstuvwx", "abcdefgh"),
        ("hf_abcdefghijklmnopqrstuvwx", "abcdefgh"),
        ("Authorization: Bearer abcdefghijklmnopqrstuvwx", "abcdefgh"),
        ("token: Bearer abcdefghijklmnopqrstuvwx", "abcdefgh"),
        ("token: hunter2", "hunter2"),
        ("export AGX_DB_PASSWORD=hunter2", "hunter2"),
        ("AWS_SECRET_ACCESS_KEY=hunter2", "hunter2"),
        ("{'password': 'hunter2'}", "hunter2"),
        ('{"api_key":"two words hunter2"}', "hunter2"),
        (r"{\"password\": \"hunter2\"}", "hunter2"),
        ("mot de passe : hunter2", "hunter2"),
        ("postgresql://user:hunter2@host/db", "hunter2"),
    ],
)
def test_a_secret_is_replaced_once_and_for_all(text: str, secret: str) -> None:
    redacted = redact(text)

    assert secret not in redacted
    assert "[redacted]" in redacted
    assert redact(redacted) == redacted


def test_what_surrounds_a_secret_stays() -> None:
    assert redact("set password=hunter2 then rerun") == "set password=[redacted] then rerun"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("edited /home/alice/repo/file.py", "edited ~/repo/file.py"),
        ("-I/home/alice/include", "-I~/include"),
        ("wrote to /root/.ssh/config", "wrote to ~/.ssh/config"),
        ("/Users/alice/repo", "~/repo"),
        (r"C:\Users\alice\repo", r"~\repo"),
    ],
)
def test_a_home_directory_becomes_a_tilde(text: str, expected: str) -> None:
    assert redact(text) == expected


def test_a_value_is_redacted_at_every_level_and_by_its_key() -> None:
    value = {
        "cmd": ["cat /home/alice/x", {"db_password": "hunter2"}],
        "token": 1234,
        "max_tokens": 500,
        "secret": None,
    }

    assert redact_value(value) == {
        "cmd": ["cat ~/x", {"db_password": "[redacted]"}],
        "token": "[redacted]",
        "max_tokens": 500,
        "secret": None,
    }

"""Heuristic secret / host-path redaction for episodes (WP07 rule A4, 09-CONVENTIONS SEC6).

Best-effort pattern matching, applied before persistence: it is not a substitute for the
agent simply never putting secrets in an episode. A match is replaced, not refused: a
session whose first message names a path or a token still has lessons worth keeping."""

from __future__ import annotations

import re
from typing import Any

REDACTED = "[redacted]"

_KEY = r"(?:(?:api|access|secret|private)[_-]?key|secret|password|passwd|passphrase|token)"

# Recognizable tokens first: `token: Bearer <x>` must lose <x>, not only the word after `:`.
# `keep` is what stays in front of the secret.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    # PEM private key: the whole block, or the rest of the text when its end was cut off
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S
    ),
    re.compile(r"AKIA[0-9A-Z]{16}"),  # AWS access key id
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),  # OpenAI / Anthropic secret key
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),  # GitHub token
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bhf_[A-Za-z0-9]{20,}"),  # Hugging Face token
    re.compile(r"(?i)(?P<keep>\bbearer\s+)[a-z0-9._~+/=-]{20,}"),
    re.compile(r"(?P<keep>://[^/\s:@]*:)(?!\[redacted\]@)[^\s/@]+(?=@)"),  # user:password@host
    # `password: x`, `AGX_DB_PASSWORD=x`, `"api_key": "x"`
    re.compile(
        rf"(?i)(?P<keep>(?:{_KEY}|mot de passe)\b\\?[\"']?\s*[:=]\s*)(?!\[redacted\])"
        r"(?:\"[^\"]*\"|'[^']*'|\S+)"
    ),
)

_HOST_HOME = re.compile(r"/home/[\w.-]+|/root(?![\w-])|/Users/[\w.-]+|[A-Za-z]:\\+Users\\+[\w.-]+")

_SECRET_NAME = re.compile(rf"(?i){_KEY}$")


def _keep(match: re.Match[str]) -> str:
    return (match.groupdict().get("keep") or "") + REDACTED


def redact(text: str) -> str:
    """`text` with its secrets replaced by `[redacted]`, and home directories by `~`."""
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(_keep, text)
    return _HOST_HOME.sub("~", text)


def redact_value(value: Any) -> Any:  # noqa: ANN401 - free-form JSON (tool args, outcome)
    """`redact` on every string of a JSON-like value, keys included. What a key such as
    `password` holds goes whole, since nothing in the value itself would give it away."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {
            redact_value(key): REDACTED
            if item is not None and _SECRET_NAME.search(str(key))
            else redact_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact_value(item) for item in value]
    return value

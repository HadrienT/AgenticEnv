from __future__ import annotations

import time
from typing import Any

import jwt
import pytest
from corelib.access_auth import AccessPolicy, CloudflareAccessAuth
from corelib.errors import ConfigError
from cryptography.hazmat.primitives.asymmetric import rsa

_AUD = "ab" * 32
_ENV = {
    "AGX_ACCESS_TEAM_DOMAIN": "team.cloudflareaccess.com",
    "AGX_ACCESS_AUD": _AUD,
    "AGX_ACCESS_EMAILS": "Owner@Example.com",
}
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _token(key: Any = _KEY, algorithm: str = "RS256", **overrides: Any) -> str:
    now = int(time.time())
    claims = {
        "iss": "https://team.cloudflareaccess.com",
        "aud": [_AUD],
        "email": "owner@example.com",
        "iat": now,
        "exp": now + 900,
        **overrides,
    }
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, key, algorithm=algorithm)


async def _call(*tokens: str, lookup: Any = None, scope_type: str = "http") -> tuple[Any, bool]:
    reached = False
    sent: list[dict[str, Any]] = []

    async def app(_scope: Any, _receive: Any, send: Any) -> None:
        nonlocal reached
        reached = True
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    auth = CloudflareAccessAuth(
        app, AccessPolicy.from_env(_ENV), lookup or (lambda _token: _KEY.public_key())
    )
    headers = [(b"cf-access-jwt-assertion", t.encode()) for t in tokens]
    await auth({"type": scope_type, "headers": headers}, None, send)
    return sent[0].get("status"), reached


async def test_the_allowed_user_reaches_the_app() -> None:
    assert await _call(_token()) == (200, True)


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(_token(email="someone@example.com"), id="another user"),
        pytest.param(_token(email=None, common_name="x.access"), id="service token"),
        pytest.param(_token(aud=["cd" * 32]), id="another Access application"),
        pytest.param(_token(iss="https://evil.cloudflareaccess.com"), id="another team"),
        pytest.param(_token(exp=int(time.time()) - 3600), id="expired"),
        pytest.param(_token(exp=None), id="no expiry"),
        pytest.param(_token(key=_OTHER_KEY), id="another key"),
        pytest.param(_token(key="s" * 32, algorithm="HS256"), id="another algorithm"),
        pytest.param(_token(key=None, algorithm="none"), id="unsigned"),
        pytest.param("not-a-token", id="garbage"),
    ],
)
async def test_any_other_token_never_reaches_the_app(token: str) -> None:
    assert await _call(token) == (401, False)


async def test_no_token_or_two_never_reach_the_app() -> None:
    assert await _call() == (401, False)
    assert await _call(_token(), _token()) == (401, False)


async def test_unreachable_keys_refuse_the_request() -> None:
    def down(_token: str) -> Any:
        raise jwt.PyJWKClientConnectionError("timeout")

    assert await _call(_token(), lookup=down) == (503, False)


async def test_a_websocket_never_reaches_the_app() -> None:
    assert await _call(_token(), scope_type="websocket") == (None, False)


@pytest.mark.parametrize("name", list(_ENV))
@pytest.mark.parametrize("value", [None, "", "https://x"])
def test_an_incomplete_policy_stops_the_server(name: str, value: str | None) -> None:
    env = {k: v for k, v in _ENV.items() if k != name}
    if value is not None:
        env[name] = value
    with pytest.raises(ConfigError, match=name):
        AccessPolicy.from_env(env)

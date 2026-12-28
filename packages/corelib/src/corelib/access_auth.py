"""Authentication of an MCP server published through a Cloudflare tunnel.

Cloudflare Access signs the user in (its Managed OAuth is what Claude's connectors
speak) and adds a signed `Cf-Access-Jwt-Assertion` header to every request it lets
through. The header is checked here again: the port is also reachable from the
Docker bridges, and an Access application removed or loosened by mistake in the
dashboard must not open the server.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import jwt

from corelib.errors import ConfigError
from corelib.logging import get_logger

logger = get_logger(__name__)

Scope = dict[str, Any]
KeyLookup = Callable[[str], Any]

_HEADER = b"cf-access-jwt-assertion"
_TEAM_DOMAIN_RE = re.compile(r"[a-z0-9-]+\.cloudflareaccess\.com")
_AUDIENCE_RE = re.compile(r"[0-9a-f]{64}")
# Cloudflare refuses urllib's default User-Agent on some zones (error 1010).
_USER_AGENT = "agenticenv-mcp"


@dataclass(frozen=True)
class AccessPolicy:
    """Which Access application the tokens must come from, and who may use them."""

    team_domain: str
    audience: str
    emails: frozenset[str]

    @property
    def issuer(self) -> str:
        return f"https://{self.team_domain}"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> AccessPolicy:
        """Reads `AGX_ACCESS_*`. Anything missing or malformed stops the server: it
        never starts with a policy that lets more people in than intended."""
        values = os.environ if env is None else env
        team_domain = values.get("AGX_ACCESS_TEAM_DOMAIN", "").strip().lower()
        audience = values.get("AGX_ACCESS_AUD", "").strip()
        emails = frozenset(
            e.strip().casefold()
            for e in values.get("AGX_ACCESS_EMAILS", "").split(",")
            if e.strip()
        )
        invalid = [
            name
            for name, ok in (
                ("AGX_ACCESS_TEAM_DOMAIN", _TEAM_DOMAIN_RE.fullmatch(team_domain)),
                ("AGX_ACCESS_AUD", _AUDIENCE_RE.fullmatch(audience)),
                ("AGX_ACCESS_EMAILS", emails and all("@" in e for e in emails)),
            )
            if not ok
        ]
        if invalid:
            raise ConfigError(
                f"missing or malformed Cloudflare Access settings: {', '.join(invalid)}",
                details={"fields": invalid},
            )
        return cls(team_domain=team_domain, audience=audience, emails=emails)


def _jwks_lookup(policy: AccessPolicy) -> KeyLookup:
    client = jwt.PyJWKClient(
        f"{policy.issuer}/cdn-cgi/access/certs",
        lifespan=3600,
        timeout=5,
        headers={"User-Agent": _USER_AGENT},
    )
    return lambda token: client.get_signing_key_from_jwt(token).key


class CloudflareAccessAuth:
    """ASGI middleware: no valid Access token of an allowed user, no MCP."""

    def __init__(self, app: Any, policy: AccessPolicy, key_lookup: KeyLookup | None = None) -> None:
        self._app = app
        self._policy = policy
        self._key_lookup = key_lookup or _jwks_lookup(policy)

    def _verify(self, token: str) -> None:
        claims = jwt.decode(
            token,
            self._key_lookup(token),
            algorithms=["RS256"],
            audience=self._policy.audience,
            issuer=self._policy.issuer,
            leeway=30,
            options={"require": ["exp", "iat", "iss", "aud"]},
        )
        # A service token has no email: only a signed-in person gets in.
        email = claims.get("email")
        if not isinstance(email, str) or email.casefold() not in self._policy.emails:
            raise jwt.InvalidTokenError("the token's user is not allowed")

    async def _refusal(self, scope: Scope) -> tuple[int, bytes] | None:
        tokens = [value for name, value in scope["headers"] if name == _HEADER]
        if len(tokens) != 1:
            return 401, b"missing Cloudflare Access token\n"
        try:
            # In a thread: the first call, and one an hour, fetches Cloudflare's keys.
            await asyncio.to_thread(self._verify, tokens[0].decode("latin-1"))
        except jwt.PyJWKClientConnectionError as exc:
            logger.error("cannot fetch the Cloudflare Access keys", extra={"error": str(exc)})
            return 503, b"cannot check the Cloudflare Access token\n"
        except jwt.PyJWTError as exc:
            logger.warning("request refused", extra={"reason": str(exc)})
            return 401, b"invalid Cloudflare Access token\n"
        return None

    async def __call__(self, scope: Scope, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        if scope["type"] != "http":  # a websocket: MCP has none
            await send({"type": "websocket.close", "code": 1008})
            return
        refusal = await self._refusal(scope)
        if refusal is None:
            await self._app(scope, receive, send)
            return
        status, body = refusal
        headers = [(b"content-type", b"text/plain")]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

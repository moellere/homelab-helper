"""Checking a token an OpenID Connect provider signed.

Shared by the two places that accept one: the hosted MCP server (a bearer
access token, ``mcp_server/http.py``) and the web pages' sign-in (the id token
that comes back from the code exchange, ``web_auth.py``). It lives outside
``mcp_server`` so the web process can check a token without loading the tools.

A token is accepted only when the configured issuer signed it (RS256 or ES256,
keys from the issuer's published set), it is addressed to us, it has not
expired, and it names one of the allowed groups.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Protocol

import httpx
import jwt

if TYPE_CHECKING:
    from collections.abc import Callable

ALGORITHMS = ("RS256", "ES256")


class OidcError(RuntimeError):
    """The provider's published configuration could not be used."""


class TokenRules(Protocol):
    @property
    def issuer(self) -> str: ...
    @property
    def audience(self) -> str: ...
    @property
    def groups(self) -> frozenset[str]: ...
    @property
    def groups_claim(self) -> str: ...
    @property
    def jwks_url(self) -> str | None: ...


def _discover_jwks_url(issuer: str) -> str:
    url = issuer.rstrip("/") + "/.well-known/openid-configuration"
    found = httpx.get(url, timeout=10.0).raise_for_status().json().get("jwks_uri")
    if not isinstance(found, str) or not found:
        raise OidcError(f"{url} names no jwks_uri")
    return found


class TokenChecker:
    """Accepts a token only when the issuer signed it for us and it names an allowed group."""

    def __init__(self, cfg: TokenRules, *, key_for: Callable[[str], Any] | None = None) -> None:
        self._cfg = cfg
        self._key_for = key_for
        self._jwks: jwt.PyJWKClient | None = None

    def _signing_key(self, token: str) -> Any:
        if self._key_for is not None:
            return self._key_for(token)
        if self._jwks is None:
            self._jwks = jwt.PyJWKClient(self._cfg.jwks_url or _discover_jwks_url(self._cfg.issuer))
        return self._jwks.get_signing_key_from_jwt(token).key

    def _claims(self, token: str) -> dict[str, Any] | None:
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                self._signing_key(token),
                algorithms=list(ALGORITHMS),
                audience=self._cfg.audience,
                issuer=self._cfg.issuer,
                options={"require": ["exp", "iss", "aud"]},
            )
        except (jwt.PyJWTError, httpx.HTTPError, OidcError):
            return None
        held = claims.get(self._cfg.groups_claim)
        if not isinstance(held, list) or not self._cfg.groups.intersection(map(str, held)):
            return None
        return claims

    async def claims(self, token: str) -> dict[str, Any] | None:
        """The verified claims, or ``None`` for any token we would not accept."""
        return await asyncio.to_thread(self._claims, token)


__all__ = ["ALGORITHMS", "OidcError", "TokenChecker", "TokenRules"]

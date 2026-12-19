"""The MCP server over Streamable HTTP, for hosted clients (``helper mcp serve --http``).

A hosted client (the Claude apps, for one) connects from its vendor's servers,
so it needs a public HTTPS URL and OAuth. This process is an OAuth *resource
server* only: it runs no authorization server and stores no password. It
checks that each request carries a JWT your identity provider signed, for this
audience, belonging to someone in an allowed group, and serves the RFC 9728
metadata that tells a client where to sign in.

Settings (all ``HOMELAB_HELPER_MCP_OAUTH_*``): ``ISSUER`` and ``AUDIENCE`` must
equal the token's ``iss`` and ``aud``; ``RESOURCE`` is the public URL of
``/mcp``; ``GROUPS`` is the comma-separated allowlist, and a token in none of
them is refused. ``JWKS_URL`` is read from the issuer's OpenID configuration
unless set; ``GROUPS_CLAIM`` defaults to ``groups``.

Two rules keep the remote surface narrower than the local one. Without OAuth
configured the server binds to loopback only. And the tools that *run*
something (``REMOTE_HIDDEN_TOOLS``) are not offered unless the operator passes
``--allow-execute``: a remote agent drafts a proposal, and the approval
listener asks the phone and runs it where the credentials live.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl

from homelab_helper.oidc import TokenChecker

if TYPE_CHECKING:
    from collections.abc import Callable

    from mcp.server.mcpserver import MCPServer
    from starlette.applications import Starlette

PREFIX = "HOMELAB_HELPER_MCP_OAUTH_"
LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
REMOTE_HIDDEN_TOOLS = ("execute_proposal", "execute_maintenance_run")
DEFAULT_SCOPES = ("openid", "profile")


class McpHttpConfigError(RuntimeError):
    """The HTTP server was asked for something its configuration does not allow."""


@dataclass(frozen=True)
class OAuthConfig:
    issuer: str
    audience: str
    resource: str
    groups: frozenset[str]
    groups_claim: str = "groups"
    jwks_url: str | None = None
    scopes: tuple[str, ...] = DEFAULT_SCOPES
    """Advertised in the resource metadata, so a client asks for the scope that carries the groups."""

    @classmethod
    def from_env(cls) -> OAuthConfig | None:
        """``None`` when no OAuth setting is present; an error when only some are."""

        def get(name: str) -> str:
            return (os.environ.get(PREFIX + name) or "").strip()

        issuer, audience, resource = get("ISSUER"), get("AUDIENCE"), get("RESOURCE")
        groups = frozenset(g.strip() for g in get("GROUPS").split(",") if g.strip())
        if not (issuer or audience or resource or groups):
            return None
        missing = [
            PREFIX + name
            for name, value in (
                ("ISSUER", issuer),
                ("AUDIENCE", audience),
                ("RESOURCE", resource),
                ("GROUPS", groups),
            )
            if not value
        ]
        if missing:
            raise McpHttpConfigError(f"OAuth is partly configured; also set {', '.join(missing)}")
        return cls(
            issuer=issuer,
            audience=audience,
            resource=resource,
            groups=groups,
            groups_claim=get("GROUPS_CLAIM") or "groups",
            jwks_url=get("JWKS_URL") or None,
            scopes=tuple(get("SCOPES").split()) or DEFAULT_SCOPES,
        )


class JwtVerifier(TokenChecker):
    """The token check, in the shape the MCP SDK asks a resource server for."""

    def __init__(self, cfg: OAuthConfig, *, key_for: Callable[[str], Any] | None = None) -> None:
        super().__init__(cfg, key_for=key_for)
        self._scopes = cfg.scopes

    async def verify_token(self, token: str) -> AccessToken | None:
        claims = await self.claims(token)
        if claims is None:
            return None
        return AccessToken(
            token=token,
            client_id=str(claims.get("azp") or claims.get("client_id") or self._cfg.audience),
            # The gate is the groups claim, already checked. Not every provider puts
            # `scope` in the token, so the advertised scopes count as held with it.
            scopes=sorted({*str(claims.get("scope") or "").split(), *self._scopes}),
            expires_at=int(claims["exp"]),
            subject=str(claims.get("sub") or "") or None,
        )


def hide_remote_tools(server: MCPServer) -> list[str]:
    """Drop the tools that run something. Returns the names removed."""
    removed = []
    for name in REMOTE_HIDDEN_TOOLS:
        try:
            server.remove_tool(name)
        except Exception:  # already absent is fine
            continue
        removed.append(name)
    return removed


def build_http_app(
    server: MCPServer,
    *,
    host: str = "127.0.0.1",
    oauth: OAuthConfig | None = None,
    verifier: JwtVerifier | None = None,
    allowed_hosts: list[str] | None = None,
) -> Starlette:
    """The ASGI app for ``/mcp``. Refuses a non-loopback bind without OAuth."""
    if oauth is None and host not in LOOPBACK:
        raise McpHttpConfigError(
            f"refusing to serve MCP on {host} without OAuth; set {PREFIX}ISSUER, "
            "AUDIENCE, RESOURCE and GROUPS, or bind to 127.0.0.1"
        )
    security = None
    if oauth is not None:
        server.settings.auth = AuthSettings(
            issuer_url=AnyHttpUrl(oauth.issuer),
            resource_server_url=AnyHttpUrl(oauth.resource),
            required_scopes=list(oauth.scopes),
        )
        # The SDK reads the verifier from the server when it builds the app.
        server._token_verifier = verifier or JwtVerifier(oauth)
        public = urlsplit(oauth.resource).netloc
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[public, *(allowed_hosts or [])],
            allowed_origins=[],
        )
    return server.streamable_http_app(
        stateless_http=True, json_response=True, transport_security=security, host=host
    )


def serve_http(
    server: MCPServer,
    *,
    host: str,
    port: int,
    allow_execute: bool = False,
    allowed_hosts: list[str] | None = None,
) -> None:
    """Run the HTTP server under uvicorn (blocking)."""
    import uvicorn  # noqa: PLC0415 - the server stack only loads when serving

    if not allow_execute:
        hide_remote_tools(server)
    app = build_http_app(
        server, host=host, oauth=OAuthConfig.from_env(), allowed_hosts=allowed_hosts
    )
    uvicorn.run(app, host=host, port=port, log_level="info")


__all__ = [
    "REMOTE_HIDDEN_TOOLS",
    "JwtVerifier",
    "McpHttpConfigError",
    "OAuthConfig",
    "build_http_app",
    "hide_remote_tools",
    "serve_http",
]

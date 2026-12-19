"""``helper mcp serve --http``: OAuth resource server, loopback rule, hidden tools."""

from __future__ import annotations

import contextlib
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from typer.testing import CliRunner

from homelab_helper.cli.main import app as cli
from homelab_helper.cli.main import click_app
from homelab_helper.mcp_server import server
from homelab_helper.mcp_server.http import (
    REMOTE_HIDDEN_TOOLS,
    JwtVerifier,
    McpHttpConfigError,
    OAuthConfig,
    build_http_app,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
CFG = OAuthConfig(
    issuer="https://id.example.com/o/helper/",
    audience="helper",
    resource="https://helper.example.com/mcp",
    groups=frozenset({"lab-operators"}),
)
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}


def _token(key: Any = KEY, **claims: Any) -> str:
    body = {
        "iss": CFG.issuer,
        "aud": CFG.audience,
        "exp": int(time.time()) + 600,
        "sub": "someone",
        "groups": ["lab-operators"],
        **claims,
    }
    return jwt.encode({k: v for k, v in body.items() if v is not None}, key, algorithm="RS256")


@pytest.fixture
def restore_server() -> Iterator[None]:
    """``build_http_app`` sets auth on the shared server object; put it back."""
    yield
    server.settings.auth = None
    server._token_verifier = None


@contextlib.asynccontextmanager
async def _client(host: str = "0.0.0.0") -> AsyncIterator[httpx.AsyncClient]:
    verifier = JwtVerifier(CFG, key_for=lambda _t: KEY.public_key())
    app = build_http_app(server, host=host, oauth=CFG, verifier=verifier)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://helper.example.com"
        ) as client,
    ):
        yield client


async def _init(client: httpx.AsyncClient, token: str | None, **headers: str) -> httpx.Response:
    auth = {"Authorization": f"Bearer {token}"} if token else {}
    return await client.post("/mcp", json=INIT, headers={**HEADERS, **auth, **headers})


async def test_unsigned_request_is_told_where_to_sign_in(restore_server: None) -> None:
    async with _client() as c:
        refused = await _init(c, None)
        assert refused.status_code == 401
        assert "resource_metadata=" in refused.headers["www-authenticate"]
        meta = (await c.get("/.well-known/oauth-protected-resource/mcp")).json()
        assert meta["resource"] == CFG.resource
        assert meta["authorization_servers"] == [CFG.issuer]
        # A client asks for what is listed here; with nothing listed it gets a
        # token without groups and can never get in.
        assert meta["scopes_supported"] == ["openid", "profile"]


async def test_only_a_token_for_us_from_an_allowed_group_gets_in(restore_server: None) -> None:
    async with _client() as c:
        assert (await _init(c, _token())).status_code == 200
        for bad in (
            _token(groups=["family"]),
            _token(groups=None),
            _token(aud="another-app"),
            _token(iss="https://evil.example/"),
            _token(exp=int(time.time()) - 60),
            _token(key=OTHER_KEY),
            "not-a-jwt",
        ):
            assert (await _init(c, bad)).status_code == 401
        unsigned = jwt.encode({"iss": CFG.issuer, "aud": CFG.audience}, "", algorithm="none")
        assert (await _init(c, unsigned)).status_code == 401


async def test_foreign_host_header_is_refused(restore_server: None) -> None:
    async with _client() as c:
        assert (await _init(c, _token(), Host="evil.example")).status_code == 421


def test_refuses_to_leave_loopback_without_oauth() -> None:
    with pytest.raises(McpHttpConfigError, match="without OAuth"):
        build_http_app(server, host="0.0.0.0", oauth=None)


def test_oauth_config_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ISSUER", "AUDIENCE", "RESOURCE", "GROUPS", "GROUPS_CLAIM", "JWKS_URL"):
        monkeypatch.delenv(f"HOMELAB_HELPER_MCP_OAUTH_{name}", raising=False)
    assert OAuthConfig.from_env() is None
    monkeypatch.setenv("HOMELAB_HELPER_MCP_OAUTH_ISSUER", CFG.issuer)
    with pytest.raises(McpHttpConfigError, match="GROUPS"):
        OAuthConfig.from_env()
    monkeypatch.setenv("HOMELAB_HELPER_MCP_OAUTH_AUDIENCE", "helper")
    monkeypatch.setenv("HOMELAB_HELPER_MCP_OAUTH_RESOURCE", CFG.resource)
    monkeypatch.setenv("HOMELAB_HELPER_MCP_OAUTH_GROUPS", "lab-operators, admins")
    cfg = OAuthConfig.from_env()
    assert cfg is not None
    assert cfg.groups == {"lab-operators", "admins"}


def test_cli_refuses_a_public_bind_without_oauth(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ISSUER", "AUDIENCE", "RESOURCE", "GROUPS"):
        monkeypatch.delenv(f"HOMELAB_HELPER_MCP_OAUTH_{name}", raising=False)
    code = (
        "import sys; from typer.testing import CliRunner; from homelab_helper.cli.main import app; "
        "r = CliRunner().invoke(app, ['mcp', 'serve', '--http', '--host', '0.0.0.0']); "
        "sys.exit(0 if r.exit_code == 2 and 'without OAuth' in r.stdout else 1)"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_remote_profile_hides_the_tools_that_run_something() -> None:
    # In a subprocess: removing a tool mutates the shared server object.
    code = (
        "import asyncio; from homelab_helper.mcp_server import server; "
        "from homelab_helper.mcp_server.http import hide_remote_tools, REMOTE_HIDDEN_TOOLS; "
        "assert sorted(hide_remote_tools(server)) == sorted(REMOTE_HIDDEN_TOOLS); "
        "names = {t.name for t in asyncio.run(server.list_tools())}; "
        "assert not names & set(REMOTE_HIDDEN_TOOLS), names; "
        "assert {'list_findings', 'propose_action', 'pending_actions'} <= names"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
    assert set(REMOTE_HIDDEN_TOOLS) == {"execute_proposal", "execute_maintenance_run"}


def test_cli_serve_declares_the_http_options() -> None:
    serve = click_app.commands["mcp"].commands["serve"]  # type: ignore[attr-defined]
    assert {"http", "host", "port", "allow_execute", "allowed_host"} <= {
        p.name for p in serve.params
    }
    assert CliRunner().invoke(cli, ["mcp", "serve", "--help"]).exit_code == 0

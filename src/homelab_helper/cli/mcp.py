"""`helper mcp ...` — run the harness's MCP server (Phase 4).

``serve`` blocks on stdio and is what an MCP client launches; ``tools`` prints
the tool roster for a quick smoke check without a client.
"""

from __future__ import annotations

import asyncio

import typer
from rich.console import Console
from rich.table import Table

mcp_app = typer.Typer(
    name="mcp",
    help="Model Context Protocol server for Claude Desktop / Claude Code / Cursor.",
    no_args_is_help=True,
)

console = Console()


@mcp_app.command(name="serve")
def mcp_serve(
    http: bool = typer.Option(
        False, "--http", help="Serve Streamable HTTP at /mcp instead of stdio (hosted clients)."
    ),
    host: str = typer.Option("127.0.0.1", "--host", help="Bind address (with --http)."),
    port: int = typer.Option(8720, "--port", help="TCP port (with --http)."),
    allow_execute: bool = typer.Option(
        False,
        "--allow-execute",
        help="With --http, also offer the tools that run a proposal or a maintenance run.",
    ),
    allowed_host: list[str] = typer.Option(
        [], "--allowed-host", help="Extra Host header to accept (with --http and OAuth)."
    ),
) -> None:
    """Serve the harness's MCP tools: over stdio (a client launches it), or over HTTP.

    ``--http`` is for hosted clients. It binds to loopback unless OAuth is
    configured (``HOMELAB_HELPER_MCP_OAUTH_*``), and it leaves out the tools
    that run something unless ``--allow-execute`` is given.
    """
    # Imported here: the server builds itself and loads .env at import, which
    # no other command should pay for.
    from homelab_helper.mcp_server import main, server  # noqa: PLC0415

    if not http:
        main()
        return
    from homelab_helper.mcp_server.http import McpHttpConfigError, serve_http  # noqa: PLC0415

    try:
        serve_http(
            server, host=host, port=port, allow_execute=allow_execute, allowed_hosts=allowed_host
        )
    except McpHttpConfigError as exc:
        console.print(f"[red]config error:[/red] {exc}")
        raise typer.Exit(code=2) from exc


@mcp_app.command(name="tools")
def mcp_tools() -> None:
    """List the MCP tools this server exposes (smoke check, no client needed)."""
    from homelab_helper.mcp_server import server  # noqa: PLC0415

    tools = asyncio.run(server.list_tools())
    table = Table(title=f"{len(tools)} MCP tool(s)")
    table.add_column("tool", no_wrap=True)
    table.add_column("description", overflow="fold")
    for t in sorted(tools, key=lambda t: t.name):
        table.add_row(t.name, (t.description or "").split("\n")[0])
    console.print(table)


__all__ = ["mcp_app"]

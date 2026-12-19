"""``helper`` Typer app — entry point for the CLI.

Currently wired:

- ``helper version``
- ``helper db init|status|reset|migrate``
- ``helper discover host|show``
- ``helper findings list|show|ack|resolve|suppress``
- ``helper host show``
- ``helper audit``
- ``helper assert list|show|run``
- ``helper probes ...``

The remaining Phase 1 verbs (``netbox bootstrap``, ``discover network``,
``config``) land as those subsystems come online.
"""

from __future__ import annotations

import typer
from rich.console import Console
from typer.main import get_command

from homelab_helper import __version__
from homelab_helper.cli.approvals import approvals_app
from homelab_helper.cli.assertion import assert_app
from homelab_helper.cli.audit import audit_app
from homelab_helper.cli.bottlenecks import bottlenecks_app
from homelab_helper.cli.chat import chat_app, onboard_app
from homelab_helper.cli.config import config_app
from homelab_helper.cli.daemon import daemon_app
from homelab_helper.cli.db import db_app
from homelab_helper.cli.diagram import diagram_app
from homelab_helper.cli.diff import diff_app
from homelab_helper.cli.digest import digest_app
from homelab_helper.cli.discover import discover_app
from homelab_helper.cli.execute import exec_app
from homelab_helper.cli.findings import findings_app
from homelab_helper.cli.host import host_app
from homelab_helper.cli.maintenance import maintenance_app
from homelab_helper.cli.mcp import mcp_app
from homelab_helper.cli.netbox import netbox_app
from homelab_helper.cli.part import part_app
from homelab_helper.cli.plan import plan_app
from homelab_helper.cli.probes import probes_app
from homelab_helper.cli.schedule import schedule_app
from homelab_helper.cli.service import service_app
from homelab_helper.cli.skills import skills_app
from homelab_helper.cli.status import status_app
from homelab_helper.cli.trust import trust_app
from homelab_helper.cli.usage import usage_app
from homelab_helper.cli.view import view_app
from homelab_helper.cli.window import window_app
from homelab_helper.config import load_env

app = typer.Typer(name="helper", no_args_is_help=True)
app.add_typer(db_app)
app.add_typer(digest_app)
app.add_typer(discover_app)
app.add_typer(findings_app)
app.add_typer(host_app)
app.add_typer(audit_app, name="audit")
app.add_typer(assert_app)
app.add_typer(netbox_app)
app.add_typer(probes_app)
app.add_typer(config_app, name="config")
app.add_typer(view_app)
app.add_typer(diff_app)
app.add_typer(mcp_app)
app.add_typer(chat_app)
app.add_typer(onboard_app)
app.add_typer(skills_app)
app.add_typer(plan_app)
app.add_typer(bottlenecks_app)
app.add_typer(trust_app)
app.add_typer(exec_app)
app.add_typer(approvals_app)
app.add_typer(daemon_app)
app.add_typer(usage_app)
app.add_typer(window_app)
app.add_typer(maintenance_app)
app.add_typer(part_app)
app.add_typer(schedule_app)
app.add_typer(service_app)
app.add_typer(status_app)
app.add_typer(diagram_app)

console = Console()


@app.callback()
def _root() -> None:
    """homelab-helper - inventory, audit, and (eventually) recommendations."""
    load_env()


@app.command(name="version")
def version_cmd() -> None:
    """Print the installed homelab-helper version."""
    console.print(f"homelab-helper [bold cyan]{__version__}[/bold cyan]")


@app.command(name="serve")
def serve_cmd(
    host: str = typer.Option("127.0.0.1", "--host", help="Bind address."),
    port: int = typer.Option(8710, "--port", help="TCP port."),
    approvals: bool = typer.Option(
        False,
        "--approvals",
        help="Let a signed-in person approve or deny a waiting action from the page.",
    ),
    chat: bool = typer.Option(
        False, "--chat", help="Add a page for asking about the lab (uses the configured LLM)."
    ),
) -> None:
    """Serve the web pages, plus GET /status and /healthz (blocking)."""
    from homelab_helper.status_api import build_app  # noqa: PLC0415 - FastAPI only when serving
    from homelab_helper.web_auth import WebAuthConfigError  # noqa: PLC0415

    try:
        web = build_app(ui=True, approvals=approvals, chat=chat)
    except WebAuthConfigError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc
    import uvicorn  # noqa: PLC0415

    console.print(f"serving pages on http://{host}:{port}/")
    uvicorn.run(web, host=host, port=port, log_level="info")


if __name__ == "__main__":  # pragma: no cover
    app()


# The click view of the app, for the generated CLI reference (mkdocs-click).
click_app = get_command(app)

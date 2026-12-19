from pathlib import Path
from typing import Annotated

import typer

from voiceqa import __version__

app = typer.Typer(name="voiceqa", no_args_is_help=True, add_completion=False)


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"voiceqa {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_print_version, is_eager=True, help="Show the version and exit."
        ),
    ] = False,
) -> None:
    """Test any web app by voice: screen, API and database must agree."""


@app.command()
def doctor(
    as_json: Annotated[bool, typer.Option("--json", help="Print the results as JSON.")] = False,
) -> None:
    """Check the environment voiceqa needs."""
    import json
    from dataclasses import asdict

    from voiceqa.doctor import format_table, run_checks

    checks = run_checks()
    failed = any(c.status == "fail" for c in checks)
    if as_json:
        typer.echo(json.dumps({"ok": not failed, "checks": [asdict(c) for c in checks]}, indent=2))
    else:
        typer.echo(format_table(checks))
    if failed:
        raise typer.Exit(1)


@app.command("init")
def init_project(
    path: Annotated[Path, typer.Argument(help="Project folder.")] = Path(),
    yes: Annotated[bool, typer.Option("--yes", help="Replace files that already exist.")] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show the plan and write nothing.")
    ] = False,
) -> None:
    """Detect the project's setup and write its voiceqa files."""
    from voiceqa import init

    try:
        report = init.run(path, yes=yes, dry_run=dry_run)
    except NotADirectoryError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from None
    typer.echo(init.render(report))


@app.command()
def mcp() -> None:
    """Run the MCP server over stdio."""
    from voiceqa.mcp_server import run

    run()

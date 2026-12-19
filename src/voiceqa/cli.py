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
def doctor() -> None:
    """Check the environment voiceqa needs."""
    typer.echo("doctor: not implemented yet")


@app.command()
def mcp() -> None:
    """Run the MCP server over stdio."""
    from voiceqa.mcp_server import run

    run()

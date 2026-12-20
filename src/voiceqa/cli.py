from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

import typer

from voiceqa import __version__

if TYPE_CHECKING:
    from voiceqa.store import RunStore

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
    mcp: Annotated[
        bool,
        typer.Option("--mcp", help="Also add the server to .mcp.json (without the plugin)."),
    ] = False,
) -> None:
    """Detect the project's setup and write its voiceqa files."""
    from voiceqa import init

    try:
        report = init.run(path, yes=yes, dry_run=dry_run, mcp=mcp)
    except NotADirectoryError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from None
    typer.echo(init.render(report))


@app.command()
def mcp() -> None:
    """Run the MCP server over stdio."""
    from voiceqa.mcp_server import run

    run()


runs_app = typer.Typer(help="List, show and prune recorded runs.", no_args_is_help=True)
app.add_typer(runs_app, name="runs")
ProjectOption = Annotated[Path, typer.Option("--project", "-C", help="Project folder.")]


def _run_store(project: Path) -> "RunStore":
    from voiceqa.store import RunStore, StoreError

    try:
        return RunStore(project)
    except StoreError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from None


@runs_app.command("list")
def runs_list(
    project: ProjectOption = Path(),
    as_json: Annotated[bool, typer.Option("--json", help="Print the runs as JSON.")] = False,
) -> None:
    """List runs, newest first."""
    import json
    from dataclasses import asdict

    runs = _run_store(project).list()
    if as_json:
        typer.echo(json.dumps([asdict(r) | {"path": str(r.path)} for r in runs], indent=2))
        return
    if not runs:
        typer.echo("No runs yet.")
        return
    for r in runs:
        size = f"{r.size_bytes / 1024**2:.1f} MB"
        outcome = r.outcome or "unfinished"
        typer.echo(f"{r.id}  {outcome:<11}  {r.environment:<10}  {size:>9}  {r.goal}")


@runs_app.command("show")
def runs_show(
    run_id: Annotated[str, typer.Argument(help="Run id from `voiceqa runs list`.")],
    project: ProjectOption = Path(),
) -> None:
    """Print a run's report, where its folder is and its HTML page."""
    from voiceqa.viewer import PAGE

    info = _run_store(project).get(run_id)
    if info is None:
        typer.echo(f"No run {run_id}.", err=True)
        raise typer.Exit(1)
    report = info.path / "report.md"
    shown = report if report.is_file() else info.path / "run.json"
    typer.echo(shown.read_text("utf-8"))
    typer.echo(f"Folder: {info.path}")
    if (info.path / PAGE).is_file():
        typer.echo(f"Page: {info.path / PAGE}")


@runs_app.command("prune")
def runs_prune(
    project: ProjectOption = Path(),
    keep: Annotated[int, typer.Option(min=1, help="Runs to keep.")] = 30,
    max_gb: Annotated[float, typer.Option(min=0, help="Size to stay under, in GB.")] = 2.0,
) -> None:
    """Delete the oldest runs past --keep or --max-gb; the newest run always stays."""
    deleted = _run_store(project).prune(keep=keep, max_bytes=int(max_gb * 1024**3))
    typer.echo(f"Deleted {len(deleted)} runs." + "".join(f"\n  {i}" for i in deleted))


@runs_app.command("reindex")
def runs_reindex(project: ProjectOption = Path()) -> None:
    """Rebuild the run index from the run folders."""
    typer.echo(f"Indexed {_run_store(project).reindex()} runs.")


e2e_app = typer.Typer(no_args_is_help=True, help="Run the project's end-to-end tests.")
app.add_typer(e2e_app, name="e2e")


@e2e_app.command("run")
def e2e_run(
    test: Annotated[
        str | None, typer.Option("--test", help="Run one test: a name, or a spec file path.")
    ] = None,
    project: ProjectOption = Path(),
    timeout: Annotated[float, typer.Option(help="Seconds before the run is stopped.")] = 1200,
    as_json: Annotated[bool, typer.Option("--json", help="Print the result as JSON.")] = False,
) -> None:
    """Run the profile's e2e command and report its tests."""
    import json
    from dataclasses import asdict

    from voiceqa import credentials, e2e

    try:
        config = e2e.profile_e2e(project)
        found = credentials.for_project(project)
    except (e2e.E2EError, credentials.CredentialsError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from None
    if found is not None and found.missing:
        status = {"needs_input": "credentials", "credentials": found.public()}
        typer.echo(json.dumps(status, indent=2) if as_json else found.render())
        typer.echo(found.fix(), err=True)
        raise typer.Exit(1)
    try:
        result = e2e.run(
            project,
            config,
            test=test,
            timeout=timeout,
            env=found.values if found else None,
            pythonpath=found.pythonpath if found else (),
        )
    except e2e.E2EError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from None
    typer.echo(json.dumps(asdict(result), indent=2) if as_json else e2e.render(result))
    if not result.ok:
        raise typer.Exit(1)


bug_app = typer.Typer(no_args_is_help=True, help="File bug reports.")
app.add_typer(bug_app, name="bug")


@bug_app.command("file")
def bug_file(
    report: Annotated[Path, typer.Argument(help="A report voiceqa wrote under .voiceqa/bugs/.")],
    sink: Annotated[str, typer.Option("--sink", help="github or command.")] = "github",
    yes: Annotated[bool, typer.Option("--yes", help="Post it, not just plan.")] = False,
    project: ProjectOption = Path(),
) -> None:
    """File a bug report to GitHub Issues or the profile's command."""
    import shlex

    from voiceqa.bugs import BugError, file_report
    from voiceqa.profile import Bugs, ProfileError, load

    if sink not in ("github", "command"):
        raise typer.BadParameter("use github or command", param_hint="--sink")
    target: Literal["github", "command"] = "github" if sink == "github" else "command"
    profile_path = project / ".voiceqa" / "profile.toml"
    try:
        bugs = load(profile_path).bugs if profile_path.exists() else Bugs()
        result = file_report(target, report, project, bugs, confirmed=yes)
    except (BugError, ProfileError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    command = shlex.join(result.argv or [])
    if not result.done:
        typer.echo(f"Would run: {command}\nRun again with --yes to post it.")
        return
    typer.echo(result.output or f"Posted with: {command}")


known_app = typer.Typer(no_args_is_help=True, help="Known answers: sign off checked values.")
app.add_typer(known_app, name="known")


@known_app.command("sign")
def known_sign(
    snapshot: Annotated[Path, typer.Argument(help="A case in .voiceqa/known-answers/snapshots/.")],
    by: Annotated[str, typer.Option("--by", help="Who checked the values and signs them off.")],
) -> None:
    """Sign off a snapshot: it becomes a known answer with your name and today's date."""
    from voiceqa.checks.known import KnownAnswerError, sign

    try:
        target = sign(snapshot, by)
    except KnownAnswerError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    typer.echo(f"Signed: {target}")

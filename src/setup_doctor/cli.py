"""Command-line interface for setup-doctor."""

from pathlib import Path
from typing import Optional

import typer

from setup_doctor.extract import extract_commands_with_fallback
from setup_doctor.runner import (
    DockerExecutionError,
    DockerUnavailableError,
    ImagePullError,
    RepositoryError,
    StepResult,
    is_long_running_command,
    run_commands,
)

app = typer.Typer(help="Find setup commands in a Markdown README.")
_NO_COMMANDS_MESSAGE = (
    "No setup commands found. Nothing to test. "
    "Add an Installation section with code blocks."
)


@app.callback()
def main() -> None:
    """Find setup commands in a Markdown README."""


@app.command()
def extract(path: Path) -> None:
    """Print setup commands found in PATH."""
    if not path.is_file():
        raise typer.BadParameter(f"File does not exist: {path}", param_hint="path")

    commands, found_outside_section = extract_commands_with_fallback(
        path.read_text(encoding="utf-8")
    )
    if found_outside_section:
        typer.echo(
            "Note: Shell commands were found outside an install section."
        )
    for command in commands:
        typer.echo(command)


def _print_summary(
    steps: list[StepResult], found_outside_section: bool = False
) -> None:
    passed = sum(step.status == "PASS" for step in steps)
    failed = sum(step.status == "FAIL" for step in steps)
    skipped = sum(step.status.startswith("SKIPPED") for step in steps)
    typer.echo(f"Summary: {passed} passed, {failed} failed, {skipped} skipped.")

    if failed:
        failed_step = next(
            index for index, step in enumerate(steps, start=1) if step.status == "FAIL"
        )
        typer.echo(f"Verdict: Setup breaks at step {failed_step}")
    elif found_outside_section:
        typer.echo(
            "Verdict: Commands were found outside an install section; "
            "this is not a setup pass."
        )
    else:
        typer.echo("Verdict: A newcomer could follow this README")


@app.command()
def run(
    path: Path,
    image: str = typer.Option("python:3.12-slim", "--image"),
    repo: Optional[str] = typer.Option(None, "--repo"),
    report: Optional[Path] = typer.Option(None, "--report"),
    run_servers: bool = typer.Option(False, "--run-servers"),
    yes: bool = typer.Option(False, "--yes", "-y"),
) -> None:
    """Run extracted setup commands in a disposable Docker container."""
    if not path.is_file():
        raise typer.BadParameter(f"File does not exist: {path}", param_hint="path")

    commands, found_outside_section = extract_commands_with_fallback(
        path.read_text(encoding="utf-8")
    )
    if not commands:
        typer.echo(_NO_COMMANDS_MESSAGE)
        if report is not None:
            try:
                report.write_text(
                    f"# setup-doctor run report\n\n{_NO_COMMANDS_MESSAGE}\n",
                    encoding="utf-8",
                )
            except OSError as exc:
                typer.echo(f"Could not write report: {exc}", err=True)
                raise typer.Exit(code=1) from exc
            typer.echo(f"Report written to {report}")
        raise typer.Exit(code=1)

    if found_outside_section:
        typer.echo(
            "Note: Shell commands were found outside an install section."
        )

    typer.echo("Commands to run:")
    for index, command in enumerate(commands, start=1):
        skip_note = (
            " [will be skipped: long-running]"
            if not run_servers and is_long_running_command(command)
            else ""
        )
        typer.echo(f"{index}. {command}{skip_note}")

    if not yes and not typer.confirm("Run these commands?"):
        typer.echo("Cancelled.")
        return

    try:
        steps = run_commands(
            commands,
            image=image,
            repo=repo,
            report_path=report,
            run_servers=run_servers,
            found_outside_section=found_outside_section,
        )
    except (DockerUnavailableError, ImagePullError, RepositoryError, DockerExecutionError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        typer.echo(f"Could not write report: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if report is not None:
        typer.echo(f"Report written to {report}")
    _print_summary(steps, found_outside_section=found_outside_section)
    if found_outside_section or any(step.status == "FAIL" for step in steps):
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()

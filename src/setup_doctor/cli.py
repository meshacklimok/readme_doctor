"""Command-line interface for setup-doctor."""

from pathlib import Path
from typing import Optional

import typer

from setup_doctor.extract import extract_commands
from setup_doctor.runner import (
    DockerExecutionError,
    DockerUnavailableError,
    ImagePullError,
    RepositoryError,
    run_commands,
)

app = typer.Typer(help="Find setup commands in a Markdown README.")


@app.callback()
def main() -> None:
    """Find setup commands in a Markdown README."""


@app.command()
def extract(path: Path) -> None:
    """Print setup commands found in PATH."""
    if not path.is_file():
        raise typer.BadParameter(f"File does not exist: {path}", param_hint="path")

    for command in extract_commands(path.read_text(encoding="utf-8")):
        typer.echo(command)


@app.command()
def run(
    path: Path,
    image: str = typer.Option("python:3.12-slim", "--image"),
    repo: Optional[str] = typer.Option(None, "--repo"),
    yes: bool = typer.Option(False, "--yes", "-y"),
) -> None:
    """Run extracted setup commands in a disposable Docker container."""
    if not path.is_file():
        raise typer.BadParameter(f"File does not exist: {path}", param_hint="path")

    commands = extract_commands(path.read_text(encoding="utf-8"))
    if not commands:
        typer.echo("No setup commands found.")
        return

    typer.echo("Commands to run:")
    for index, command in enumerate(commands, start=1):
        typer.echo(f"{index}. {command}")

    if not yes and not typer.confirm("Run these commands?"):
        typer.echo("Cancelled.")
        return

    try:
        succeeded = run_commands(commands, image=image, repo=repo)
    except (DockerUnavailableError, ImagePullError, RepositoryError, DockerExecutionError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    if not succeeded:
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()

"""Command-line interface for setup-doctor."""

import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Optional

import typer

from setup_doctor.extract import extract_commands_with_fallback
from setup_doctor.image import choose_image
from setup_doctor.runner import (
    DockerExecutionError,
    DockerUnavailableError,
    ImagePullError,
    RepositoryError,
    RunResult,
    StepResult,
    clean_docker_resources,
    plan_steps,
    run_commands,
    write_report,
)

app = typer.Typer(help="Find setup commands in a Markdown README.")
_NO_COMMANDS_MESSAGE = (
    "No setup commands found. Nothing to test. "
    "Add an Installation section with code blocks."
)


def _result_payload(
    image: str,
    steps: list[StepResult],
    found_outside_section: bool,
    run_completed: bool,
    no_commands: bool = False,
) -> dict[str, object]:
    failed = sum(step.status in {"FAIL", "timeout"} for step in steps)
    if no_commands:
        verdict = _NO_COMMANDS_MESSAGE
    elif any(step.status == "timeout" for step in steps):
        timeout_step = next(
            index
            for index, step in enumerate(steps, start=1)
            if step.status == "timeout"
        )
        verdict = f"Step {timeout_step} timed out"
    elif failed:
        failed_step = next(
            index
            for index, step in enumerate(steps, start=1)
            if step.status == "FAIL"
        )
        verdict = f"Setup breaks at step {failed_step}"
    elif (
        not run_completed
        or found_outside_section
        or not steps
        or any(step.status.startswith("Not run") for step in steps)
    ):
        verdict = "Run did not complete. No verdict."
    else:
        verdict = "A newcomer could follow this README"

    return {
        "image": image,
        "steps": [
            {
                "command": step.command,
                "status": step.status,
                "duration": step.elapsed,
                "exit_code": step.exit_code,
                "output_tail": "\n".join(step.output_tail.splitlines()[-15:]),
                "diagnosis": (
                    {
                        "title": step.diagnosis.title,
                        "explanation": step.diagnosis.explanation,
                        "fix": step.diagnosis.fix,
                    }
                    if step.diagnosis is not None
                    else None
                ),
            }
            for step in steps
        ],
        "summary": {
            "passed": sum(step.status == "PASS" for step in steps),
            "failed": failed,
            "skipped": sum(step.status.startswith("SKIPPED") for step in steps),
            "not_run": sum(step.status.startswith("Not run") for step in steps),
        },
        "verdict": verdict,
    }


def _exit_code(
    steps: list[StepResult],
    found_outside_section: bool = False,
    run_completed: bool = False,
    no_commands: bool = False,
    docker_unavailable: bool = False,
) -> int:
    if docker_unavailable:
        return 3
    if no_commands:
        return 2
    if any(step.status in {"FAIL", "timeout"} for step in steps):
        return 1
    if (
        not run_completed
        or found_outside_section
        or not steps
        or any(step.status.startswith("Not run") for step in steps)
    ):
        return 2
    return 0


def _write_json(payload: dict[str, object], output: Optional[Path]) -> None:
    content = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    if output is None:
        typer.echo(content, nl=False)
    else:
        output.write_text(content, encoding="utf-8")
        typer.echo(f"JSON result written to {output}", err=True)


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
    steps: list[StepResult],
    found_outside_section: bool = False,
    run_completed: bool = True,
) -> None:
    passed = sum(step.status == "PASS" for step in steps)
    failed = sum(step.status in {"FAIL", "timeout"} for step in steps)
    skipped = sum(step.status.startswith("SKIPPED") for step in steps)
    typer.echo(f"Summary: {passed} passed, {failed} failed, {skipped} skipped.")

    if any(step.status == "timeout" for step in steps):
        timeout_step = next(
            index
            for index, step in enumerate(steps, start=1)
            if step.status == "timeout"
        )
        typer.echo(f"Verdict: Step {timeout_step} timed out")
    elif failed:
        failed_step = next(
            index
            for index, step in enumerate(steps, start=1)
            if step.status == "FAIL"
        )
        typer.echo(f"Verdict: Setup breaks at step {failed_step}")
    elif (
        not run_completed
        or found_outside_section
        or any(step.status.startswith("Not run") for step in steps)
    ):
        typer.echo("Verdict: Run did not complete. No verdict.")
    else:
        typer.echo("Verdict: A newcomer could follow this README")


@app.command()
def run(
    path: Path,
    image: Optional[str] = typer.Option(None, "--image"),
    repo: Optional[str] = typer.Option(None, "--repo"),
    report: Optional[Path] = typer.Option(None, "--report"),
    output_format: str = typer.Option("text", "--format"),
    output: Optional[Path] = typer.Option(None, "--output"),
    run_servers: bool = typer.Option(False, "--run-servers"),
    allow_unsafe: bool = typer.Option(False, "--allow-unsafe"),
    timeout: float = typer.Option(300, "--timeout"),
    total_timeout: Optional[float] = typer.Option(None, "--total-timeout"),
    cache: bool = typer.Option(False, "--cache"),
    yes: bool = typer.Option(False, "--yes", "-y"),
) -> None:
    """Run extracted setup commands in a disposable Docker container."""
    output_format = output_format.casefold()
    if output_format not in {"text", "json"}:
        raise typer.BadParameter("Choose either 'text' or 'json'.", param_hint="--format")
    if output is not None and output_format != "json":
        raise typer.BadParameter("--output requires --format json.", param_hint="--output")
    if timeout <= 0:
        raise typer.BadParameter("--timeout must be greater than zero.", param_hint="--timeout")
    if total_timeout is not None and total_timeout <= 0:
        raise typer.BadParameter(
            "--total-timeout must be greater than zero.",
            param_hint="--total-timeout",
        )
    if not path.is_file():
        raise typer.BadParameter(f"File does not exist: {path}", param_hint="path")

    commands, found_outside_section = extract_commands_with_fallback(
        path.read_text(encoding="utf-8")
    )
    project_root = path.parent
    if repo is not None and not repo.startswith(("http://", "https://")):
        local_repo = Path(repo).expanduser()
        if local_repo.is_dir():
            project_root = local_repo
    try:
        if image is None:
            image, image_reason = choose_image(project_root)
        else:
            image_reason = "using the explicitly requested --image value."
    except OSError as exc:
        typer.echo(f"Could not inspect project runtime metadata: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if not commands:
        report_error: Optional[OSError] = None
        if report is not None:
            try:
                write_report(
                    report,
                    [],
                    found_outside_section,
                    run_completed=False,
                    image=image,
                )
                with report.open("a", encoding="utf-8") as report_file:
                    report_file.write(f"\n{_NO_COMMANDS_MESSAGE}\n")
            except OSError as exc:
                report_error = exc

        if output_format == "json":
            if report_error is not None:
                typer.echo(f"Could not write report: {report_error}", err=True)
            payload = _result_payload(
                image,
                [],
                found_outside_section,
                run_completed=False,
                no_commands=True,
            )
            try:
                _write_json(payload, output)
            except OSError as exc:
                typer.echo(f"Could not write JSON output: {exc}", err=True)
            raise typer.Exit(code=2)

        typer.echo(_NO_COMMANDS_MESSAGE)
        if report_error is not None:
            typer.echo(f"Could not write report: {report_error}", err=True)
            raise typer.Exit(code=2)
        if report is not None:
            typer.echo(f"Report written to {report}")
        raise typer.Exit(code=2)

    json_mode = output_format == "json"
    typer.echo(
        f"Using Docker image {image} ({image_reason})",
        err=json_mode,
    )

    if found_outside_section:
        typer.echo(
            "Note: Shell commands were found outside an install section.",
            err=json_mode,
        )

    steps = plan_steps(
        commands,
        repo=repo,
        run_servers=run_servers,
        allow_unsafe=allow_unsafe,
    )
    total_timeout_label = (
        "none" if total_timeout is None else f"{total_timeout:g}s"
    )
    typer.echo(
        f"Commands to run (per-command timeout: {timeout:g}s; "
        f"total timeout: {total_timeout_label}):",
        err=json_mode,
    )
    for index, step in enumerate(steps, start=1):
        skip_note = ""
        command = step.command
        if step.source_command is not None:
            command = step.source_command
            skip_note = f" [rewritten to: {step.command}]"
        elif step.status.startswith("SKIPPED"):
            reason = step.status[len("SKIPPED (") : -1]
            skip_note = f" [will be skipped: {reason}]"
        typer.echo(f"{index}. {command}{skip_note}", err=json_mode)

    if not yes and not typer.confirm("Run these commands?", err=json_mode):
        steps = [StepResult(command=command) for command in commands]
        if report is not None:
            try:
                write_report(
                    report,
                    steps,
                    found_outside_section,
                    run_completed=False,
                    image=image,
                )
            except OSError as exc:
                typer.echo(f"Could not write report: {exc}", err=True)
        if json_mode:
            try:
                _write_json(
                    _result_payload(
                        image,
                        steps,
                        found_outside_section,
                        run_completed=False,
                    ),
                    output,
                )
            except OSError as exc:
                typer.echo(f"Could not write JSON output: {exc}", err=True)
            raise typer.Exit(code=2)
        typer.echo("Cancelled.")
        _print_summary(
            steps,
            found_outside_section=found_outside_section,
            run_completed=False,
        )
        raise typer.Exit(code=2)

    progress = StringIO()
    run_result = RunResult(steps=steps, completed=False)
    error_message: Optional[str] = None
    docker_unavailable = False
    try:
        if json_mode:
            with redirect_stdout(progress):
                run_result = run_commands(
                    commands,
                    image=image,
                    repo=repo,
                    report_path=report,
                    run_servers=run_servers,
                    found_outside_section=found_outside_section,
                    step_results=steps,
                    allow_unsafe=allow_unsafe,
                    timeout_seconds=timeout,
                    total_timeout=total_timeout,
                    cache=cache,
                )
        else:
            run_result = run_commands(
                commands,
                image=image,
                repo=repo,
                report_path=report,
                run_servers=run_servers,
                found_outside_section=found_outside_section,
                step_results=steps,
                allow_unsafe=allow_unsafe,
                timeout_seconds=timeout,
                total_timeout=total_timeout,
                cache=cache,
            )
        steps = run_result.steps
    except DockerUnavailableError as exc:
        error_message = str(exc)
        docker_unavailable = True
    except (ImagePullError, RepositoryError, DockerExecutionError) as exc:
        error_message = str(exc)
    except OSError as exc:
        error_message = f"Could not write report: {exc}"
    except Exception as exc:
        error_message = f"Setup Doctor hit an internal error: {exc}"
        if report is not None:
            try:
                write_report(
                    report,
                    steps,
                    found_outside_section,
                    run_completed=False,
                    image=image,
                )
            except OSError as report_error:
                error_message += f" Could not write report: {report_error}"

    if json_mode:
        progress_text = progress.getvalue()
        if progress_text:
            typer.echo(progress_text, err=True, nl=False)
        if error_message is not None:
            typer.echo(error_message, err=True)
        elif report is not None:
            typer.echo(f"Report written to {report}", err=True)
        payload = _result_payload(
            image,
            steps,
            found_outside_section,
            run_completed=run_result.completed,
        )
        exit_code = _exit_code(
            steps,
            found_outside_section=found_outside_section,
            run_completed=run_result.completed,
            docker_unavailable=docker_unavailable,
        )
        try:
            _write_json(payload, output)
        except OSError as exc:
            typer.echo(f"Could not write JSON output: {exc}", err=True)
            if exit_code == 0:
                exit_code = 2
        raise typer.Exit(code=exit_code)

    if error_message is not None:
        typer.echo(error_message, err=True)
        raise typer.Exit(
            code=_exit_code(
                steps,
                found_outside_section=found_outside_section,
                run_completed=False,
                docker_unavailable=docker_unavailable,
            )
        )
    if report is not None:
        typer.echo(f"Report written to {report}")
    _print_summary(
        steps,
        found_outside_section=found_outside_section,
        run_completed=run_result.completed,
    )
    exit_code = _exit_code(
        steps,
        found_outside_section=found_outside_section,
        run_completed=run_result.completed,
    )
    if exit_code:
        raise typer.Exit(code=exit_code)


@app.command()
def clean() -> None:
    """Remove setup-doctor containers and named package-cache volumes."""
    try:
        removed_containers, removed_volumes = clean_docker_resources()
    except DockerUnavailableError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=3) from exc
    except DockerExecutionError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(
        f"Removed {removed_containers} setup-doctor containers and "
        f"{removed_volumes} package-cache volumes."
    )


if __name__ == "__main__":
    app()

"""Command-line interface for setup-doctor."""

import json
import re
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Optional

import typer

from setup_doctor.batch import read_repository_urls, render_markdown, run_batch
from setup_doctor.extract import extract_commands_with_fallback
from setup_doctor.image import (
    choose_image,
    needs_node_prerequisite,
    node_engine_requirement,
)
from setup_doctor.runner import (
    DockerExecutionError,
    DockerUnavailableError,
    ImagePullError,
    NetworkPolicy,
    RepositoryError,
    RunResult,
    StepResult,
    clean_docker_resources,
    _mask_secrets,
    _readme_improvements,
    _probe_env_example,
    _verdict,
    plan_steps,
    run_commands,
    write_report,
)

app = typer.Typer(help="Find setup commands in a Markdown README.")
_NO_COMMANDS_MESSAGE = (
    "No setup commands found. Nothing to test. "
    "Add an Installation section with code blocks."
)
_ENVIRONMENT_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _environment_variables(
    assignments: Optional[list[str]],
    env_file: Optional[Path],
) -> dict[str, str]:
    result: dict[str, str] = {}

    def add_assignment(assignment: str, source: str) -> None:
        if "=" not in assignment:
            raise typer.BadParameter(
                f"Expected KEY=VALUE in {source}.",
                param_hint="--env" if source == "--env" else "--env-file",
            )
        key, value = assignment.split("=", maxsplit=1)
        key = key.strip()
        if not _ENVIRONMENT_KEY.fullmatch(key):
            raise typer.BadParameter(
                f"Invalid environment variable name in {source}; "
                "use a name such as KEY=value.",
                param_hint="--env" if source == "--env" else "--env-file",
            )
        result[key] = value.strip()

    if env_file is not None:
        if not env_file.is_file():
            raise typer.BadParameter(
                f"Environment file does not exist: {env_file}",
                param_hint="--env-file",
            )
        try:
            lines = env_file.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise typer.BadParameter(
                f"Could not read environment file: {exc}",
                param_hint="--env-file",
            ) from exc
        for line_number, line in enumerate(lines, start=1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("export "):
                stripped = stripped[len("export ") :]
            try:
                add_assignment(stripped, "--env-file")
            except typer.BadParameter as exc:
                raise typer.BadParameter(
                    f"Invalid environment file line {line_number}: {exc.message}",
                    param_hint="--env-file",
                ) from exc
            key = stripped.split("=", maxsplit=1)[0].strip()
            value = result[key]
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                result[key] = value[1:-1]

    for assignment in assignments or []:
        add_assignment(assignment, "--env")
    return result


def _result_payload(
    image: str,
    steps: list[StepResult],
    found_outside_section: bool,
    run_completed: bool,
    no_commands: bool = False,
    environment_names: Optional[list[str]] = None,
    secrets: Optional[list[str]] = None,
    probed_variables: Optional[list[str]] = None,
    node_version_warning: Optional[str] = None,
    node_engine: Optional[str] = None,
    network_policy: str = "on",
) -> dict[str, object]:
    secrets = secrets or []
    probed_variables = probed_variables or []
    failed = sum(step.status in {"FAIL", "timeout"} for step in steps)
    if no_commands:
        verdict = _NO_COMMANDS_MESSAGE
    else:
        verdict = _verdict(steps, found_outside_section, run_completed)

    def display_status(step: StepResult) -> str:
        labels = []
        if step.ran_despite_failure:
            labels.append("ran despite earlier failure")
        if step.used_placeholder_variables:
            labels.append("with placeholder variables")
        suffix = " " + " ".join(f"({item})" for item in labels) if labels else ""
        return f"{step.status}{suffix}"

    return {
        "image": image,
        "network_policy": network_policy,
        "environment_variables": environment_names or [],
        "probed_environment_variables": probed_variables,
        "probe_env_example": _probe_env_example(probed_variables),
        "node_version_warning": node_version_warning,
        "steps": [
            {
                "command": _mask_secrets(step.command, secrets),
                "status": display_status(step),
                "duration": step.elapsed,
                "exit_code": step.exit_code,
                "output_tail": _mask_secrets(
                    "\n".join(step.output_tail.splitlines()[-15:]),
                    secrets,
                ),
                "ran_despite_failure": step.ran_despite_failure,
                "is_prerequisite": step.is_prerequisite,
                "passed_with_placeholders": step.passed_with_placeholders,
                "used_placeholder_variables": step.used_placeholder_variables,
                "probed_variables": step.probed_variables,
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
            "environment": sum(step.status == "environment" for step in steps),
            "skipped": sum(step.status.startswith("SKIPPED") for step in steps),
            "not_run": sum(step.status.startswith("Not run") for step in steps),
        },
        "verdict": verdict,
        "what_to_fix_in_readme": _readme_improvements(
            steps,
            node_engine=node_engine,
        ),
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
        any(step.status == "environment" for step in steps)
        or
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
    node_version_warning: Optional[str] = None,
    node_engine: Optional[str] = None,
) -> None:
    passed = sum(step.status == "PASS" for step in steps)
    failed = sum(step.status in {"FAIL", "timeout"} for step in steps)
    environment = sum(step.status == "environment" for step in steps)
    skipped = sum(step.status.startswith("SKIPPED") for step in steps)
    typer.echo(
        f"Summary: {passed} passed, {failed} failed, {environment} environment, "
        f"{skipped} skipped."
    )
    if node_version_warning is not None:
        typer.echo(f"Runtime warning: {node_version_warning}")
    typer.echo(f"Verdict: {_verdict(steps, found_outside_section, run_completed)}")
    improvements = _readme_improvements(steps, node_engine=node_engine)
    if improvements:
        typer.echo("What to fix in your README:")
        for improvement in improvements:
            typer.echo(f"- {improvement}")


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
    env: Optional[list[str]] = typer.Option(None, "--env"),
    env_file: Optional[Path] = typer.Option(None, "--env-file"),
    keep_going: bool = typer.Option(False, "--keep-going"),
    probe_env: bool = typer.Option(False, "--probe-env"),
    no_prereqs: bool = typer.Option(False, "--no-prereqs"),
    network: NetworkPolicy = typer.Option(NetworkPolicy.ON, "--network"),
    work_size_mb: int = typer.Option(2048, "--work-size-mb", min=1),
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
    environment = _environment_variables(env, env_file)
    environment_names = list(environment)
    secrets = list(environment.values())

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
        node_engine = node_engine_requirement(project_root)
        add_node_prerequisite = (
            not no_prereqs
            and needs_node_prerequisite(project_root, image, commands)
        )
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
                    environment_names=environment_names,
                    secrets=secrets,
                    network_policy=network.value,
                    work_size_mb=work_size_mb,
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
                environment_names=environment_names,
                secrets=secrets,
                network_policy=network.value,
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
    if add_node_prerequisite:
        steps.insert(
            0,
            StepResult(
                command=(
                    "apt-get update && apt-get install -y "
                    "--no-install-recommends nodejs npm"
                ),
                is_prerequisite=True,
            ),
        )
    total_timeout_label = (
        "none" if total_timeout is None else f"{total_timeout:g}s"
    )
    typer.echo(
        f"Commands to run (per-command timeout: {timeout:g}s; "
        f"total timeout: {total_timeout_label}; "
        f"network policy: {network.value}):",
        err=json_mode,
    )
    if environment_names:
        typer.echo(
            "Environment variables to pass: "
            + ", ".join(environment_names),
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
        typer.echo(
            f"{index}. "
            f"{'[setup-doctor prerequisite] ' if step.is_prerequisite else ''}"
            f"{_mask_secrets(command, secrets)}"
            f"{_mask_secrets(skip_note, secrets)}",
            err=json_mode,
        )

    if not yes and not typer.confirm("Run these commands?", err=json_mode):
        if report is not None:
            try:
                write_report(
                    report,
                    steps,
                    found_outside_section,
                    run_completed=False,
                    image=image,
                    environment_names=environment_names,
                    secrets=secrets,
                    node_engine=node_engine,
                    network_policy=network.value,
                    work_size_mb=work_size_mb,
                )
            except OSError as exc:
                typer.echo(
                    f"Could not write report: {_mask_secrets(str(exc), secrets)}",
                    err=True,
                )
        if json_mode:
            try:
                _write_json(
                    _result_payload(
                        image,
                        steps,
                        found_outside_section,
                        run_completed=False,
                        environment_names=environment_names,
                        secrets=secrets,
                        node_engine=node_engine,
                        network_policy=network.value,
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
                    environment=environment,
                    keep_going=keep_going,
                    env_file_path=env_file,
                    probe_env=probe_env,
                    node_engine=node_engine,
                    project_root=project_root,
                    network_policy=network.value,
                    work_size_mb=work_size_mb,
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
                environment=environment,
                keep_going=keep_going,
                env_file_path=env_file,
                probe_env=probe_env,
                node_engine=node_engine,
                project_root=project_root,
                network_policy=network.value,
                work_size_mb=work_size_mb,
            )
        steps = run_result.steps
    except DockerUnavailableError as exc:
        error_message = _mask_secrets(str(exc), secrets)
        docker_unavailable = True
    except (ImagePullError, RepositoryError, DockerExecutionError) as exc:
        error_message = _mask_secrets(str(exc), secrets)
    except OSError as exc:
        error_message = f"Could not write report: {_mask_secrets(str(exc), secrets)}"
    except Exception as exc:
        error_message = (
            f"Setup Doctor hit an internal error: {_mask_secrets(str(exc), secrets)}"
        )
        if report is not None:
            try:
                write_report(
                    report,
                    steps,
                    found_outside_section,
                    run_completed=False,
                    image=image,
                    environment_names=environment_names,
                    secrets=secrets,
                    node_engine=node_engine,
                    network_policy=network.value,
                    work_size_mb=work_size_mb,
                )
            except OSError as report_error:
                error_message += (
                    " Could not write report: "
                    f"{_mask_secrets(str(report_error), secrets)}"
                )

    if network == NetworkPolicy.OFF and any(
        step.status in {"FAIL", "timeout"} for step in steps
    ):
        typer.echo(
            "Network policy is off; container commands cannot access the network.",
            err=json_mode,
        )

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
            environment_names=environment_names,
            secrets=secrets,
            probed_variables=run_result.probed_variables,
            node_version_warning=run_result.node_version_warning,
            node_engine=node_engine,
            network_policy=network.value,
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
        node_version_warning=run_result.node_version_warning,
        node_engine=node_engine,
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


@app.command()
def batch(
    path: Path,
    output: Path = typer.Option(Path("results.md"), "--output"),
    json_output: Path = typer.Option(Path("results.json"), "--json"),
    timeout: float = typer.Option(600, "--timeout"),
    cache: bool = typer.Option(False, "--cache"),
    probe_env: bool = typer.Option(False, "--probe-env"),
    keep_going: bool = typer.Option(False, "--keep-going"),
    network: NetworkPolicy = typer.Option(NetworkPolicy.ON, "--network"),
    work_size_mb: int = typer.Option(2048, "--work-size-mb", min=1),
    yes_run_untrusted: bool = typer.Option(False, "--yes-run-untrusted"),
    limit: Optional[int] = typer.Option(None, "--limit", min=1),
) -> None:
    """Run setup checks against public repositories listed in PATH."""
    if not yes_run_untrusted:
        raise typer.BadParameter(
            "Batch executes untrusted README commands. "
            "Pass --yes-run-untrusted to acknowledge the risk.",
            param_hint="--yes-run-untrusted",
        )
    if timeout <= 0:
        raise typer.BadParameter("--timeout must be greater than zero.", param_hint="--timeout")
    if not path.is_file():
        raise typer.BadParameter(f"File does not exist: {path}", param_hint="path")
    if output.expanduser().resolve() == json_output.expanduser().resolve():
        raise typer.BadParameter(
            "--output and --json must refer to different files.",
            param_hint="--json",
        )

    try:
        repos = read_repository_urls(path, limit=limit)
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc), param_hint="PATH") from exc

    typer.echo(
        "WARNING: README commands will execute inside disposable Docker "
        "containers. Docker is not a perfect sandbox. "
        f"Network policy: {network.value}."
    )
    payload, interrupted = run_batch(
        repos,
        timeout=timeout,
        cache=cache,
        probe_env=probe_env,
        keep_going=keep_going,
        network_policy=network.value,
        work_size_mb=work_size_mb,
    )
    try:
        output.write_text(render_markdown(payload), encoding="utf-8")
        json_output.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        typer.echo(f"Could not write batch results: {exc.strerror or exc}", err=True)
        raise typer.Exit(code=1) from exc

    typer.echo("Markdown and JSON batch results written.")
    if interrupted:
        typer.echo("Batch interrupted; partial results were written.", err=True)
        raise typer.Exit(code=130)


if __name__ == "__main__":
    app()

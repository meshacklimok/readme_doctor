"""Command-line interface for setup-doctor."""

import json
import re
from copy import deepcopy
from dataclasses import fields
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Optional

import typer

from setup_doctor.batch import read_repository_urls, render_markdown, run_batch
from setup_doctor.components import (
    Component,
    attribute_commands,
    detect_components,
)
from setup_doctor.extract import (
    extract_commands_with_source,
)
from setup_doctor.image import (
    choose_image,
    needs_node_prerequisite,
    node_engine_requirement,
)
from setup_doctor.runner import (
    ContainerPreparationError,
    DockerExecutionError,
    DockerUnavailableError,
    ImagePullError,
    NetworkPolicy,
    RepositoryError,
    RunResult,
    StepResult,
    WorkDirectoryLimitError,
    clean_docker_resources,
    _mask_secrets,
    _readme_improvements,
    _probe_env_example,
    _NETWORK_DISABLED_TITLE,
    _COMMAND_TIMEOUT_SECONDS,
    _NODE_PREREQUISITE_TIMEOUT_SECONDS,
    _verdict,
    plan_steps,
    run_commands,
    write_report,
)

app = typer.Typer(help="Find setup commands in a Markdown README.")


def _version_callback(value: bool) -> None:
    if value:
        from importlib.metadata import version

        typer.echo(f"setup-doctor {version('setup-doctor')}")
        raise typer.Exit()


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
    components: Optional[list[dict[str, object]]] = None,
    component_results: Optional[list[dict[str, object]]] = None,
    component_suggestions: Optional[list[str]] = None,
    verdict_override: Optional[str] = None,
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

    improvements = _readme_improvements(steps, node_engine=node_engine)
    improvements.extend(
        suggestion
        for suggestion in component_suggestions or []
        if suggestion not in improvements
    )
    component_summary = {
        "passed": sum(
            item.get("verdict") == "README steps passed"
            for item in component_results or []
            if item.get("type") != "Repository root"
        ),
        "total": sum(
            item.get("type") != "Repository root"
            for item in component_results or []
        ),
    }

    return {
        "image": image,
        "network_policy": network_policy,
        "components": components or [],
        "component_results": component_results or [],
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
                "component": (
                    {"path": step.component, "type": step.component_type}
                    if step.component is not None
                    else None
                ),
                "diagnosis": (
                    {
                        "title": step.diagnosis.title,
                        "explanation": step.diagnosis.explanation,
                        "fix": step.diagnosis.fix,
                        "confidence": step.diagnosis.confidence,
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
            "tool_errors": sum(step.status == "tool error" for step in steps),
            "skipped": sum(step.status.startswith("SKIPPED") for step in steps),
            "not_run": sum(step.status.startswith("Not run") for step in steps),
            "components_passed": component_summary["passed"],
            "components_total": component_summary["total"],
        },
        "verdict": verdict_override or verdict,
        "what_to_fix_in_readme": improvements,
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
        any(step.status in {"environment", "tool error"} for step in steps)
        or
        not run_completed
        or found_outside_section
        or not steps
        or any(step.status.startswith("Not run") for step in steps)
    ):
        return 2
    return 0


def _run_per_component(
    *,
    components: list[Component],
    steps: list[StepResult],
    project_root: Path,
    image_override: Optional[str],
    root_image: str,
    repo: Optional[str],
    run_servers: bool,
    allow_unsafe: bool,
    timeout: float,
    node_prerequisite_timeout: float,
    total_timeout: Optional[float],
    cache: bool,
    environment: dict[str, str],
    keep_going: bool,
    env_file: Optional[Path],
    probe_env: bool,
    no_prereqs: bool,
    network: str,
    work_size_mb: int,
    found_outside_section: bool,
) -> tuple[RunResult, list[dict[str, object]], str]:
    """Run each detected project and unattributed root steps sequentially."""
    partitions: list[tuple[Optional[Component], list[StepResult]]] = [
        (
            component,
            [
                step
                for step in steps
                if step.component == component.path and not step.is_prerequisite
            ],
        )
        for component in components
    ]
    root_steps = [
        step
        for step in steps
        if step.component is None and not step.is_prerequisite
    ]
    if root_steps:
        partitions.append((None, root_steps))
    if not components and not root_steps:
        partitions.append((None, [step for step in steps if not step.is_prerequisite]))

    results: list[dict[str, object]] = []
    completed = True
    probed_variables: list[str] = []
    node_warnings: list[str] = []
    for component, component_steps in partitions:
        component_root = (
            project_root
            if component is None or component.path == "."
            else project_root / component.path
        )
        if image_override is not None:
            component_image = image_override
        elif component is not None:
            component_image = choose_image(component_root)[0]
        else:
            component_image = root_image
        title = (
            "Repository root (unattributed)"
            if component is None
            else component.path
        )
        if not component_steps:
            results.append(
                {
                    "path": title,
                    "type": "Repository root" if component is None else component.type,
                    "image": component_image,
                    "verdict": "No README setup steps",
                    "passed": 0,
                    "failed": 0,
                    "environment": 0,
                    "skipped": 0,
                }
            )
            continue

        selected_ids = {id(step) for step in component_steps}
        selected_indexes = {
            index
            for index, step in enumerate(steps)
            if id(step) in selected_ids
        }
        selected_steps = deepcopy(steps)
        for index, step in enumerate(selected_steps):
            if index not in selected_indexes:
                step.status = "SKIPPED (other component)"
        selected_commands = [step.command for step in selected_steps]
        component_commands = [step.command for step in component_steps]
        node_engine = node_engine_requirement(component_root)
        if (
            component is not None
            and component.type == "Node"
            and not no_prereqs
            and needs_node_prerequisite(
                component_root,
                component_image,
                component_commands,
            )
        ):
            prerequisite = StepResult(
                command=(
                    "apt-get update && apt-get install -y "
                    "--no-install-recommends nodejs npm"
                ),
                is_prerequisite=True,
                component=component.path,
                component_type=component.type,
                node_requirement_documented=(
                    component_steps[0].node_requirement_documented
                    if component_steps
                    else False
                ),
                working_directory=component.path,
            )
            selected_steps.insert(0, prerequisite)

        run_result = run_commands(
            selected_commands,
            image=component_image,
            repo=repo,
            run_servers=run_servers,
            found_outside_section=found_outside_section,
            step_results=selected_steps,
            allow_unsafe=allow_unsafe,
            timeout_seconds=timeout,
            node_prerequisite_timeout_seconds=node_prerequisite_timeout,
            total_timeout=total_timeout,
            cache=cache,
            environment=environment,
            keep_going=keep_going,
            env_file_path=env_file,
            probe_env=probe_env,
            node_engine=node_engine,
            project_root=component_root,
            network_policy=network,
            work_size_mb=work_size_mb,
            component_mode=True,
        )
        result_offset = len(selected_steps) - len(steps)
        prerequisite_result = next(
            (step for step in run_result.steps if step.is_prerequisite),
            None,
        )
        for index in selected_indexes:
            original_step = steps[index]
            executed_step = run_result.steps[index + result_offset]
            for step_field in fields(StepResult):
                setattr(
                    original_step,
                    step_field.name,
                    getattr(executed_step, step_field.name),
                )
        if prerequisite_result is not None:
            insertion_index = min(selected_indexes, default=len(steps))
            steps.insert(insertion_index, prerequisite_result)
        completed = completed and run_result.completed
        probed_variables.extend(
            name
            for name in run_result.probed_variables
            if name not in probed_variables
        )
        if (
            run_result.node_version_warning is not None
            and run_result.node_version_warning not in node_warnings
        ):
            node_warnings.append(run_result.node_version_warning)
        component_report_steps = list(component_steps)
        if prerequisite_result is not None:
            component_report_steps.insert(0, prerequisite_result)
        failed = sum(
            step.status in {"FAIL", "timeout"} for step in component_report_steps
        )
        passed = sum(step.status == "PASS" for step in component_steps)
        environment_count = sum(
            step.status in {"environment", "tool error"}
            for step in component_report_steps
        )
        skipped = sum(
            step.status.startswith("SKIPPED") for step in component_report_steps
        )
        prerequisite_failed = (
            prerequisite_result is not None
            and prerequisite_result.status in {"environment", "tool error"}
        )
        if prerequisite_failed and component is not None and component.type == "Node":
            component_verdict = "Node component not tested: prerequisite failed"
        else:
            component_verdict = (
                _verdict(
                    component_report_steps,
                    found_outside_section,
                    run_result.completed,
                )
                if any(step.status != "Not run" for step in component_report_steps)
                else "No README setup steps"
            )
        results.append(
            {
                "path": title,
                "type": "Repository root" if component is None else component.type,
                "image": component_image,
                "verdict": component_verdict,
                "passed": passed,
                "failed": failed,
                "environment": environment_count,
                "skipped": skipped,
            }
        )

    component_results = [
        item for item in results if item["type"] != "Repository root"
    ]
    if components:
        passed_components = sum(
            item["verdict"] == "README steps passed" for item in component_results
        )
        combined = f"{passed_components} of {len(components)} components passed"
        if any(
            item["verdict"] == "Node component not tested: prerequisite failed"
            for item in component_results
        ):
            combined += "; Node component not tested: prerequisite failed"
        root_result = next(
            (item for item in results if item["type"] == "Repository root"),
            None,
        )
        if root_result is not None and root_result["verdict"] != "README steps passed":
            combined += "; repository-root steps did not pass"
        if any(
            step.status in {"FAIL", "timeout", "environment", "tool error"}
            or step.diagnosis is not None
            and step.diagnosis.title == _NETWORK_DISABLED_TITLE
            for step in steps
        ):
            combined = _verdict(steps, found_outside_section, completed)
    else:
        combined = results[0]["verdict"] if results else "No README setup steps"
    return (
        RunResult(
            steps=steps,
            completed=completed,
            probed_variables=probed_variables,
            node_version_warning="; ".join(node_warnings) if node_warnings else None,
        ),
        results,
        combined,
    )


def _write_json(payload: dict[str, object], output: Optional[Path]) -> None:
    content = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    if output is None:
        typer.echo(content, nl=False)
    else:
        output.write_text(content, encoding="utf-8")
        typer.echo(f"JSON result written to {output}", err=True)


@app.callback()
def main(
    version: bool = typer.Option(
        False, "--version", callback=_version_callback, is_eager=True, help="Show version and exit"
    ),
) -> None:
    """Find setup commands in a Markdown README."""


@app.command()
def extract(path: Path) -> None:
    """Print setup commands found in PATH."""
    if not path.is_file():
        raise typer.BadParameter(f"File does not exist: {path}", param_hint="path")

    commands, fallback_section, found_outside_section = extract_commands_with_source(
        path.read_text(encoding="utf-8")
    )
    found_outside_section = found_outside_section or fallback_section is not None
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
    component_suggestions: Optional[list[str]] = None,
    component_results: Optional[list[dict[str, object]]] = None,
    verdict_override: Optional[str] = None,
) -> None:
    passed = sum(step.status == "PASS" for step in steps)
    failed = sum(step.status in {"FAIL", "timeout"} for step in steps)
    environment = sum(step.status == "environment" for step in steps)
    tool_errors = sum(step.status == "tool error" for step in steps)
    skipped = sum(step.status.startswith("SKIPPED") for step in steps)
    tool_error_count = f"{tool_errors} tool errors, " if tool_errors else ""
    typer.echo(
        f"Summary: {passed} passed, {failed} failed, {environment} environment, "
        f"{tool_error_count}{skipped} skipped."
    )
    if node_version_warning is not None:
        typer.echo(f"Runtime warning: {node_version_warning}")
    if component_results:
        typer.echo("Component verdicts:")
        for result in component_results:
            typer.echo(
                f"- {result['path']} ({result['type']}): {result['verdict']}"
            )
    typer.echo(
        f"Verdict: {verdict_override or _verdict(steps, found_outside_section, run_completed)}"
    )
    improvements = _readme_improvements(steps, node_engine=node_engine)
    improvements.extend(
        suggestion
        for suggestion in component_suggestions or []
        if suggestion not in improvements
    )
    if improvements:
        typer.echo("What to fix in your README:")
        for improvement in improvements:
            typer.echo(f"- {improvement}")


def _print_next_step(report: Optional[Path], json_mode: bool, steps: list[StepResult]) -> None:
    """Print a one-line hint for what to do next."""
    failed = sum(step.status in {"FAIL", "timeout"} for step in steps)
    if failed:
        hint = "Fix the failing step(s) above and rerun"
    else:
        hint = "All steps passed; add more commands to your README or commit the changes"
    if report:
        hint += f" (report: {report})"
    if json_mode:
        hint = f"[next] {hint}"
    typer.echo(hint)


@app.command()
def run(
    path: Optional[Path] = typer.Argument(
        None, help="Path to README file (default: ./README.md)"
    ),
    image: Optional[str] = typer.Option(None, "--image"),
    repo: Optional[str] = typer.Option(None, "--repo"),
    report: Optional[Path] = typer.Option(None, "--report"),
    output_format: str = typer.Option("text", "--format"),
    output: Optional[Path] = typer.Option(None, "--output"),
    run_servers: bool = typer.Option(False, "--run-servers"),
    allow_unsafe: bool = typer.Option(False, "--allow-unsafe"),
    timeout: Optional[float] = typer.Option(
        None,
        "--timeout",
        help="Per-command timeout (default: 300s; Node prerequisite: 900s).",
    ),
    total_timeout: Optional[float] = typer.Option(None, "--total-timeout"),
    cache: bool = typer.Option(False, "--cache"),
    env: Optional[list[str]] = typer.Option(None, "--env"),
    env_file: Optional[Path] = typer.Option(None, "--env-file"),
    keep_going: bool = typer.Option(False, "--keep-going"),
    probe_env: bool = typer.Option(False, "--probe-env"),
    no_prereqs: bool = typer.Option(False, "--no-prereqs"),
    network: NetworkPolicy = typer.Option(NetworkPolicy.ON, "--network"),
    work_size_mb: int = typer.Option(2048, "--work-size-mb", min=1),
    per_component: bool = typer.Option(False, "--per-component"),
    yes: bool = typer.Option(False, "--yes", "-y"),
) -> None:
    """Run extracted setup commands in a disposable Docker container."""
    requested_timeout = timeout
    timeout = _COMMAND_TIMEOUT_SECONDS if timeout is None else timeout
    node_prerequisite_timeout = (
        _NODE_PREREQUISITE_TIMEOUT_SECONDS
        if requested_timeout is None
        else timeout
    )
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
    # Default path to ./README.md if not provided
    if path is None:
        path = Path("README.md")
    if not path.is_file():
        raise typer.BadParameter(f"File does not exist: {path}", param_hint="path")
    # Track if repo was explicitly provided (not defaulted)
    repo_explicit = repo is not None
    # Default repo to current directory if not provided
    if repo is None:
        repo = "."
    environment = _environment_variables(env, env_file)
    environment_names = list(environment)
    secrets = list(environment.values())

    readme_text = path.read_text(encoding="utf-8")
    commands, fallback_section, found_outside_section = extract_commands_with_source(
        readme_text
    )
    found_outside_section = found_outside_section or fallback_section is not None
    node_requirement_documented = bool(
        re.search(r"\b(?:node(?:\.js)?|npm)\b", readme_text, re.IGNORECASE)
    )
    project_root = path.parent
    requested_image = image
    # Only override project_root with repo if repo was explicitly provided
    if repo_explicit and not repo.startswith(("http://", "https://")):
        local_repo = Path(repo).expanduser()
        if local_repo.is_dir():
            project_root = local_repo
    # For plan_steps/run_commands, only pass repo if explicitly provided
    repo_for_plan = repo if repo_explicit else None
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
        components = detect_components(project_root)
        attributions = attribute_commands(commands, components)
    except OSError as exc:
        typer.echo(f"Could not inspect project runtime metadata: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    component_coverage = {
        attribution.component.path
        for attribution in attributions
        if attribution.component is not None
    }
    component_suggestions = [
        f"Component {component.path} ({component.type}) has no setup steps in the README"
        for component in components
        if component.path not in component_coverage
    ]
    component_payloads: list[dict[str, object]] = [
        {
            "path": component.path,
            "type": component.type,
            "manifests": list(component.manifests),
            "image": (
                requested_image
                if requested_image is not None
                else choose_image(
                    project_root
                    if component.path == "."
                    else project_root / component.path
                )[0]
            ),
        }
        for component in components
    ]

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
                    components=component_payloads,
                    component_suggestions=component_suggestions,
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
                components=component_payloads,
                component_suggestions=component_suggestions,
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
        repo=repo_for_plan,
        run_servers=run_servers,
        allow_unsafe=allow_unsafe,
    )
    for step, attribution in zip(steps, attributions):
        step.component = (
            attribution.component.path if attribution.component is not None else None
        )
        step.component_type = (
            attribution.component.type if attribution.component is not None else None
        )
        step.working_directory = attribution.working_directory
        step.node_requirement_documented = node_requirement_documented
    if components:
        typer.echo("Detected components:", err=json_mode)
        for component, details in zip(components, component_payloads):
            image_note = (
                f"; image: {details['image']}" if per_component else ""
            )
            typer.echo(
                f"- {component.path} ({component.type}{image_note})",
                err=json_mode,
            )
    if add_node_prerequisite and not per_component:
        node_component = next(
            (component for component in components if component.type == "Node"),
            None,
        )
        steps.insert(
            0,
            StepResult(
                command=(
                    "apt-get update && apt-get install -y "
                    "--no-install-recommends nodejs npm"
                ),
                is_prerequisite=True,
                component=node_component.path if node_component is not None else None,
                component_type="Node" if node_component is not None else None,
                node_requirement_documented=node_requirement_documented,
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
        if step.is_prerequisite:
            label = "[setup-doctor prerequisite] "
        else:
            label = (
                f"[component: {step.component} ({step.component_type})] "
                if step.component is not None
                else ""
            )
        fallback_note = (
            f" [from a {fallback_section} section]"
            if fallback_section is not None and not step.is_prerequisite
            else ""
        )
        typer.echo(
            f"{index}. {label}{_mask_secrets(command, secrets)}"
            f"{fallback_note}{_mask_secrets(skip_note, secrets)}",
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
                    components=component_payloads,
                    component_suggestions=component_suggestions,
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
                        components=component_payloads,
                        component_suggestions=component_suggestions,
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
    component_results: list[dict[str, object]] = []
    verdict_override: Optional[str] = None
    error_message: Optional[str] = None
    docker_unavailable = False
    try:
        if per_component:
            if json_mode:
                with redirect_stdout(progress):
                    run_result, component_results, verdict_override = (
                        _run_per_component(
                            components=components,
                            steps=steps,
                            project_root=project_root,
                            image_override=requested_image,
                            root_image=image,
                            repo=repo_for_plan,
                            run_servers=run_servers,
                            allow_unsafe=allow_unsafe,
                            timeout=timeout,
                            node_prerequisite_timeout=node_prerequisite_timeout,
                            total_timeout=total_timeout,
                            cache=cache,
                            environment=environment,
                            keep_going=keep_going,
                            env_file=env_file,
                            probe_env=probe_env,
                            no_prereqs=no_prereqs,
                            network=network.value,
                            work_size_mb=work_size_mb,
                            found_outside_section=found_outside_section,
                        )
                    )
            else:
                run_result, component_results, verdict_override = (
                    _run_per_component(
                        components=components,
                        steps=steps,
                        project_root=project_root,
                        image_override=requested_image,
                        root_image=image,
                        repo=repo_for_plan,
                        run_servers=run_servers,
                        allow_unsafe=allow_unsafe,
                        timeout=timeout,
                        node_prerequisite_timeout=node_prerequisite_timeout,
                        total_timeout=total_timeout,
                        cache=cache,
                        environment=environment,
                        keep_going=keep_going,
                        env_file=env_file,
                        probe_env=probe_env,
                        no_prereqs=no_prereqs,
                        network=network.value,
                        work_size_mb=work_size_mb,
                        found_outside_section=found_outside_section,
                    )
                )
        elif json_mode:
            with redirect_stdout(progress):
                run_result = run_commands(
                    commands,
                    image=image,
                    repo=repo_for_plan,
                    report_path=report,
                    run_servers=run_servers,
                    found_outside_section=found_outside_section,
                    step_results=steps,
                    allow_unsafe=allow_unsafe,
                    timeout_seconds=timeout,
                    node_prerequisite_timeout_seconds=node_prerequisite_timeout,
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
                    components=component_payloads,
                    component_suggestions=component_suggestions,
                )
        else:
            run_result = run_commands(
                commands,
                image=image,
                repo=repo_for_plan,
                report_path=report,
                run_servers=run_servers,
                found_outside_section=found_outside_section,
                step_results=steps,
                allow_unsafe=allow_unsafe,
                timeout_seconds=timeout,
                node_prerequisite_timeout_seconds=node_prerequisite_timeout,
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
                components=component_payloads,
                component_suggestions=component_suggestions,
            )
        steps = run_result.steps
    except DockerUnavailableError as exc:
        error_message = _mask_secrets(str(exc), secrets)
        docker_unavailable = True
    except ContainerPreparationError as exc:
        reason = _mask_secrets(str(exc), secrets)
        typer.echo(
            f"Setup Doctor could not prepare the container: {reason}",
            err=True,
        )
        raise typer.Exit(code=3) from exc
    except WorkDirectoryLimitError as exc:
        error_message = _mask_secrets(str(exc), secrets)
        # Report was already written by run_commands with correct work_size_enforcement
        if report is not None:
            typer.echo(f"Report written to {report}")
        typer.echo(error_message, err=True)
        raise typer.Exit(code=2) from exc
    except (ImagePullError, RepositoryError, DockerExecutionError) as exc:
        error_message = _mask_secrets(str(exc), secrets)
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
                    probed_variables=[],
                    node_version_warning=None,
                    node_engine=node_engine,
                    network_policy=network.value,
                    work_size_mb=work_size_mb,
                    work_size_enforcement="not-applied",
                    monitor_warnings=[],
                    components=component_payloads,
                    component_results=component_results,
                    component_suggestions=component_suggestions,
                    verdict_override=verdict_override,
                )
                typer.echo(f"Report written to {report}")
            except Exception as report_error:
                import traceback
                traceback.print_exc()
                error_message += (
                    " Could not write report: "
                    f"{_mask_secrets(str(report_error), secrets)}"
                )
        typer.echo(error_message, err=True)
        raise typer.Exit(code=2) from exc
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
                    probed_variables=[],
                    node_version_warning=None,
                    node_engine=node_engine,
                    network_policy=network.value,
                    work_size_mb=work_size_mb,
                    work_size_enforcement="not-applied",
                    monitor_warnings=[],
                    components=component_payloads,
                    component_results=component_results,
                    component_suggestions=component_suggestions,
                    verdict_override=verdict_override,
                )
                typer.echo(f"Report written to {report}")
            except OSError as report_error:
                error_message += (
                    " Could not write report: "
                    f"{_mask_secrets(str(report_error), secrets)}"
                )
        typer.echo(error_message, err=True)
        raise typer.Exit(code=2) from exc

    if per_component and report is not None:
        try:
            write_report(
                report,
                steps,
                found_outside_section,
                run_completed=run_result.completed,
                image=image,
                environment_names=environment_names,
                secrets=secrets,
                probed_variables=run_result.probed_variables,
                node_version_warning=run_result.node_version_warning,
                node_engine=node_engine,
                network_policy=network.value,
                work_size_mb=work_size_mb,
                components=component_payloads,
                component_results=component_results,
                component_suggestions=component_suggestions,
                verdict_override=verdict_override,
            )
        except OSError as exc:
            error_message = (
                f"Could not write report: {_mask_secrets(str(exc), secrets)}"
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
            components=component_payloads,
            component_results=component_results,
            component_suggestions=component_suggestions,
            verdict_override=verdict_override,
        )
        exit_code = _exit_code(
            steps,
            found_outside_section=found_outside_section,
            run_completed=run_result.completed,
            docker_unavailable=docker_unavailable,
        )
        if (
            per_component
            and exit_code == 0
            and any(
                item["verdict"] == "No README setup steps"
                for item in component_results
                if item["type"] != "Repository root"
            )
        ):
            exit_code = 2
        try:
            _write_json(payload, output)
        except OSError as exc:
            typer.echo(f"Could not write JSON output: {exc}", err=True)
            if exit_code == 0:
                exit_code = 2
        raise typer.Exit(code=exit_code)

    if error_message is not None:
        typer.echo(error_message, err=True)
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
                    probed_variables=[],
                    node_version_warning=None,
                    node_engine=node_engine,
                    network_policy=network.value,
                    work_size_mb=work_size_mb,
                    work_size_enforcement="not-applied",
                    monitor_warnings=[],
                    components=component_payloads,
                    component_results=component_results,
                    component_suggestions=component_suggestions,
                    verdict_override=verdict_override,
                )
                typer.echo(f"Report written to {report}")
            except OSError as report_error:
                typer.echo(
                    f"Could not write report: {_mask_secrets(str(report_error), secrets)}",
                    err=True,
                )
            else:
                typer.echo(f"Report written to {report}")
        _print_summary(
            steps,
            found_outside_section=found_outside_section,
            run_completed=False,
            node_version_warning=run_result.node_version_warning,
            node_engine=node_engine,
            component_suggestions=component_suggestions,
            component_results=component_results,
            verdict_override=verdict_override,
        )
        _print_next_step(report, json_mode, steps)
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
        component_suggestions=component_suggestions,
        component_results=component_results,
        verdict_override=verdict_override,
    )
    exit_code = _exit_code(
        steps,
        found_outside_section=found_outside_section,
        run_completed=run_result.completed,
    )
    if (
        per_component
        and exit_code == 0
        and any(
            item["verdict"] == "No README setup steps"
            for item in component_results
            if item["type"] != "Repository root"
        )
    ):
        exit_code = 2
    _print_next_step(report, json_mode, steps)
    if exit_code:
        raise typer.Exit(code=exit_code)


@app.command()
def clean() -> None:
    """Remove setup-doctor containers and named package-cache volumes."""
    try:
        removed_containers, removed_volumes, removed_images = clean_docker_resources()
    except DockerUnavailableError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=3) from exc
    except DockerExecutionError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(
        f"Removed {removed_containers} setup-doctor containers and "
        f"{removed_volumes} package-cache volumes, and "
        f"{removed_images} Node prerequisite image"
        f"{'s' if removed_images != 1 else ''}."
    )


@app.command()
def batch(
    path: Path,
    output: Path = typer.Option(Path("results.md"), "--output"),
    json_output: Path = typer.Option(Path("results.json"), "--json"),
    timeout: Optional[float] = typer.Option(
        None,
        "--timeout",
        help="Per-command timeout (default: 600s; Node prerequisite: 900s).",
    ),
    cache: bool = typer.Option(False, "--cache"),
    probe_env: bool = typer.Option(False, "--probe-env"),
    keep_going: bool = typer.Option(False, "--keep-going"),
    network: NetworkPolicy = typer.Option(NetworkPolicy.ON, "--network"),
    work_size_mb: int = typer.Option(2048, "--work-size-mb", min=1),
    yes_run_untrusted: bool = typer.Option(False, "--yes-run-untrusted"),
    limit: Optional[int] = typer.Option(None, "--limit", min=1),
) -> None:
    """Run setup checks against public repositories listed in PATH."""
    requested_timeout = timeout
    timeout = 600 if timeout is None else timeout
    node_prerequisite_timeout = (
        _NODE_PREREQUISITE_TIMEOUT_SECONDS
        if requested_timeout is None
        else timeout
    )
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
        node_prerequisite_timeout=node_prerequisite_timeout,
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

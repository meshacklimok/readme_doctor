"""Run setup checks sequentially across public Git repositories."""

from __future__ import annotations

import re
import subprocess
import tempfile
import time
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, dataclass, field
from io import StringIO
from pathlib import Path
from urllib.parse import urlsplit

from setup_doctor.diagnose import DiagnosisConfidence
from setup_doctor.extract import extract_commands_with_fallback
from setup_doctor.image import (
    choose_image,
    needs_node_prerequisite,
    node_engine_requirement,
)
from setup_doctor.runner import (
    NetworkPolicy,
    RunResult,
    StepResult,
    _verdict,
    plan_steps,
    run_commands,
)

_README_NAMES = ("README.md", "README.rst", "readme.md")
_LOCAL_PATH = re.compile(
    r"(?<![\w:])(?:/home/[^/\s:]+(?:/[^\s:]+)*|"
    r"/Users/[^/\s:]+(?:/[^\s:]+)*|"
    r"/(?:var/)?tmp/[^\s:]+|"
    r"/root(?:/[^\s:]+)*|"
    r"[A-Za-z]:\\Users\\[^\s]+)"
)
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b((?:[A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|"
    r"API[_-]?KEY|PRIVATE[_-]?KEY|CREDENTIAL)[A-Z0-9_]*)\s*=\s*)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_SECRET_OPTION = re.compile(
    r"(?i)(--?(?:password|passwd|token|secret|api[-_]?key|"
    r"client[-_]?secret|access[-_]?token)(?:=|\s+))"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_URL_CREDENTIALS = re.compile(r"(?i)\b(https?://)[^/@\s]+@")
_BEARER_TOKEN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*")
_AWS_ACCESS_KEY = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
_GITHUB_TOKEN = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"
)


class BatchToolError(RuntimeError):
    """A repository could not be checked by setup-doctor."""


@dataclass
class BatchRepoResult:
    repo: str
    detected_image: str
    commands_found: int
    passed: int
    failed: int
    skipped: int
    environment: int
    verdict: str
    first_failing_step: str | None
    diagnosis_title: str
    total_duration: float
    network_policy: str = "on"
    diagnosis_confidence: DiagnosisConfidence | None = None
    skip_reason: str | None = None
    tool_error: str | None = None


@dataclass
class _RepoState:
    image: str = "unknown"
    commands: list[str] = field(default_factory=list)
    steps: list[StepResult] = field(default_factory=list)


def read_repository_urls(path: Path, limit: int | None = None) -> list[str]:
    """Read and validate selected HTTPS Git URLs from a text file."""
    lines = path.read_text(encoding="utf-8").splitlines()
    entries = [
        (line_number, line.strip())
        for line_number, line in enumerate(lines, start=1)
        if line.strip() and not line.strip().startswith("#")
    ]
    if limit is not None:
        entries = entries[:limit]

    urls: list[str] = []
    for line_number, url in entries:
        try:
            parts = urlsplit(url)
            valid_port = parts.port
        except ValueError:
            valid_port = None
            valid = False
        else:
            valid = (
                parts.scheme.casefold() == "https"
                and parts.hostname is not None
                and parts.username is None
                and parts.password is None
                and not parts.query
                and not parts.fragment
                and not any(character.isspace() for character in url)
                and (valid_port is None or 0 < valid_port < 65536)
            )
        if not valid:
            raise ValueError(
                f"Invalid repository URL on line {line_number}: expected an "
                "HTTPS URL without credentials, query, or fragment."
            )
        urls.append(url)
    return urls


def sanitize_text(text: str, local_root: Path | None = None) -> str:
    """Redact common secret formats and host-local paths from report text."""
    if local_root is not None:
        root = str(local_root.resolve())
        text = text.replace(root, "<local-path>")
    text = _SECRET_ASSIGNMENT.sub(r"\1[REDACTED]", text)
    text = _SECRET_OPTION.sub(r"\1[REDACTED]", text)
    text = _URL_CREDENTIALS.sub(r"\1[REDACTED]@", text)
    text = _BEARER_TOKEN.sub("Bearer [REDACTED]", text)
    text = _AWS_ACCESS_KEY.sub("[REDACTED]", text)
    text = _GITHUB_TOKEN.sub("[REDACTED]", text)
    return _LOCAL_PATH.sub("<local-path>", text)


def _clone_repository(url: str, destination: Path, timeout: float) -> None:
    try:
        subprocess.run(
            ["git", "clone", "--depth", "1", url, str(destination)],
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise BatchToolError("git clone timed out") from exc
    except subprocess.CalledProcessError as exc:
        detail = sanitize_text(
            (exc.stderr or exc.stdout or "").strip(),
            destination.parent,
        )
        if detail:
            raise BatchToolError(f"git clone failed: {detail[-1000:]}") from exc
        raise BatchToolError("git clone failed") from exc
    except OSError as exc:
        raise BatchToolError(f"Could not start git clone: {exc.strerror or exc}") from exc


def _readme_path(root: Path) -> Path | None:
    return next(
        (root / name for name in _README_NAMES if (root / name).is_file()),
        None,
    )


def _step_counts(steps: list[StepResult]) -> tuple[int, int, int, int]:
    passed = sum(step.status == "PASS" for step in steps)
    failed = sum(step.status in {"FAIL", "timeout"} for step in steps)
    skipped = sum(step.status.startswith("SKIPPED") for step in steps)
    environment = sum(step.status in {"environment", "tool error"} for step in steps)
    return passed, failed, skipped, environment


def _first_failure(
    steps: list[StepResult],
    local_root: Path,
) -> tuple[str | None, str]:
    readme_step_number = 0
    for step in steps:
        if step.is_prerequisite:
            label = f"prerequisite: {sanitize_text(step.command, local_root)}"
        else:
            readme_step_number += 1
            label = f"{readme_step_number}. {sanitize_text(step.command, local_root)}"
        if step.status in {"FAIL", "timeout", "environment", "tool error"}:
            title = (
                step.diagnosis.title
                if step.diagnosis is not None
                else "No known fix yet"
            )
            return label, title
    return None, "No known fix yet"


def _first_failure_confidence(
    steps: list[StepResult],
) -> DiagnosisConfidence | None:
    return next(
        (
            step.diagnosis.confidence
            for step in steps
            if step.status in {"FAIL", "timeout", "environment", "tool error"}
            and step.diagnosis is not None
        ),
        None,
    )


def _unknown_errors(
    repo: str,
    steps: list[StepResult],
    local_root: Path,
) -> list[dict[str, object]]:
    errors: list[dict[str, object]] = []
    readme_step_number = 0
    for step in steps:
        if not step.is_prerequisite:
            readme_step_number += 1
        if (
            step.status not in {"FAIL", "timeout", "environment", "tool error"}
            or step.diagnosis is not None
        ):
            continue
        output_lines = step.output_tail.splitlines()[-5:]
        errors.append(
            {
                "repo": repo,
                "step": (
                    "prerequisite"
                    if step.is_prerequisite
                    else str(readme_step_number)
                ),
                "command": sanitize_text(step.command, local_root),
                "output_tail": sanitize_text("\n".join(output_lines), local_root),
            }
        )
    return errors


def _result_from_steps(
    repo: str,
    state: _RepoState,
    local_root: Path,
    found_outside_section: bool,
    run_result: RunResult,
    duration: float,
    network_policy: str,
) -> tuple[BatchRepoResult, list[dict[str, object]]]:
    passed, failed, skipped, environment = _step_counts(state.steps)
    first_failing_step, diagnosis_title = _first_failure(state.steps, local_root)
    return (
        BatchRepoResult(
            repo=repo,
            detected_image=state.image,
            commands_found=len(state.commands),
            passed=passed,
            failed=failed,
            skipped=skipped,
            environment=environment,
            verdict=_verdict(
                state.steps,
                found_outside_section,
                run_result.completed,
            ),
            first_failing_step=first_failing_step,
            diagnosis_title=diagnosis_title,
            total_duration=duration,
            network_policy=network_policy,
            diagnosis_confidence=_first_failure_confidence(state.steps),
        ),
        _unknown_errors(repo, state.steps, local_root),
    )


def _tool_error_result(
    repo: str,
    state: _RepoState,
    local_root: Path | None,
    error: str,
    duration: float,
    network_policy: str,
) -> BatchRepoResult:
    passed, failed, skipped, environment = _step_counts(state.steps)
    first_failing_step, diagnosis_title = (
        _first_failure(state.steps, local_root)
        if local_root is not None
        else (None, "No known fix yet")
    )
    return BatchRepoResult(
        repo=repo,
        detected_image=state.image,
        commands_found=len(state.commands),
        passed=passed,
        failed=failed,
        skipped=skipped,
        environment=environment,
        verdict="tool error",
        first_failing_step=first_failing_step,
        diagnosis_title=diagnosis_title,
        total_duration=duration,
        network_policy=network_policy,
        diagnosis_confidence=_first_failure_confidence(state.steps),
        tool_error=sanitize_text(error, local_root),
    )


def _run_repository(
    repo: str,
    checkout: Path,
    state: _RepoState,
    timeout: float,
    node_prerequisite_timeout: float,
    cache: bool,
    probe_env: bool,
    keep_going: bool,
    network_policy: str,
    work_size_mb: int,
) -> tuple[BatchRepoResult | None, list[dict[str, object]]]:
    _clone_repository(repo, checkout, timeout)
    readme = _readme_path(checkout)
    if readme is None:
        return (
            BatchRepoResult(
                repo=repo,
                detected_image=state.image,
                commands_found=0,
                passed=0,
                failed=0,
                skipped=0,
                environment=0,
                verdict="Skipped: no README found",
                first_failing_step=None,
                diagnosis_title="No known fix yet",
                total_duration=0.0,
                network_policy=network_policy,
                skip_reason="No README.md, README.rst, or readme.md found.",
            ),
            [],
        )

    state.commands, found_outside_section = extract_commands_with_fallback(
        readme.read_text(encoding="utf-8")
    )
    state.image, _ = choose_image(checkout)
    if not state.commands:
        return (
            BatchRepoResult(
                repo=repo,
                detected_image=state.image,
                commands_found=0,
                passed=0,
                failed=0,
                skipped=0,
                environment=0,
                verdict="Skipped: no setup commands found",
                first_failing_step=None,
                diagnosis_title="No known fix yet",
                total_duration=0.0,
                network_policy=network_policy,
                skip_reason="No shell commands found in the README.",
            ),
            [],
        )

    node_engine = node_engine_requirement(checkout)
    steps = plan_steps(state.commands, repo=str(checkout))
    if needs_node_prerequisite(checkout, state.image, state.commands):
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
    state.steps = steps

    with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
        run_result = run_commands(
            state.commands,
            image=state.image,
            repo=str(checkout),
            found_outside_section=found_outside_section,
            step_results=steps,
            timeout_seconds=timeout,
            node_prerequisite_timeout_seconds=node_prerequisite_timeout,
            cache=cache,
            keep_going=keep_going,
            probe_env=probe_env,
            node_engine=node_engine,
            project_root=checkout,
            network_policy=network_policy,
            work_size_mb=work_size_mb,
        )
    return (
        _result_from_steps(
            repo,
            state,
            checkout,
            found_outside_section,
            run_result,
            0.0,
            network_policy,
        )
    )


def _summary(
    results: list[BatchRepoResult],
    unknown_errors: list[dict[str, object]],
) -> dict[str, object]:
    diagnoses: dict[str, int] = {}
    for result in results:
        if (
            result.diagnosis_title != "No known fix yet"
            and result.failed + result.environment
        ):
            diagnoses[result.diagnosis_title] = (
                diagnoses.get(result.diagnosis_title, 0) + 1
            )
    common_diagnoses = [
        {"title": title, "count": count}
        for title, count in sorted(
            diagnoses.items(),
            key=lambda item: (-item[1], item[0].casefold()),
        )
    ]
    return {
        "repos_passed_fully": sum(
            result.verdict == "README steps passed" for result in results
        ),
        "repos_broke_at_readme_step": sum(
            result.verdict.startswith("README breaks at step") for result in results
        ),
        "repos_with_environment_problems": sum(
            result.environment > 0 for result in results
        ),
        "repos_with_no_commands": sum(
            result.verdict == "Skipped: no setup commands found" for result in results
        ),
        "repos_skipped_without_readme": sum(
            result.verdict == "Skipped: no README found" for result in results
        ),
        "tool_errors": sum(result.verdict == "tool error" for result in results),
        "most_common_diagnosis_titles": common_diagnoses,
        "no_known_fix_errors": unknown_errors,
    }


def build_batch_payload(
    results: list[BatchRepoResult],
    unknown_errors: list[dict[str, object]],
    network_policy: str = "on",
) -> dict[str, object]:
    """Build the stable JSON result shape and aggregate summary."""
    return {
        "network_policy": network_policy,
        "results": [asdict(result) for result in results],
        "summary": _summary(results, unknown_errors),
    }


def _markdown_cell(value: object) -> str:
    if value is None:
        return "-"
    return str(value).replace("|", r"\|").replace("\n", " ")


def render_markdown(payload: dict[str, object]) -> str:
    """Render the batch result table and summary as Markdown."""
    results = payload["results"]
    summary = payload["summary"]
    assert isinstance(results, list)
    assert isinstance(summary, dict)
    headers = [
        "Repo",
        "Network policy",
        "Detected image",
        "Commands found",
        "Passed",
        "Failed",
        "Skipped",
        "Environment",
        "Verdict",
        "First failing step",
        "Diagnosis title",
        "Confidence",
        "Total duration (s)",
        "Details",
    ]
    lines = [
        "# setup-doctor batch results",
        "",
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in results:
        assert isinstance(row, dict)
        details = row.get("skip_reason") or row.get("tool_error")
        values = [
            row["repo"],
            row["network_policy"],
            row["detected_image"],
            row["commands_found"],
            row["passed"],
            row["failed"],
            row["skipped"],
            row["environment"],
            row["verdict"],
            row["first_failing_step"],
            row["diagnosis_title"],
            row["diagnosis_confidence"],
            f"{row['total_duration']:.2f}",
            details,
        ]
        lines.append(
            "| " + " | ".join(_markdown_cell(value) for value in values) + " |"
        )

    common = summary["most_common_diagnosis_titles"]
    unknown = summary["no_known_fix_errors"]
    lines.extend(
        [
            "",
            "## Summary",
            "",
            f"- Network policy: {payload['network_policy']}",
            f"- Repos passed fully: {summary['repos_passed_fully']}",
            f"- Broke at a README step: {summary['repos_broke_at_readme_step']}",
            (
                "- Had environment problems: "
                f"{summary['repos_with_environment_problems']}"
            ),
            f"- Had no setup commands: {summary['repos_with_no_commands']}",
            f"- Skipped without a README: {summary['repos_skipped_without_readme']}",
            f"- Tool errors: {summary['tool_errors']}",
            "- Most common diagnosis titles: "
            + (
                ", ".join(f"{item['title']} ({item['count']})" for item in common)
                if common
                else "None"
            ),
            "",
            "## Errors with no known fix",
            "",
        ]
    )
    if unknown:
        for error in unknown:
            lines.extend(
                [
                    (
                        f"- **{_markdown_cell(error['repo'])}**, step "
                        f"{_markdown_cell(error['step'])}: "
                        f"`{_markdown_cell(error['command'])}`"
                    ),
                    "",
                    "  ```text",
                    *[
                        "  " + line
                        for line in str(error["output_tail"]).splitlines()
                    ],
                    "  ```",
                ]
            )
    else:
        lines.append("None.")
    return "\n".join(lines) + "\n"


def run_batch(
    repos: list[str],
    timeout: float = 600,
    cache: bool = False,
    probe_env: bool = False,
    keep_going: bool = False,
    network_policy: str = "on",
    work_size_mb: int = 2048,
    node_prerequisite_timeout: float = 900,
) -> tuple[dict[str, object], bool]:
    """Check each repository sequentially and retain partial results on Ctrl+C."""
    try:
        network_policy = NetworkPolicy(network_policy).value
    except ValueError as exc:
        raise ValueError("network_policy must be 'on' or 'off'.") from exc
    if work_size_mb <= 0:
        raise ValueError("work_size_mb must be greater than zero.")
    results: list[BatchRepoResult] = []
    unknown_errors: list[dict[str, object]] = []
    interrupted = False
    for repo in repos:
        started = time.monotonic()
        state = _RepoState()
        checkout: Path | None = None
        result: BatchRepoResult | None = None
        unknown: list[dict[str, object]] = []
        try:
            with tempfile.TemporaryDirectory(prefix="setup-doctor-batch-") as directory:
                checkout = Path(directory) / "checkout"
                result, unknown = _run_repository(
                    repo,
                    checkout,
                    state,
                    timeout,
                    node_prerequisite_timeout,
                    cache,
                    probe_env,
                    keep_going,
                    network_policy,
                    work_size_mb,
                )
            if result is not None:
                result.total_duration = time.monotonic() - started
                results.append(result)
            unknown_errors.extend(unknown)
        except KeyboardInterrupt:
            results.append(
                _tool_error_result(
                    repo,
                    state,
                    checkout,
                    "Interrupted by user.",
                    time.monotonic() - started,
                    network_policy,
                )
            )
            interrupted = True
            break
        except Exception as exc:  # noqa: BLE001
            results.append(
                _tool_error_result(
                    repo,
                    state,
                    checkout,
                    str(exc) or exc.__class__.__name__,
                    time.monotonic() - started,
                    network_policy,
                )
            )

    return (
        build_batch_payload(results, unknown_errors, network_policy),
        interrupted,
    )

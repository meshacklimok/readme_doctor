"""Run extracted setup commands in a disposable Docker container."""

import io
import os
import re
import shlex
import socket
import tarfile
import tempfile
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from importlib.metadata import version
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

import docker
import requests
import typer
from dulwich import errors as dulwich_errors
from dulwich import porcelain
from pathspec import PathSpec

from setup_doctor.diagnose import Diagnosis, diagnose


_COMMAND_TIMEOUT_SECONDS = 300
_LONG_RUNNING_PATTERNS = (
    re.compile(r"\brunserver\b", re.IGNORECASE),
    re.compile(r"\bflask\s+run\b", re.IGNORECASE),
    re.compile(r"\b(?:uvicorn|gunicorn)(?:\s|$)", re.IGNORECASE),
    re.compile(r"\bnpm\s+start\b|\bnpm\s+run\s+dev\b", re.IGNORECASE),
    re.compile(r"\b(?:npm|yarn|pnpm)\s+run\s+(?:watch|serve)\b", re.IGNORECASE),
    re.compile(r"(?:^|[;&|]\s*)serve(?:\s|$)", re.IGNORECASE),
    re.compile(r"\b(?:webpack|vite|next)\b[^\n]*--watch\b", re.IGNORECASE),
    re.compile(r"\b(?:cargo\s+watch|watchmedo\s+auto-restart)\b", re.IGNORECASE),
    re.compile(r"\bpython(?:3(?:\.\d+)?)?\s+-m\s+http\.server\b", re.IGNORECASE),
    re.compile(r"--watch(?:=|\s|$)", re.IGNORECASE),
)
_SKIPPED_DIRECTORIES = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "media",
}
_MAX_REPOSITORY_FILE_BYTES = 5 * 1024 * 1024
_ALWAYS_IGNORED_FILES = PathSpec.from_lines(
    "gitignore",
    [
        ".env",
        ".env.*",
        "*.pem",
        "*.key",
        "*.sqlite3",
        "db.sqlite3",
    ],
)


@dataclass
class _CommandResult:
    exit_code: Optional[int]
    output: str
    timed_out: bool = False
    diagnostic_output: str = ""


@dataclass
class StepResult:
    command: str
    status: str = "Not run"
    elapsed: float = 0.0
    exit_code: Optional[int] = None
    diagnosis: Optional[Diagnosis] = None
    output_tail: str = ""


@dataclass
class RunResult:
    steps: list[StepResult]
    completed: bool


def is_long_running_command(command: str) -> bool:
    """Return whether a command is a known server or watch-mode command."""
    return any(pattern.search(command) for pattern in _LONG_RUNNING_PATTERNS)


def _directory_aliases(directory: str) -> set[str]:
    normalized = directory.strip().rstrip("/")
    if normalized.startswith("./"):
        normalized = normalized[2:]
    aliases = {normalized} if normalized else set()
    basename = Path(normalized).name
    if basename:
        aliases.add(basename)
    return aliases


def _repo_name(repo: str) -> str:
    parsed = urlsplit(repo)
    repo_path = parsed.path or repo.rsplit(":", maxsplit=1)[-1]
    name = Path(repo_path.rstrip("/")).name
    return name[:-4] if name.endswith(".git") else name


def _clone_directory(command: str) -> Optional[str]:
    if re.search(r"&&|\|\||[;|]", command):
        return None
    try:
        parts = shlex.split(command)
    except ValueError:
        return None
    if len(parts) < 3 or parts[:2] != ["git", "clone"]:
        return None

    index = 2
    options_with_values = {
        "-b",
        "-c",
        "-o",
        "--branch",
        "--config",
        "--depth",
        "--filter",
        "--origin",
        "--upload-pack",
    }
    while index < len(parts) and parts[index].startswith("-"):
        if parts[index] in options_with_values:
            index += 2
        else:
            index += 1
    if index >= len(parts):
        return None
    if index + 1 < len(parts):
        return parts[index + 1]

    parsed = urlsplit(parts[index])
    clone_path = parsed.path or parts[index].rsplit(":", maxsplit=1)[-1]
    directory = Path(clone_path.rstrip("/")).name
    return directory[:-4] if directory.endswith(".git") else directory


def _cd_directory(command: str) -> Optional[str]:
    try:
        parts = shlex.split(command)
    except ValueError:
        return None
    if len(parts) == 2 and parts[0] == "cd":
        return parts[1]
    return None


def _contains_root_removal(command: str) -> bool:
    try:
        parts = shlex.split(command.replace("\\\n", " "))
    except ValueError:
        return bool(
            re.search(
                r"\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+(?:--\s+)?/(?:\s|$|[;&|])",
                command,
            )
        )
    for index, part in enumerate(parts[:-1]):
        if part != "rm":
            continue
        option_index = index + 1
        while option_index < len(parts) and parts[option_index] == "--":
            option_index += 1
        if option_index >= len(parts):
            continue
        option = parts[option_index]
        if not option.startswith("-") or "r" not in option or "f" not in option:
            continue
        path_index = option_index + 1
        if path_index < len(parts) and parts[path_index] == "--":
            path_index += 1
        if path_index < len(parts) and parts[path_index] == "/":
            return True
    return False


def _is_unsafe_command(command: str) -> bool:
    if _contains_root_removal(command):
        return True
    patterns = (
        r"(?:^|[\n;&|]\s*)git\s+(?:commit|push)\b",
        r"(?:^|[\n;&|]\s*)rm\s+-[^\s]*[rf][^\s]*\b",
        r"(?:^|[\n;&|]\s*)sudo\b",
        r"(?:^|[\n;&|]\s*)docker\s+run\b",
        r"\bcurl\b[^;\n]*\|\s*(?:sh|bash)\b",
    )
    return any(re.search(pattern, command, re.IGNORECASE) for pattern in patterns)


def plan_steps(
    commands: list[str],
    repo: Optional[str] = None,
    run_servers: bool = False,
    allow_unsafe: bool = False,
) -> list[StepResult]:
    """Mark known skipped commands before creating a Docker container."""
    steps = [StepResult(command=command) for command in commands]
    repo_aliases = _directory_aliases(_repo_name(repo)) if repo is not None else set()
    next_cd_aliases: set[str] = set()

    for step in steps:
        status: Optional[str] = None
        if repo is not None and next_cd_aliases:
            cd_directory = _cd_directory(step.command)
            if cd_directory is not None and (
                _directory_aliases(cd_directory) & next_cd_aliases
            ):
                status = "SKIPPED (repo already provided)"
            next_cd_aliases = set()

        if status is None and repo is not None:
            clone_directory = _clone_directory(step.command)
            if clone_directory is not None:
                status = "SKIPPED (repo already provided)"
                next_cd_aliases = repo_aliases | _directory_aliases(clone_directory)

        if status is None and _is_unsafe_command(step.command):
            if _contains_root_removal(step.command) or not allow_unsafe:
                status = "SKIPPED (unsafe or not a setup step)"

        if status is None and not run_servers and is_long_running_command(step.command):
            status = "SKIPPED (long running)"

        if status is not None:
            step.status = status
    return steps


class DockerUnavailableError(RuntimeError):
    """Raised when the Docker daemon cannot be reached."""


class ImagePullError(RuntimeError):
    """Raised when the requested Docker image cannot be pulled."""


class RepositoryError(RuntimeError):
    """Raised when the optional repository cannot be prepared or copied."""


class DockerExecutionError(RuntimeError):
    """Raised when Docker cannot create or run the setup container."""


def _create_client() -> docker.DockerClient:
    client: Optional[docker.DockerClient] = None
    try:
        client = docker.from_env()
        client.ping()
        return client
    except (docker.errors.DockerException, requests.exceptions.RequestException) as exc:
        if client is not None:
            try:
                client.close()
            except docker.errors.DockerException as close_error:
                raise DockerUnavailableError(
                    "Docker is unavailable, and its client could not be closed: "
                    f"{close_error}"
                ) from exc
        raise DockerUnavailableError(
            "Docker is unavailable. Install Docker and make sure its daemon is running."
        ) from exc


def _repository_archive(repo: str) -> tuple[bytes, int, int, int]:
    if repo.startswith(("https://", "http://")):
        try:
            with tempfile.TemporaryDirectory() as temporary_directory:
                checkout = Path(temporary_directory) / "checkout"
                porcelain.clone(repo, str(checkout))
                return _archive_directory(checkout)
        except (
            OSError,
            ValueError,
            tarfile.TarError,
            dulwich_errors.ChecksumMismatch,
            dulwich_errors.FileFormatException,
            dulwich_errors.GitProtocolError,
            dulwich_errors.MissingCommitError,
            dulwich_errors.NotGitRepository,
            dulwich_errors.ObjectMissing,
            dulwich_errors.WrongObjectException,
        ) as exc:
            raise RepositoryError(f"Could not clone repository {repo}: {exc}") from exc

    if "://" in repo or repo.startswith("git@"):
        raise RepositoryError(
            "Only HTTP(S) Git URLs are supported. "
            "Use an HTTP(S) URL or a local repository path."
        )

    repo_path = Path(repo).expanduser()
    if not repo_path.is_dir():
        raise RepositoryError(f"Repository path is not a directory: {repo_path}")
    try:
        return _archive_directory(repo_path.resolve())
    except (OSError, tarfile.TarError) as exc:
        raise RepositoryError(f"Could not read repository {repo_path}: {exc}") from exc


def _count_files(directory: Path) -> int:
    count = 0
    for root, directories, filenames in os.walk(directory, followlinks=False):
        root_path = Path(root)
        directories[:] = [
            name for name in directories if not (root_path / name).is_symlink()
        ]
        count += sum(not (root_path / name).is_symlink() for name in filenames)
    return count


def _archive_directory(directory: Path) -> tuple[bytes, int, int, int]:
    archive_buffer = io.BytesIO()
    skipped_files = 0
    copied_files = 0
    copied_bytes = 0
    ignore_file = directory / ".gitignore"
    ignored_paths = (
        PathSpec.from_lines("gitignore", ignore_file.read_text(encoding="utf-8").splitlines())
        if ignore_file.is_file()
        else PathSpec.from_lines("gitignore", [])
    )
    with tarfile.open(fileobj=archive_buffer, mode="w") as archive:
        for root, directories, filenames in os.walk(directory, followlinks=False):
            root_path = Path(root)
            retained_directories = []
            for name in directories:
                item = root_path / name
                if item.is_symlink():
                    skipped_files += _count_files(item)
                    continue
                relative_path = item.relative_to(directory).as_posix()
                if (
                    name in _SKIPPED_DIRECTORIES
                    or _ALWAYS_IGNORED_FILES.match_file(relative_path + "/")
                    or ignored_paths.match_file(relative_path + "/")
                ):
                    skipped_files += _count_files(item)
                else:
                    retained_directories.append(name)
            directories[:] = retained_directories

            for name in directories:
                item = root_path / name
                archive.add(
                    item,
                    arcname=item.relative_to(directory).as_posix(),
                    recursive=False,
                )
            for name in filenames:
                item = root_path / name
                relative_path = item.relative_to(directory).as_posix()
                if item.is_symlink():
                    skipped_files += 1
                elif (
                    _ALWAYS_IGNORED_FILES.match_file(relative_path)
                    or ignored_paths.match_file(relative_path)
                    or item.stat().st_size > _MAX_REPOSITORY_FILE_BYTES
                ):
                    skipped_files += 1
                else:
                    archive.add(
                        item,
                        arcname=relative_path,
                        recursive=False,
                    )
                    copied_files += 1
                    copied_bytes += item.stat().st_size

    return archive_buffer.getvalue(), skipped_files, copied_files, copied_bytes


def _output_text(output: object) -> str:
    if isinstance(output, bytes):
        return output.decode("utf-8", errors="replace")
    if isinstance(output, str):
        return output
    return ""


class _OutputBuffer:
    def __init__(self) -> None:
        self.lines: deque[str] = deque(maxlen=20)
        self.pending_line = ""
        self.diagnostic_output = ""

    def add(self, text: str) -> None:
        self.diagnostic_output = (self.diagnostic_output + text)[-4096:]
        lines = (self.pending_line + text).split("\n")
        self.pending_line = lines.pop()
        self.lines.extend(line.rstrip("\r") for line in lines)

    def finish(self) -> tuple[str, str]:
        if self.pending_line:
            self.lines.append(self.pending_line.rstrip("\r"))
            self.pending_line = ""
        return "\n".join(self.lines), self.diagnostic_output


class _PersistentShell:
    """Keep shell state alive between command steps in one container."""

    def __init__(self, container: docker.models.containers.Container) -> None:
        self.container = container
        self.socket = None
        self._socket_wrapper: Optional[object] = None
        self.buffer = ""
        self._last_diagnostic_output = ""
        token = uuid.uuid4().hex
        self.ready_marker = f"__SETUP_DOCTOR_READY_{token}__"
        self.status_marker = f"__SETUP_DOCTOR_STEP_{token}__"

        api = container.client.api
        exec_id = api.exec_create(
            container.id,
            cmd=[
                "/bin/bash",
                "--noprofile",
                "--norc",
                "-c",
                "stty -echo; "
                f"printf '\\n{self.ready_marker}:ready\\n'; "
                "exec /bin/bash --noprofile --norc -s",
            ],
            stdin=True,
            stdout=True,
            stderr=True,
            tty=True,
            workdir="/work",
        )["Id"]
        socket_wrapper = api.exec_start(exec_id, tty=True, socket=True)
        self._socket_wrapper = socket_wrapper
        self.socket = getattr(socket_wrapper, "_sock", socket_wrapper)
        try:
            self.socket.settimeout(None)
            _, ready_status = self._read_until(
                self.ready_marker,
                timeout=10,
                output_buffer=_OutputBuffer(),
            )
        except (OSError, socket.timeout) as exc:
            self.close()
            raise DockerExecutionError(
                f"Could not start the persistent container shell: {exc}"
            ) from exc
        if ready_status != "ready":
            self.close()
            raise DockerExecutionError("Could not start the persistent container shell.")

    def _read_until(
        self,
        marker: str,
        timeout: float,
        output_buffer: _OutputBuffer,
    ) -> tuple[str, Optional[str]]:
        deadline = time.monotonic() + timeout
        while True:
            marker_index = self.buffer.find(marker)
            if marker_index >= 0:
                status_start = marker_index + len(marker)
                newline_index = self.buffer.find("\n", status_start)
                if newline_index >= 0:
                    output_buffer.add(self.buffer[:marker_index])
                    status = self.buffer[status_start:newline_index].strip().lstrip(":")
                    self.buffer = self.buffer[newline_index + 1 :]
                    output, diagnostic = output_buffer.finish()
                    self._last_diagnostic_output = diagnostic
                    return output, status

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise socket.timeout()
            self.socket.settimeout(remaining)
            try:
                chunk = self.socket.recv(4096)
            except socket.timeout:
                output_buffer.add(self.buffer)
                self.buffer = ""
                raise
            if not chunk:
                output_buffer.add(self.buffer)
                self.buffer = ""
                output, diagnostic = output_buffer.finish()
                self._last_diagnostic_output = diagnostic
                return output, None

            self.buffer += chunk.decode("utf-8", errors="replace")
            marker_index = self.buffer.find(marker)
            if marker_index < 0:
                safe_end = max(0, len(self.buffer) - len(marker) - 16)
                if safe_end:
                    output_buffer.add(self.buffer[:safe_end])
                    self.buffer = self.buffer[safe_end:]

    def run(self, command: str) -> _CommandResult:
        output_buffer = _OutputBuffer()
        try:
            self.socket.settimeout(None)
            self.socket.sendall(
                (
                    f"{command}\n"
                    "__setup_doctor_status=$?\n"
                    f"printf '\\n{self.status_marker}:%s\\n' "
                    '"$__setup_doctor_status"\n'
                ).encode()
            )
            output, status = self._read_until(
                self.status_marker,
                timeout=_COMMAND_TIMEOUT_SECONDS,
                output_buffer=output_buffer,
            )
        except socket.timeout:
            try:
                self.container.kill()
            except docker.errors.DockerException as exc:
                raise DockerExecutionError(
                    f"Could not stop timed-out command: {exc}"
                ) from exc
            output, diagnostic = output_buffer.finish()
            return _CommandResult(
                exit_code=124,
                output=output,
                timed_out=True,
                diagnostic_output=diagnostic,
            )
        except OSError as exc:
            raise DockerExecutionError(
                f"Could not communicate with the persistent container shell: {exc}"
            ) from exc

        diagnostic = getattr(self, "_last_diagnostic_output", "")
        try:
            exit_code = int(status) if status is not None else 1
        except ValueError:
            exit_code = 1
        return _CommandResult(
            exit_code=exit_code,
            output=output,
            diagnostic_output=diagnostic,
        )

    def close(self) -> None:
        if self._socket_wrapper is not None:
            response = getattr(self._socket_wrapper, "_response", None)
            close = getattr(self._socket_wrapper, "close", None)
            try:
                if response is not None:
                    response.close()
            finally:
                if close is not None:
                    close()


def _report_failure(
    command: str,
    exit_code: Optional[int],
    output: object,
    elapsed: float,
    timed_out: bool = False,
    diagnostic_output: Optional[str] = None,
) -> Optional[Diagnosis]:
    if timed_out:
        typer.echo(
            f"[FAIL] {command} ({elapsed:.2f}s) - "
            f"timed out after {_COMMAND_TIMEOUT_SECONDS} seconds."
        )
    else:
        typer.echo(f"[FAIL] {command} ({elapsed:.2f}s)")

    typer.echo(f"Exit code: {exit_code if exit_code is not None else 'unknown'}")
    lines = _output_text(output).splitlines()
    output_tail = "\n".join(lines[-20:])
    diagnosis = (
        diagnose(
            command,
            exit_code,
            diagnostic_output if diagnostic_output is not None else _output_text(output),
        )
        if exit_code is not None
        else None
    )
    if diagnosis is None:
        typer.echo("No known fix yet")
    else:
        typer.echo(f"Problem: {diagnosis.title}")
        typer.echo(f"Why: {diagnosis.explanation}")
        typer.echo(f"Try: {diagnosis.fix}")
    typer.echo("Last 20 lines of output:")
    typer.echo(output_tail if output_tail else "(no output)")
    return diagnosis


def _code_block(text: str) -> list[str]:
    longest_backtick_run = max(
        (len(run) for run in re.findall(r"`+", text)),
        default=0,
    )
    fence = "`" * max(3, longest_backtick_run + 1)
    return [f"{fence}text", text, fence]


def write_report(
    report_path: Path,
    steps: list[StepResult],
    found_outside_section: bool = False,
    run_completed: bool = False,
    image: str = "unknown",
) -> None:
    report_lines = [
        "# setup-doctor run report",
        "",
        f"- Image: `{image}`",
        f"- Date: {datetime.now().astimezone().date().isoformat()}",
        f"- setup-doctor version: {version('setup-doctor')}",
        "",
    ]
    if found_outside_section:
        report_lines.extend(
            [
                "Shell commands were found outside an install section.",
                "",
            ]
        )
    for index, step in enumerate(steps, start=1):
        report_lines.extend(
            [
                f"## Step {index}: {step.status}",
                "",
                "**Command:**",
                "",
                *_code_block(step.command),
                "",
                f"- Duration: {step.elapsed:.2f}s",
                "",
            ]
        )
        if step.status == "FAIL":
            report_lines.extend(
                [
                    f"- Exit code: {step.exit_code if step.exit_code is not None else 'unknown'}",
                    "",
                ]
            )
        if step.diagnosis is not None:
            report_lines.extend(
                [
                    f"- Problem: {step.diagnosis.title}",
                    f"- Why: {step.diagnosis.explanation}",
                    f"- Try: {step.diagnosis.fix}",
                    "",
                ]
            )
        elif step.status == "FAIL":
            report_lines.extend(["No known fix yet.", ""])
        output_tail = "\n".join(step.output_tail.splitlines()[-15:])
        report_lines.extend(
            [
                "**Last 15 lines of output:**",
                "",
                *_code_block(output_tail or "(no output)"),
                "",
            ]
        )

    passed = sum(step.status == "PASS" for step in steps)
    failed = sum(step.status == "FAIL" for step in steps)
    skipped = sum(step.status.startswith("SKIPPED") for step in steps)
    report_lines.extend(
        [
            "## Summary",
            "",
            f"- Passed: {passed}",
            f"- Failed: {failed}",
            f"- Skipped: {skipped}",
            "",
        ]
    )
    if failed:
        failed_step = next(
            index for index, step in enumerate(steps, start=1) if step.status == "FAIL"
        )
        report_lines.append(f"Verdict: Setup breaks at step {failed_step}")
    elif (
        not run_completed
        or found_outside_section
        or not steps
        or any(step.status.startswith("Not run") for step in steps)
    ):
        report_lines.append(
            "Verdict: Run did not complete. No verdict."
        )
    else:
        report_lines.append("Verdict: A newcomer could follow this README")

    report_path.write_text("\n".join(report_lines), encoding="utf-8")


def run_commands(
    commands: list[str],
    image: str,
    repo: Optional[str] = None,
    report_path: Optional[Path] = None,
    run_servers: bool = False,
    found_outside_section: bool = False,
    step_results: Optional[list[StepResult]] = None,
    allow_unsafe: bool = False,
) -> RunResult:
    """Run commands sequentially in one resource-limited container."""
    planned_steps = plan_steps(
        commands,
        repo=repo,
        run_servers=run_servers,
        allow_unsafe=allow_unsafe,
    )
    steps = step_results if step_results is not None else planned_steps
    if step_results is not None:
        if len(step_results) != len(planned_steps):
            raise ValueError("step_results must match the commands list.")
        for step, planned_step in zip(step_results, planned_steps):
            if step.status == "Not run" and planned_step.status != "Not run":
                step.status = planned_step.status
    client: Optional[docker.DockerClient] = None
    container: Optional[docker.models.containers.Container] = None
    shell: Optional[_PersistentShell] = None

    for step in steps:
        if step.status.startswith("SKIPPED"):
            typer.echo(f"[{step.status}] {step.command}")

    if not any(step.status == "Not run" for step in steps):
        if report_path is not None:
            write_report(
                report_path,
                steps,
                found_outside_section,
                run_completed=True,
                image=image,
            )
        return RunResult(steps=steps, completed=True)

    run_completed = False
    try:
        repo_archive: Optional[bytes] = None
        skipped_file_count = 0
        copied_file_count = 0
        copied_byte_count = 0
        if repo is not None:
            (
                repo_archive,
                skipped_file_count,
                copied_file_count,
                copied_byte_count,
            ) = _repository_archive(repo)
        client = _create_client()
        try:
            client.images.pull(image)
        except docker.errors.DockerException as exc:
            raise ImagePullError(f"Could not pull Docker image {image}: {exc}") from exc

        try:
            container = client.containers.create(
                image,
                command=["sleep", "infinity"],
                mem_limit="1g",
                nano_cpus=1_000_000_000,
                privileged=False,
            )
            container.start()
            # /work cannot be the working directory until this command creates it.
            mkdir_result = container.exec_run(
                ["mkdir", "-p", "/work"],
                workdir="/",
            )
            if mkdir_result.exit_code != 0:
                details = _output_text(mkdir_result.output).strip()
                raise DockerExecutionError(
                    f"Could not create /work in the container: {details or 'mkdir failed'}"
                )
            if repo_archive is not None:
                try:
                    copied = container.put_archive("/work", repo_archive)
                except docker.errors.DockerException as exc:
                    raise RepositoryError(
                        f"Could not copy the repo into the container.\nDocker details: {exc}"
                    ) from exc
                if not copied:
                    raise RepositoryError(
                        "Could not copy the repo into the container.\n"
                        "Docker details: put_archive returned no success."
                    )
            if repo is not None:
                typer.echo(
                    f"Copied {copied_file_count} "
                    f"{'file' if copied_file_count == 1 else 'files'} "
                    f"({copied_byte_count} bytes); skipped {skipped_file_count} "
                    f"{'file' if skipped_file_count == 1 else 'files'}."
                )
        except RepositoryError:
            raise
        except docker.errors.DockerException as exc:
            raise DockerExecutionError(f"Could not prepare the Docker container: {exc}") from exc

        try:
            shell = _PersistentShell(container)
        except (docker.errors.DockerException, requests.exceptions.RequestException) as exc:
            raise DockerExecutionError(
                f"Could not start the persistent container shell: {exc}"
            ) from exc
        for index, step in enumerate(steps):
            if step.status != "Not run":
                continue
            started_at = time.monotonic()
            try:
                result = shell.run(step.command)
            except (docker.errors.DockerException, requests.exceptions.RequestException) as exc:
                raise DockerExecutionError(
                    f"Could not execute command in Docker: {exc}"
                ) from exc

            elapsed = time.monotonic() - started_at
            step.elapsed = elapsed
            if result.exit_code == 0:
                step.status = "PASS"
                step.exit_code = result.exit_code
                step.output_tail = result.output
                typer.echo(f"[PASS] {step.command} ({elapsed:.2f}s)")
                continue

            step.status = "FAIL"
            step.exit_code = result.exit_code
            step.output_tail = result.output
            step.diagnosis = _report_failure(
                step.command,
                result.exit_code,
                result.output,
                elapsed,
                timed_out=result.timed_out,
                diagnostic_output=result.diagnostic_output,
            )
            for blocked_step in steps[index + 1 :]:
                if blocked_step.status == "Not run":
                    blocked_step.status = f"Not run (blocked by step {index + 1})"
                    typer.echo(
                        f"[NOT RUN] {blocked_step.command} "
                        f"(blocked by step {index + 1})"
                    )
            break
        run_completed = True
    finally:
        if shell is not None:
            try:
                shell.close()
            except Exception as exc:
                run_completed = False
                typer.echo(f"Warning: could not close container shell: {exc}", err=True)
        if container is not None:
            try:
                container.remove(force=True)
            except Exception as exc:
                run_completed = False
                typer.echo(f"Warning: could not remove Docker container: {exc}", err=True)
        if client is not None:
            try:
                client.close()
            except Exception as exc:
                run_completed = False
                typer.echo(f"Warning: could not close Docker client: {exc}", err=True)
        if report_path is not None:
            write_report(
                report_path,
                steps,
                found_outside_section,
                run_completed=run_completed,
                image=image,
            )
    return RunResult(steps=steps, completed=run_completed)

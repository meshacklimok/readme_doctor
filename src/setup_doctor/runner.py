"""Run extracted setup commands in a disposable Docker container."""

import io
import os
import re
import socket
import tarfile
import tempfile
import time
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import docker
import requests
import typer
from dulwich import errors as dulwich_errors
from dulwich import porcelain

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
}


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


def is_long_running_command(command: str) -> bool:
    """Return whether a command is a known server or watch-mode command."""
    return any(pattern.search(command) for pattern in _LONG_RUNNING_PATTERNS)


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


def _repository_archive(repo: str) -> tuple[bytes, int]:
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


def _is_excluded_file(name: str) -> bool:
    return name == ".env" or name.startswith(".env.") or name.endswith((".pem", ".key"))


def _count_files(directory: Path) -> int:
    count = 0
    for root, directories, filenames in os.walk(directory, followlinks=False):
        root_path = Path(root)
        directories[:] = [
            name for name in directories if not (root_path / name).is_symlink()
        ]
        count += sum(not (root_path / name).is_symlink() for name in filenames)
    return count


def _archive_directory(directory: Path) -> tuple[bytes, int]:
    archive_buffer = io.BytesIO()
    skipped_files = 0
    with tarfile.open(fileobj=archive_buffer, mode="w") as archive:
        for root, directories, filenames in os.walk(directory, followlinks=False):
            root_path = Path(root)
            retained_directories = []
            for name in directories:
                item = root_path / name
                if item.is_symlink():
                    continue
                if (
                    name in _SKIPPED_DIRECTORIES
                    or name == ".env"
                    or name.startswith(".env.")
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
                if _is_excluded_file(name):
                    skipped_files += 1
                elif not item.is_symlink():
                    archive.add(
                        item,
                        arcname=item.relative_to(directory).as_posix(),
                        recursive=False,
                    )

    return archive_buffer.getvalue(), skipped_files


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
        self.buffer = ""
        self._last_diagnostic_output = ""
        token = uuid.uuid4().hex
        self.ready_marker = f"__SETUP_DOCTOR_READY_{token}__"
        self.status_marker = f"__SETUP_DOCTOR_STEP_{token}__"

        api = container.client.api
        exec_id = api.exec_create(
            container.id,
            cmd=["/bin/bash", "--noprofile", "--norc", "-s"],
            stdin=True,
            stdout=True,
            stderr=True,
            tty=True,
            workdir="/work",
        )["Id"]
        self.socket = api.exec_start(exec_id, tty=True, socket=True)
        try:
            self.socket.settimeout(None)
            self.socket.sendall(
                f"stty -echo; printf '\\n{self.ready_marker}:ready\\n'\n".encode()
            )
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
        if self.socket is not None:
            self.socket.close()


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


def _write_report(
    report_path: Path,
    steps: list[StepResult],
    found_outside_section: bool = False,
) -> None:
    report_lines = ["# setup-doctor run report", ""]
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
            ]
        )
        if step.status != "Not run":
            report_lines.extend(
                [
                    f"- Duration: {step.elapsed:.2f}s",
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
        if step.status == "FAIL":
            report_lines.extend(
                [
                    "**Last 20 lines of output:**",
                    "",
                    *_code_block(step.output_tail or "(no output)"),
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
    elif found_outside_section:
        report_lines.append(
            "Verdict: Commands were found outside an install section; "
            "this is not a setup pass."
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
) -> list[StepResult]:
    """Run commands sequentially in one resource-limited container."""
    steps = [StepResult(command=command) for command in commands]
    client: Optional[docker.DockerClient] = None
    container: Optional[docker.models.containers.Container] = None
    shell: Optional[_PersistentShell] = None

    for step in steps:
        if not run_servers and is_long_running_command(step.command):
            step.status = "SKIPPED (long running)"
            typer.echo(f"[SKIPPED (long running)] {step.command}")

    if not any(step.status == "Not run" for step in steps):
        if report_path is not None:
            _write_report(report_path, steps, found_outside_section)
        return steps

    try:
        repo_archive: Optional[bytes] = None
        skipped_file_count = 0
        if repo is not None:
            repo_archive, skipped_file_count = _repository_archive(repo)
        client = _create_client()
        try:
            client.images.pull(image)
        except docker.errors.DockerException as exc:
            raise ImagePullError(f"Could not pull Docker image {image}: {exc}") from exc

        try:
            container = client.containers.create(
                image,
                command=[
                    "python",
                    "-c",
                    "import os, time; os.makedirs('/work', exist_ok=True); time.sleep(10**9)",
                ],
                mem_limit="1g",
                nano_cpus=1_000_000_000,
                privileged=False,
            )
            container.start()
            if repo_archive is not None and not container.put_archive("/work", repo_archive):
                raise RepositoryError("Docker could not copy the repository into /work.")
            if repo is not None:
                typer.echo(
                    f"Skipped {skipped_file_count} files while copying the repository."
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
        for step in steps:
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
            break
        return steps
    finally:
        if shell is not None:
            try:
                shell.close()
            except OSError as exc:
                typer.echo(f"Warning: could not close container shell: {exc}", err=True)
        if container is not None:
            try:
                container.remove(force=True)
            except docker.errors.DockerException as exc:
                typer.echo(f"Warning: could not remove Docker container: {exc}", err=True)
        if client is not None:
            try:
                client.close()
            except docker.errors.DockerException as exc:
                typer.echo(f"Warning: could not close Docker client: {exc}", err=True)
        if report_path is not None:
            _write_report(report_path, steps, found_outside_section)

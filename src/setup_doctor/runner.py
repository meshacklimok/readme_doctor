"""Run extracted setup commands in a disposable Docker container."""

import io
import os
import tarfile
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import docker
import requests
import typer
from dulwich import errors as dulwich_errors
from dulwich import porcelain


_COMMAND_TIMEOUT_SECONDS = 300


@dataclass
class _CommandResult:
    exit_code: Optional[int]
    output: str
    timed_out: bool = False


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


def _repository_archive(repo: str) -> bytes:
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
        "Only HTTP(S) Git URLs are supported. Use an HTTP(S) URL or a local repository path."
        )

    repo_path = Path(repo).expanduser()
    if not repo_path.is_dir():
        raise RepositoryError(f"Repository path is not a directory: {repo_path}")
    try:
        return _archive_directory(repo_path.resolve())
    except (OSError, tarfile.TarError) as exc:
        raise RepositoryError(f"Could not read repository {repo_path}: {exc}") from exc


def _archive_directory(directory: Path) -> bytes:
    archive_buffer = io.BytesIO()
    with tarfile.open(fileobj=archive_buffer, mode="w") as archive:
        for root, directories, filenames in os.walk(directory, followlinks=False):
            root_path = Path(root)
            directories[:] = [
                name
                for name in directories
                if name != ".git" and not (root_path / name).is_symlink()
            ]

            for name in directories:
                item = root_path / name
                archive.add(
                    item,
                    arcname=item.relative_to(directory).as_posix(),
                    recursive=False,
                )
            for name in filenames:
                item = root_path / name
                if name != ".git" and not item.is_symlink():
                    archive.add(
                        item,
                        arcname=item.relative_to(directory).as_posix(),
                        recursive=False,
                    )

    return archive_buffer.getvalue()


def _output_text(output: object) -> str:
    if isinstance(output, bytes):
        return output.decode("utf-8", errors="replace")
    if isinstance(output, str):
        return output
    return ""


def _exec_command(
    container: docker.models.containers.Container, command: str
) -> _CommandResult:
    api = container.client.api
    exec_id = api.exec_create(
        container.id,
        cmd=["/bin/sh", "-lc", command],
        stdout=True,
        stderr=True,
        workdir="/work",
    )["Id"]
    output_lines: deque[str] = deque(maxlen=20)
    output_lock = threading.Lock()
    stream_finished = threading.Event()
    stream_errors: list[Exception] = []

    def collect_output() -> None:
        pending_line = ""
        try:
            stream = api.exec_start(exec_id, stream=True, tty=False)
            try:
                for chunk in stream:
                    lines = (pending_line + _output_text(chunk)).split("\n")
                    pending_line = lines.pop()
                    with output_lock:
                        output_lines.extend(line.rstrip("\r") for line in lines)
            finally:
                stream.close()
            if pending_line:
                with output_lock:
                    output_lines.append(pending_line.rstrip("\r"))
        except (docker.errors.DockerException, requests.exceptions.RequestException) as exc:
            stream_errors.append(exc)
        finally:
            stream_finished.set()

    stream_thread = threading.Thread(target=collect_output, daemon=True)
    stream_thread.start()
    if not stream_finished.wait(_COMMAND_TIMEOUT_SECONDS):
        try:
            container.kill()
        except docker.errors.DockerException as exc:
            raise DockerExecutionError(f"Could not stop timed-out command: {exc}") from exc
        stream_finished.wait(5)
        with output_lock:
            output = "\n".join(output_lines)
        return _CommandResult(exit_code=124, output=output, timed_out=True)

    if stream_errors:
        raise DockerExecutionError(f"Could not read command output: {stream_errors[0]}")

    try:
        status = api.exec_inspect(exec_id)
    except docker.errors.DockerException as exc:
        raise DockerExecutionError(f"Could not read command exit status: {exc}") from exc

    with output_lock:
        output = "\n".join(output_lines)
    return _CommandResult(exit_code=status.get("ExitCode"), output=output)


def _report_failure(
    command: str,
    exit_code: Optional[int],
    output: object,
    elapsed: float,
    timed_out: bool = False,
) -> None:
    if timed_out:
        typer.echo(
            f"[FAIL] {command} ({elapsed:.2f}s) - "
            f"timed out after {_COMMAND_TIMEOUT_SECONDS} seconds."
        )
    else:
        typer.echo(f"[FAIL] {command} ({elapsed:.2f}s)")

    typer.echo(f"Exit code: {exit_code if exit_code is not None else 'unknown'}")
    lines = _output_text(output).splitlines()
    typer.echo("Last 20 lines of output:")
    typer.echo("\n".join(lines[-20:]) if lines else "(no output)")


def run_commands(commands: list[str], image: str, repo: Optional[str] = None) -> bool:
    """Run commands sequentially in one resource-limited container."""
    repo_archive = _repository_archive(repo) if repo is not None else None
    client = _create_client()
    container: Optional[docker.models.containers.Container] = None

    try:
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
        except RepositoryError:
            raise
        except docker.errors.DockerException as exc:
            raise DockerExecutionError(f"Could not prepare the Docker container: {exc}") from exc

        for command in commands:
            started_at = time.monotonic()
            try:
                result = _exec_command(container, command)
            except (docker.errors.DockerException, requests.exceptions.RequestException) as exc:
                raise DockerExecutionError(f"Could not execute command in Docker: {exc}") from exc

            elapsed = time.monotonic() - started_at
            if result.exit_code == 0:
                typer.echo(f"[PASS] {command} ({elapsed:.2f}s)")
                continue

            _report_failure(
                command,
                result.exit_code,
                result.output,
                elapsed,
                timed_out=result.timed_out,
            )
            return False
        return True
    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except docker.errors.DockerException as exc:
                typer.echo(f"Warning: could not remove Docker container: {exc}", err=True)
        try:
            client.close()
        except docker.errors.DockerException as exc:
            typer.echo(f"Warning: could not close Docker client: {exc}", err=True)

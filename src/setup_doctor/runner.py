"""Run extracted setup commands in a disposable Docker container."""

import io
import hashlib
import math
import os
import posixpath
import re
import shlex
import signal
import socket
import sys
import tarfile
import tempfile
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from importlib.metadata import version
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

import docker
import requests
import typer
from dulwich import errors as dulwich_errors
from dulwich import porcelain
from pathspec import PathSpec

from setup_doctor.diagnose import (
    Diagnosis,
    diagnose,
    missing_environment_variable,
)


_COMMAND_TIMEOUT_SECONDS = 300
_NODE_PREREQUISITE_TIMEOUT_SECONDS = 900
_DOCKER_API_TIMEOUT_FLOOR_SECONDS = 60
_DOCKER_API_TIMEOUT_GRACE_SECONDS = 10
_NODE_POLL_API_TIMEOUT_SECONDS = 15
_NODE_PROGRESS_INTERVAL_SECONDS = 5
_NON_INTERACTIVE_PROGRESS_INTERVAL_SECONDS = 30
_OUTPUT_IDLE_TIMEOUT_SECONDS = 60
_READ_POLL_SECONDS = 1.0
_DEFAULT_WORK_SIZE_MB = 2048
_TMPFS_SIZE = "256m"
_PID_LIMIT = 512
_SETUP_USER = "sdoctor"
_NETWORK_DISABLED_TITLE = "The container has no network access (--network off)"
_NETWORK_DISABLED_VERDICT = (
    "Setup incomplete: network disabled; steps that need downloads were not tested"
)
_SETUP_UID = 10000
_SETUP_GID = 10000
_MAX_CAPTURED_OUTPUT_LINES = 200
_MAX_OUTPUT_LINE_CHARS = 16384
_OUTPUT_PATH_PATTERN = re.compile(
    r"""(?P<quote>['"])/[^'"\r\n]*(?P=quote)|"""
    r"""(?<![\w'"])/(?:[^/\s:'"]+/)*[^/\s:'"]+"""
)
_ANSI_ESCAPE_PATTERN = re.compile(r"\x1b\[[?0-9;]*[a-zA-Z]")
_CACHE_VOLUMES = {
    "setup-doctor-pip-cache": "/home/sdoctor/.cache/pip",
    "setup-doctor-npm-cache": "/home/sdoctor/.npm",
}
_SETUP_DOCTOR_LABEL = "setup-doctor"
_ENV_PROBE_PLACEHOLDER = "setup-doctor-placeholder"
_MAX_ENV_PROBES = 15
_NODE_PREREQUISITE_COMMAND = (
    "apt-get update && apt-get install -y --no-install-recommends nodejs npm"
)
_NODE_PREREQUISITE_CAPABILITIES = [
    "CHOWN",
    "SETUID",
    "SETGID",
    "DAC_OVERRIDE",
    "FOWNER",
]
_NODE_PREREQUISITE_IMAGE = "setup-doctor/node-prerequisite"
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
    last_output_age: Optional[float] = None
    timeout_kind: str = "command"


@dataclass
class StepResult:
    command: str
    status: str = "Not run"
    elapsed: float = 0.0
    exit_code: Optional[int] = None
    diagnosis: Optional[Diagnosis] = None
    output_tail: str = ""
    source_command: Optional[str] = None
    display_label: Optional[str] = None
    ran_despite_failure: bool = False
    is_prerequisite: bool = False
    passed_with_placeholders: bool = False
    used_placeholder_variables: bool = False
    probed_variables: list[str] = field(default_factory=list)
    component: Optional[str] = None
    component_type: Optional[str] = None
    working_directory: Optional[str] = None
    node_requirement_documented: bool = False


@dataclass
class RunResult:
    steps: list[StepResult]
    completed: bool
    probed_variables: list[str] = field(default_factory=list)
    node_version_warning: Optional[str] = None
    work_size_enforcement: str = "not-applied"
    monitor_warnings: list[str] = field(default_factory=list)


class NetworkPolicy(str, Enum):
    ON = "on"
    OFF = "off"


@dataclass(frozen=True)
class _NodeImagePreparation:
    image: Optional[str]
    output: str = ""
    cached: bool = False
    tool_error: bool = False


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
    if not repo.startswith(("http://", "https://")) and not repo.startswith("git@"):
        return Path(repo).expanduser().resolve().name
    parsed = urlsplit(repo)
    repo_path = parsed.path or repo.rsplit(":", maxsplit=1)[-1]
    name = Path(repo_path.rstrip("/")).name
    return name[:-4] if name.endswith(".git") else name


def _local_repo_path(repo: str) -> Optional[Path]:
    if repo.startswith(("http://", "https://")) or repo.startswith("git@"):
        return None
    return Path(repo).expanduser().resolve()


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


def _normalized_cd_target(target: str) -> str:
    return posixpath.normpath(target.replace("\\", "/"))


def _repo_subpath_exists(repo_root: Optional[Path], subpath: str) -> bool:
    if repo_root is None or not subpath or subpath.startswith("/"):
        return False
    root = repo_root.resolve()
    if subpath == ".":
        return root.is_dir()
    relative_path = Path(subpath)
    if any(part in _SKIPPED_DIRECTORIES for part in relative_path.parts):
        return False
    candidate_path = root / relative_path
    if any(
        (root / Path(*relative_path.parts[:index])).is_symlink()
        for index in range(1, len(relative_path.parts) + 1)
    ):
        return False
    candidate = candidate_path.resolve()
    if not candidate.is_relative_to(root) or not candidate.is_dir():
        return False

    ignored_paths = PathSpec.from_lines(
        "gitignore",
        (root / ".gitignore").read_text(encoding="utf-8").splitlines()
        if (root / ".gitignore").is_file()
        else [],
    )
    ignored_target = relative_path.as_posix().rstrip("/") + "/"
    return not (
        _ALWAYS_IGNORED_FILES.match_file(ignored_target)
        or ignored_paths.match_file(ignored_target)
    )


def _work_directory_after_cd(
    current_directory: str,
    target: str,
) -> Optional[str]:
    if target == "/work":
        return "."
    if target.startswith("/work/"):
        target = target[len("/work/") :]
        current_directory = "."
    elif target.startswith("/"):
        return None

    resolved = posixpath.normpath(posixpath.join(current_directory, target))
    if resolved == ".." or resolved.startswith("../"):
        return None
    return resolved


def _clean_shell_output(output: str, command: str) -> str:
    """Remove shell prompt prefixes and command lines echoed by an interactive shell."""
    activated_environment = (
        r"(?:(?:\([^()\r\n]*(?:\([^()\r\n]*\)[^()\r\n]*)?\)\s*)*)"
    )
    prompt = re.compile(
        r"^\s*"
        + activated_environment
        + r"(?:(?:[\w.-]+(?:@[\w.-]+)?(?::[^\s]*)?)[#$>]|[$>])\s*"
    )
    bash_prompt_tail = re.compile(
        r"(?:\s*(?:\([^()\r\n]*(?:\([^()\r\n]*\)[^()\r\n]*)?\)\s*)*)"
        r"bash-5\.2#\s*$"
    )
    command_lines = {
        line.strip()
        for line in command.replace("\\\r\n", " ").replace("\\\n", " ").splitlines()
        if line.strip()
    }
    command_lines.add(command.strip())
    cleaned_lines = []
    previous_line: Optional[str] = None
    for physical_line in output.replace("\r\n", "\n").split("\n"):
        line = physical_line.split("\r")[-1]
        cleaned = bash_prompt_tail.sub("", prompt.sub("", line, count=1)).rstrip()
        normalized = cleaned.strip()
        if not normalized or normalized in command_lines:
            continue
        if normalized == previous_line:
            continue
        cleaned_lines.append(cleaned)
        previous_line = normalized
    return "\n".join(cleaned_lines)


def _mask_secrets(text: str, secrets: list[str]) -> str:
    for secret in sorted((value for value in secrets if value), key=len, reverse=True):
        text = text.replace(secret, "***")
    return text


def _sanitize_output(text: str, secrets: list[str]) -> str:
    return _mask_secrets(text, secrets).replace(
        _ENV_PROBE_PLACEHOLDER,
        "[placeholder]",
    )


def _directory_after_cd(current_directory: str, command: str) -> Optional[str]:
    target = _cd_directory(command)
    if target is None:
        return None
    if target == "/work":
        return "."
    if target.startswith("/work/"):
        target = target[len("/work/") :]
        current_directory = "."
    elif target.startswith("/"):
        return posixpath.normpath(target)
    elif target == "~":
        return current_directory
    return posixpath.normpath(posixpath.join(current_directory, target))


def _uses_python_environment(command: str) -> bool:
    return bool(
        re.search(
            r"\b(?:python(?:3(?:\.\d+)?)?(?:\s+-m\s+pip)?|pip(?:3)?|"
            r"uv|poetry|pipenv)\b",
            command,
            re.IGNORECASE,
        )
    )


def _python_environment_after(
    command: str,
    current_directory: str,
    current_environment: str,
) -> str:
    try:
        parts = shlex.split(command)
    except ValueError:
        return current_environment
    if parts == ["deactivate"]:
        return "default"
    for index, part in enumerate(parts[:-1]):
        if part not in {"source", "."}:
            continue
        activation = parts[index + 1]
        suffix = "/bin/activate"
        if not activation.endswith(suffix):
            continue
        virtual_environment = activation[: -len(suffix)] or "."
        if virtual_environment.startswith("/work/"):
            virtual_environment = virtual_environment[len("/work/") :]
            current_directory = "."
        elif virtual_environment.startswith("/"):
            return posixpath.normpath(virtual_environment)
        return posixpath.normpath(
            posixpath.join(current_directory, virtual_environment)
        )
    return current_environment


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
    repo_root = _local_repo_path(repo) if repo is not None else None
    pending_clone_aliases: set[str] = set()
    current_directory = "."

    for step in steps:
        status: Optional[str] = None
        next_clone_aliases: set[str] = set()
        if repo is not None:
            cd_directory = _cd_directory(step.command)
            if cd_directory is not None:
                target = _normalized_cd_target(cd_directory)
                target_parts = target.strip("/").split("/")
                aliases = repo_aliases | pending_clone_aliases
                if target in aliases:
                    status = "SKIPPED (already in the repo)"
                    current_directory = "."
                elif target_parts and target_parts[0] in aliases and len(target_parts) > 1:
                    subpath = posixpath.normpath("/".join(target_parts[1:]))
                    if _repo_subpath_exists(repo_root, subpath):
                        step.source_command = step.command
                        step.command = f"cd {shlex.quote(subpath)}"
                        step.display_label = "rewritten"
                        current_directory = subpath
                if status is None and step.display_label is None:
                    next_directory = _work_directory_after_cd(
                        current_directory,
                        cd_directory,
                    )
                    if next_directory is None:
                        status = "SKIPPED (outside the repo)"
                    elif _repo_subpath_exists(repo_root, next_directory):
                        current_directory = next_directory

            clone_directory = _clone_directory(step.command)
            if clone_directory is not None:
                status = "SKIPPED (repo already provided)"
                next_clone_aliases = repo_aliases | _directory_aliases(clone_directory)
        pending_clone_aliases = next_clone_aliases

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


class DockerToolError(DockerExecutionError):
    """Raised when Docker fails while communicating with a running container."""


class ContainerPreparationError(DockerExecutionError):
    """Raised when the container cannot be prepared before README execution."""


class WorkDirectoryLimitError(DockerExecutionError):
    """Raised when /work exceeds its configured writable size limit."""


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


def _ensure_setup_user(
    container: docker.models.containers.Container,
) -> None:
    command = (
        "set -eu; "
        f"if grep -q '^sdoctor:' /etc/passwd && "
        f"! grep -q '^sdoctor:[^:]*:{_SETUP_UID}:{_SETUP_GID}:' /etc/passwd; then "
        "echo 'existing sdoctor account has incompatible ids' >&2; exit 1; fi; "
        f"if grep -q '^sdoctor:' /etc/group && "
        f"! grep -q '^sdoctor:[^:]*:{_SETUP_GID}:' /etc/group; then "
        "echo 'existing sdoctor group has an incompatible id' >&2; exit 1; fi; "
        f"if grep -q '^[^:]*:[^:]*:{_SETUP_UID}:' /etc/passwd && "
        f"! grep -q '^sdoctor:[^:]*:{_SETUP_UID}:' /etc/passwd; then "
        "echo 'setup UID is already in use' >&2; exit 1; fi; "
        f"if grep -q '^[^:]*:[^:]*:{_SETUP_GID}:' /etc/group && "
        f"! grep -q '^sdoctor:[^:]*:{_SETUP_GID}:' /etc/group; then "
        "echo 'setup GID is already in use' >&2; exit 1; fi; "
        f"if ! grep -q '^sdoctor:[^:]*:{_SETUP_GID}:' /etc/group; then "
        f"printf 'sdoctor:x:{_SETUP_GID}:\\n' >> /etc/group; fi; "
        f"if ! grep -q '^sdoctor:[^:]*:{_SETUP_UID}:' /etc/passwd; then "
        f"printf 'sdoctor:x:{_SETUP_UID}:{_SETUP_GID}:setup-doctor:"
        "/home/sdoctor:/bin/bash\\n' >> /etc/passwd; "
        "fi; "
        "mkdir -p /home/sdoctor; chmod 0777 /home/sdoctor"
    )
    try:
        result = container.exec_run(
            ["/bin/sh", "-c", command],
            workdir="/",
            user="0",
        )
    except docker.errors.DockerException as exc:
        raise ContainerPreparationError("could not create the sdoctor user") from exc
    if result.exit_code != 0:
        details = _output_text(result.output).strip()
        reason = "could not create the sdoctor user"
        if details:
            reason += f" ({details[:160]})"
        raise ContainerPreparationError(reason)


def _storage_option_unsupported(error: docker.errors.APIError) -> bool:
    message = (
        f"{error} {getattr(error, 'explanation', '')}"
    ).casefold()
    return (
        ("storage-opt" in message or "storage option" in message)
        and any(
            phrase in message
            for phrase in ("not supported", "unsupported", "only supported", "unknown")
        )
    )


def _work_directory_size_bytes(
    container: docker.models.containers.Container,
) -> int:
    try:
        result = container.exec_run(
            ["du", "-sk", "/work"],
            workdir="/",
            user="0",
        )
    except (
        docker.errors.DockerException,
        requests.exceptions.RequestException,
    ) as exc:
        raise DockerToolError(
            f"Could not inspect /work size inside the container: {exc}"
        ) from exc
    output = _output_text(result.output)
    tokens = output.split()
    if tokens and tokens[0].isdigit():
        # du can exit nonzero when files vanish while it runs (for example,
        # during pip install); the size line for /work is still usable.
        return int(tokens[0]) * 1024
    if result.exit_code != 0:
        details = output.strip()
        raise DockerExecutionError(
            "Could not inspect /work size inside the container: "
            f"{details or 'du failed'}"
        )
    raise DockerExecutionError("Could not parse /work size reported by du.")


def _check_work_directory_limit(
    container: docker.models.containers.Container,
    work_size_mb: int,
) -> None:
    used_bytes = _work_directory_size_bytes(container)
    limit_bytes = work_size_mb * 1024 * 1024
    if used_bytes > limit_bytes:
        used_mb = used_bytes / (1024 * 1024)
        raise WorkDirectoryLimitError(
            f"/work exceeded the configured {work_size_mb} MiB size limit "
            f"(current usage is {used_mb:.1f} MiB). The run was stopped."
        )


def _cache_mounts(client: docker.DockerClient) -> dict[str, dict[str, str]]:
    mounts: dict[str, dict[str, str]] = {}
    try:
        existing_volumes = {
            volume.name: volume for volume in client.volumes.list()
        }
        for name, destination in _CACHE_VOLUMES.items():
            volume = existing_volumes.get(name)
            if volume is None:
                volume = client.volumes.create(
                    name=name,
                    labels={_SETUP_DOCTOR_LABEL: "true"},
                )
            mounts[volume.name] = {"bind": destination, "mode": "rw"}
    except docker.errors.DockerException as exc:
        raise DockerExecutionError(f"Could not prepare Docker cache volumes: {exc}") from exc
    return mounts


def clean_docker_resources() -> tuple[int, int, int]:
    """Remove setup-doctor containers, images, and named package-cache volumes."""
    client = _create_client()
    removed_containers = 0
    removed_volumes = 0
    removed_images = 0
    errors: list[str] = []
    try:
        try:
            containers = client.containers.list(
                all=True,
                filters={"label": f"{_SETUP_DOCTOR_LABEL}=true"},
            )
        except docker.errors.DockerException as exc:
            raise DockerExecutionError(
                f"Could not list setup-doctor containers: {exc}"
            ) from exc

        for container in containers:
            try:
                container.remove(force=True)
                removed_containers += 1
            except docker.errors.NotFound:
                continue
            except docker.errors.DockerException as exc:
                errors.append(f"container {container.id}: {exc}")

        try:
            volumes = client.volumes.list()
        except docker.errors.DockerException as exc:
            raise DockerExecutionError(
                f"Could not list Docker volumes: {exc}"
            ) from exc

        for volume in volumes:
            if volume.name not in _CACHE_VOLUMES:
                continue
            try:
                volume.remove(force=True)
                removed_volumes += 1
            except docker.errors.NotFound:
                continue
            except docker.errors.DockerException as exc:
                errors.append(f"volume {volume.name}: {exc}")

        try:
            images = client.images.list(filters={"label": f"{_SETUP_DOCTOR_LABEL}=true"})
        except docker.errors.DockerException as exc:
            raise DockerExecutionError(
                f"Could not list setup-doctor images: {exc}"
            ) from exc

        for image in images:
            labels = (
                image.attrs.get("Config", {}).get("Labels") or {}
                if isinstance(image.attrs, dict)
                else {}
            )
            if "setup-doctor-node-cache-key" not in labels:
                continue
            try:
                client.images.remove(image.id, force=True)
                removed_images += 1
            except docker.errors.NotFound:
                continue
            except docker.errors.DockerException as exc:
                errors.append(f"image {image.id}: {exc}")
    finally:
        try:
            client.close()
        except docker.errors.DockerException as exc:
            errors.append(f"Docker client: {exc}")

    if errors:
        raise DockerExecutionError(
            "Some setup-doctor resources could not be removed: " + "; ".join(errors)
        )
    return removed_containers, removed_volumes, removed_images


def _node_cache_key(base_image: str) -> str:
    return hashlib.sha256(
        f"{base_image}\0{_NODE_PREREQUISITE_COMMAND}".encode()
    ).hexdigest()


def _set_docker_api_timeout(
    client: docker.DockerClient,
    operation_timeout_seconds: float,
) -> None:
    client.api.timeout = max(
        _DOCKER_API_TIMEOUT_FLOOR_SECONDS,
        math.ceil(
            operation_timeout_seconds + _DOCKER_API_TIMEOUT_GRACE_SECONDS
        ),
    )


def _prepare_node_image(
    client: docker.DockerClient,
    base_image: str,
    cache: bool,
    timeout_seconds: float = _NODE_PREREQUISITE_TIMEOUT_SECONDS,
) -> _NodeImagePreparation:
    """Install Node in a temporary, narrowly privileged container."""
    _set_docker_api_timeout(client, timeout_seconds)
    cache_key = _node_cache_key(base_image)
    tag = (
        f"{_NODE_PREREQUISITE_IMAGE}:{cache_key[:20]}"
        if cache
        else f"{_NODE_PREREQUISITE_IMAGE}:run-{uuid.uuid4().hex}"
    )
    if cache:
        try:
            cached_image = client.images.get(tag)
        except docker.errors.ImageNotFound:
            cached_image = None
        if cached_image is not None:
            labels = cached_image.attrs.get("Config", {}).get("Labels") or {}
            if labels.get("setup-doctor-node-cache-key") == cache_key:
                return _NodeImagePreparation(image=tag, cached=True)
            client.images.remove(tag, force=True)

    container: Optional[docker.models.containers.Container] = None
    image_created = not cache
    output = ""
    try:
        container = client.containers.create(
            base_image,
            command=["sleep", "infinity"],
            mem_limit="1g",
            nano_cpus=1_000_000_000,
            pids_limit=_PID_LIMIT,
            privileged=False,
            cap_drop=["ALL"],
            cap_add=_NODE_PREREQUISITE_CAPABILITIES,
            security_opt=["no-new-privileges:true"],
            network_mode="bridge",
            environment={},
            labels={_SETUP_DOCTOR_LABEL: "true"},
        )
        container.start()
        node_progress = _LiveProgress("Node prerequisite")
        exit_code, output = _run_node_install(
            container,
            timeout_seconds,
            progress_callback=node_progress.update,
        )
        node_progress.clear()
        if exit_code != 0:
            return _NodeImagePreparation(image=None, output=output)
        container.commit(
            repository=_NODE_PREREQUISITE_IMAGE,
            tag=tag.rsplit(":", maxsplit=1)[-1],
            changes=[
                f"LABEL {_SETUP_DOCTOR_LABEL}=true",
                f"LABEL setup-doctor-node-cache-key={cache_key}",
            ],
        )
        if cache:
            image_created = True
        return _NodeImagePreparation(image=tag, cached=cache)
    except (
        docker.errors.DockerException,
        requests.exceptions.RequestException,
        DockerExecutionError,
    ) as exc:
        if image_created and not cache:
            try:
                client.images.remove(tag, force=True)
            except docker.errors.DockerException:
                pass
        output = str(exc)
        return _NodeImagePreparation(image=None, output=output, tool_error=True)
    except BaseException:
        if image_created and not cache:
            try:
                client.images.remove(tag, force=True)
            except docker.errors.DockerException:
                pass
        raise
    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except docker.errors.NotFound:
                pass
            except docker.errors.DockerException as exc:
                if image_created and not cache:
                    try:
                        client.images.remove(tag, force=True)
                    except docker.errors.DockerException:
                        pass
                raise DockerExecutionError(
                    f"Could not remove Node prerequisite container: {exc}"
                ) from exc


def _repository_archive(
    repo: str,
    excluded_files: Optional[set[Path]] = None,
) -> tuple[bytes, int, int, int]:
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
        return _archive_directory(repo_path.resolve(), excluded_files=excluded_files)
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


def _archive_directory(
    directory: Path,
    excluded_files: Optional[set[Path]] = None,
) -> tuple[bytes, int, int, int]:
    archive_buffer = io.BytesIO()
    skipped_files = 0
    copied_files = 0
    copied_bytes = 0
    excluded_files = excluded_files or set()
    ignore_file = directory / ".gitignore"
    ignored_paths = (
        PathSpec.from_lines("gitignore", ignore_file.read_text(encoding="utf-8").splitlines())
        if ignore_file.is_file()
        else PathSpec.from_lines("gitignore", [])
    )
    with tarfile.open(fileobj=archive_buffer, mode="w") as archive:
        work_directory = tarfile.TarInfo(name=".")
        work_directory.type = tarfile.DIRTYPE
        work_directory.mode = 0o755
        work_directory.uid = _SETUP_UID
        work_directory.gid = _SETUP_GID
        work_directory.uname = _SETUP_USER
        work_directory.gname = _SETUP_USER
        archive.addfile(work_directory)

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
                tar_info = archive.gettarinfo(
                    str(item),
                    arcname=item.relative_to(directory).as_posix(),
                )
                tar_info.mode = 0o755
                tar_info.uid = _SETUP_UID
                tar_info.gid = _SETUP_GID
                tar_info.uname = _SETUP_USER
                tar_info.gname = _SETUP_USER
                archive.addfile(tar_info)
            for name in filenames:
                item = root_path / name
                relative_path = item.relative_to(directory).as_posix()
                if item.is_symlink():
                    skipped_files += 1
                elif (
                    item.resolve() in excluded_files
                    or _ALWAYS_IGNORED_FILES.match_file(relative_path)
                    or ignored_paths.match_file(relative_path)
                    or item.stat().st_size > _MAX_REPOSITORY_FILE_BYTES
                ):
                    skipped_files += 1
                else:
                    tar_info = archive.gettarinfo(str(item), arcname=relative_path)
                    tar_info.mode = 0o755 if item.stat().st_mode & 0o111 else 0o644
                    tar_info.uid = _SETUP_UID
                    tar_info.gid = _SETUP_GID
                    tar_info.uname = _SETUP_USER
                    tar_info.gname = _SETUP_USER
                    with item.open("rb") as source:
                        archive.addfile(tar_info, source)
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
        self.lines: deque[str] = deque(maxlen=_MAX_CAPTURED_OUTPUT_LINES)
        self.pending_line = ""
        self.last_progress_line = ""
        self.last_line: Optional[str] = None
        self.diagnostic_output = ""
        self.last_output_at: Optional[float] = None
        self.path_line_counts: dict[str, int] = {}

    def add(self, text: str) -> None:
        text = _ANSI_ESCAPE_PATTERN.sub("", text)
        self.diagnostic_output = (self.diagnostic_output + text)[-4096:]
        for character in text:
            if character == "\r":
                if self.pending_line:
                    self.last_progress_line = self.pending_line
                    self.pending_line = ""
            elif character == "\n":
                line = self.pending_line or self.last_progress_line
                self._append_line(line)
                self.pending_line = ""
                self.last_progress_line = ""
            else:
                self.pending_line += character
                if len(self.pending_line) > _MAX_OUTPUT_LINE_CHARS:
                    self.pending_line = self.pending_line[-_MAX_OUTPUT_LINE_CHARS:]
                self.last_progress_line = ""

    def record_output(self) -> None:
        self.last_output_at = time.monotonic()

    def _append_line(self, line: str) -> None:
        line = line.rstrip()
        if not line:
            return
        template, path_count = _OUTPUT_PATH_PATTERN.subn("...", line)
        if path_count:
            if template not in self.path_line_counts and len(self.path_line_counts) >= (
                _MAX_CAPTURED_OUTPUT_LINES
            ):
                del self.path_line_counts[next(iter(self.path_line_counts))]
            self.path_line_counts[template] = (
                self.path_line_counts.get(template, 0) + 1
            )
        if line != self.last_line:
            self.lines.append(line)
            self.last_line = line

    def finish(self) -> tuple[str, str]:
        self._append_line(self.pending_line or self.last_progress_line)
        self.pending_line = ""
        self.last_progress_line = ""
        output_lines: list[str] = []
        seen_path_templates: set[str] = set()
        for line in self.lines:
            template, path_count = _OUTPUT_PATH_PATTERN.subn("...", line)
            if path_count:
                total_count = self.path_line_counts.get(template, 1)
                if total_count > 1:
                    if template in seen_path_templates:
                        continue
                    seen_path_templates.add(template)
                    line = f"{template} (repeated {total_count:,} times)"
            output_lines.append(line)
        return "\n".join(output_lines), self.diagnostic_output


def _run_node_install(
    container: docker.models.containers.Container,
    timeout_seconds: float,
    progress_callback: Optional[Callable[[float], None]] = None,
) -> tuple[int, str]:
    api = container.client.api
    log_path = f"/tmp/setup-doctor-node-{uuid.uuid4().hex}.log"
    exec_id = api.exec_create(
        container.id,
        cmd=[
            "/bin/sh",
            "-c",
            f"exec >{shlex.quote(log_path)} 2>&1; "
            f"timeout {timeout_seconds:g}s /bin/sh -c "
            f"{shlex.quote(_NODE_PREREQUISITE_COMMAND)}",
        ],
        stdout=True,
        stderr=True,
        stdin=False,
        tty=False,
        user="0",
        workdir="/",
    )["Id"]
    api.exec_start(exec_id, detach=True)
    output_buffer = _OutputBuffer()
    started_at = time.monotonic()
    deadline = started_at + timeout_seconds + 1
    output_offset = 0

    previous_api_timeout = getattr(
        api,
        "timeout",
        _DOCKER_API_TIMEOUT_FLOOR_SECONDS,
    )
    if not isinstance(previous_api_timeout, (int, float)):
        previous_api_timeout = _DOCKER_API_TIMEOUT_FLOOR_SECONDS
    api.timeout = min(previous_api_timeout, _NODE_POLL_API_TIMEOUT_SECONDS)
    try:
        while True:
            inspection = api.exec_inspect(exec_id)
            read_result = container.exec_run(
                [
                    "/bin/sh",
                    "-c",
                    f"tail -c +{output_offset + 1} {shlex.quote(log_path)} "
                    "2>/dev/null || true",
                ],
                workdir="/",
                user="0",
            )
            if read_result.exit_code != 0:
                raise DockerToolError(
                    "Could not read the Node prerequisite output file: "
                    f"{_output_text(read_result.output).strip()}"
                )
            new_output = read_result.output
            if isinstance(new_output, bytes):
                output_offset += len(new_output)
            output_buffer.add(_output_text(new_output))

            elapsed = time.monotonic() - started_at
            if not inspection.get("Running", False):
                exit_code = inspection.get("ExitCode")
                if not isinstance(exit_code, int):
                    raise DockerExecutionError(
                        "Could not determine whether the Node prerequisite completed."
                    )
                output, _ = output_buffer.finish()
                if exit_code == 0:
                    cleanup = container.exec_run(
                        ["rm", "-f", "--", log_path],
                        workdir="/",
                        user="0",
                    )
                    if cleanup.exit_code != 0:
                        raise DockerToolError(
                            "Could not remove the Node prerequisite output file."
                        )
                return exit_code, output
            if elapsed >= timeout_seconds:
                container.kill()
                output, _ = output_buffer.finish()
                return 124, output
            if progress_callback is not None:
                progress_callback(elapsed)
            time.sleep(min(1, max(0, deadline - time.monotonic())))
    finally:
        api.timeout = previous_api_timeout


class _PersistentShell:
    """Keep shell state alive between command steps in one container."""

    def __init__(
        self,
        container: docker.models.containers.Container,
        user: str = _SETUP_USER,
    ) -> None:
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
                "export PS1='' PS2='' PROMPT_COMMAND='' "
                "VIRTUAL_ENV_DISABLE_PROMPT=1; "
                f"printf '\\n{self.ready_marker}:ready\\n'; "
                "exec /bin/bash --noprofile --norc -s",
            ],
            stdin=True,
            stdout=True,
            stderr=True,
            tty=True,
            workdir="/work",
            user=user,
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
        progress_callback: Optional[Callable[[float], None]] = None,
    ) -> tuple[str, Optional[str]]:
        started_at = time.monotonic()
        deadline = started_at + timeout
        last_progress_at = started_at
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
                output_buffer.add(self.buffer)
                self.buffer = ""
                raise socket.timeout()
            self.socket.settimeout(min(remaining, _READ_POLL_SECONDS))
            try:
                chunk = self.socket.recv(4096)
            except socket.timeout:
                now = time.monotonic()
                if now >= deadline:
                    output_buffer.add(self.buffer)
                    self.buffer = ""
                    raise
                if progress_callback is not None and now - last_progress_at >= 1:
                    progress_callback(now - started_at)
                    last_progress_at = now
                time.sleep(min(0.05, deadline - now))
                continue

            if not chunk:
                output_buffer.add(self.buffer)
                self.buffer = ""
                output, diagnostic = output_buffer.finish()
                self._last_diagnostic_output = diagnostic
                return output, None

            now = time.monotonic()
            if progress_callback is not None and now - last_progress_at >= 1:
                progress_callback(now - started_at)
                last_progress_at = now
            output_buffer.record_output()
            self.buffer += chunk.decode("utf-8", errors="replace")
            marker_index = self.buffer.find(marker)
            if marker_index < 0:
                safe_end = max(0, len(self.buffer) - len(marker) - 16)
                if safe_end:
                    output_buffer.add(self.buffer[:safe_end])
                    self.buffer = self.buffer[safe_end:]

    def run(
        self,
        command: str,
        timeout_seconds: Optional[float] = None,
        timeout_kind: str = "command",
        progress_callback: Optional[Callable[[float], None]] = None,
    ) -> _CommandResult:
        output_buffer = _OutputBuffer()
        timeout_seconds = (
            _COMMAND_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
        )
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
                timeout=timeout_seconds,
                output_buffer=output_buffer,
                progress_callback=progress_callback,
            )
        except socket.timeout:
            try:
                self.container.kill()
            except docker.errors.DockerException as exc:
                raise DockerToolError(
                    f"Could not stop timed-out command: {exc}"
                ) from exc
            output, diagnostic = output_buffer.finish()
            return _CommandResult(
                exit_code=124,
                output=_clean_shell_output(output, command),
                timed_out=True,
                diagnostic_output=diagnostic,
                last_output_age=(
                    None
                    if output_buffer.last_output_at is None
                    else max(0, time.monotonic() - output_buffer.last_output_at)
                ),
                timeout_kind=timeout_kind,
            )
        except OSError as exc:
            raise DockerToolError(
                f"Could not communicate with the persistent container shell: {exc}"
            ) from exc

        diagnostic = getattr(self, "_last_diagnostic_output", "")
        try:
            exit_code = int(status) if status is not None else 1
        except ValueError:
            exit_code = 1
        return _CommandResult(
            exit_code=exit_code,
            output=_clean_shell_output(output, command),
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


class _LiveProgress:
    def __init__(self, command: str, enabled: Optional[bool] = None) -> None:
        self.command = command
        self.enabled = sys.stderr.isatty() if enabled is None else enabled
        self.last_message = ""
        self._next_non_interactive_at = _NON_INTERACTIVE_PROGRESS_INTERVAL_SECONDS

    def update(self, elapsed: float) -> None:
        if not self.enabled:
            # Non-interactive mode: print a line every 30 seconds
            if elapsed >= self._next_non_interactive_at:
                typer.echo(
                    f"Running {self.command} ({elapsed:.0f}s)", err=True
                )
                self._next_non_interactive_at += _NON_INTERACTIVE_PROGRESS_INTERVAL_SECONDS
            return
        self.last_message = f"Running {self.command} ({elapsed:.0f}s)"
        typer.echo(f"\r{self.last_message}", err=True, nl=False)

    def clear(self) -> None:
        if self.enabled and self.last_message:
            typer.echo(f"\r{' ' * len(self.last_message)}\r", err=True, nl=False)
            self.last_message = ""


def _timeout_diagnosis(
    last_output_age: Optional[float],
    timeout_kind: str,
) -> Diagnosis:
    if (
        last_output_age is not None
        and last_output_age < _OUTPUT_IDLE_TIMEOUT_SECONDS
    ):
        timeout_option = "--total-timeout" if timeout_kind == "total" else "--timeout"
        return Diagnosis(
            title="Timed out while still working (probably a slow download or install)",
            explanation=(
                "The command was still producing output shortly before its time limit."
            ),
            fix=(
                f"Rerun with a larger {timeout_option} value, for example "
                f"{timeout_option} 600."
            ),
            confidence="likely",
        )
    return Diagnosis(
        title="Timed out with no output (the command may be waiting for input or stuck)",
        explanation=(
            "The command produced no output recently, so it may be waiting for input "
            "or stuck."
        ),
        fix="Check whether the command needs input or is stuck, then retry.",
        confidence="hypothesis",
    )


def _report_failure(
    command: str,
    exit_code: Optional[int],
    output: object,
    elapsed: float,
    timed_out: bool = False,
    diagnostic_output: Optional[str] = None,
    diagnosis_override: Optional[Diagnosis] = None,
    timeout_seconds: float = _COMMAND_TIMEOUT_SECONDS,
    timeout_kind: str = "command",
    last_output_age: Optional[float] = None,
    secrets: Optional[list[str]] = None,
    ran_despite_failure: bool = False,
    environment_failure: bool = False,
    is_prerequisite: bool = False,
    used_placeholder_variables: bool = False,
) -> Optional[Diagnosis]:
    secrets = secrets or []
    display_command = _mask_secrets(command, secrets)
    labels = []
    if ran_despite_failure:
        labels.append("ran despite earlier failure")
    label = f" ({labels[0]})" if labels else ""
    if used_placeholder_variables:
        label += " (with placeholder variables)"
    prefix = " [setup-doctor prerequisite]" if is_prerequisite else ""
    if environment_failure:
        typer.echo(f"[ENVIRONMENT]{prefix} {display_command}{label} ({elapsed:.2f}s)")
    elif timed_out:
        typer.echo(
            f"[TIMEOUT]{prefix} {display_command}{label} ({elapsed:.2f}s) - "
            f"timed out after {timeout_seconds:g} seconds."
        )
    else:
        typer.echo(f"[FAIL]{prefix} {display_command}{label} ({elapsed:.2f}s)")

    typer.echo(f"Exit code: {exit_code if exit_code is not None else 'unknown'}")
    cleaned_output = _sanitize_output(
        _clean_shell_output(_output_text(output), command),
        secrets,
    )
    lines = cleaned_output.splitlines()
    output_tail = "\n".join(lines[-20:])
    if diagnosis_override is not None:
        diagnosis = diagnosis_override
    elif timed_out:
        diagnosis = _timeout_diagnosis(last_output_age, timeout_kind)
    elif exit_code is not None:
        diagnosis = diagnose(
            command,
            exit_code,
            diagnostic_output if diagnostic_output is not None else _output_text(output),
        )
    else:
        diagnosis = None
    if diagnosis is None:
        typer.echo("No known fix yet")
    else:
        typer.echo(f"Cause ({diagnosis.confidence}): {diagnosis.title}")
        typer.echo(f"Why: {diagnosis.explanation}")
        typer.echo(f"Try: {diagnosis.fix}")
    typer.echo("Last 20 lines of output:")
    typer.echo(output_tail if output_tail else "(no output)")
    return diagnosis


def _docker_tool_error_diagnosis(command: str, secrets: list[str]) -> Diagnosis:
    step = _mask_secrets(command, secrets)
    return Diagnosis(
        title=f"Docker did not respond in time while running {step}",
        explanation=(
            "The Docker API timed out or failed while communicating with the "
            "container; the command's exit status is unknown."
        ),
        fix="Retry with a larger --timeout value, or check that Docker is responsive.",
        confidence="confirmed",
    )


def _report_tool_error(
    command: str,
    error: str,
    secrets: list[str],
) -> Diagnosis:
    diagnosis = _docker_tool_error_diagnosis(command, secrets)
    typer.echo(f"[TOOL ERROR] {_mask_secrets(command, secrets)}")
    typer.echo(f"Cause ({diagnosis.confidence}): {diagnosis.title}")
    typer.echo(f"Why: {diagnosis.explanation}")
    typer.echo(f"Try: {diagnosis.fix}")
    details = _mask_secrets(error, secrets).strip()
    if details:
        typer.echo(f"Docker details: {details}")
    return diagnosis


def _missing_repo_cd_diagnosis(
    command: str,
    repo: str,
    output: str,
) -> Optional[Diagnosis]:
    target = _cd_directory(command)
    repo_root = _local_repo_path(repo)
    if (
        target is None
        or repo_root is None
        or re.search(r"No such file or directory", output, re.IGNORECASE) is None
    ):
        return None

    normalized_target = _normalized_cd_target(target)
    repo_aliases = _directory_aliases(_repo_name(repo))
    parts = normalized_target.strip("/").split("/")
    if normalized_target in repo_aliases:
        return None
    if parts and parts[0] in repo_aliases and len(parts) > 1:
        missing_path = posixpath.normpath("/".join(parts[1:]))
    else:
        missing_path = normalized_target
    if _repo_subpath_exists(repo_root, missing_path):
        return None

    return Diagnosis(
        title="README folder path does not exist",
        explanation=(
            f"This README says to cd into {target}, but there is no {target} "
            "folder in the repo. The README may assume a different folder layout."
        ),
        fix="Check the repository layout and update the README's cd command.",
        confidence="confirmed",
    )


def _code_block(text: str) -> list[str]:
    longest_backtick_run = max(
        (len(run) for run in re.findall(r"`+", text)),
        default=0,
    )
    fence = "`" * max(3, longest_backtick_run + 1)
    return [f"{fence}text", text, fence]


def _readme_improvements(
    steps: list[StepResult],
    node_engine: Optional[str] = None,
) -> list[str]:
    improvements: list[str] = []
    variables: list[str] = []
    for step in steps:
        variables.extend(
            name for name in step.probed_variables if name not in variables
        )
        if step.status not in {"FAIL", "timeout", "environment"}:
            continue
        if step.is_prerequisite:
            continue
        if step.diagnosis is None:
            continue
        title = step.diagnosis.title
        variable_match = re.fullmatch(r"Required environment variable (\S+) is missing", title)
        if variable_match is not None:
            if variable_match.group(1) not in variables:
                variables.append(variable_match.group(1))
            continue
        if title.startswith("The container image does not include "):
            runtime = title.removeprefix("The container image does not include ")
            if runtime == "Node.js" and step.node_requirement_documented:
                continue
            node_version = (
                f" {node_engine}" if runtime == "Node.js" and node_engine else ""
            )
            suggestion = f"State that {runtime}{node_version} is required."
        elif title == "README folder path does not exist":
            suggestion = "The README refers to a folder that isn't in the repo."
        elif title == "A Python dependency is missing":
            suggestion = (
                step.diagnosis.readme_suggestion or step.diagnosis.fix
            )
        elif title == "Python build tools are missing":
            suggestion = (
                "List the system package to install "
                "(e.g. build-essential and python3-dev)."
            )
        elif title == "PostgreSQL development files are missing":
            suggestion = "List the system package to install (e.g. libpq-dev)."
        elif title == "Database connection failed":
            suggestion = "Document how to start and configure the required database."
        elif title.startswith("Timed out"):
            suggestion = "Set expectations for setup duration and note any required inputs."
        elif title == "No compatible package version was found":
            suggestion = "Check that the README names a package version supported by this Python version."
        else:
            continue
        if suggestion not in improvements:
            improvements.append(suggestion)
    if variables:
        improvements.insert(
            0,
            "Document these variables and add an .env.example: "
            + ", ".join(variables),
        )
    return improvements


def _probe_env_example(variables: list[str]) -> str:
    if not variables:
        return ""
    lines = [
        "# Placeholders were used during probing; replace them with real values.",
        *(f"{name}=" for name in variables),
    ]
    return "\n".join(lines)


def _node_version_warning(
    required: Optional[str],
    installed: Optional[str],
) -> Optional[str]:
    if required is None or installed is None:
        return None
    required_match = re.search(r"\d+(?:\.\d+){0,2}", required)
    installed_match = re.search(r"\d+(?:\.\d+){0,2}", installed)
    if required_match is None or installed_match is None:
        return None

    def version_tuple(value: str) -> tuple[int, int, int]:
        parts = [int(part) for part in value.split(".")]
        parts.extend([0, 0])
        return parts[0], parts[1], parts[2]

    if version_tuple(installed_match.group()) >= version_tuple(required_match.group()):
        return None
    return (
        f"package.json requests Node.js {required}, but the container has "
        f"Node.js {installed}."
    )


def _verdict(
    steps: list[StepResult],
    found_outside_section: bool,
    run_completed: bool,
) -> str:
    readme_step_number = 0
    failing_step: Optional[int] = None
    for step in steps:
        if step.is_prerequisite:
            continue
        readme_step_number += 1
        if failing_step is None and step.status in {"FAIL", "timeout"}:
            failing_step = readme_step_number

    prerequisite_failed = any(
        step.is_prerequisite and step.status in {"environment", "tool error"}
        for step in steps
    )
    if failing_step is not None:
        verdict = f"README breaks at step {failing_step}"
        if prerequisite_failed:
            verdict += ". Node component not tested: prerequisite failed"
        elif any(
            step.diagnosis is not None
            and step.diagnosis.title == _NETWORK_DISABLED_TITLE
            for step in steps
        ):
            verdict += ". Network disabled; steps that need downloads were not tested"
        elif any(step.status in {"environment", "tool error"} for step in steps):
            verdict += ". Setup also has an environment or Docker tool problem"
        return verdict

    if prerequisite_failed:
        return "Node component not tested: prerequisite failed"
    if any(
        step.diagnosis is not None
        and step.diagnosis.title == _NETWORK_DISABLED_TITLE
        for step in steps
    ):
        return _NETWORK_DISABLED_VERDICT
    if (
        any(step.status in {"environment", "tool error"} for step in steps)
        or not run_completed
        or found_outside_section
        or not steps
        or any(step.status.startswith("Not run") for step in steps)
    ):
        return "Setup incomplete: environment or prerequisite problem"
    return "README steps passed"


def _readme_failure_number(steps: list[StepResult], step_index: int) -> int:
    return sum(not step.is_prerequisite for step in steps[:step_index]) + 1


def _container_node_version(
    container: docker.models.containers.Container,
) -> Optional[str]:
    try:
        result = container.exec_run(["node", "--version"], workdir="/work")
    except docker.errors.DockerException as exc:
        raise DockerExecutionError(
            f"Could not inspect the installed Node.js version: {exc}"
        ) from exc
    if result.exit_code != 0:
        return None
    match = re.search(r"\bv?\d+(?:\.\d+){1,2}\b", _output_text(result.output))
    return match.group().lstrip("v") if match is not None else None


def write_report(
    report_path: Path,
    steps: list[StepResult],
    found_outside_section: bool = False,
    run_completed: bool = False,
    image: str = "unknown",
    environment_names: Optional[list[str]] = None,
    secrets: Optional[list[str]] = None,
    probed_variables: Optional[list[str]] = None,
    node_version_warning: Optional[str] = None,
    node_engine: Optional[str] = None,
    network_policy: str = "on",
    work_size_mb: int = _DEFAULT_WORK_SIZE_MB,
    work_size_enforcement: str = "not-applied",
    monitor_warnings: Optional[list[str]] = None,
    components: Optional[list[dict[str, object]]] = None,
    component_results: Optional[list[dict[str, object]]] = None,
    component_suggestions: Optional[list[str]] = None,
    verdict_override: Optional[str] = None,
) -> None:
    secrets = secrets or []
    probed_variables = probed_variables or []
    report_lines = [
        "# setup-doctor run report",
        "",
        f"- Image: `{image}`",
        f"- Network policy: `{network_policy}`",
        f"- `/work` size limit: {work_size_mb} MiB ({work_size_enforcement})",
        f"- Date: {datetime.now().astimezone().date().isoformat()}",
        f"- setup-doctor version: {version('setup-doctor')}",
        "",
    ]
    if monitor_warnings:
        report_lines.extend(["", "- Work size monitor warnings:"])
        for warning in monitor_warnings:
            report_lines.append(f"  - {warning}")
        report_lines.append("")
    if node_version_warning is not None:
        report_lines.extend([f"- Runtime warning: {node_version_warning}", ""])
    if environment_names:
        report_lines.extend(
            [
                "- Environment variables: "
                + ", ".join(f"`{name}`" for name in environment_names),
                "",
            ]
        )
    if found_outside_section:
        report_lines.extend(
            [
                "Shell commands were found outside an install section.",
                "",
            ]
        )
    if components:
        report_lines.extend(["## Detected components", ""])
        for component in components:
            report_lines.append(
                f"- `{component['path']}` ({component['type']})"
                + (
                    f" — image `{component['image']}`"
                    if component.get("image")
                    else ""
                )
            )
        report_lines.append("")
    if component_results:
        report_lines.extend(["## Component verdicts", ""])
        for component_result in component_results:
            report_lines.append(
                f"- `{component_result['path']}` "
                f"({component_result['type']}): {component_result['verdict']}"
            )
        report_lines.append("")
    for index, step in enumerate(steps, start=1):
        labels = []
        if step.is_prerequisite:
            labels.append("[setup-doctor prerequisite]")
        if step.ran_despite_failure:
            labels.append("ran despite earlier failure")
        if step.used_placeholder_variables:
            labels.append("with placeholder variables")
        if step.component is not None:
            labels.append(f"component: {step.component} ({step.component_type})")
        label = " " + " ".join(f"({item})" for item in labels) if labels else ""
        report_lines.extend(
            [
                f"## Step {index}: {step.status}{label}",
                "",
                "**Command:**",
                "",
                *_code_block(_mask_secrets(step.command, secrets)),
                "",
                f"- Duration: {step.elapsed:.2f}s",
                "",
            ]
        )
        if step.status in {"FAIL", "timeout", "environment"}:
            report_lines.extend(
                [
                    f"- Exit code: {step.exit_code if step.exit_code is not None else 'unknown'}",
                    "",
                ]
            )
        if step.diagnosis is not None:
            report_lines.extend(
                [
                    f"- Cause ({step.diagnosis.confidence}): {step.diagnosis.title}",
                    f"- Why: {step.diagnosis.explanation}",
                    f"- Try: {step.diagnosis.fix}",
                    "",
                ]
            )
        elif step.status in {"FAIL", "timeout", "environment"}:
            report_lines.extend(["No known fix yet.", ""])
        output_tail = _mask_secrets(
            "\n".join(step.output_tail.splitlines()[-15:]),
            secrets,
        )
        report_lines.extend(
            [
                "**Last 15 lines of output:**",
                "",
                *_code_block(output_tail or "(no output)"),
                "",
            ]
        )

    passed = sum(step.status == "PASS" for step in steps)
    failed = sum(step.status in {"FAIL", "timeout"} for step in steps)
    environment = sum(step.status == "environment" for step in steps)
    tool_errors = sum(step.status == "tool error" for step in steps)
    skipped = sum(step.status.startswith("SKIPPED") for step in steps)
    report_lines.extend(
        [
            "## Summary",
            "",
            f"- Passed: {passed}",
            f"- Failed: {failed}",
            f"- Environment/prerequisite issues: {environment}",
            f"- Docker tool errors: {tool_errors}",
            f"- Skipped: {skipped}",
            "",
        ]
    )
    report_lines.append(
        f"Verdict: {verdict_override or _verdict(steps, found_outside_section, run_completed)}"
    )

    improvements = _readme_improvements(steps, node_engine=node_engine)
    for suggestion in component_suggestions or []:
        if suggestion not in improvements:
            improvements.append(suggestion)
    if improvements:
        report_lines.extend(["", "## What to fix in your README", ""])
        report_lines.extend(f"- {item}" for item in improvements)

    if probed_variables:
        report_lines.extend(
            [
                "",
                "## Environment variable probe",
                "",
                "Warning: Probe values are placeholders. Steps marked "
                "`with placeholder variables` are not verified with real values.",
                "",
                f"Variables this project needs: {', '.join(probed_variables)}",
                "",
                "**Generated `.env.example`:**",
                "",
                "```dotenv",
                _probe_env_example(probed_variables),
                "```",
            ]
        )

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
    timeout_seconds: float = _COMMAND_TIMEOUT_SECONDS,
    node_prerequisite_timeout_seconds: Optional[float] = None,
    total_timeout: Optional[float] = None,
    cache: bool = False,
    environment: Optional[dict[str, str]] = None,
    keep_going: bool = False,
    env_file_path: Optional[Path] = None,
    probe_env: bool = False,
    node_engine: Optional[str] = None,
    project_root: Optional[Path] = None,
    network_policy: str = "on",
    work_size_mb: int = _DEFAULT_WORK_SIZE_MB,
    component_mode: bool = False,
    components: Optional[list[dict[str, object]]] = None,
    component_results: Optional[list[dict[str, object]]] = None,
    component_suggestions: Optional[list[str]] = None,
) -> RunResult:
    """Run commands sequentially in one resource-limited container."""
    probed_variables: list[str] = []
    node_version_warning: Optional[str] = None
    node_prerequisite_timeout = (
        _NODE_PREREQUISITE_TIMEOUT_SECONDS
        if node_prerequisite_timeout_seconds is None
        else node_prerequisite_timeout_seconds
    )
    try:
        active_network_policy = NetworkPolicy(network_policy)
    except ValueError as exc:
        raise ValueError("network_policy must be 'on' or 'off'.") from exc
    if work_size_mb <= 0:
        raise ValueError("work_size_mb must be greater than zero.")
    planned_steps = plan_steps(
        commands,
        repo=repo,
        run_servers=run_servers,
        allow_unsafe=allow_unsafe,
    )
    steps = step_results if step_results is not None else planned_steps
    environment = environment or {}
    secrets = list(environment.values())
    environment_names = list(environment)
    if step_results is not None:
        readme_steps = [step for step in step_results if not step.is_prerequisite]
        if len(readme_steps) != len(planned_steps):
            raise ValueError("step_results must match the commands list.")
        for step, planned_step in zip(readme_steps, planned_steps):
            step.command = planned_step.command
            step.source_command = planned_step.source_command
            step.display_label = planned_step.display_label
            if step.status == "Not run" and planned_step.status != "Not run":
                step.status = planned_step.status
    client: Optional[docker.DockerClient] = None
    container: Optional[docker.models.containers.Container] = None
    shell: Optional[_PersistentShell] = None
    root_shell: Optional[_PersistentShell] = None
    prepared_node_image: Optional[str] = None
    work_size_enforcement = "not-applied"
    monitor_warnings: list[str] = []
    preparation_failed = False
    node_prerequisite_failed = False
    node_prerequisite = next(
        (
            step
            for step in steps
            if step.is_prerequisite
            and step.command.strip() == _NODE_PREREQUISITE_COMMAND
        ),
        None,
    )

    for step in steps:
        if (
            step.status.startswith("SKIPPED")
            and step.status != "SKIPPED (other component)"
        ):
            typer.echo(
                f"[{step.status}] {_mask_secrets(step.command, secrets)}"
            )

    if not any(step.status == "Not run" for step in steps):
        if report_path is not None:
            write_report(
                report_path,
                steps,
                found_outside_section,
                run_completed=True,
                image=image,
                environment_names=environment_names,
                secrets=secrets,
                node_engine=node_engine,
                network_policy=active_network_policy.value,
                work_size_mb=work_size_mb,
                work_size_enforcement=work_size_enforcement,
                monitor_warnings=monitor_warnings,
                components=components,
                component_results=component_results,
                component_suggestions=component_suggestions,
            )
        import sys
        print(f"DEBUG run_commands: returning RunResult (all steps done)", file=sys.stderr)
        sys.stderr.flush()
        return RunResult(
            steps=steps,
            completed=True,
            work_size_enforcement=work_size_enforcement,
            monitor_warnings=monitor_warnings,
        )

    run_completed = False
    previous_signal_handlers = (
        signal.getsignal(signal.SIGINT),
        signal.getsignal(signal.SIGTERM),
    )

    def _interrupt(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt("setup-doctor run interrupted")

    signal.signal(signal.SIGINT, _interrupt)
    signal.signal(signal.SIGTERM, _interrupt)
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
            ) = _repository_archive(
                repo,
                excluded_files=(
                    {env_file_path.resolve()}
                    if env_file_path is not None
                    else None
                ),
            )
        client = _create_client()
        _set_docker_api_timeout(
            client,
            max(
                timeout_seconds,
                node_prerequisite_timeout
                if node_prerequisite is not None
                else timeout_seconds,
            ),
        )
        try:
            client.images.pull(image)
        except docker.errors.DockerException as exc:
            raise ImagePullError(f"Could not pull Docker image {image}: {exc}") from exc

        execution_image = image
        if node_prerequisite is not None:
            prerequisite_started = time.monotonic()
            if active_network_policy == NetworkPolicy.OFF:
                preparation = _NodeImagePreparation(
                    image=None,
                    output="Node.js could not be installed because networking is off",
                )
            else:
                try:
                    preparation = _prepare_node_image(
                        client,
                        image,
                        cache,
                        timeout_seconds=node_prerequisite_timeout,
                    )
                except (
                    docker.errors.DockerException,
                    requests.exceptions.RequestException,
                    DockerExecutionError,
                ) as exc:
                    preparation = _NodeImagePreparation(
                        image=None,
                        output=str(exc),
                        tool_error=True,
                    )
            node_prerequisite.elapsed = time.monotonic() - prerequisite_started
            if preparation.image is not None:
                execution_image = preparation.image
                if not preparation.cached:
                    prepared_node_image = preparation.image
                node_prerequisite.status = "PASS"
                node_prerequisite.exit_code = 0
                node_prerequisite.output_tail = (
                    "Node.js installed in a separate prerequisite container."
                )
                typer.echo(
                    "[PASS] [setup-doctor prerequisite] "
                    f"{_mask_secrets(node_prerequisite.command, secrets)} "
                    f"({node_prerequisite.elapsed:.2f}s)"
                )
            elif preparation.tool_error:
                node_prerequisite_failed = True
                node_prerequisite.status = "tool error"
                node_prerequisite.exit_code = None
                node_prerequisite.output_tail = preparation.output
                node_prerequisite.diagnosis = _report_tool_error(
                    node_prerequisite.command,
                    preparation.output,
                    secrets,
                )
            else:
                node_prerequisite_failed = True
                node_prerequisite.status = "environment"
                node_prerequisite.exit_code = 1
                node_prerequisite.output_tail = "\n".join(
                    preparation.output.splitlines()[-20:]
                )
                diagnosis = Diagnosis(
                    title="Setup Doctor could not install Node.js in its sandbox",
                    explanation=(
                        "The isolated Node.js prerequisite did not complete; "
                        "the README setup commands were not responsible for this failure."
                    ),
                    fix=(
                        "Check Docker networking and the selected base image, then "
                        "retry the setup-doctor run."
                    ),
                    confidence="hypothesis",
                )
                node_prerequisite.diagnosis = _report_failure(
                    node_prerequisite.command,
                    node_prerequisite.exit_code,
                    preparation.output,
                    node_prerequisite.elapsed,
                    diagnosis_override=diagnosis,
                    secrets=secrets,
                    environment_failure=True,
                    is_prerequisite=True,
                )

        container_environment = {
            "PIP_PROGRESS_BAR": "off",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "npm_config_progress": "false",
            "HOME": "/home/sdoctor",
        }
        container_environment.update(environment)
        container_options: dict[str, object] = {
            "command": ["sleep", "infinity"],
            "mem_limit": "1g",
            "nano_cpus": 1_000_000_000,
            "privileged": False,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "pids_limit": _PID_LIMIT,
            "network_mode": (
                "bridge"
                if active_network_policy == NetworkPolicy.ON
                else "none"
            ),
            "pid_mode": "",
            "ipc_mode": "",
            "devices": [],
            "tmpfs": {
                "/tmp": f"rw,nosuid,nodev,size={_TMPFS_SIZE}",
            },
            "storage_opt": {"size": f"{work_size_mb}M"},
            "labels": {_SETUP_DOCTOR_LABEL: "true"},
            "environment": container_environment,
        }
        work_size_enforcement = "storage-driver quota and live /work monitor"
        if cache:
            try:
                cache_mounts = _cache_mounts(client)
            except DockerExecutionError:
                raise
            container_options["volumes"] = cache_mounts
            container_environment["PIP_CACHE_DIR"] = _CACHE_VOLUMES[
                "setup-doctor-pip-cache"
            ]
            container_environment["npm_config_cache"] = _CACHE_VOLUMES[
                "setup-doctor-npm-cache"
            ]

        try:
            try:
                container = client.containers.create(execution_image, **container_options)
            except docker.errors.APIError as exc:
                if not _storage_option_unsupported(exc):
                    raise
                container_options.pop("storage_opt")
                work_size_enforcement = "live /work monitor (storage quota unavailable)"
                monitor_warnings.append(
                    "Docker storage-driver quotas are unavailable; "
                    f"/work will be monitored against {work_size_mb} MiB."
                )
                container = client.containers.create(execution_image, **container_options)
            container.start()
            _ensure_setup_user(container)
            mkdir_result = container.exec_run(
                ["mkdir", "-p", "-m", "0777", "/work"],
                workdir="/",
                user="0",
            )
            if mkdir_result.exit_code != 0:
                raise ContainerPreparationError("could not create /work")
            if repo_archive is not None:
                try:
                    copied = container.put_archive("/work", repo_archive)
                except docker.errors.DockerException as exc:
                    raise ContainerPreparationError(
                        "could not copy repository into the container"
                    ) from exc
                if not copied:
                    raise ContainerPreparationError(
                        "could not copy repository into the container"
                    )
            if cache:
                cache_result = container.exec_run(
                    [
                        "/bin/sh",
                        "-c",
                        "mkdir -p /home/sdoctor/.cache/pip /home/sdoctor/.npm && "
                        "chmod 0777 /home/sdoctor/.cache/pip /home/sdoctor/.npm",
                    ],
                    workdir="/",
                    user="0",
                )
                if cache_result.exit_code != 0:
                    raise ContainerPreparationError(
                        "could not prepare package cache directories"
                    )
            if repo is not None:
                typer.echo(
                    f"Copied {copied_file_count} "
                    f"{'file' if copied_file_count == 1 else 'files'} "
                    f"({copied_byte_count} bytes); skipped {skipped_file_count} "
                    f"{'file' if skipped_file_count == 1 else 'files'}."
                )
        except ContainerPreparationError:
            raise
        except RepositoryError:
            raise
        except docker.errors.DockerException as exc:
            raise ContainerPreparationError(
                "could not initialize the container"
            ) from exc

        import sys
        print(f"DEBUG: container preparation done, container={container.id}", file=sys.stderr)
        sys.stderr.flush()

        try:
            shell = _PersistentShell(container, user=_SETUP_USER)
        except (docker.errors.DockerException, requests.exceptions.RequestException) as exc:
            raise ContainerPreparationError(
                "could not start the setup shell"
            ) from exc
        command_run_started_at = time.monotonic()
        current_directory = "."
        current_python_environment = "default"
        failed_contexts: list[tuple[str, str, bool, int]] = []
        active_placeholders: set[str] = set()
        probe_attempts = 0
        installed_node_version = (
            _container_node_version(container) if node_engine is not None else None
        )
        node_version_warning = _node_version_warning(
            node_engine,
            installed_node_version,
        )
        import sys
        print(f"DEBUG: entering step loop, steps={len(steps)}", file=sys.stderr)
        sys.stderr.flush()
        for index, step in enumerate(steps):
            import sys
            print(f"DEBUG step loop: index={index}, step={step.command}, status={step.status}", file=sys.stderr)
            sys.stderr.flush()
            if step.status != "Not run":
                continue
            if node_prerequisite_failed and (
                step.component_type == "Node"
                or re.match(
                    r"^\s*(?:npm|npx|yarn|pnpm)(?:\s|$)",
                    step.command,
                    re.IGNORECASE,
                )
            ):
                step.status = (
                    "Not run (Node component not tested: prerequisite failed)"
                )
                typer.echo(
                    f"[NOT RUN] {_mask_secrets(step.command, secrets)} "
                    "(Node component not tested: prerequisite failed)"
                )
                continue
            active_shell = shell
            if step.is_prerequisite:
                if root_shell is None:
                    try:
                        root_shell = _PersistentShell(container, user="0")
                    except (
                        docker.errors.DockerException,
                        requests.exceptions.RequestException,
                    ) as exc:
                        raise ContainerPreparationError(
                            "could not start the root prerequisite shell"
                        ) from exc
                active_shell = root_shell
            if keep_going and failed_contexts:
                next_directory = _directory_after_cd(
                    current_directory,
                    step.command,
                )
                step_python_environment = _python_environment_after(
                    step.command,
                    current_directory,
                    current_python_environment,
                )
                blocker = next(
                    (
                        failed_index
                        for (
                            failed_directory,
                            failed_environment,
                            failed_python,
                            failed_index,
                        ) in failed_contexts
                        if next_directory is None
                        and (
                            current_directory == failed_directory
                            or (
                                failed_python
                                and _uses_python_environment(step.command)
                                and step_python_environment == failed_environment
                            )
                        )
                    ),
                    None,
                )
                if blocker is not None:
                    step.status = f"Not run (blocked by step {blocker})"
                    typer.echo(
                        f"[NOT RUN] {_mask_secrets(step.command, secrets)} "
                        f"(blocked by step {blocker})"
                    )
                    continue
                step.ran_despite_failure = True
            else:
                step_python_environment = _python_environment_after(
                    step.command,
                    current_directory,
                    current_python_environment,
                )
            started_at = time.monotonic()
            result: Optional[_CommandResult] = None
            diagnosis: Optional[Diagnosis] = None
            tool_error: Optional[Exception] = None
            while True:
                effective_timeout = timeout_seconds
                timeout_kind = "command"
                if total_timeout is not None:
                    remaining_total = total_timeout - (
                        time.monotonic() - command_run_started_at
                    )
                    if remaining_total <= 0:
                        result = _CommandResult(
                            exit_code=124,
                            output="",
                            timed_out=True,
                            timeout_kind="total",
                        )
                        effective_timeout = total_timeout
                        timeout_kind = "total"
                    elif remaining_total <= timeout_seconds:
                        effective_timeout = remaining_total
                        timeout_kind = "total"

                progress = _LiveProgress(_mask_secrets(step.command, secrets))

                def update_progress(elapsed: float) -> None:
                    _check_work_directory_limit(container, work_size_mb)
                    progress.update(elapsed)

                try:
                    if result is None or result.exit_code == 0:
                        _check_work_directory_limit(container, work_size_mb)
                        command_to_run = step.command
                        if component_mode and step.working_directory is not None:
                            directory = posixpath.normpath(
                                f"/work/{step.working_directory}"
                            )
                            if directory != "/work" and not directory.startswith(
                                "/work/"
                            ):
                                raise DockerExecutionError(
                                    "Component working directory escaped /work."
                                )
                            command_to_run = (
                                f"cd {shlex.quote(directory)} && {step.command}"
                            )
                        result = active_shell.run(
                            command_to_run,
                            timeout_seconds=effective_timeout,
                            timeout_kind=timeout_kind,
                            progress_callback=update_progress,
                        )
                        if not result.timed_out:
                            _check_work_directory_limit(container, work_size_mb)
                except (
                    docker.errors.DockerException,
                    requests.exceptions.RequestException,
                    DockerToolError,
                ) as exc:
                    tool_error = exc
                    # Set step status for tool error before breaking
                    step.status = "tool error"
                    step.elapsed = time.monotonic() - started_at
                    step.diagnosis = _report_tool_error(
                        step.command,
                        str(tool_error),
                        secrets,
                    )
                    break
                finally:
                    progress.clear()

                if tool_error is not None:
                    break
                result.output = _sanitize_output(result.output, secrets)
                result.diagnostic_output = _sanitize_output(
                    result.diagnostic_output,
                    secrets,
                )
                step.elapsed = time.monotonic() - started_at
                if result.exit_code == 0:
                    diagnosis = None
                    break

                cd_diagnosis = (
                    _missing_repo_cd_diagnosis(
                        step.command,
                        repo,
                        result.output,
                    )
                    if repo is not None
                    else None
                )
                if result.timed_out:
                    diagnosis = _timeout_diagnosis(
                        result.last_output_age,
                        result.timeout_kind,
                    )
                elif cd_diagnosis is not None:
                    diagnosis = cd_diagnosis
                elif result.exit_code is not None:
                    diagnosis = diagnose(
                        step.command,
                        result.exit_code,
                        result.diagnostic_output or result.output,
                        project_root=project_root,
                        readme_commands=commands,
                        network_policy=active_network_policy.value,
                    )

                variable = missing_environment_variable(
                    result.diagnostic_output or result.output
                )
                if (
                    not probe_env
                    or diagnosis is None
                    or not diagnosis.title.startswith(
                        "Required environment variable"
                    )
                    or variable is None
                ):
                    break
                if variable in probed_variables:
                    break
                probed_variables.append(variable)
                step.probed_variables.append(variable)
                if probe_attempts >= _MAX_ENV_PROBES:
                    break

                if total_timeout is not None:
                    remaining_total = total_timeout - (
                        time.monotonic() - command_run_started_at
                    )
                    if remaining_total <= 0:
                        result = _CommandResult(
                            exit_code=124,
                            output="",
                            timed_out=True,
                            timeout_kind="total",
                        )
                        diagnosis = _timeout_diagnosis(None, "total")
                        step.elapsed = time.monotonic() - started_at
                        break
                    probe_timeout = min(timeout_seconds, remaining_total)
                else:
                    probe_timeout = timeout_seconds

                typer.echo(
                    f"[PROBE] Retrying README step "
                    f"{_readme_failure_number(steps, index)} with a placeholder "
                    f"for {variable}."
                )
                try:
                    probe_result = shell.run(
                        f"export {variable}={shlex.quote(_ENV_PROBE_PLACEHOLDER)}",
                        timeout_seconds=probe_timeout,
                        timeout_kind="total" if total_timeout is not None else "command",
                    )
                except (
                    docker.errors.DockerException,
                    requests.exceptions.RequestException,
                ) as exc:
                    raise DockerExecutionError(
                        f"Could not set a probe placeholder for {variable}: {exc}"
                    ) from exc
                if probe_result.timed_out:
                    result = probe_result
                    effective_timeout = probe_timeout
                    diagnosis = _timeout_diagnosis(
                        probe_result.last_output_age,
                        probe_result.timeout_kind,
                    )
                    step.elapsed = time.monotonic() - started_at
                    break
                if probe_result.exit_code != 0:
                    raise DockerExecutionError(
                        f"Could not set a probe placeholder for {variable}."
                    )
                active_placeholders.add(variable)
                probe_attempts += 1
                result = None

            step.used_placeholder_variables = bool(active_placeholders)
            elapsed = step.elapsed
            if tool_error is not None:
                result = _CommandResult(exit_code=None, output=str(tool_error))
                step.elapsed = time.monotonic() - started_at
                elapsed = step.elapsed
                diagnosis = _docker_tool_error_diagnosis(step.command, secrets)
            if result.exit_code == 0:
                step.status = "PASS"
                step.exit_code = result.exit_code
                step.output_tail = result.output
                step.passed_with_placeholders = step.used_placeholder_variables
                step_directory = _directory_after_cd(
                    current_directory,
                    step.command,
                )
                if step_directory is not None:
                    current_directory = step_directory
                current_python_environment = step_python_environment
                labels = []
                if step.ran_despite_failure:
                    labels.append("ran despite earlier failure")
                if step.used_placeholder_variables:
                    labels.append("with placeholder variables")
                label = " " + " ".join(f"({item})" for item in labels) if labels else ""
                prefix = "[setup-doctor prerequisite] " if step.is_prerequisite else ""
                typer.echo(
                    f"[PASS] {prefix}{_mask_secrets(step.command, secrets)}{label} "
                    f"({elapsed:.2f}s)"
                )
                if step.is_prerequisite and node_engine is not None:
                    installed_node_version = _container_node_version(container)
                    node_version_warning = _node_version_warning(
                        node_engine,
                        installed_node_version,
                    )
                continue

            environment_failure = step.is_prerequisite or (
                diagnosis is not None
                and (
                    diagnosis.title.startswith(
                        "The container image does not include "
                    )
                    or diagnosis.title
                    in {
                        "The container has no network access (--network off)",
                        "The container could not reach the network",
                    }
                )
            )
            step.status = (
                "tool error"
                if tool_error is not None
                else "environment"
                if environment_failure
                else "timeout"
                if result.timed_out
                else "FAIL"
            )
            step.exit_code = None if tool_error is not None else result.exit_code
            step.output_tail = _sanitize_output(result.output, secrets)
            if tool_error is not None:
                step.diagnosis = _report_tool_error(
                    step.command,
                    str(tool_error),
                    secrets,
                )
            else:
                step.diagnosis = _report_failure(
                    step.command,
                    result.exit_code,
                    result.output,
                    elapsed,
                    timed_out=result.timed_out,
                    diagnostic_output=result.diagnostic_output,
                    diagnosis_override=diagnosis,
                    timeout_seconds=effective_timeout,
                    timeout_kind=result.timeout_kind,
                    last_output_age=result.last_output_age,
                    secrets=secrets,
                    ran_despite_failure=step.ran_despite_failure,
                    environment_failure=environment_failure,
                    is_prerequisite=step.is_prerequisite,
                    used_placeholder_variables=step.used_placeholder_variables,
                )
            if step.is_prerequisite:
                for blocked_step in steps[index + 1 :]:
                    if blocked_step.status != "Not run":
                        continue
                    if (
                        blocked_step.component_type == "Node"
                        or re.match(
                            r"^\s*(?:npm|npx|yarn|pnpm)(?:\s|$)",
                            blocked_step.command,
                            re.IGNORECASE,
                        )
                    ):
                        blocked_step.status = (
                            "Not run (Node component not tested: prerequisite failed)"
                        )
                        typer.echo(
                            f"[NOT RUN] {_mask_secrets(blocked_step.command, secrets)} "
                            "(Node component not tested: prerequisite failed)"
                        )
                continue
            failed_contexts.append(
                (
                    current_directory,
                    step_python_environment,
                    _uses_python_environment(step.command),
                    index + 1,
                )
            )
            current_python_environment = step_python_environment
            for blocked_step in steps[index + 1 :]:
                if not keep_going and blocked_step.status == "Not run":
                    blocked_step.status = f"Not run (blocked by step {index + 1})"
                    typer.echo(
                        f"[NOT RUN] {_mask_secrets(blocked_step.command, secrets)} "
                        f"(blocked by step {index + 1})"
                    )
            if not keep_going or result.timed_out:
                if keep_going and result.timed_out:
                    for blocked_step in steps[index + 1 :]:
                        if blocked_step.status == "Not run":
                            blocked_step.status = (
                                f"Not run (blocked by step {index + 1})"
                            )
                            typer.echo(
                                f"[NOT RUN] {_mask_secrets(blocked_step.command, secrets)} "
                                f"(blocked by step {index + 1})"
                            )
                break
        run_completed = True
    except ContainerPreparationError:
        preparation_failed = True
        raise
    except WorkDirectoryLimitError as exc:
        # Write report with correct work_size_enforcement before re-raising
        if report_path is not None:
            write_report(
                report_path,
                steps,
                found_outside_section,
                run_completed=False,
                image=image,
                environment_names=environment_names,
                secrets=secrets,
                probed_variables=probed_variables,
                node_version_warning=node_version_warning,
                node_engine=node_engine,
                network_policy=active_network_policy.value,
                work_size_mb=work_size_mb,
                work_size_enforcement=work_size_enforcement,
                monitor_warnings=monitor_warnings,
                components=components,
                component_results=component_results,
                component_suggestions=component_suggestions,
            )
        raise
    finally:
        signal.signal(signal.SIGINT, previous_signal_handlers[0])
        signal.signal(signal.SIGTERM, previous_signal_handlers[1])
        if shell is not None:
            try:
                shell.close()
            except Exception as exc:
                run_completed = False
                typer.echo(f"Warning: could not close container shell: {exc}", err=True)
        if root_shell is not None:
            try:
                root_shell.close()
            except Exception as exc:
                run_completed = False
                typer.echo(
                    f"Warning: could not close root prerequisite shell: {exc}",
                    err=True,
                )
        if container is not None:
            try:
                container.remove(force=True)
            except Exception as exc:
                run_completed = False
                typer.echo(f"Warning: could not remove Docker container: {exc}", err=True)
        if prepared_node_image is not None and client is not None:
            try:
                client.images.remove(prepared_node_image, force=True)
            except docker.errors.NotFound:
                pass
            except docker.errors.DockerException as exc:
                run_completed = False
                typer.echo(
                    f"Warning: could not remove temporary Node prerequisite image: {exc}",
                    err=True,
                )
        if client is not None:
            try:
                client.close()
            except Exception as exc:
                run_completed = False
                typer.echo(f"Warning: could not close Docker client: {exc}", err=True)
        if report_path is not None and not preparation_failed:
            write_report(
                report_path,
                steps,
                found_outside_section,
                run_completed=run_completed,
                image=image,
                environment_names=environment_names,
                secrets=secrets,
                probed_variables=probed_variables,
                node_version_warning=node_version_warning,
                node_engine=node_engine,
                network_policy=active_network_policy.value,
                work_size_mb=work_size_mb,
                work_size_enforcement=work_size_enforcement,
                monitor_warnings=monitor_warnings,
                components=components,
                component_results=component_results,
                component_suggestions=component_suggestions,
            )
    if probed_variables:
        typer.echo(
            "Warning: steps passed only with placeholders are not verified "
            "with real environment values."
        )
        typer.echo(f"Variables this project needs: {', '.join(probed_variables)}")
        typer.echo("Generated .env.example:")
        typer.echo(_probe_env_example(probed_variables))
    return RunResult(
        steps=steps,
        completed=run_completed,
        probed_variables=probed_variables,
        node_version_warning=node_version_warning,
        work_size_enforcement=work_size_enforcement,
        monitor_warnings=monitor_warnings,
    )

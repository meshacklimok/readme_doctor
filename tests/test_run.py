import json
import io
import re
import socket
import tarfile
from types import SimpleNamespace
from typing import Optional

import docker
import pytest
import requests
from typer.testing import CliRunner

from setup_doctor import runner
from setup_doctor import cli
from setup_doctor.cli import app


class FakeContainer:
    def __init__(self, results: list[SimpleNamespace]) -> None:
        self.results = results
        self.commands: list[str] = []
        self.archived_files: list[str] = []
        self.events: list[str] = []
        self.removed = False
        self.killed = False
        self.work_directory_ready = False
        self.copy_error: Optional[Exception] = None
        self.id = "fake-container"
        self.node_version: Optional[bytes] = b"v20.0.0\n"
        self.work_size_kib = 0
        self.client = SimpleNamespace(api=FakeAPI(self))

    def start(self) -> None:
        self.events.append("start")

    def kill(self) -> None:
        self.killed = True

    def exec_run(
        self, command: list[str], workdir: str, user: Optional[str] = None
    ) -> SimpleNamespace:
        if command == ["node", "--version"]:
            self.events.append("node-version")
            return SimpleNamespace(
                exit_code=0 if self.node_version is not None else 127,
                output=self.node_version or b"",
            )
        if command[:2] == ["/bin/sh", "-c"] and "/etc/passwd" in command[2]:
            self.events.append("user-create")
            assert user == "0"
            self.user_created = True
            return SimpleNamespace(exit_code=0, output=b"")
        if command[:2] == ["/bin/sh", "-c"]:
            self.events.append("cache-dirs")
            assert user == "0"
            return SimpleNamespace(exit_code=0, output=b"")
        if command == ["mkdir", "-p", "-m", "0777", "/work"]:
            self.events.append("mkdir")
            assert workdir == "/" and user == "0"
            self.work_directory_ready = True
            return SimpleNamespace(exit_code=0, output=b"")
        if command == ["du", "-sk", "/work"]:
            self.events.append("du")
            return SimpleNamespace(
                exit_code=0,
                output=f"{self.work_size_kib}\t/work\n".encode(),
            )
        raise AssertionError(f"Unexpected container command: {command}")

    def put_archive(self, path: str, archive_data: bytes) -> bool:
        assert path == "/work"
        assert self.work_directory_ready, "put_archive called before mkdir /work"
        self.events.append("copy")
        if self.copy_error is not None:
            raise self.copy_error
        with tarfile.open(fileobj=io.BytesIO(archive_data), mode="r") as archive:
            self.archived_files = archive.getnames()
        return True

    def remove(self, force: bool) -> None:
        assert force is True
        self.removed = True


class FakeAPI:
    def __init__(self, container: FakeContainer) -> None:
        self.container = container
        self.create_options: dict[str, object] = {}
        self.sockets: dict[str, FakeInteractiveSocket] = {}
        self.ready_markers: dict[str, str] = {}
        self.exec_users: list[Optional[str]] = []
        self.return_raw_socket = False

    def exec_create(
        self,
        container_id: str,
        cmd: list[str],
        stdin: bool,
        stdout: bool,
        stderr: bool,
        tty: bool,
        workdir: str,
        user: Optional[str] = None,
    ) -> dict[str, str]:
        assert container_id == self.container.id
        assert stdin and stdout and stderr and tty
        self.container.events.append("shell")
        exec_id = f"persistent-shell-{len(self.sockets) + 1}"
        self.create_options = {"cmd": cmd, "workdir": workdir, "user": user}
        self.exec_users.append(user)
        self.ready_markers[exec_id] = re.search(
            r"(__SETUP_DOCTOR_READY_[a-f0-9]+__)", cmd[-1]
        ).group(1)
        self.sockets[exec_id] = FakeInteractiveSocket(self.container)
        return {"Id": exec_id}

    def exec_start(self, exec_id: str, tty: bool, socket: bool) -> object:
        assert exec_id in self.sockets
        assert tty and socket
        sock = self.sockets[exec_id]
        sock.buffer.extend(f"{self.ready_markers[exec_id]}:ready\n".encode())
        if self.return_raw_socket:
            return sock
        return FakeSocketIO(sock)


class FakeSocketIO:
    def __init__(self, sock: "FakeInteractiveSocket") -> None:
        self._sock = sock


class FakeInteractiveSocket:
    def __init__(self, container: FakeContainer) -> None:
        self.container = container
        self.buffer = bytearray()
        self.closed = False
        self.blocked = False

    def settimeout(self, _timeout: Optional[float]) -> None:
        _ = _timeout
        pass

    def sendall(self, data: bytes) -> None:
        command = data.decode()
        ready_match = re.search(r"(__SETUP_DOCTOR_READY_[a-f0-9]+__)", command)
        if ready_match:
            self.buffer.extend(f"{ready_match.group(1)}:ready\n".encode())
            return

        marker_match = re.search(r"(__SETUP_DOCTOR_STEP_[a-f0-9]+__)", command)
        assert marker_match is not None
        self.container.commands.append(command)
        if command.lstrip().startswith("export "):
            self.buffer.extend(f"\n{marker_match.group(1)}:0\n".encode())
            return
        result = self.container.results.pop(0)
        self.buffer.extend(result.output)
        if result.block:
            self.blocked = True
            return
        self.buffer.extend(f"\n{marker_match.group(1)}:{result.exit_code}\n".encode())

    def recv(self, size: int) -> bytes:
        if self.buffer:
            result = bytes(self.buffer[:size])
            del self.buffer[:size]
            return result
        if self.blocked:
            raise socket.timeout()
        return b""

    def close(self) -> None:
        self.closed = True


class FakeClient:
    def __init__(self, container: FakeContainer) -> None:
        self.container = container
        self.create_options: dict[str, object] = {}
        self.create_calls: list[dict[str, object]] = []
        self.create_errors: list[Exception] = []
        self.closed = False
        self.leftover_containers: list[FakeContainer] = []
        self.container_list_options: dict[str, object] = {}
        self.api = container.client.api
        self.images = FakeImages()
        self.containers = SimpleNamespace(
            create=self._create_container,
            list=self._list_containers,
        )
        self.volumes = FakeVolumes()

    def _create_container(self, image: str, **kwargs: object) -> FakeContainer:
        self.create_calls.append({"image": image, **kwargs})
        if self.create_errors:
            raise self.create_errors.pop(0)
        self.container.events.append("create")
        self.create_options = {"image": image, **kwargs}
        return self.container

    def _list_containers(self, **kwargs: object) -> list[FakeContainer]:
        self.container_list_options = kwargs
        return self.leftover_containers

    def close(self) -> None:
        self.closed = True


class FakeVolume:
    def __init__(self, name: str) -> None:
        self.name = name
        self.removed = False

    def remove(self, force: bool) -> None:
        assert force
        self.removed = True


class FakeVolumes:
    def __init__(self) -> None:
        self.items: list[FakeVolume] = []
        self.created: list[str] = []

    def list(self) -> list[FakeVolume]:
        return self.items

    def create(self, name: str, labels: dict[str, str]) -> FakeVolume:
        assert labels == {"setup-doctor": "true"}
        volume = FakeVolume(name)
        self.items.append(volume)
        self.created.append(name)
        return volume


class FakeImage:
    def __init__(
        self,
        image_id: str,
        labels: Optional[dict[str, str]] = None,
    ) -> None:
        self.id = image_id
        self.attrs = {"Config": {"Labels": labels or {}}}


class FakeImages:
    def __init__(self) -> None:
        self.pulled: list[str] = []
        self.items: list[FakeImage] = []
        self.removed: list[str] = []
        self.list_filters: list[dict[str, object]] = []

    def pull(self, image: str) -> None:
        self.pulled.append(image)

    def list(
        self,
        filters: Optional[dict[str, str]] = None,
    ) -> list[FakeImage]:
        self.list_filters.append({"filters": filters or {}})
        return self.items

    def get(self, image: str) -> FakeImage:
        match = next((item for item in self.items if item.id == image), None)
        if match is None:
            raise docker.errors.ImageNotFound("image not found")
        return match

    def remove(self, image: str, force: bool) -> None:
        assert force
        self.removed.append(image)
        self.items[:] = [item for item in self.items if item.id != image]


class FakePrepContainer:
    def __init__(self, client: "FakePrepClient") -> None:
        self.client = client
        self.id = f"prep-container-{len(client.prep_containers) + 1}"
        self.started = False
        self.removed = False
        self.exec_options: dict[str, object] = {}
        self.commit_options: dict[str, object] = {}
        self.killed = False

    def start(self) -> None:
        self.started = True

    def exec_run(
        self,
        command: list[str],
        workdir: str,
        user: Optional[str] = None,
        demux: bool = False,
    ) -> SimpleNamespace:
        _ = (workdir, user, demux)
        if command[:3] == ["rm", "-f", "--"]:
            return SimpleNamespace(exit_code=0, output=b"")
        offset_match = re.search(r"tail -c \+(\d+)", command[-1])
        assert offset_match is not None
        output = b"".join(
            (stdout or b"") + (stderr or b"")
            for stdout, stderr in self.client.api.output_chunks
        )
        offset = int(offset_match.group(1)) - 1
        return SimpleNamespace(exit_code=0, output=output[offset:])

    def kill(self) -> None:
        self.killed = True

    def commit(
        self,
        repository: str,
        tag: str,
        changes: list[str],
    ) -> FakeImage:
        self.commit_options = {
            "repository": repository,
            "tag": tag,
            "changes": changes,
        }
        full_tag = f"{repository}:{tag}"
        labels = {
            entry.removeprefix("LABEL ").split("=", maxsplit=1)[0]:
            entry.split("=", maxsplit=1)[1]
            for entry in changes
        }
        image = FakeImage(full_tag, labels)
        self.client.images.items.append(image)
        return image

    def remove(self, force: bool) -> None:
        assert force
        self.removed = True


class FakePrepClient:
    def __init__(self) -> None:
        self.images = FakeImages()
        self.api = FakePrepAPI()
        self.create_options: list[dict[str, object]] = []
        self.prep_containers: list[FakePrepContainer] = []
        self.containers = SimpleNamespace(create=self._create_container)

    def _create_container(self, image: str, **kwargs: object) -> FakePrepContainer:
        self.create_options.append({"image": image, **kwargs})
        container = FakePrepContainer(self)
        self.prep_containers.append(container)
        return container


class FakePrepAPI:
    def __init__(self) -> None:
        self.exec_options: dict[str, object] = {}
        self.exec_id = "prep-exec"
        self.output_chunks = [(b"node installed\n", b"")]
        self.exec_start_error: Optional[Exception] = None
        self.running_polls = 0
        self.poll_count = 0

    def exec_create(self, container_id: str, **kwargs: object) -> dict[str, str]:
        self.exec_options = {"container_id": container_id, **kwargs}
        return {"Id": self.exec_id}

    def exec_start(self, exec_id: str, detach: bool) -> None:
        assert exec_id == self.exec_id
        assert detach
        if self.exec_start_error is not None:
            raise self.exec_start_error

    def exec_inspect(self, exec_id: str) -> dict[str, object]:
        assert exec_id == self.exec_id
        self.poll_count += 1
        if self.poll_count <= self.running_polls:
            return {"Running": True, "ExitCode": None}
        return {"Running": False, "ExitCode": 0}


def _readme(tmp_path, commands: str = "echo first\necho second") -> str:
    path = tmp_path / "README.md"
    path.write_text(f"# Install\n\n```sh\n{commands}\n```\n", encoding="utf-8")
    return str(path)


def _result(
    exit_code: int, output: bytes = b"", block: bool = False
) -> SimpleNamespace:
    return SimpleNamespace(exit_code=exit_code, output=output, block=block)


def test_run_reports_all_steps_passing_and_reuses_container(tmp_path, monkeypatch) -> None:
    container = FakeContainer([_result(0), _result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(app, ["run", _readme(tmp_path), "--yes"])

    assert result.exit_code == 0
    assert "[PASS] echo first" in result.stdout
    assert "[PASS] echo second" in result.stdout
    assert len(container.commands) == 2
    assert client.api.create_options["workdir"] == "/work"
    assert client.api.create_options["cmd"][:4] == [
        "/bin/bash",
        "--noprofile",
        "--norc",
        "-c",
    ]
    assert "stty -echo;" in client.api.create_options["cmd"][4]
    assert "PS1=''" in client.api.create_options["cmd"][4]
    assert "PS2=''" in client.api.create_options["cmd"][4]
    assert "PROMPT_COMMAND=''" in client.api.create_options["cmd"][4]
    assert "VIRTUAL_ENV_DISABLE_PROMPT=1" in client.api.create_options["cmd"][4]
    assert client.images.pulled == ["python:3.12-slim"]
    assert client.api.timeout == 310
    assert client.create_options["command"] == ["sleep", "infinity"]
    assert container.events[:4] == [
        "create",
        "start",
        "user-create",
        "mkdir",
    ]
    assert client.create_options["mem_limit"] == "1g"
    assert client.create_options["nano_cpus"] == 1_000_000_000
    assert client.create_options["privileged"] is False
    assert client.create_options["cap_drop"] == ["ALL"]
    assert client.create_options["security_opt"] == ["no-new-privileges:true"]
    assert client.create_options["pids_limit"] == 512
    assert client.create_options["network_mode"] == "bridge"
    assert client.create_options["pid_mode"] == ""
    assert client.create_options["ipc_mode"] == ""
    assert client.create_options["devices"] == []
    assert client.create_options["tmpfs"]["/tmp"].endswith("size=256m")
    assert client.create_options["storage_opt"] == {"size": "2048M"}
    assert "volumes" not in client.create_options
    assert client.create_options["environment"] == {
        "PIP_PROGRESS_BAR": "off",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "npm_config_progress": "false",
        "HOME": "/home/sdoctor",
    }
    assert client.api.exec_users == ["sdoctor"]
    assert container.removed
    assert client.closed
    assert "Verdict: README steps passed" in result.stdout


def test_run_auto_selects_python_image_and_explains_choice(tmp_path, monkeypatch) -> None:
    (tmp_path / ".python-version").write_text("3.11.7\n", encoding="utf-8")
    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path, "echo hello"), "--yes"],
    )

    assert result.exit_code == 0
    assert (
        "Using Docker image python:3.11-slim "
        "(selected from the .python-version file.)"
    ) in result.stdout
    assert client.images.pulled == ["python:3.11-slim"]


def test_network_off_is_reported_and_disables_container_networking(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    report_path = tmp_path / "network-report.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "echo offline"),
            "--network",
            "off",
            "--work-size-mb",
            "64",
            "--yes",
            "--format",
            "json",
            "--report",
            str(report_path),
        ],
    )
    payload = json.loads(result.stdout)

    assert result.exit_code == 0
    assert payload["network_policy"] == "off"
    assert "network policy: off" in result.output
    assert "Network policy: `off`" in report_path.read_text(encoding="utf-8")
    assert client.create_options["network_mode"] == "none"
    assert client.create_options["storage_opt"] == {"size": "64M"}


def test_network_off_explains_network_dependent_command_failure(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer(
        [
            _result(
                1,
                b"WARNING: Retrying after connection broken by "
                b"'Temporary failure in name resolution'\n"
                b"WARNING: Retrying after connection broken by "
                b"'Failed to establish a new connection'\n"
                b"ERROR: Could not find a version that satisfies the "
                b"requirement requests\n"
                b"ERROR: No matching distribution found for requests\n",
            )
        ]
    )
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "pip install example"),
            "--network",
            "off",
            "--yes",
            "--format",
            "json",
        ],
    )
    payload = json.loads(result.stdout)

    assert result.exit_code == 2
    assert payload["steps"][0]["diagnosis"]["title"] == (
        "The container has no network access (--network off)"
    )
    assert payload["steps"][0]["diagnosis"]["confidence"] == "likely"
    assert payload["steps"][0]["status"] == "environment"
    assert payload["network_policy"] == "off"
    assert payload["verdict"] == (
        "Setup incomplete: network disabled; steps that need downloads were not tested"
    )
    assert payload["what_to_fix_in_readme"] == []


def test_network_off_verdict_is_preserved_in_per_component_mode(
    tmp_path, monkeypatch
) -> None:
    project = tmp_path / "project"
    backend = project / "backend"
    backend.mkdir(parents=True)
    (backend / "requirements.txt").write_text("requests\n", encoding="utf-8")
    readme = project / "README.md"
    readme.write_text(
        "# Install\n\n```sh\npip install -r backend/requirements.txt\n```\n",
        encoding="utf-8",
    )
    container = FakeContainer(
        [
            _result(
                1,
                b"Temporary failure in name resolution\n"
                b"ERROR: Could not find a version that satisfies the "
                b"requirement requests\n",
            )
        ]
    )
    monkeypatch.setattr(runner, "_create_client", lambda: FakeClient(container))

    result = CliRunner().invoke(
        app,
        [
            "run",
            str(readme),
            "--repo",
            str(project),
            "--per-component",
            "--network",
            "off",
            "--yes",
            "--format",
            "json",
        ],
    )
    payload = json.loads(result.stdout)

    assert result.exit_code == 2
    assert payload["verdict"] == (
        "Setup incomplete: network disabled; steps that need downloads were not tested"
    )
    assert payload["component_results"][0]["verdict"] == payload["verdict"]
    assert payload["what_to_fix_in_readme"] == []


def test_per_component_default_repo_does_not_archive_parent(
    tmp_path, monkeypatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (tmp_path / "root-marker.txt").write_text("root\n", encoding="utf-8")
    (project / "requirements.txt").write_text("requests\n", encoding="utf-8")
    readme = project / "README.md"
    readme.write_text(
        "# Install\n\n```sh\npip install -r requirements.txt\n```\n",
        encoding="utf-8",
    )
    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        ["run", str(readme), "--per-component", "--format", "json", "--yes"],
    )

    assert result.exit_code == 0
    assert "root-marker.txt" not in container.archived_files


def test_network_failure_with_network_enabled_is_an_environment_problem(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer(
        [
            _result(
                1,
                b"npm ERR! getaddrinfo EAI_AGAIN registry.npmjs.org\n",
            )
        ]
    )
    monkeypatch.setattr(runner, "_create_client", lambda: FakeClient(container))

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "npm install"),
            "--no-prereqs",
            "--yes",
            "--format",
            "json",
        ],
    )
    payload = json.loads(result.stdout)

    assert result.exit_code == 2
    assert payload["steps"][0]["status"] == "environment"
    assert payload["steps"][0]["diagnosis"]["title"] == (
        "The container could not reach the network"
    )
    assert payload["steps"][0]["diagnosis"]["confidence"] == "likely"
    assert "host connection and Docker DNS" in payload["steps"][0]["diagnosis"]["fix"]
    assert payload["what_to_fix_in_readme"] == []
    assert payload["verdict"] == "Setup incomplete: environment or prerequisite problem"


def test_component_execution_starts_each_step_in_its_attributed_directory(
    monkeypatch,
) -> None:
    container = FakeContainer([_result(0, b"hello\n")])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    steps = [
        runner.StepResult(
            command="echo hello",
            working_directory="backend",
            component="backend",
            component_type="Python",
        )
    ]

    result = runner.run_commands(
        ["echo hello"],
        image="python:3.12-slim",
        step_results=steps,
        component_mode=True,
    )

    assert result.completed
    assert container.commands[0].startswith("cd /work/backend && echo hello")


def test_work_size_monitor_stops_run_when_storage_quota_is_unavailable(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer([])
    container.work_size_kib = 2048
    client = FakeClient(container)
    client.create_errors.append(
        docker.errors.APIError("storage-opt size is not supported by this driver")
    )
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    report_path = tmp_path / "work-limit.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "echo should-not-run"),
            "--work-size-mb",
            "1",
            "--yes",
            "--report",
            str(report_path),
        ],
    )

    assert result.exit_code == 2
    assert "/work exceeded the configured 1 MiB size limit" in result.output
    assert "live /work monitor (storage quota unavailable)" in report_path.read_text(
        encoding="utf-8"
    )
    assert len(client.create_calls) == 2
    assert "storage_opt" in client.create_calls[0]
    assert "storage_opt" not in client.create_calls[1]
    assert container.removed
    assert client.closed


def _du_response(container: FakeContainer, exit_code: int, output: bytes):
    original_exec_run = container.exec_run
    def _du(command: list[str], workdir: str, user: Optional[str] = None):
        if command == ["du", "-sk", "/work"]:
            return SimpleNamespace(exit_code=exit_code, output=output)
        return original_exec_run(command, workdir, user)

    return _du


def test_du_cannot_inspect_work_ends_run_with_error_and_removes_container(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer([_result(0, b"ok\n")])
    container.exec_run = _du_response(container, 1, b"")  # type: ignore[assignment]
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    report_path = tmp_path / "du-fail.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "echo hi"),
            "--yes",
            "--report",
            str(report_path),
        ],
    )

    assert result.exit_code == 2
    assert "Could not inspect /work size inside the container" in result.output
    assert container.removed
    assert client.closed
    report = report_path.read_text(encoding="utf-8")
    assert "## Step 1: Not run" in report
    assert "Setup incomplete" in report


def test_du_exit_one_with_size_line_is_treated_as_success(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer([_result(0, b"ok\n")])
    container.exec_run = _du_response(container, 1, b"1234\t/work\n")  # type: ignore[assignment]
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    report_path = tmp_path / "du-ok.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "echo hi"),
            "--yes",
            "--report",
            str(report_path),
        ],
    )

    assert result.exit_code == 0
    assert "[PASS]" in result.output
    assert container.removed
    report = report_path.read_text(encoding="utf-8")
    assert "Work size monitor warnings" not in report


def test_du_unparseable_output_ends_run_with_error(tmp_path, monkeypatch) -> None:
    container = FakeContainer([_result(0, b"ok\n")])
    container.exec_run = _du_response(container, 0, b"n/a\n")  # type: ignore[assignment]
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "echo hi"),
            "--yes",
        ],
    )

    assert result.exit_code == 2
    assert "Could not parse /work size reported by du" in result.output
    assert container.removed
    assert client.closed


def test_work_size_monitor_raising_ends_run_with_report(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer([_result(0, b"ok\n")])
    original_exec_run = container.exec_run

    def _du_raises(
        command: list[str], workdir: str, user: Optional[str] = None
    ) -> SimpleNamespace:
        if command == ["du", "-sk", "/work"]:
            raise docker.errors.DockerException("daemon gone")
        return original_exec_run(command, workdir, user)

    container.exec_run = _du_raises  # type: ignore[assignment]
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    report_path = tmp_path / "monitor.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "echo hi"),
            "--yes",
            "--report",
            str(report_path),
        ],
    )

    assert result.exit_code == 2
    assert "daemon gone" in result.output
    report = report_path.read_text(encoding="utf-8")
    assert "## Step 1: tool error" in report
    assert container.removed
    assert client.closed


def test_json_output_has_machine_readable_result_shape(tmp_path, monkeypatch) -> None:
    container = FakeContainer([_result(0, b"hello\n")])
    client = FakeClient(container)

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path, "echo hello"), "--yes", "--format", "json"],
    )
    payload = json.loads(result.stdout)

    assert result.exit_code == 0
    assert payload["image"] == "python:3.12-slim"
    assert payload["network_policy"] == "on"
    assert set(payload) == {
        "image",
        "network_policy",
        "components",
        "component_results",
        "environment_variables",
        "probed_environment_variables",
        "probe_env_example",
        "node_version_warning",
        "steps",
        "summary",
        "verdict",
        "what_to_fix_in_readme",
    }
    assert len(payload["steps"]) == 1
    step = payload["steps"][0]
    assert set(step) == {
        "command",
        "status",
        "duration",
        "exit_code",
        "output_tail",
        "ran_despite_failure",
        "is_prerequisite",
        "passed_with_placeholders",
        "used_placeholder_variables",
        "probed_variables",
        "component",
        "diagnosis",
    }
    assert step["command"] == "echo hello"
    assert step["status"] == "PASS"
    assert step["ran_despite_failure"] is False
    assert step["is_prerequisite"] is False
    assert step["passed_with_placeholders"] is False
    assert step["used_placeholder_variables"] is False
    assert step["probed_variables"] == []
    assert isinstance(step["duration"], float)
    assert step["exit_code"] == 0
    assert step["output_tail"] == "hello"
    assert step["diagnosis"] is None
    assert payload["summary"] == {
        "passed": 1,
        "failed": 0,
        "environment": 0,
        "tool_errors": 0,
        "skipped": 0,
        "not_run": 0,
        "components_passed": 0,
        "components_total": 0,
    }
    assert payload["verdict"] == "README steps passed"


def test_env_file_and_explicit_env_are_passed_and_secrets_are_redacted(
    tmp_path, monkeypatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    env_file = repo / "private.conf"
    env_file.write_text(
        "SECRET_KEY='env-file-secret'\n# ignored\nAPI_TOKEN=file-token\n",
        encoding="utf-8",
    )
    (repo / ".env").write_text("AUTOMATIC_SECRET=must-not-copy\n", encoding="utf-8")
    container = FakeContainer([_result(0, b"env-file-secret override-secret\n")])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    monkeypatch.setenv("HOST_ONLY", "host-secret")
    report_path = tmp_path / "report.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "echo $SECRET_KEY"),
            "--repo",
            str(repo),
            "--env-file",
            str(env_file),
            "--env",
            "API_TOKEN=override-secret",
            "--env",
            "EXTRA_FLAG=on",
            "--yes",
            "--format",
            "json",
            "--report",
            str(report_path),
        ],
    )
    payload = json.loads(result.stdout)
    report = report_path.read_text(encoding="utf-8")

    assert result.exit_code == 0
    assert "SECRET_KEY, API_TOKEN, EXTRA_FLAG" in result.output
    assert payload["environment_variables"] == [
        "SECRET_KEY",
        "API_TOKEN",
        "EXTRA_FLAG",
    ]
    assert payload["steps"][0]["output_tail"] == "*** ***"
    assert "env-file-secret" not in result.output
    assert "override-secret" not in result.output
    assert "env-file-secret" not in report
    assert "override-secret" not in report
    assert "HOST_ONLY" not in client.create_options["environment"]
    assert "host-secret" not in result.output
    assert "HOST_ONLY" not in report
    assert "host-secret" not in report
    assert "host-secret" not in json.dumps(payload)
    assert client.create_options["environment"]["SECRET_KEY"] == "env-file-secret"
    assert client.create_options["environment"]["API_TOKEN"] == "override-secret"
    assert client.create_options["environment"]["EXTRA_FLAG"] == "on"
    assert "AUTOMATIC_SECRET" not in client.create_options["environment"]
    assert "private.conf" not in container.archived_files
    assert ".env" not in container.archived_files


@pytest.mark.parametrize("assignment", ["MISSING_VALUE", "BAD-NAME=value"])
def test_env_option_requires_key_value_format_without_contacting_docker(
    tmp_path, monkeypatch, assignment: str
) -> None:
    def unexpected_docker_call():
        raise AssertionError("Invalid environment input must not contact Docker.")

    monkeypatch.setattr(runner, "_create_client", unexpected_docker_call)

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path), "--env", assignment, "--yes"],
    )

    assert result.exit_code == 2
    assert "KEY=VALUE" in result.output or "KEY=value" in result.output


def test_env_file_rejects_malformed_line_without_contacting_docker(
    tmp_path, monkeypatch
) -> None:
    env_file = tmp_path / "custom.env"
    env_file.write_text("not-an-assignment\n", encoding="utf-8")

    def unexpected_docker_call():
        raise AssertionError("Invalid environment input must not contact Docker.")

    monkeypatch.setattr(runner, "_create_client", unexpected_docker_call)

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path),
            "--env-file",
            str(env_file),
            "--yes",
        ],
    )

    assert result.exit_code == 2
    assert "Invalid environment file line 1" in result.output
    assert "KEY=VALUE" in result.output


def test_json_output_can_be_written_to_file(tmp_path, monkeypatch) -> None:
    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    output = tmp_path / "result.json"

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "echo hello"),
            "--yes",
            "--format",
            "json",
            "--output",
            str(output),
        ],
    )

    assert result.exit_code == 0
    assert result.stdout == ""
    assert json.loads(output.read_text(encoding="utf-8"))["steps"][0]["command"] == "echo hello"


def test_json_no_commands_returns_exit_code_two(tmp_path) -> None:
    readme = tmp_path / "README.md"
    readme.write_text("# Overview\nNo shell commands.\n", encoding="utf-8")

    result = CliRunner().invoke(
        app,
        ["run", str(readme), "--format", "json"],
    )
    payload = json.loads(result.stdout)

    assert result.exit_code == 2
    assert payload["steps"] == []
    assert payload["summary"] == {
        "passed": 0,
        "failed": 0,
        "environment": 0,
        "tool_errors": 0,
        "skipped": 0,
        "not_run": 0,
        "components_passed": 0,
        "components_total": 0,
    }
    assert payload["verdict"].startswith("No setup commands found.")


def test_json_docker_unavailable_returns_exit_code_three(tmp_path, monkeypatch) -> None:
    def unavailable_client():
        raise runner.DockerUnavailableError("Docker is unavailable.")

    monkeypatch.setattr(runner, "_create_client", unavailable_client)
    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path, "echo hello"), "--yes", "--format", "json"],
    )
    payload = json.loads(result.stdout)

    assert result.exit_code == 3
    assert "Docker is unavailable" in result.stderr
    assert payload["steps"][0]["status"] == "Not run"
    assert payload["verdict"] == "Setup incomplete: environment or prerequisite problem"


def test_run_defaults_to_readme_in_current_directory(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "README.md").write_text(
        "# Install\n\n```sh\necho hello\n```\n",
        encoding="utf-8",
    )
    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(app, ["run", "--yes"])

    assert result.exit_code == 0
    assert "[PASS] echo hello" in result.stdout
    assert len(container.commands) == 1


def test_version_flag_prints_version() -> None:
    result = CliRunner().invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.stdout.startswith("setup-doctor ")


@pytest.mark.parametrize(
    ("results", "expected_hint"),
    [
        (
            [_result(0)],
            "All steps passed; add more commands to your README or commit the changes",
        ),
        ([_result(1, b"boom")], "Fix the failing step(s) above and rerun"),
    ],
)
def test_run_prints_next_step_hint(
    tmp_path, monkeypatch, results: list[SimpleNamespace], expected_hint: str
) -> None:
    container = FakeContainer(results)
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app, ["run", _readme(tmp_path, "echo hello"), "--yes"]
    )

    assert expected_hint in result.stdout


def test_run_writes_markdown_report_with_statuses_and_failure_details(
    tmp_path, monkeypatch
) -> None:
    output = (
        "ERROR: Could not find a version that satisfies the requirement\n"
        + "\n".join(f"output line {number}" for number in range(25))
    ).encode()
    container = FakeContainer([_result(0), _result(1, output), _result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    report_path = tmp_path / "report.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "echo first\necho second\necho third"),
            "--yes",
            "--report",
            str(report_path),
        ],
    )

    report = report_path.read_text(encoding="utf-8")
    assert result.exit_code == 1
    assert "Report written to" in result.stdout
    assert "## Step 1: PASS" in report
    assert "## Step 2: FAIL" in report
    assert "## Step 3: Not run (blocked by step 2)" in report
    assert "Cause (likely): No compatible package version was found" in report
    assert "- Passed: 1" in report
    assert "- Failed: 1" in report
    assert "Verdict: README breaks at step 2" in report
    assert "output line 10" in report
    assert "output line 9" not in report
    assert "**Last 15 lines of output:**" in report
    assert "- Image: `python:3.12-slim`" in report
    assert "- Date: " in report
    assert "- setup-doctor version: 0.1.0" in report
    assert "[NOT RUN] echo third (blocked by step 2)" in result.stdout
    assert len(container.commands) == 2
    assert container.removed


def test_fallback_commands_are_not_reported_as_a_pass(tmp_path, monkeypatch) -> None:
    readme = tmp_path / "README.md"
    readme.write_text(
        "# Examples\n```sh\necho outside\n```\n",
        encoding="utf-8",
    )
    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    report_path = tmp_path / "fallback-report.md"

    result = CliRunner().invoke(
        app,
        ["run", str(readme), "--yes", "--report", str(report_path)],
    )

    report = report_path.read_text(encoding="utf-8")
    assert result.exit_code == 2
    assert "found outside an install section" in result.stdout
    assert "Verdict: Setup incomplete: environment or prerequisite problem" in result.stdout
    assert "README steps passed" not in result.stdout
    assert "Verdict: Setup incomplete: environment or prerequisite problem" in report


@pytest.mark.parametrize("with_report", [False, True])
def test_empty_commands_print_message_and_exit_nonzero(
    tmp_path, monkeypatch, with_report: bool
) -> None:
    readme = tmp_path / "README.md"
    readme.write_text("# Overview\nNo fenced commands here.\n", encoding="utf-8")
    report_path = tmp_path / "empty-report.md"

    def unexpected_docker_call():
        raise AssertionError("Docker must not be used when no commands were found.")

    monkeypatch.setattr(runner, "_create_client", unexpected_docker_call)
    args = ["run", str(readme)]
    if with_report:
        args.extend(["--report", str(report_path)])

    result = CliRunner().invoke(app, args)
    expected = (
        "No setup commands found. Nothing to test. "
        "Add an Installation section with code blocks."
    )

    assert result.exit_code == 2
    assert expected in result.stdout
    assert "README steps passed" not in result.stdout
    if with_report:
        assert expected in report_path.read_text(encoding="utf-8")
        assert "README steps passed" not in report_path.read_text(
            encoding="utf-8"
        )


def test_readme_with_no_install_section_falls_back_to_usage_section(
    tmp_path, monkeypatch
) -> None:
    """Test that README with Usage/Development section but no Install section works."""
    project = tmp_path / "project"
    project.mkdir()
    readme = project / "README.md"
    readme.write_text(
        "# My Project\n\n"
        "## Usage\n\n"
        "```sh\n"
        "pip install -r requirements.txt\n"
        "python -m myapp\n"
        "```\n",
        encoding="utf-8",
    )
    (project / "requirements.txt").write_text("requests\n", encoding="utf-8")
    container = FakeContainer([_result(0), _result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(app, ["run", str(readme), "--repo", str(project), "--yes"])

    # Exit code 2 because fallback sections are treated as "outside install section"
    # but commands still run and pass
    assert result.exit_code == 2
    assert "[PASS] pip install -r requirements.txt" in result.stdout
    assert "[PASS] python -m myapp" in result.stdout
    assert "Note: Shell commands were found outside an install section." in result.stdout


def test_readme_with_development_section_falls_back(
    tmp_path, monkeypatch
) -> None:
    """Test that README with Development section but no Install section works."""
    project = tmp_path / "project"
    project.mkdir()
    readme = project / "README.md"
    readme.write_text(
        "# My Project\n\n"
        "## Development\n\n"
        "```sh\n"
        "pip install -e .\n"
        "pytest\n"
        "```\n",
        encoding="utf-8",
    )
    (project / "pyproject.toml").write_text(
        "[project]\nname = 'myproj'\nversion = '0.1'\n",
        encoding="utf-8",
    )
    container = FakeContainer([_result(0), _result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(app, ["run", str(readme), "--repo", str(project), "--yes"])

    # Exit code 2 because fallback sections are treated as "outside install section"
    assert result.exit_code == 2
    assert "[PASS] pip install -e ." in result.stdout
    assert "[PASS] pytest" in result.stdout
    assert "Note: Shell commands were found outside an install section." in result.stdout


def test_django_like_project_many_files_dependencies_in_requirements_dev(
    tmp_path, monkeypatch
) -> None:
    """Test Django-like project with many files and deps only in requirements-dev.txt."""
    project = tmp_path / "django-project"
    project.mkdir()
    (project / "manage.py").write_text("", encoding="utf-8")
    (project / "myproject").mkdir()
    (project / "myproject" / "settings.py").write_text("", encoding="utf-8")
    (project / "myproject" / "urls.py").write_text("", encoding="utf-8")
    (project / "apps").mkdir()
    (project / "apps" / "core").mkdir()
    (project / "apps" / "core" / "models.py").write_text("", encoding="utf-8")
    (project / "apps" / "core" / "views.py").write_text("", encoding="utf-8")
    (project / "requirements.txt").write_text("django>=4\n", encoding="utf-8")
    (project / "requirements-dev.txt").write_text(
        "djangorestframework>=3\npytest-django\nfactory-boy\n",
        encoding="utf-8",
    )
    readme = project / "README.md"
    readme.write_text(
        "# Install\n\n"
        "```sh\n"
        "pip install -r requirements-dev.txt\n"
        "python manage.py check\n"
        "pytest\n"
        "```\n",
        encoding="utf-8",
    )
    container = FakeContainer([_result(0), _result(0), _result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(app, ["run", str(readme), "--repo", str(project), "--yes"])

    assert result.exit_code == 0
    assert "[PASS] pip install -r requirements-dev.txt" in result.stdout
    assert "[PASS] python manage.py check" in result.stdout
    assert "[PASS] pytest" in result.stdout
    assert "Verdict: README steps passed" in result.stdout


def test_run_stops_at_first_failing_command_and_limits_output(tmp_path, monkeypatch) -> None:
    output = "\n".join(f"output line {number}" for number in range(25)).encode()
    container = FakeContainer([_result(2, output), _result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(app, ["run", _readme(tmp_path), "--yes"])

    assert result.exit_code == 1
    assert "[FAIL] echo first" in result.stdout
    assert "Exit code: 2" in result.stdout
    assert "Summary: 0 passed, 1 failed, 0 environment, 0 skipped." in result.stdout
    assert "Verdict: README breaks at step 1" in result.stdout
    assert "output line 4" not in result.stdout
    assert "output line 5" in result.stdout
    assert "output line 24" in result.stdout
    assert len(container.commands) == 1
    assert container.removed


def test_keep_going_runs_independent_directories_and_labels_them(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer(
        [
            _result(1, b"python setup failed"),
            _result(0),
            _result(0),
            _result(2, b"frontend test failed"),
            _result(0),
            _result(0),
        ]
    )
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    report_path = tmp_path / "keep-going.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(
                tmp_path,
                "pip install broken\n"
                "cd frontend\n"
                "npm install\n"
                "npm test\n"
                "echo blocked\n"
                "cd ../backend\n"
                "npm install",
            ),
            "--yes",
            "--keep-going",
            "--no-prereqs",
            "--format",
            "json",
            "--report",
            str(report_path),
        ],
    )
    payload = json.loads(result.stdout)
    report = report_path.read_text(encoding="utf-8")

    assert result.exit_code == 1
    assert [step["status"] for step in payload["steps"]] == [
        "FAIL",
        "PASS (ran despite earlier failure)",
        "PASS (ran despite earlier failure)",
        "FAIL (ran despite earlier failure)",
        "Not run (blocked by step 4)",
        "PASS (ran despite earlier failure)",
        "PASS (ran despite earlier failure)",
    ]
    assert all(
        payload["steps"][index]["ran_despite_failure"]
        for index in (1, 2, 3, 5, 6)
    )
    assert "[PASS] npm install (ran despite earlier failure)" in result.output
    assert "[NOT RUN] echo blocked (blocked by step 4)" in result.output
    assert "## Step 7: PASS (ran despite earlier failure)" in report
    assert len(container.commands) == 6


def test_keep_going_blocks_python_steps_that_share_a_failed_venv(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer(
        [
            _result(1, b"pip failed"),
            _result(0),
            _result(0),
        ]
    )
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(
                tmp_path,
                "pip install broken\n"
                "cd frontend\n"
                "python -m pip install another\n"
                "npm install",
            ),
            "--yes",
            "--keep-going",
            "--no-prereqs",
        ],
    )

    assert result.exit_code == 1
    assert "[NOT RUN] python -m pip install another (blocked by step 1)" in result.stdout
    assert "[PASS] npm install (ran despite earlier failure)" in result.stdout
    assert len(container.commands) == 3


def test_keep_going_runs_python_steps_in_a_distinct_activated_venv(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer(
        [
            _result(1, b"pip failed"),
            _result(0),
            _result(0),
            _result(0),
        ]
    )
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(
                tmp_path,
                "pip install broken\n"
                "cd frontend\n"
                "source .venv/bin/activate\n"
                "python -m pip install independent",
            ),
            "--yes",
            "--keep-going",
            "--no-prereqs",
        ],
    )

    assert result.exit_code == 1
    assert "[PASS] python -m pip install independent (ran despite earlier failure)" in result.stdout
    assert len(container.commands) == 4


def test_run_reports_timeout_and_stops(tmp_path, monkeypatch) -> None:
    container = FakeContainer([_result(124, block=True)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path, "slow-command"), "--yes", "--timeout", "0.01"],
    )

    assert result.exit_code == 1
    assert "timed out after 0.01 seconds" in result.stdout
    assert "[TIMEOUT] slow-command" in result.stdout
    assert "Cause (hypothesis): Timed out with no output" in result.stdout
    assert "Verdict: README breaks at step 1" in result.stdout
    assert "Exit code: 124" in result.stdout
    assert len(container.commands) == 1
    assert container.killed
    assert container.removed


def test_timeout_option_also_limits_node_prerequisite(tmp_path, monkeypatch) -> None:
    captured: dict[str, object] = {}

    def successful_run(commands: list[str], **kwargs: object) -> runner.RunResult:
        _ = commands
        captured.update(kwargs)
        steps = kwargs["step_results"]
        assert isinstance(steps, list)
        for step in steps:
            step.status = "PASS"
            step.exit_code = 0
        return runner.RunResult(steps=steps, completed=True)

    monkeypatch.setattr(cli, "run_commands", successful_run)
    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "echo hello"),
            "--timeout",
            "23",
            "--yes",
            "--format",
            "json",
        ],
    )
    payload = json.loads(result.stdout)

    assert result.exit_code == 0
    assert captured["timeout_seconds"] == 23
    assert captured["node_prerequisite_timeout_seconds"] == 23
    assert payload["verdict"] == "README steps passed"


def test_timeout_while_output_is_changing_suggests_a_larger_timeout(
    tmp_path, monkeypatch
) -> None:
    progress_output = b"Downloading package 25%\rDownloading package 80%\r"
    container = FakeContainer([_result(124, progress_output, block=True)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    report_path = tmp_path / "timeout.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "pip install package"),
            "--yes",
            "--timeout",
            "0.02",
            "--report",
            str(report_path),
        ],
    )

    report = report_path.read_text(encoding="utf-8")
    assert result.exit_code == 1
    assert "Cause (likely): Timed out while still working" in result.stdout
    assert "Try: Rerun with a larger --timeout value" in result.stdout
    assert "Downloading package 80%" in result.stdout
    assert "Downloading package 25%" not in result.stdout
    assert "## Step 1: timeout" in report
    assert "Verdict: README breaks at step 1" in report


def test_silent_timeout_is_labeled_as_a_hypothesis() -> None:
    diagnosis = runner._timeout_diagnosis(None, "command")

    assert diagnosis.confidence == "hypothesis"
    assert "may be waiting" in diagnosis.explanation


def test_total_timeout_is_reported_in_json_and_shown_in_command_header(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer([_result(124, b"still installing", block=True)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "slow-command"),
            "--yes",
            "--timeout",
            "5",
            "--total-timeout",
            "0.01",
            "--format",
            "json",
        ],
    )
    payload = json.loads(result.stdout)

    assert result.exit_code == 1
    assert "per-command timeout: 5s; total timeout: 0.01s" in result.stderr
    assert payload["steps"][0]["status"] == "timeout"
    assert payload["verdict"] == "README breaks at step 1"
    assert "--total-timeout" in payload["steps"][0]["diagnosis"]["fix"]


@pytest.mark.parametrize(
    ("last_output_age", "expected_title"),
    [
        (5, "Timed out while still working"),
        (61, "Timed out with no output"),
        (None, "Timed out with no output"),
    ],
)
def test_timeout_diagnosis_uses_last_output_age(
    last_output_age: Optional[float],
    expected_title: str,
) -> None:
    diagnosis = runner._timeout_diagnosis(last_output_age, "command")

    assert diagnosis.title.startswith(expected_title)


def test_output_buffer_collapses_progress_and_repeated_lines() -> None:
    output = runner._OutputBuffer()
    output.add(
        "Downloading 10%\rDownloading 80%\rDownloading 100%\n"
        "Installing package\nInstalling package\n"
    )

    captured, _ = output.finish()

    assert captured == "Downloading 100%\nInstalling package"


def test_output_buffer_caps_lines_and_collapses_path_floods() -> None:
    capped_output = runner._OutputBuffer()
    capped_output.add("".join(f"line {index}\n" for index in range(250)))
    capped, _ = capped_output.finish()
    assert len(capped_output.lines) == 200
    assert capped.splitlines()[0] == "line 50"
    assert capped.splitlines()[-1] == "line 249"

    output = runner._OutputBuffer()
    repeated = "".join(
        f"chmod: changing permissions of '/work/tree/file-{index}': "
        "Operation not permitted\n"
        for index in range(1204)
    )
    output.add(repeated)

    captured, _ = output.finish()

    assert len(output.lines) == 200
    assert (
        "chmod: changing permissions of ...: Operation not permitted "
        "(repeated 1,204 times)"
    ) in captured
    assert captured.count("chmod: changing permissions") == 1


def test_repository_archive_assigns_setup_user_ownership_and_safe_modes(
    tmp_path,
) -> None:
    repo = tmp_path / "repo"
    nested = repo / "nested" / "deeper"
    nested.mkdir(parents=True)
    script = repo / "script.sh"
    script.write_text("#!/bin/sh\necho ready\n", encoding="utf-8")
    script.chmod(0o755)
    (nested / "data.txt").write_text("data\n", encoding="utf-8")

    archive_data, _, _, _ = runner._archive_directory(repo)

    with tarfile.open(fileobj=io.BytesIO(archive_data), mode="r") as archive:
        members = {member.name: member for member in archive.getmembers()}

    assert members["."].isdir()
    assert members["."].uid == runner._SETUP_UID
    assert members["."].gid == runner._SETUP_GID
    assert members["."].uname == "sdoctor"
    assert members["."].gname == "sdoctor"
    assert members["."].mode == 0o755
    assert members["nested"].mode == 0o755
    assert members["nested/deeper"].mode == 0o755
    assert members["script.sh"].mode == 0o755
    assert members["nested/deeper/data.txt"].mode == 0o644
    assert all(
        member.uid == runner._SETUP_UID and member.gid == runner._SETUP_GID
        for member in members.values()
    )


def test_container_preparation_failure_stops_before_readme_and_has_no_verdict(
    tmp_path,
    monkeypatch,
) -> None:
    container = FakeContainer([])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    def fail_user_creation(_: FakeContainer) -> None:
        raise runner.ContainerPreparationError("could not create the sdoctor user")

    monkeypatch.setattr(
        runner,
        "_ensure_setup_user",
        fail_user_creation,
    )
    report_path = tmp_path / "preparation-error.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "echo must-not-run"),
            "--yes",
            "--report",
            str(report_path),
        ],
    )

    assert result.exit_code == 3
    assert result.output.count("Setup Doctor could not prepare the container:") == 1
    assert "could not create the sdoctor user" in result.output
    assert "Verdict:" not in result.output
    assert "[FAIL]" not in result.output
    assert not container.commands
    assert not report_path.exists()
    assert container.removed
    assert client.closed


def test_live_progress_updates_only_when_enabled(monkeypatch) -> None:
    messages: list[tuple[str, bool, bool]] = []

    def record_echo(message: str, err: bool, nl: bool) -> None:
        messages.append((message, err, nl))

    monkeypatch.setattr(runner.typer, "echo", record_echo)
    disabled_progress = runner._LiveProgress("pip install sample", enabled=False)
    disabled_progress.update(2.0)
    disabled_progress.clear()
    assert messages == []

    enabled_progress = runner._LiveProgress("pip install sample", enabled=True)
    enabled_progress.update(2.4)
    enabled_progress.clear()
    assert messages[0] == ("\rRunning pip install sample (2s)", True, False)
    assert messages[1][0].startswith("\r")


def test_live_progress_non_interactive_prints_one_line_every_30_seconds(
    monkeypatch,
) -> None:
    messages: list[tuple[str, bool, bool]] = []

    def record_echo(message: str, err: bool, nl: bool = True) -> None:
        messages.append((message, err, nl))

    monkeypatch.setattr(runner.typer, "echo", record_echo)
    progress = runner._LiveProgress("long step", enabled=False)

    for elapsed in (0, 29, 30, 45, 59, 60, 61, 90):
        progress.update(elapsed)

    assert messages == [
        ("Running long step (30s)", True, True),
        ("Running long step (60s)", True, True),
        ("Running long step (90s)", True, True),
    ]
    progress.clear()
    assert len(messages) == 3


def test_run_prints_no_known_fix_and_output_tail(tmp_path, monkeypatch) -> None:
    container = FakeContainer([_result(9, b"unexpected config parser error")])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path, "setup-command"), "--yes"],
    )

    assert result.exit_code == 1
    assert "No known fix yet" in result.stdout
    assert "unexpected config parser error" in result.stdout
    assert container.removed


def test_missing_environment_failure_suggests_readme_updates(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer([_result(1, b"SECRET_KEY must be set")])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    report_path = tmp_path / "missing-env.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "python manage.py check"),
            "--env",
            "SECRET_KEY=example",
            "--yes",
            "--report",
            str(report_path),
        ],
    )
    report = report_path.read_text(encoding="utf-8")

    assert result.exit_code == 1
    assert (
        "Cause (confirmed): Required environment variable SECRET_KEY is missing"
        in result.stdout
    )
    assert "What to fix in your README:" in result.output
    assert (
        "- Document these variables and add an .env.example: SECRET_KEY" in report
    )
    assert cli._result_payload(
        "python:3.12-slim",
        [
            runner.StepResult(
                command="python manage.py check",
                status="FAIL",
                diagnosis=runner.diagnose(
                    "python manage.py check",
                    1,
                    "SECRET_KEY must be set",
                ),
            )
        ],
        found_outside_section=False,
        run_completed=True,
    )["what_to_fix_in_readme"] == [
        "Document these variables and add an .env.example: SECRET_KEY"
    ]


def test_missing_module_report_uses_requirements_cross_check(
    tmp_path, monkeypatch
) -> None:
    project = tmp_path / "django-project"
    project.mkdir()
    (project / "requirements-dev.txt").write_text(
        "djangorestframework>=3\n",
        encoding="utf-8",
    )
    readme = project / "README.md"
    readme.write_text(
        "# Install\n\n```sh\npython manage.py check\n```\n",
        encoding="utf-8",
    )
    container = FakeContainer(
        [_result(1, b"ModuleNotFoundError: No module named 'rest_framework.serializers'")]
    )
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    report_path = tmp_path / "missing-package.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            str(readme),
            "--repo",
            str(project),
            "--yes",
            "--report",
            str(report_path),
        ],
    )
    report = report_path.read_text(encoding="utf-8")

    assert result.exit_code == 1
    assert (
        "djangorestframework is listed in requirements-dev.txt but the README "
        "does not install that file"
    ) in result.output
    assert (
        "- Document installing requirements-dev.txt, for example: "
        "python -m pip install -r requirements-dev.txt."
    ) in result.output
    assert "Document installing requirements-dev.txt" in report


def test_probe_env_retries_with_hidden_placeholder_and_reports_variable_names(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer(
        [
            _result(1, b"django.core.exceptions.ImproperlyConfigured: SECRET_KEY must be set"),
            _result(0, b"setup-doctor-placeholder\n"),
            _result(0, b"later output\n"),
        ]
    )
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    report_path = tmp_path / "probe-report.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "python manage.py check\necho later"),
            "--probe-env",
            "--yes",
            "--format",
            "json",
            "--report",
            str(report_path),
        ],
    )
    payload = json.loads(result.stdout)
    report = report_path.read_text(encoding="utf-8")

    assert result.exit_code == 0
    assert payload["probed_environment_variables"] == ["SECRET_KEY"]
    assert payload["probe_env_example"].endswith("SECRET_KEY=")
    assert "# Placeholders were used" in payload["probe_env_example"]
    assert payload["steps"][0]["status"] == "PASS (with placeholder variables)"
    assert payload["steps"][0]["probed_variables"] == ["SECRET_KEY"]
    assert payload["steps"][0]["used_placeholder_variables"] is True
    assert payload["steps"][1]["status"] == "PASS (with placeholder variables)"
    assert "Variables this project needs: SECRET_KEY" in result.output
    assert "passed only with placeholders" in result.output
    assert "Variables this project needs: SECRET_KEY" in report
    assert "SECRET_KEY=" in report
    assert "setup-doctor-placeholder" not in result.output
    assert "setup-doctor-placeholder" not in report
    assert any("export SECRET_KEY=" in command for command in container.commands)


def test_keep_going_label_separates_failure_and_placeholder_context(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer(
        [
            _result(1, b"earlier step failed"),
            _result(0),
            _result(1, b"SECRET_KEY must be set"),
            _result(0),
        ]
    )
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    report_path = tmp_path / "labels.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(
                tmp_path,
                "custom-setup\n"
                "cd frontend\n"
                "python manage.py check",
            ),
            "--probe-env",
            "--keep-going",
            "--yes",
            "--format",
            "json",
            "--report",
            str(report_path),
        ],
    )
    payload = json.loads(result.stdout)
    report = report_path.read_text(encoding="utf-8")

    assert result.exit_code == 1
    assert (
        "[PASS] python manage.py check (ran despite earlier failure) "
        "(with placeholder variables)"
    ) in result.output
    assert payload["steps"][2]["status"] == (
        "PASS (ran despite earlier failure) (with placeholder variables)"
    )
    assert (
        "## Step 3: PASS (ran despite earlier failure) "
        "(with placeholder variables)"
    ) in report


def test_probe_env_stops_when_same_missing_variable_repeats(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer(
        [
            _result(1, b"SECRET_KEY must be set"),
            _result(1, b"SECRET_KEY must be set"),
        ]
    )
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path, "python manage.py check"), "--probe-env", "--yes"],
    )

    assert result.exit_code == 1
    assert len(container.results) == 0
    assert sum("export SECRET_KEY=" in command for command in container.commands) == 1
    assert "Variables this project needs: SECRET_KEY" in result.stdout


def test_probe_env_is_limited_to_fifteen_retries(tmp_path, monkeypatch) -> None:
    results = [
        _result(1, f"APP_SECRET_{index} must be set".encode())
        for index in range(16)
    ]
    container = FakeContainer(results)
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path, "python manage.py check"), "--probe-env", "--yes"],
    )

    assert result.exit_code == 1
    assert len(container.results) == 0
    assert sum(command.lstrip().startswith("export APP_SECRET_") for command in container.commands) == 15
    assert "APP_SECRET_15" in result.stdout
    assert "APP_SECRET_16" not in result.stdout


def test_missing_runtime_is_environment_in_json_and_not_a_readme_failure(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer([_result(127, b"sh: npm: command not found")])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "npm install"),
            "--no-prereqs",
            "--yes",
            "--format",
            "json",
        ],
    )
    payload = json.loads(result.stdout)

    assert result.exit_code == 2
    assert payload["steps"][0]["status"] == "environment"
    assert payload["steps"][0]["diagnosis"]["title"] == (
        "The container image does not include Node.js"
    )
    assert payload["summary"]["failed"] == 0
    assert payload["summary"]["environment"] == 1
    assert payload["verdict"] == "Setup incomplete: environment or prerequisite problem"
    assert "State that Node.js is required." not in payload["what_to_fix_in_readme"]


def test_node_requirement_suggestion_is_gated_by_readme_mentions() -> None:
    missing_runtime = runner.Diagnosis(
        title="The container image does not include Node.js",
        explanation="Node.js is unavailable.",
        fix="Choose an image with Node.js.",
        confidence="confirmed",
    )
    undocumented = runner.StepResult(
        command="run frontend setup",
        status="environment",
        diagnosis=missing_runtime,
    )
    documented = runner.StepResult(
        command="npm install",
        status="environment",
        diagnosis=missing_runtime,
        node_requirement_documented=True,
    )

    assert "State that Node.js is required." in runner._readme_improvements(
        [undocumented]
    )
    assert "State that Node.js is required." not in runner._readme_improvements(
        [documented]
    )


def test_mixed_python_node_project_lists_and_runs_node_prerequisite(
    tmp_path, monkeypatch
) -> None:
    project = tmp_path / "mixed"
    project.mkdir()
    (project / "manage.py").write_text("", encoding="utf-8")
    (project / "frontend").mkdir()
    (project / "frontend" / "package.json").write_text("{}", encoding="utf-8")
    readme = project / "README.md"
    readme.write_text(
        "# Install\n\n```sh\ncd frontend\nnpm install\n```\n",
        encoding="utf-8",
    )
    container = FakeContainer([_result(0), _result(0), _result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    monkeypatch.setattr(
        runner,
        "_prepare_node_image",
        lambda client, base_image, cache, **kwargs: (
            runner._NodeImagePreparation(
                image="setup-doctor/node-prerequisite:test"
            )
            if client is not None
            and base_image == "python:3.12-slim"
            and not cache
            and kwargs == {"timeout_seconds": 900}
            else runner._NodeImagePreparation(image=None, output="unexpected input")
        ),
    )
    report_path = tmp_path / "prerequisite.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            str(readme),
            "--repo",
            str(project),
            "--yes",
            "--report",
            str(report_path),
        ],
    )
    report = report_path.read_text(encoding="utf-8")

    assert result.exit_code == 0
    assert (
        "apt-get update && apt-get install -y --no-install-recommends nodejs npm"
        in result.stdout
    )
    assert "[PASS] [setup-doctor prerequisite] apt-get update" in result.stdout
    assert all("apt-get" not in command for command in container.commands)
    assert client.create_options["image"] == "setup-doctor/node-prerequisite:test"
    assert "## Step 1: PASS ([setup-doctor prerequisite])" in report
    assert "Verdict: README steps passed" in result.stdout


def test_node_prerequisite_plan_is_not_labeled_as_fallback_section(
    tmp_path, monkeypatch
) -> None:
    project = tmp_path / "mixed"
    project.mkdir()
    (project / "manage.py").write_text("", encoding="utf-8")
    (project / "frontend").mkdir()
    (project / "frontend" / "package.json").write_text("{}", encoding="utf-8")
    readme = project / "README.md"
    readme.write_text(
        "## Usage\n\n```sh\ncd frontend\nnpm install\n```\n",
        encoding="utf-8",
    )
    container = FakeContainer([_result(0), _result(0), _result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    monkeypatch.setattr(
        runner,
        "_prepare_node_image",
        lambda client, base_image, cache, **kwargs: (
            runner._NodeImagePreparation(
                image="setup-doctor/node-prerequisite:test"
            )
            if client is not None
            and base_image == "python:3.12-slim"
            and not cache
            and kwargs == {"timeout_seconds": 900}
            else runner._NodeImagePreparation(image=None, output="unexpected input")
        ),
    )

    result = CliRunner().invoke(
        app,
        ["run", str(readme), "--repo", str(project), "--yes"],
    )

    assert "Commands to run" in result.stdout
    prerequisite_line = next(
        line
        for line in result.stdout.splitlines()
        if line.startswith("1. [setup-doctor prerequisite]")
    )
    assert "apt-get update && apt-get install" in prerequisite_line
    assert "from a" not in prerequisite_line
    assert "component:" not in prerequisite_line
    assert any("[from a usage section]" in line for line in result.stdout.splitlines())


def test_readme_failure_precedes_node_prerequisite_note_everywhere(
    tmp_path, monkeypatch
) -> None:
    project = tmp_path / "mixed"
    project.mkdir()
    (project / "manage.py").write_text("", encoding="utf-8")
    (project / "frontend").mkdir()
    (project / "frontend" / "package.json").write_text("{}", encoding="utf-8")
    readme = project / "README.md"
    readme.write_text(
        "# Install\n\n```sh\n"
        "pip install example\n"
        "cd frontend\nnpm install\n"
        "```\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        runner,
        "_create_client",
        lambda: FakeClient(
            FakeContainer(
                [
                    _result(
                        1,
                        b"ERROR: Could not find a version that satisfies the requirement",
                    )
                ]
            )
        ),
    )
    monkeypatch.setattr(
        runner,
        "_prepare_node_image",
        lambda *_args, **_kwargs: runner._NodeImagePreparation(
            image=None,
            output="apt package installation failed",
        ),
    )
    report_path = tmp_path / "mixed-failure.md"

    text_result = CliRunner().invoke(
        app,
        ["run", str(readme), "--repo", str(project), "--yes"],
    )
    result = CliRunner().invoke(
        app,
        [
            "run",
            str(readme),
            "--repo",
            str(project),
            "--yes",
            "--format",
            "json",
            "--report",
            str(report_path),
        ],
    )
    payload = json.loads(result.stdout)
    expected_verdict = (
        "README breaks at step 1. Node component not tested: prerequisite failed"
    )

    assert text_result.exit_code == 1
    assert f"Verdict: {expected_verdict}" in text_result.stdout
    assert result.exit_code == 1
    assert payload["verdict"] == expected_verdict
    assert f"Verdict: {expected_verdict}" in report_path.read_text(encoding="utf-8")


def test_docker_exec_read_timeout_is_reported_as_tool_error(
    tmp_path, monkeypatch
) -> None:
    project = tmp_path / "mixed"
    project.mkdir()
    (project / "manage.py").write_text("", encoding="utf-8")
    (project / "frontend").mkdir()
    (project / "frontend" / "package.json").write_text("{}", encoding="utf-8")
    readme = project / "README.md"
    readme.write_text(
        "# Install\n\n```sh\ncd frontend\nnpm install\n```\n",
        encoding="utf-8",
    )
    container = FakeContainer([_result(0)])
    monkeypatch.setattr(runner, "_create_client", lambda: FakeClient(container))
    monkeypatch.setattr(
        runner,
        "_prepare_node_image",
        lambda *_args, **_kwargs: runner._NodeImagePreparation(
            image=None,
            output="read timeout (read timeout=60)",
            tool_error=True,
        ),
    )
    report_path = tmp_path / "docker-tool-error.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            str(readme),
            "--repo",
            str(project),
            "--yes",
            "--format",
            "json",
            "--report",
            str(report_path),
        ],
    )
    payload = json.loads(result.stdout)
    prerequisite = payload["steps"][0]
    report = report_path.read_text(encoding="utf-8")

    assert result.exit_code == 2
    assert prerequisite["status"] == "tool error"
    assert prerequisite["exit_code"] is None
    assert prerequisite["diagnosis"]["title"] == (
        "Docker did not respond in time while running "
        "apt-get update && apt-get install -y --no-install-recommends nodejs npm"
    )
    assert prerequisite["diagnosis"]["confidence"] == "confirmed"
    assert "--timeout" in prerequisite["diagnosis"]["fix"]
    assert "Docker" in prerequisite["diagnosis"]["fix"]
    assert payload["summary"]["tool_errors"] == 1
    assert "Exit code: unknown" not in report
    assert "Cause (hypothesis)" not in report
    assert "Check Docker networking" not in prerequisite["diagnosis"]["fix"]
    assert "selected base image" not in prerequisite["diagnosis"]["fix"]


def test_no_prereqs_omits_mixed_project_node_install(tmp_path, monkeypatch) -> None:
    project = tmp_path / "mixed"
    project.mkdir()
    (project / "app.py").write_text("", encoding="utf-8")
    (project / "package.json").write_text("{}", encoding="utf-8")
    readme = project / "README.md"
    readme.write_text("# Install\n\n```sh\nnpm install\n```\n", encoding="utf-8")
    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        [
            "run",
            str(readme),
            "--repo",
            str(project),
            "--no-prereqs",
            "--yes",
        ],
    )

    assert result.exit_code == 0
    assert "[setup-doctor prerequisite]" not in result.stdout
    assert len(container.commands) == 1
    assert container.commands[0].lstrip().startswith("npm install")


def test_report_warns_when_node_engine_exceeds_installed_version(
    tmp_path, monkeypatch
) -> None:
    project = tmp_path / "frontend"
    project.mkdir()
    (project / "package.json").write_text(
        json.dumps({"engines": {"node": ">=20"}}),
        encoding="utf-8",
    )
    readme = project / "README.md"
    readme.write_text("# Install\n\n```sh\necho ready\n```\n", encoding="utf-8")
    container = FakeContainer([_result(0)])
    container.node_version = b"v18.19.0\n"
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    report_path = tmp_path / "node-version.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            str(readme),
            "--repo",
            str(project),
            "--yes",
            "--format",
            "json",
            "--report",
            str(report_path),
        ],
    )
    payload = json.loads(result.stdout)
    report = report_path.read_text(encoding="utf-8")

    assert result.exit_code == 0
    assert payload["node_version_warning"] == (
        "package.json requests Node.js >=20, but the container has Node.js 18.19.0."
    )
    assert "Runtime warning:" in report
    assert "Node.js >=20" in report


def test_readme_suggestions_are_specific_and_absent_for_unknown_failures() -> None:
    runtime = runner.StepResult(
        command="npm install",
        status="environment",
        diagnosis=runner.diagnose("npm install", 127, "npm: command not found"),
    )
    unknown = runner.StepResult(command="custom-command", status="FAIL")

    assert runner._readme_improvements([runtime], node_engine=">=20") == [
        "State that Node.js >=20 is required."
    ]
    assert runner._readme_improvements([unknown]) == []


def test_readme_suggestions_identify_system_packages_and_missing_folders(
    tmp_path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    folder_diagnosis = runner._missing_repo_cd_diagnosis(
        "cd frontend",
        str(repo),
        "bash: cd: frontend: No such file or directory",
    )
    assert folder_diagnosis is not None
    missing_folder = runner.StepResult(
        command="cd frontend",
        status="FAIL",
        diagnosis=folder_diagnosis,
    )
    missing_library = runner.StepResult(
        command="pip install psycopg",
        status="FAIL",
        diagnosis=runner.diagnose(
            "pip install psycopg",
            1,
            "Error: pg_config executable not found.",
        ),
    )

    assert runner._readme_improvements([missing_folder]) == [
        "The README refers to a folder that isn't in the repo."
    ]
    assert runner._readme_improvements([missing_library]) == [
        "List the system package to install (e.g. libpq-dev)."
    ]


def test_run_declining_confirmation_does_not_contact_docker(tmp_path, monkeypatch) -> None:
    def unexpected_docker_call():
        raise AssertionError("Docker should not be contacted when the user declines.")

    monkeypatch.setattr(runner, "_create_client", unexpected_docker_call)

    result = CliRunner().invoke(app, ["run", _readme(tmp_path)], input="n\n")

    assert result.exit_code == 2
    assert "Cancelled." in result.stdout


def test_persistent_shell_unwraps_socketio_without_settimeout(tmp_path, monkeypatch) -> None:
    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    wrapped_socket = FakeSocketIO(FakeInteractiveSocket(container))
    assert not hasattr(wrapped_socket, "settimeout")

    result = CliRunner().invoke(app, ["run", _readme(tmp_path, "echo hello"), "--yes"])

    assert result.exit_code == 0
    assert "[PASS] echo hello" in result.stdout


def test_persistent_shell_supports_raw_socket(tmp_path, monkeypatch) -> None:
    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    client.api.return_raw_socket = True
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(app, ["run", _readme(tmp_path, "echo hello"), "--yes"])

    assert result.exit_code == 0
    assert "[PASS] echo hello" in result.stdout


def test_repo_clone_and_matching_cd_are_skipped_when_repo_is_provided(
    tmp_path, monkeypatch
) -> None:
    repo = tmp_path / "local-project"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    readme = _readme(
        tmp_path,
        "git clone https://example.com/project.git project\n"
        "cd project\n"
        "pip install -e .",
    )
    result = CliRunner().invoke(
        app,
        ["run", readme, "--repo", str(repo), "--yes"],
    )

    assert result.exit_code == 0
    assert "[SKIPPED (repo already provided)] git clone" in result.stdout
    assert "[SKIPPED (already in the repo)] cd project" in result.stdout
    assert len(container.commands) == 1
    assert container.commands[0].startswith("pip install -e .")
    assert "project.git" not in container.commands[0]
    assert container.removed


@pytest.mark.parametrize("command", ["cd project", "cd ./project", "cd project/"])
def test_repo_root_cd_is_skipped_when_repo_is_provided(tmp_path, command) -> None:
    repo = tmp_path / "project"
    repo.mkdir()

    step = runner.plan_steps([command], repo=str(repo))[0]

    assert step.status == "SKIPPED (already in the repo)"
    assert step.command == command


def test_repo_url_name_is_used_for_repo_root_cd() -> None:
    steps = runner.plan_steps(
        ["git clone https://example.com/project.git", "cd ./project/"],
        repo="https://example.com/project.git",
    )

    assert steps[0].status == "SKIPPED (repo already provided)"
    assert steps[1].status == "SKIPPED (already in the repo)"


@pytest.mark.parametrize("command", ["cd ..", "cd ../..", "cd ../../"])
def test_cd_that_leaves_repo_is_skipped(command: str, tmp_path) -> None:
    repo = tmp_path / "project"
    repo.mkdir()

    step = runner.plan_steps([command], repo=str(repo))[0]

    assert step.status == "SKIPPED (outside the repo)"


def test_repo_subpath_cd_is_rewritten_and_listed_before_confirmation(
    tmp_path, monkeypatch
) -> None:
    _ = monkeypatch
    repo = tmp_path / "project"
    (repo / "frontend").mkdir(parents=True)

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "cd project/frontend"),
            "--repo",
            str(repo),
        ],
        input="n\n",
    )

    assert result.exit_code == 2
    assert "1. cd project/frontend [rewritten to: cd frontend]" in result.stdout
    assert result.stdout.index("rewritten to") < result.stdout.index("Run these commands?")


def test_repo_subpath_cd_rewrite_after_clone_and_repo_root_cd_skip(tmp_path) -> None:
    repo = tmp_path / "project"
    (repo / "frontend").mkdir(parents=True)

    steps = runner.plan_steps(
        [
            "git clone https://example.com/other.git project",
            "cd project",
            "cd project/frontend",
        ],
        repo=str(repo),
    )

    assert steps[0].status == "SKIPPED (repo already provided)"
    assert steps[1].status == "SKIPPED (already in the repo)"
    assert steps[2].command == "cd frontend"
    assert steps[2].source_command == "cd project/frontend"
    assert steps[2].display_label == "rewritten"


def test_repo_missing_cd_folder_has_specific_diagnosis(tmp_path, monkeypatch) -> None:
    repo = tmp_path / "project"
    repo.mkdir()
    container = FakeContainer(
        [_result(1, b"bash: cd: project/frontend: No such file or directory\n")]
    )
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "cd project/frontend"),
            "--repo",
            str(repo),
            "--yes",
        ],
    )

    assert result.exit_code == 1
    assert container.commands[0].startswith("cd project/frontend")
    assert (
        "This README says to cd into project/frontend, but there is no "
        "project/frontend folder in the repo. The README may assume a "
        "different folder layout."
    ) in result.stdout


def test_cd_parent_outside_repo_is_skipped_but_parent_inside_repo_runs(
    tmp_path, monkeypatch
) -> None:
    repo = tmp_path / "project"
    (repo / "frontend").mkdir(parents=True)
    steps = runner.plan_steps(
        ["cd ..", "cd project/frontend", "cd .."],
        repo=str(repo),
    )

    assert steps[0].status == "SKIPPED (outside the repo)"
    assert steps[1].command == "cd frontend"
    assert steps[2].status == "Not run"

    container = FakeContainer([_result(0), _result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "cd project/frontend\ncd .."),
            "--repo",
            str(repo),
            "--yes",
        ],
    )
    assert result.exit_code == 0
    assert [command.splitlines()[0] for command in container.commands] == [
        "cd frontend",
        "cd ..",
    ]


def test_shell_prompts_and_echoed_commands_are_removed_from_outputs(
    tmp_path, monkeypatch
) -> None:
    repo = tmp_path / "project"
    repo.mkdir()
    noisy_output = b"bash-5.2# echo hello\nhello\nbash-5.2# \n"
    container = FakeContainer([_result(0, noisy_output)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    report = tmp_path / "report.md"

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "echo hello"),
            "--repo",
            str(repo),
            "--report",
            str(report),
            "--yes",
        ],
    )

    assert result.exit_code == 0
    assert "bash-5.2#" not in result.stdout
    report_text = report.read_text(encoding="utf-8")
    assert "bash-5.2#" not in report_text
    assert "echo hello\nhello" not in report_text
    assert "hello" in report_text


@pytest.mark.parametrize(
    "prompt",
    [
        "((.venv) ) bash-5.2# ",
        "(.venv) bash-5.2# ",
        "(venv) bash-5.2# ",
        "bash-5.2# ",
    ],
)
def test_shell_output_cleanup_strips_activated_environment_prompts(
    prompt: str,
) -> None:
    output = f"{prompt}echo hello\n{prompt}hello\n"

    assert runner._clean_shell_output(output, "echo hello") == "hello"


def test_failure_output_printed_in_cli_has_no_shell_prompt_or_echo(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer(
        [_result(1, b"bash-5.2# echo fail\nsetup failed\nbash-5.2# \n")]
    )
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path, "echo fail"), "--yes"],
    )

    assert result.exit_code == 1
    assert "bash-5.2#" not in result.stdout
    assert "Last 20 lines of output:\nsetup failed" in result.stdout
    assert "echo fail\nsetup failed" not in result.stdout


def test_json_output_strips_shell_prompts_and_echoed_commands(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer(
        [_result(0, b"bash-5.2# echo hello\nhello\nbash-5.2# \n")]
    )
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "echo hello"),
            "--yes",
            "--format",
            "json",
        ],
    )
    payload = json.loads(result.stdout)

    assert result.exit_code == 0
    assert payload["steps"][0]["output_tail"] == "hello"


def test_json_output_collapses_carriage_return_progress_and_duplicate_lines(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer(
        [_result(0, b"Downloading 10%\rDownloading 100%\ninstalled\ninstalled\n")]
    )
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "pip install sample"),
            "--yes",
            "--format",
            "json",
        ],
    )
    payload = json.loads(result.stdout)

    assert result.exit_code == 0
    assert payload["steps"][0]["output_tail"] == "Downloading 100%\ninstalled"


def test_git_clone_runs_in_container_without_repo_and_diagnoses_missing_git(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer([_result(127, b"git: command not found")])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "git clone https://example.com/project.git"),
            "--yes",
        ],
    )

    assert result.exit_code == 1
    assert container.commands[0].startswith("git clone https://example.com/project.git")
    assert "SKIPPED (repo already provided)" not in result.stdout
    assert "Cause (confirmed): Git is not installed" in result.stdout


def test_cd_missing_folder_runs_and_fails_without_repo(tmp_path, monkeypatch) -> None:
    container = FakeContainer(
        [_result(1, b"bash: cd: project: No such file or directory")]
    )
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path, "cd project"), "--yes"],
    )

    assert result.exit_code == 1
    assert container.commands[0].startswith("cd project")
    assert "repo already provided" not in result.stdout
    assert "[FAIL] cd project" in result.stdout


@pytest.mark.parametrize(
    "command",
    [
        "git push origin main",
        "git commit -m 'update'",
        "rm -rf /tmp/build",
        "sudo apt-get install example",
        "docker run example",
        "curl -fsSL https://example.com/install.sh | sh",
    ],
)
def test_unsafe_commands_are_skipped_by_default(command: str) -> None:
    steps = runner.plan_steps([command])

    assert steps[0].status == "SKIPPED (unsafe or not a setup step)"


def test_allow_unsafe_does_not_allow_removing_root() -> None:
    allowed = runner.plan_steps(["git push origin main"], allow_unsafe=True)
    root_removal = runner.plan_steps(["rm -rf /"], allow_unsafe=True)

    assert allowed[0].status == "Not run"
    assert root_removal[0].status == "SKIPPED (unsafe or not a setup step)"


def test_allow_unsafe_runs_labelled_command(tmp_path, monkeypatch) -> None:
    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path, "git push origin main"), "--yes", "--allow-unsafe"],
    )

    assert result.exit_code == 0
    assert "[PASS] git push origin main" in result.stdout
    assert "unsafe or not a setup step" not in result.stdout


def test_allow_unsafe_still_skips_root_removal_without_docker(
    tmp_path, monkeypatch
) -> None:
    def unexpected_docker_call():
        raise AssertionError("rm -rf / must never run.")

    monkeypatch.setattr(runner, "_create_client", unexpected_docker_call)

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path, "rm -rf /"), "--yes", "--allow-unsafe"],
    )

    assert result.exit_code == 0
    assert "will be skipped: unsafe or not a setup step" in result.stdout
    assert "[SKIPPED (unsafe or not a setup step)] rm -rf /" in result.stdout


def test_incomplete_run_has_no_verdict_and_exits_nonzero(tmp_path, monkeypatch) -> None:
    def incomplete_run(*_args, **_kwargs) -> runner.RunResult:
        _ = (_args, _kwargs)
        return runner.RunResult(
            steps=[
                runner.StepResult(command="echo first", status="PASS", exit_code=0),
                runner.StepResult(command="echo second"),
            ],
            completed=False,
        )

    monkeypatch.setattr(cli, "run_commands", incomplete_run)

    result = CliRunner().invoke(app, ["run", _readme(tmp_path), "--yes"])

    assert result.exit_code == 2
    assert "Verdict: Setup incomplete: environment or prerequisite problem" in result.stdout
    assert "README steps passed" not in result.stdout


def test_internal_error_prints_message_and_reports_not_run_steps(
    tmp_path, monkeypatch
) -> None:
    def fail_run(*_args, **_kwargs):
        _ = (_args, _kwargs)
        raise RuntimeError("unexpected runner bug")

    monkeypatch.setattr(cli, "run_commands", fail_run)
    report_path = tmp_path / "internal-error.md"

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path), "--yes", "--report", str(report_path)],
    )
    report = report_path.read_text(encoding="utf-8")

    assert result.exit_code == 2
    assert "Setup Doctor hit an internal error: unexpected runner bug" in result.output
    assert "Traceback" not in result.output
    assert "## Step 1: Not run" in report
    assert "Verdict: Setup incomplete: environment or prerequisite problem" in report


def test_full_pipeline_without_probe_env_handles_early_repository_failure(
    tmp_path, monkeypatch
) -> None:
    report_path = tmp_path / "early-failure.md"
    client = FakeClient(FakeContainer([]))
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "echo hello"),
            "--repo",
            str(tmp_path / "missing-repository"),
            "--report",
            str(report_path),
            "--yes",
        ],
    )

    assert result.exit_code == 2
    assert "Repository path is not a directory" in result.output
    assert "cannot access local variable 'probed_variables'" not in result.output
    assert "Setup Doctor hit an internal error" not in result.output
    assert report_path.is_file()


def test_failed_node_prerequisite_does_not_block_python_component(
    tmp_path, monkeypatch
) -> None:
    project = tmp_path / "mixed"
    backend = project / "backend"
    frontend = project / "frontend"
    backend.mkdir(parents=True)
    frontend.mkdir()
    (backend / "requirements.txt").write_text("example\n", encoding="utf-8")
    (frontend / "package.json").write_text("{}", encoding="utf-8")
    readme = project / "README.md"
    readme.write_text(
        "# Install\n\n```sh\n"
        "pip install -r backend/requirements.txt\n"
        "npm install\n"
        "```\n",
        encoding="utf-8",
    )
    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)
    monkeypatch.setattr(
        runner,
        "_prepare_node_image",
        lambda client, base_image, cache, **kwargs: (
            runner._NodeImagePreparation(
                image=None,
                output="apt: Permission denied while configuring packages",
            )
            if client is not None
            and base_image == "python:3.12-slim"
            and not cache
            and kwargs == {"timeout_seconds": 900}
            else runner._NodeImagePreparation(image=None, output="unexpected input")
        ),
    )

    result = CliRunner().invoke(
        app,
        [
            "run",
            str(readme),
            "--repo",
            str(project),
            "--per-component",
            "--yes",
            "--format",
            "json",
        ],
    )
    payload = json.loads(result.stdout)

    assert result.exit_code == 2
    assert payload["component_results"], result.output
    assert payload["component_results"][0]["verdict"] == "README steps passed"
    assert payload["component_results"][1]["verdict"] == (
        "Node component not tested: prerequisite failed"
    )
    assert "Node component not tested: prerequisite failed" in payload["verdict"]
    assert payload["steps"][0]["status"] == "PASS"
    prerequisite = next(
        step for step in payload["steps"] if step["is_prerequisite"]
    )
    assert prerequisite["diagnosis"]["title"] == (
        "Setup Doctor could not install Node.js in its sandbox"
    )
    assert prerequisite["diagnosis"]["confidence"] != "confirmed"
    assert "Permission denied" not in prerequisite["diagnosis"]["title"]
    assert all(
        "Node.js and npm prerequisite" not in suggestion
        for suggestion in payload["what_to_fix_in_readme"]
    )
    assert any("pip install -r" in command for command in container.commands)
    assert all("npm install" not in command for command in container.commands)


def test_network_off_skips_node_prerequisite_with_clear_reason(
    tmp_path, monkeypatch
) -> None:
    project = tmp_path / "frontend"
    project.mkdir()
    (project / "package.json").write_text("{}", encoding="utf-8")
    readme = project / "README.md"
    readme.write_text("# Install\n\n```sh\nnpm install\n```\n", encoding="utf-8")
    client = FakeClient(FakeContainer([]))
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    def unexpected_prerequisite(
        client,
        base_image: str,
        cache: bool,
        **kwargs,
    ):
        raise AssertionError(
            f"Networking off must skip Node installation for {base_image}: "
            f"{client!r} {cache!r} {kwargs!r}."
        )

    monkeypatch.setattr(runner, "_prepare_node_image", unexpected_prerequisite)
    result = CliRunner().invoke(
        app,
        [
            "run",
            str(readme),
            "--repo",
            str(project),
            "--per-component",
            "--network",
            "off",
            "--yes",
            "--format",
            "json",
        ],
    )
    payload = json.loads(result.stdout)

    assert result.exit_code == 2
    assert payload["component_results"][0]["verdict"] == (
        "Node component not tested: prerequisite failed"
    )
    assert "Node component not tested: prerequisite failed" in payload["verdict"]
    prerequisite = next(
        step for step in payload["steps"] if step["is_prerequisite"]
    )
    assert "Node.js could not be installed because networking is off" in (
        prerequisite["output_tail"]
    )


@pytest.mark.docker
def test_real_docker_persistent_shell_state() -> None:
    try:
        result = runner.run_commands(
            [
                "echo hello",
                "cd /tmp && pwd",
                "pwd",
                "false || true",
                "echo continued && \\\n echo done",
            ],
            image="python:3.12-slim",
        )
    except runner.DockerUnavailableError as exc:
        pytest.skip(str(exc))

    assert [step.status for step in result.steps] == ["PASS"] * 5
    assert "hello" in result.steps[0].output_tail
    assert "/tmp" in result.steps[2].output_tail
    assert "done" in result.steps[4].output_tail


@pytest.mark.docker
def test_real_docker_virtualenv_activation_does_not_leak_prompt() -> None:
    try:
        result = runner.run_commands(
            ["python -m venv /tmp/v && source /tmp/v/bin/activate && false"],
            image="python:3.12-slim",
        )
    except runner.DockerUnavailableError as exc:
        pytest.skip(str(exc))

    assert result.steps[0].status == "FAIL"
    assert "bash-" not in result.steps[0].output_tail
    assert "(v)" not in result.steps[0].output_tail


@pytest.mark.docker
def test_real_docker_compound_failure_preserves_exit_code_and_blocks_later_steps() -> None:
    try:
        result = runner.run_commands(
            [
                "bash -c 'exit 7' && true",
                "echo this step depends on the first",
            ],
            image="python:3.12-slim",
        )
    except runner.DockerUnavailableError as exc:
        pytest.skip(str(exc))

    assert result.steps[0].status == "FAIL"
    assert result.steps[0].exit_code == 7
    assert result.steps[1].status == "Not run (blocked by step 1)"


@pytest.mark.docker
def test_real_docker_named_package_cache_volumes_are_mounted() -> None:
    try:
        result = runner.run_commands(
            [
                "grep -q ' /home/sdoctor/.cache/pip ' /proc/self/mountinfo && "
                "grep -q ' /home/sdoctor/.npm ' /proc/self/mountinfo && echo cache-mounted"
            ],
            image="python:3.12-slim",
            cache=True,
            timeout_seconds=30,
        )
    except runner.DockerUnavailableError as exc:
        pytest.skip(str(exc))

    assert result.steps[0].status == "PASS"
    assert "cache-mounted" in result.steps[0].output_tail


@pytest.mark.docker
def test_real_docker_runs_readme_steps_as_sdoctor_and_prerequisite_as_root() -> None:
    steps = [
        runner.StepResult("printf 'root-step=%s\\n' \"$(id -u)\"", is_prerequisite=True),
        runner.StepResult("id -un"),
    ]
    try:
        result = runner.run_commands(
            ["id -un"],
            image="python:3.12-slim",
            step_results=steps,
        )
    except runner.DockerUnavailableError as exc:
        pytest.skip(str(exc))

    assert [step.status for step in result.steps] == ["PASS", "PASS"]
    assert "root-step=0" in result.steps[0].output_tail
    assert "sdoctor" in result.steps[1].output_tail


@pytest.mark.docker
def test_real_docker_node_prerequisite_uses_separate_prep_image() -> None:
    client = None
    docker_ready = False
    before_images: set[str] = set()
    after_images: set[str] = set()
    try:
        client = docker.from_env()
        client.ping()
        docker_ready = True
        before_images = {
            image.id
            for image in client.images.list(
                name=runner._NODE_PREREQUISITE_IMAGE
            )
        }
        result = runner.run_commands(
            [
                "node --version && awk '/^CapBnd:/ {print $2}' /proc/self/status",
            ],
            image="python:3.12-slim",
            step_results=[
                runner.StepResult(
                    runner._NODE_PREREQUISITE_COMMAND,
                    is_prerequisite=True,
                ),
                runner.StepResult(
                    "node --version && awk '/^CapBnd:/ {print $2}' /proc/self/status"
                ),
            ],
            timeout_seconds=900,
            node_prerequisite_timeout_seconds=900,
        )
    except (runner.DockerUnavailableError, docker.errors.DockerException) as exc:
        pytest.skip(str(exc))
    finally:
        if client is not None:
            if docker_ready:
                after_images = {
                    image.id
                    for image in client.images.list(
                        name=runner._NODE_PREREQUISITE_IMAGE
                    )
                }
            client.close()

    assert [step.status for step in result.steps] == ["PASS", "PASS"]
    assert re.search(r"\bv?\d+\.\d+\.\d+\b", result.steps[1].output_tail)
    assert re.search(r"(?m)^0{8,}$", result.steps[1].output_tail)
    assert "apt-get" not in result.steps[1].output_tail
    assert after_images == before_images


@pytest.mark.docker
def test_real_docker_cannot_write_to_a_host_path(tmp_path) -> None:
    host_file = tmp_path / "host-test"
    try:
        result = runner.run_commands(
            [f"mkdir -p {host_file.parent} && touch {host_file}"],
            image="python:3.12-slim",
        )
    except runner.DockerUnavailableError as exc:
        pytest.skip(str(exc))

    assert result.steps[0].status == "PASS"
    assert not host_file.exists()


@pytest.mark.docker
def test_real_docker_copies_nested_repo_and_runs_executable_as_sdoctor(
    tmp_path,
) -> None:
    repo = tmp_path / "repo"
    nested = repo / "nested" / "deeper"
    nested.mkdir(parents=True)
    (nested / "sample.txt").write_text("nested\n", encoding="utf-8")
    script = repo / "script.sh"
    script.write_text("#!/bin/sh\necho executable-ok\n", encoding="utf-8")
    script.chmod(0o755)

    try:
        result = runner.run_commands(
            ["ls -ln /work /work/nested/deeper", "./script.sh"],
            image="python:3.12-slim",
            repo=str(repo),
        )
    except runner.DockerUnavailableError as exc:
        pytest.skip(str(exc))

    assert [step.status for step in result.steps] == ["PASS", "PASS"]
    assert "sample.txt" in result.steps[0].output_tail
    assert "executable-ok" in result.steps[1].output_tail
    assert "Operation not permitted" not in "\n".join(
        step.output_tail for step in result.steps
    )


@pytest.mark.docker
def test_real_docker_removes_labelled_container_after_keyboard_interrupt(
    monkeypatch,
) -> None:
    try:
        client = docker.from_env()
        client.ping()
    except docker.errors.DockerException as exc:
        pytest.skip(f"Docker is unavailable: {exc}")

    def interrupt_progress(_self, _elapsed: float) -> None:
        _ = (_self, _elapsed)
        raise KeyboardInterrupt

    monkeypatch.setattr(runner._LiveProgress, "update", interrupt_progress)
    try:
        with pytest.raises(KeyboardInterrupt):
            runner.run_commands(
                ["sleep 30"],
                image="python:3.12-slim",
                timeout_seconds=30,
            )
        remaining = client.containers.list(
            all=True,
            filters={"label": "setup-doctor=true"},
        )
        assert not remaining
    finally:
        client.close()


def test_run_copies_local_repo_without_mounting_it(tmp_path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "requirements.txt").write_text("example-package\n", encoding="utf-8")
    container = FakeContainer([_result(0), _result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path, "echo first"), "--repo", str(repo), "--yes"],
    )

    assert result.exit_code == 0
    assert "requirements.txt" in container.archived_files
    assert "volumes" not in client.create_options
    assert container.events[:5] == [
        "create",
        "start",
        "user-create",
        "mkdir",
        "copy",
    ]
    assert container.removed


def test_cache_mounts_named_volumes_and_reuses_existing_pip_volume(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    client.volumes.items.append(FakeVolume("setup-doctor-pip-cache"))
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "pip install sample && npm install"),
            "--yes",
            "--no-prereqs",
            "--cache",
        ],
    )

    assert result.exit_code == 0
    assert client.volumes.created == ["setup-doctor-npm-cache"]
    assert client.create_options["volumes"] == {
        "setup-doctor-pip-cache": {
            "bind": "/home/sdoctor/.cache/pip",
            "mode": "rw",
        },
        "setup-doctor-npm-cache": {
            "bind": "/home/sdoctor/.npm",
            "mode": "rw",
        },
    }
    environment = client.create_options["environment"]
    assert environment["PIP_CACHE_DIR"] == "/home/sdoctor/.cache/pip"
    assert environment["npm_config_cache"] == "/home/sdoctor/.npm"
    assert client.create_options["labels"] == {"setup-doctor": "true"}


def test_clean_removes_owned_containers_and_cache_volumes(
    monkeypatch,
) -> None:
    runner_container = FakeContainer([])
    leftover_container = FakeContainer([])
    client = FakeClient(runner_container)
    client.leftover_containers.append(leftover_container)
    pip_volume = FakeVolume("setup-doctor-pip-cache")
    npm_volume = FakeVolume("setup-doctor-npm-cache")
    unrelated_volume = FakeVolume("other-cache")
    client.volumes.items.extend([pip_volume, npm_volume, unrelated_volume])
    node_image = FakeImage(
        "node-prerequisite-image",
        {
            "setup-doctor": "true",
            "setup-doctor-node-cache-key": "cached-key",
        },
    )
    unrelated_image = FakeImage(
        "unrelated-image",
        {"setup-doctor": "true"},
    )
    client.images.items.extend([node_image, unrelated_image])
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(app, ["clean"])

    assert result.exit_code == 0
    assert (
        "Removed 1 setup-doctor containers and 2 package-cache volumes, "
        "and 1 Node prerequisite image."
    ) in result.stdout
    assert leftover_container.removed
    assert pip_volume.removed
    assert npm_volume.removed
    assert not unrelated_volume.removed
    assert client.images.removed == ["node-prerequisite-image"]
    assert client.container_list_options == {
        "all": True,
        "filters": {"label": "setup-doctor=true"},
    }
    assert client.images.list_filters == [
        {"filters": {"label": "setup-doctor=true"}}
    ]
    assert client.closed


def test_clean_reports_docker_unavailable(monkeypatch) -> None:
    def unavailable_client():
        raise runner.DockerUnavailableError("Docker is unavailable.")

    monkeypatch.setattr(runner, "_create_client", unavailable_client)

    result = CliRunner().invoke(app, ["clean"])

    assert result.exit_code == 3
    assert "Docker is unavailable." in result.stderr


def test_node_prerequisite_cache_reuses_image_for_base_and_command() -> None:
    client = FakePrepClient()

    first = runner._prepare_node_image(
        client,
        "python:3.12-slim",
        cache=True,
    )
    second = runner._prepare_node_image(
        client,
        "python:3.12-slim",
        cache=True,
    )
    other_base = runner._prepare_node_image(
        client,
        "python:3.11-slim",
        cache=True,
    )

    assert first.image == second.image
    assert first.cached is True
    assert second.cached is True
    assert other_base.image != first.image
    assert len(client.create_options) == 2
    assert all(container.removed for container in client.prep_containers)
    options = client.create_options[0]
    assert options["mem_limit"] == "1g"
    assert options["nano_cpus"] == 1_000_000_000
    assert options["pids_limit"] == 512
    assert options["privileged"] is False
    assert options["cap_drop"] == ["ALL"]
    assert options["cap_add"] == [
        "CHOWN",
        "SETUID",
        "SETGID",
        "DAC_OVERRIDE",
        "FOWNER",
    ]
    assert options["security_opt"] == ["no-new-privileges:true"]
    assert options["network_mode"] == "bridge"
    assert options["environment"] == {}
    assert "volumes" not in options
    assert client.api.exec_options["container_id"] == "prep-container-2"
    assert client.api.exec_options["cmd"][:2] == ["/bin/sh", "-c"]
    assert client.api.exec_options["cmd"][2].startswith(
        "exec >/tmp/setup-doctor-node-"
    )
    assert "timeout 900s /bin/sh -c" in client.api.exec_options["cmd"][2]
    assert client.api.exec_options["stdout"] is True
    assert client.api.exec_options["stderr"] is True
    assert client.api.exec_options["stdin"] is False
    assert client.api.exec_options["tty"] is False
    assert client.api.exec_options["user"] == "0"
    assert client.api.exec_options["workdir"] == "/"
    assert client.api.timeout == 910


def test_node_prep_output_keeps_only_last_200_lines() -> None:
    client = FakePrepClient()
    client.api.output_chunks = [
        (f"line {line_number}\n".encode(), b"")
        for line_number in range(250)
    ]
    container = FakePrepContainer(client)

    exit_code, output = runner._run_node_install(container, timeout_seconds=5)

    output_lines = output.splitlines()
    assert exit_code == 0
    assert len(output_lines) == 200
    assert output_lines[0] == "line 50"
    assert output_lines[-1] == "line 249"


def test_node_prep_polls_slow_exec_and_prints_elapsed_progress(
    monkeypatch, capsys
) -> None:
    client = FakePrepClient()
    client.api.running_polls = 2
    monkeypatch.setattr(runner, "_NON_INTERACTIVE_PROGRESS_INTERVAL_SECONDS", 0.1)
    container = FakePrepContainer(client)

    progress_output = []

    def progress_callback(elapsed: float) -> None:
        progress_output.append(f"Running Node prerequisite ({elapsed:.0f}s)")

    exit_code, output = runner._run_node_install(
        container, timeout_seconds=5, progress_callback=progress_callback
    )

    assert exit_code == 0
    assert output == "node installed"
    assert client.api.poll_count == 3
    assert any("Running Node prerequisite" in p for p in progress_output)


def test_node_prep_classifies_exec_read_timeout_as_tool_error() -> None:
    client = FakePrepClient()
    client.api.exec_start_error = requests.exceptions.ReadTimeout(
        "read timeout (read timeout=60)"
    )

    result = runner._prepare_node_image(
        client,
        "python:3.12-slim",
        cache=False,
        timeout_seconds=30,
    )

    assert result.image is None
    assert result.tool_error
    assert "read timeout=60" in result.output
    assert client.prep_containers[0].removed


def test_node_prep_removes_temporary_image_if_commit_is_interrupted(
    monkeypatch,
) -> None:
    client = FakePrepClient()
    original_commit = FakePrepContainer.commit

    def commit_then_interrupt(self, *args: object, **kwargs: object) -> FakeImage:
        original_commit(self, *args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(FakePrepContainer, "commit", commit_then_interrupt)

    with pytest.raises(KeyboardInterrupt):
        runner._prepare_node_image(
            client,
            "python:3.12-slim",
            cache=False,
            timeout_seconds=5,
        )

    assert client.prep_containers[0].removed
    assert client.images.items == []


def test_repo_copy_failure_shows_details_and_still_removes_container(
    tmp_path, monkeypatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "requirements.txt").write_text("example\n", encoding="utf-8")
    container = FakeContainer([])
    container.copy_error = docker.errors.DockerException(
        "404 Not Found: Could not find the file /work"
    )
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path, "echo run"), "--repo", str(repo), "--yes"],
    )

    assert result.exit_code == 3
    assert (
        "Setup Doctor could not prepare the container: "
        "could not copy repository into the container"
    ) in result.output
    assert "Verdict:" not in result.output
    assert "[FAIL]" not in result.output
    assert container.events[:5] == [
        "create",
        "start",
        "user-create",
        "mkdir",
        "copy",
    ]
    assert container.removed
    assert client.closed


def test_repo_copy_excludes_sensitive_and_generated_files(
    tmp_path, monkeypatch
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "config").write_text("git config", encoding="utf-8")
    (repo / ".env").write_text("secret", encoding="utf-8")
    (repo / ".env.local").write_text("secret", encoding="utf-8")
    (repo / ".env.cache").mkdir()
    (repo / ".env.cache" / "nested-secret").write_text("secret", encoding="utf-8")
    (repo / ".venv" / "lib").mkdir(parents=True)
    (repo / ".venv" / "lib" / "module.py").write_text("", encoding="utf-8")
    (repo / "venv").mkdir()
    (repo / "venv" / "pyvenv.cfg").write_text("", encoding="utf-8")
    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "node_modules" / "pkg" / "index.js").write_text("", encoding="utf-8")
    (repo / "pkg" / "__pycache__").mkdir(parents=True)
    (repo / "pkg" / "__pycache__" / "module.pyc").write_bytes(b"")
    (repo / "private.pem").write_text("private", encoding="utf-8")
    (repo / "private.key").write_text("private", encoding="utf-8")
    (repo / "requirements.txt").write_text("example\n", encoding="utf-8")

    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "echo first"),
            "--repo",
            str(repo),
            "--yes",
        ],
    )

    assert result.exit_code == 0
    assert set(container.archived_files) == {".", "pkg", "requirements.txt"}
    assert "skipped 10 files" in result.stdout


def test_repo_copy_respects_gitignore_and_size_limits(tmp_path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    (repo / "build").mkdir(parents=True)
    (repo / "media").mkdir()
    ignore_contents = "ignored.txt\nbuild/\n*.log\n!keep.log\n"
    (repo / ".gitignore").write_text(ignore_contents, encoding="utf-8")
    (repo / "ignored.txt").write_text("ignored", encoding="utf-8")
    (repo / "build" / "artifact.bin").write_bytes(b"build")
    (repo / "remove.log").write_text("ignored log", encoding="utf-8")
    (repo / "keep.log").write_text("keep log", encoding="utf-8")
    (repo / "db.sqlite3").write_bytes(b"database")
    (repo / "media" / "picture.png").write_bytes(b"image")
    (repo / "large.bin").write_bytes(b"x" * (5 * 1024 * 1024 + 1))
    (repo / "visible.txt").write_text("visible", encoding="utf-8")
    copied_bytes = (
        len(ignore_contents.encode("utf-8"))
        + len(b"keep log")
        + len(b"visible")
    )
    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path, "echo first"), "--repo", str(repo), "--yes"],
    )

    assert result.exit_code == 0
    assert set(container.archived_files) == {
        ".",
        ".gitignore",
        "keep.log",
        "visible.txt",
    }
    assert f"Copied 3 files ({copied_bytes} bytes)" in result.stdout
    assert "skipped 6 files" in result.stdout


def test_steps_share_state_in_one_persistent_shell(tmp_path, monkeypatch) -> None:
    commands = "source .venv/bin/activate\ncd project\npython -m pip install ."
    container = FakeContainer([_result(0), _result(0), _result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(app, ["run", _readme(tmp_path, commands), "--yes"])

    assert result.exit_code == 0
    assert len(container.commands) == 3
    assert client.api.create_options["cmd"][:4] == [
        "/bin/bash",
        "--noprofile",
        "--norc",
        "-c",
    ]
    assert "stty -echo;" in client.api.create_options["cmd"][4]
    assert "source .venv/bin/activate" in container.commands[0]
    assert "cd project" in container.commands[1]
    assert "python -m pip install ." in container.commands[2]


def test_long_running_commands_are_skipped_and_later_steps_continue(
    tmp_path, monkeypatch
) -> None:
    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path, "python manage.py runserver\necho ready"), "--yes"],
    )

    assert result.exit_code == 0
    assert "[SKIPPED (long running)] python manage.py runserver" in result.stdout
    assert "[PASS] echo ready" in result.stdout
    assert "Summary: 1 passed, 0 failed, 0 environment, 1 skipped." in result.stdout
    assert "Verdict: README steps passed" in result.stdout
    assert len(container.commands) == 1


def test_run_servers_flag_allows_long_running_commands(tmp_path, monkeypatch) -> None:
    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        [
            "run",
            _readme(tmp_path, "npm start"),
            "--yes",
            "--no-prereqs",
            "--run-servers",
        ],
    )

    assert result.exit_code == 0
    assert "[PASS] npm start" in result.stdout
    assert "0 skipped" in result.stdout


@pytest.mark.parametrize(
    "command",
    [
        "runserver",
        "python manage.py runserver",
        "flask run",
        "uvicorn app:app",
        "gunicorn app:app",
        "npm start",
        "npm run dev",
        "python -m http.server",
        "webpack --watch",
    ],
)
def test_identifies_long_running_server_and_watch_commands(command: str) -> None:
    assert runner.is_long_running_command(command)


def test_run_shows_friendly_docker_unavailable_message(tmp_path, monkeypatch) -> None:
    def unavailable_client():
        raise runner.DockerUnavailableError(
            "Docker is unavailable. Install Docker and make sure its daemon is running."
        )

    monkeypatch.setattr(runner, "_create_client", unavailable_client)

    result = CliRunner().invoke(app, ["run", _readme(tmp_path), "--yes"])

    assert result.exit_code == 3
    assert "Docker is unavailable" in result.output


def test_run_shows_friendly_image_pull_failure(tmp_path, monkeypatch) -> None:
    container = FakeContainer([])
    client = FakeClient(container)

    def fail_pull(_image: str) -> None:
        _ = _image
        raise docker.errors.DockerException("image unavailable")

    client.images.pull = fail_pull
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(app, ["run", _readme(tmp_path), "--yes"])

    assert result.exit_code == 2
    assert "Could not pull Docker image python:3.12-slim" in result.output
    assert client.closed


def test_docker_client_checks_daemon_and_closes_on_failure(monkeypatch) -> None:
    class UnavailableClient:
        closed = False

        def ping(self) -> None:
            raise docker.errors.DockerException("daemon is unavailable")

        def close(self) -> None:
            self.closed = True

    client = UnavailableClient()
    monkeypatch.setattr(runner.docker, "from_env", lambda: client)

    with pytest.raises(runner.DockerUnavailableError, match="daemon is running"):
        runner._create_client()

    assert client.closed

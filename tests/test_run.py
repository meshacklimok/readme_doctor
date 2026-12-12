import io
import re
import socket
import tarfile
from types import SimpleNamespace
from typing import Optional

import docker
import pytest
from typer.testing import CliRunner

from setup_doctor import runner
from setup_doctor.cli import app


class FakeContainer:
    def __init__(self, results: list[SimpleNamespace]) -> None:
        self.results = results
        self.commands: list[str] = []
        self.archived_files: list[str] = []
        self.removed = False
        self.killed = False
        self.id = "fake-container"
        self.client = SimpleNamespace(api=FakeAPI(self))

    def start(self) -> None:
        pass

    def kill(self) -> None:
        self.killed = True

    def put_archive(self, path: str, archive_data: bytes) -> bool:
        assert path == "/work"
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
        self.socket = FakeInteractiveSocket(container)

    def exec_create(
        self,
        container_id: str,
        cmd: list[str],
        stdin: bool,
        stdout: bool,
        stderr: bool,
        tty: bool,
        workdir: str,
    ) -> dict[str, str]:
        assert container_id == self.container.id
        assert stdin and stdout and stderr and tty
        self.create_options = {"cmd": cmd, "workdir": workdir}
        return {"Id": "persistent-shell"}

    def exec_start(self, exec_id: str, tty: bool, socket: bool) -> FakeInteractiveSocket:
        assert exec_id == "persistent-shell"
        assert tty and socket
        return self.socket


class FakeInteractiveSocket:
    def __init__(self, container: FakeContainer) -> None:
        self.container = container
        self.buffer = bytearray()
        self.closed = False
        self.blocked = False

    def settimeout(self, timeout: Optional[float]) -> None:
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
        result = self.container.results.pop(0)
        if result.block:
            self.blocked = True
            return
        self.buffer.extend(result.output)
        self.buffer.extend(f"\n{marker_match.group(1)}:{result.exit_code}\n".encode())

    def recv(self, size: int) -> bytes:
        if self.blocked:
            raise socket.timeout()
        if not self.buffer:
            return b""
        result = bytes(self.buffer[:size])
        del self.buffer[:size]
        return result

    def close(self) -> None:
        self.closed = True


class FakeClient:
    def __init__(self, container: FakeContainer) -> None:
        self.container = container
        self.pulled_images: list[str] = []
        self.create_options: dict[str, object] = {}
        self.closed = False
        self.api = container.client.api
        self.images = SimpleNamespace(pull=self.pulled_images.append)
        self.containers = SimpleNamespace(create=self._create_container)

    def _create_container(self, image: str, **kwargs: object) -> FakeContainer:
        self.create_options = {"image": image, **kwargs}
        return self.container

    def close(self) -> None:
        self.closed = True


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
    assert client.api.create_options["cmd"] == [
        "/bin/bash",
        "--noprofile",
        "--norc",
        "-s",
    ]
    assert client.pulled_images == ["python:3.12-slim"]
    assert client.create_options["mem_limit"] == "1g"
    assert client.create_options["nano_cpus"] == 1_000_000_000
    assert client.create_options["privileged"] is False
    assert "volumes" not in client.create_options
    assert "environment" not in client.create_options
    assert container.removed
    assert client.closed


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
    assert "## Step 3: Not run" in report
    assert "Problem: No compatible package version was found" in report
    assert "- Passed: 1" in report
    assert "- Failed: 1" in report
    assert "Verdict: Setup breaks at step 2" in report
    assert "output line 5" in report
    assert "output line 4" not in report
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
    assert result.exit_code == 1
    assert "found outside an install section" in result.stdout
    assert "this is not a setup pass" in result.stdout
    assert "A newcomer could follow this README" not in result.stdout
    assert "this is not a setup pass" in report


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

    assert result.exit_code == 1
    assert expected in result.stdout
    assert "A newcomer could follow this README" not in result.stdout
    if with_report:
        assert expected in report_path.read_text(encoding="utf-8")
        assert "A newcomer could follow this README" not in report_path.read_text(
            encoding="utf-8"
        )


def test_run_stops_at_first_failing_command_and_limits_output(tmp_path, monkeypatch) -> None:
    output = "\n".join(f"output line {number}" for number in range(25)).encode()
    container = FakeContainer([_result(2, output), _result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(app, ["run", _readme(tmp_path), "--yes"])

    assert result.exit_code == 1
    assert "[FAIL] echo first" in result.stdout
    assert "Exit code: 2" in result.stdout
    assert "Summary: 0 passed, 1 failed, 0 skipped." in result.stdout
    assert "Verdict: Setup breaks at step 1" in result.stdout
    assert "output line 4" not in result.stdout
    assert "output line 5" in result.stdout
    assert "output line 24" in result.stdout
    assert len(container.commands) == 1
    assert container.removed


def test_run_reports_timeout_and_stops(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(runner, "_COMMAND_TIMEOUT_SECONDS", 0.01)
    container = FakeContainer([_result(124, b"timed out", block=True)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(app, ["run", _readme(tmp_path, "slow-command"), "--yes"])

    assert result.exit_code == 1
    assert "timed out after 0.01 seconds" in result.stdout
    assert "Problem: Command timed out" in result.stdout
    assert "Exit code: 124" in result.stdout
    assert len(container.commands) == 1
    assert container.killed
    assert container.removed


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


def test_run_declining_confirmation_does_not_contact_docker(tmp_path, monkeypatch) -> None:
    def unexpected_docker_call():
        raise AssertionError("Docker should not be contacted when the user declines.")

    monkeypatch.setattr(runner, "_create_client", unexpected_docker_call)

    result = CliRunner().invoke(app, ["run", _readme(tmp_path)], input="n\n")

    assert result.exit_code == 0
    assert "Cancelled." in result.stdout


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
    assert container.removed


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
    assert set(container.archived_files) == {"pkg", "requirements.txt"}
    assert "Skipped 10 files while copying the repository." in result.stdout


def test_steps_share_state_in_one_persistent_shell(tmp_path, monkeypatch) -> None:
    commands = "source .venv/bin/activate\ncd project\npython -m pip install ."
    container = FakeContainer([_result(0), _result(0), _result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(app, ["run", _readme(tmp_path, commands), "--yes"])

    assert result.exit_code == 0
    assert len(container.commands) == 3
    assert client.api.create_options["cmd"] == [
        "/bin/bash",
        "--noprofile",
        "--norc",
        "-s",
    ]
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
    assert "Summary: 1 passed, 0 failed, 1 skipped." in result.stdout
    assert "Verdict: A newcomer could follow this README" in result.stdout
    assert len(container.commands) == 1


def test_run_servers_flag_allows_long_running_commands(tmp_path, monkeypatch) -> None:
    container = FakeContainer([_result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path, "npm start"), "--yes", "--run-servers"],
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

    assert result.exit_code == 1
    assert "Docker is unavailable" in result.output


def test_run_shows_friendly_image_pull_failure(tmp_path, monkeypatch) -> None:
    container = FakeContainer([])
    client = FakeClient(container)

    def fail_pull(image: str) -> None:
        raise docker.errors.DockerException("image unavailable")

    client.images.pull = fail_pull
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(app, ["run", _readme(tmp_path), "--yes"])

    assert result.exit_code == 1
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

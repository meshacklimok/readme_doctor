import json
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
        self.client = SimpleNamespace(api=FakeAPI(self))

    def start(self) -> None:
        self.events.append("start")

    def kill(self) -> None:
        self.killed = True

    def exec_run(
        self, command: list[str], workdir: str
    ) -> SimpleNamespace:
        self.events.append("mkdir")
        assert command == ["mkdir", "-p", "/work"]
        assert workdir == "/"
        self.work_directory_ready = True
        return SimpleNamespace(exit_code=0, output=b"")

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
        self.socket = FakeInteractiveSocket(container)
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
    ) -> dict[str, str]:
        assert container_id == self.container.id
        assert stdin and stdout and stderr and tty
        self.container.events.append("shell")
        self.create_options = {"cmd": cmd, "workdir": workdir}
        self.ready_marker = re.search(
            r"(__SETUP_DOCTOR_READY_[a-f0-9]+__)", cmd[-1]
        ).group(1)
        return {"Id": "persistent-shell"}

    def exec_start(self, exec_id: str, tty: bool, socket: bool) -> object:
        assert exec_id == "persistent-shell"
        assert tty and socket
        self.socket.buffer.extend(f"{self.ready_marker}:ready\n".encode())
        if self.return_raw_socket:
            return self.socket
        return FakeSocketIO(self.socket)


class FakeSocketIO:
    def __init__(self, sock: FakeInteractiveSocket) -> None:
        self._sock = sock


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
        self.container.events.append("create")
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
    assert client.api.create_options["cmd"][:4] == [
        "/bin/bash",
        "--noprofile",
        "--norc",
        "-c",
    ]
    assert "stty -echo;" in client.api.create_options["cmd"][4]
    assert client.pulled_images == ["python:3.12-slim"]
    assert client.create_options["command"] == ["sleep", "infinity"]
    assert container.events == ["create", "start", "mkdir", "shell"]
    assert client.create_options["mem_limit"] == "1g"
    assert client.create_options["nano_cpus"] == 1_000_000_000
    assert client.create_options["privileged"] is False
    assert "volumes" not in client.create_options
    assert "environment" not in client.create_options
    assert container.removed
    assert client.closed
    assert "Verdict: A newcomer could follow this README" in result.stdout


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
    assert client.pulled_images == ["python:3.11-slim"]


def test_json_output_has_machine_readable_result_shape(tmp_path, monkeypatch) -> None:
    container = FakeContainer([_result(0, b"hello\n")])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(
        app,
        ["run", _readme(tmp_path, "echo hello"), "--yes", "--format", "json"],
    )
    payload = json.loads(result.stdout)

    assert result.exit_code == 0
    assert payload["image"] == "python:3.12-slim"
    assert set(payload) == {"image", "steps", "summary", "verdict"}
    assert len(payload["steps"]) == 1
    step = payload["steps"][0]
    assert set(step) == {
        "command",
        "status",
        "duration",
        "exit_code",
        "output_tail",
        "diagnosis",
    }
    assert step["command"] == "echo hello"
    assert step["status"] == "PASS"
    assert isinstance(step["duration"], float)
    assert step["exit_code"] == 0
    assert step["output_tail"] == "hello"
    assert step["diagnosis"] is None
    assert payload["summary"] == {
        "passed": 1,
        "failed": 0,
        "skipped": 0,
        "not_run": 0,
    }
    assert payload["verdict"] == "A newcomer could follow this README"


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
        "skipped": 0,
        "not_run": 0,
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
    assert payload["verdict"] == "Run did not complete. No verdict."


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
    assert "Problem: No compatible package version was found" in report
    assert "- Passed: 1" in report
    assert "- Failed: 1" in report
    assert "Verdict: Setup breaks at step 2" in report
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
    assert "Verdict: Run did not complete. No verdict." in result.stdout
    assert "A newcomer could follow this README" not in result.stdout
    assert "Verdict: Run did not complete. No verdict." in report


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
    assert "[SKIPPED (repo already provided)] cd project" in result.stdout
    assert len(container.commands) == 1
    assert container.commands[0].startswith("pip install -e .")
    assert "project.git" not in container.commands[0]
    assert container.removed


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
    assert "Problem: Git is not installed" in result.stdout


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
    def incomplete_run(*args, **kwargs) -> runner.RunResult:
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
    assert "Verdict: Run did not complete. No verdict." in result.stdout
    assert "A newcomer could follow this README" not in result.stdout


def test_internal_error_prints_message_and_reports_not_run_steps(
    tmp_path, monkeypatch
) -> None:
    def fail_run(*args, **kwargs):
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
    assert "Verdict: Run did not complete. No verdict." in report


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
    assert container.events == ["create", "start", "mkdir", "copy", "shell"]
    assert container.removed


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

    assert result.exit_code == 2
    assert "Could not copy the repo into the container." in result.output
    assert "Docker details: 404 Not Found: Could not find the file /work" in result.output
    assert container.events == ["create", "start", "mkdir", "copy"]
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
    assert set(container.archived_files) == {"pkg", "requirements.txt"}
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
    assert set(container.archived_files) == {".gitignore", "keep.log", "visible.txt"}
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

    assert result.exit_code == 3
    assert "Docker is unavailable" in result.output


def test_run_shows_friendly_image_pull_failure(tmp_path, monkeypatch) -> None:
    container = FakeContainer([])
    client = FakeClient(container)

    def fail_pull(image: str) -> None:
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

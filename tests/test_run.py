import io
import tarfile
import threading
from types import SimpleNamespace
from typing import Iterator, Optional

import docker
import pytest
from typer.testing import CliRunner

from setup_doctor import runner
from setup_doctor.cli import app


class FakeContainer:
    def __init__(self, results: list[SimpleNamespace]) -> None:
        self.results = results
        self.commands: list[tuple[list[str], str]] = []
        self.archived_files: list[str] = []
        self.removed = False
        self.killed = False
        self.release_stream = threading.Event()
        self.active_result: Optional[SimpleNamespace] = None
        self.id = "fake-container"
        self.client = SimpleNamespace(api=FakeAPI(self))

    def start(self) -> None:
        pass

    def kill(self) -> None:
        self.killed = True
        self.release_stream.set()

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

    def exec_create(
        self,
        container_id: str,
        cmd: list[str],
        stdout: bool,
        stderr: bool,
        workdir: str,
    ) -> dict[str, str]:
        assert container_id == self.container.id
        assert stdout and stderr
        self.container.commands.append((cmd, workdir))
        self.container.active_result = self.container.results.pop(0)
        self.container.release_stream.clear()
        return {"Id": str(len(self.container.commands))}

    def exec_start(self, exec_id: str, stream: bool, tty: bool) -> Iterator[bytes]:
        assert stream and not tty
        result = self.container.active_result
        assert result is not None
        if result.block:
            self.container.release_stream.wait()
        if result.output:
            yield result.output

    def exec_inspect(self, exec_id: str) -> dict[str, int]:
        result = self.container.active_result
        assert result is not None
        return {"ExitCode": result.exit_code}


class FakeClient:
    def __init__(self, container: FakeContainer) -> None:
        self.container = container
        self.pulled_images: list[str] = []
        self.create_options: dict[str, object] = {}
        self.closed = False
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
    assert all(workdir == "/work" for _, workdir in container.commands)
    assert client.pulled_images == ["python:3.12-slim"]
    assert client.create_options["mem_limit"] == "1g"
    assert client.create_options["nano_cpus"] == 1_000_000_000
    assert client.create_options["privileged"] is False
    assert "volumes" not in client.create_options
    assert "environment" not in client.create_options
    assert container.removed
    assert client.closed


def test_run_stops_at_first_failing_command_and_limits_output(tmp_path, monkeypatch) -> None:
    output = "\n".join(f"output line {number}" for number in range(25)).encode()
    container = FakeContainer([_result(2, output), _result(0)])
    client = FakeClient(container)
    monkeypatch.setattr(runner, "_create_client", lambda: client)

    result = CliRunner().invoke(app, ["run", _readme(tmp_path), "--yes"])

    assert result.exit_code == 1
    assert "[FAIL] echo first" in result.stdout
    assert "Exit code: 2" in result.stdout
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
    assert "Exit code: 124" in result.stdout
    assert len(container.commands) == 1
    assert container.killed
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

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import pytest
from typer.testing import CliRunner

from setup_doctor import batch
from setup_doctor.cli import app
from setup_doctor.diagnose import diagnose
from setup_doctor.runner import RunResult, StepResult


def _repos_file(tmp_path: Path, *lines: str) -> Path:
    path = tmp_path / "repos.txt"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _mock_git_clone(monkeypatch, readme_for_url=None) -> list[str]:
    cloned: list[str] = []

    def clone(command, **_kwargs):
        _ = _kwargs
        assert command[:4] == ["git", "clone", "--depth", "1"]
        url = command[4]
        checkout = Path(command[5])
        checkout.mkdir(parents=True)
        cloned.append(url)
        if readme_for_url is not None:
            readme = readme_for_url(url)
            if readme is not None:
                (checkout / "README.md").write_text(readme, encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(batch.subprocess, "run", clone)
    return cloned


def _install_readme(command: str = "echo setup") -> str:
    return f"# Install\n\n```sh\n{command}\n```\n"


def _mock_successful_runner(
    monkeypatch,
    fail_first: bool = False,
    network_policies: Optional[list[str]] = None,
) -> list[str]:
    checked: list[str] = []

    def run_commands(commands, image, repo, step_results, **kwargs):
        _ = (commands, image)
        checked.append(repo)
        if network_policies is not None:
            network_policies.append(kwargs["network_policy"])
        for step in step_results:
            if step.status != "Not run":
                continue
            if fail_first and len(checked) == 1:
                step.status = "FAIL"
                step.exit_code = 1
                step.output_tail = (
                    "line 1\nline 2\nline 3\nline 4\n"
                    "API_TOKEN=secret-value\n/home/local-user/private/file\nline 7"
                )
                break
            step.status = "PASS"
            step.exit_code = 0
        return RunResult(steps=step_results, completed=True)

    monkeypatch.setattr(batch, "run_commands", run_commands)
    return checked


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/owner/repo.git",
        "git@github.com:owner/repo.git",
        "https://user:password@github.com/owner/repo.git",
        "https://github.com/owner/repo.git?token=secret",
    ],
)
def test_batch_rejects_non_https_and_credential_urls_before_cloning(
    tmp_path: Path, monkeypatch, url: str
) -> None:
    cloned = _mock_git_clone(monkeypatch, lambda _: _install_readme())
    result = CliRunner().invoke(
        app,
        ["batch", str(_repos_file(tmp_path, url)), "--yes-run-untrusted"],
    )

    assert result.exit_code != 0
    assert "Invalid repository URL on line 1" in result.output
    assert cloned == []


def test_batch_requires_explicit_untrusted_repository_acknowledgement(
    tmp_path: Path, monkeypatch
) -> None:
    cloned = _mock_git_clone(monkeypatch, lambda _: _install_readme())
    result = CliRunner().invoke(
        app,
        ["batch", str(_repos_file(tmp_path, "https://github.com/owner/repo.git"))],
    )

    assert result.exit_code != 0
    assert "--yes-run-untrusted" in result.output
    assert "Docker is not a perfect sandbox" not in result.output
    assert cloned == []


def test_batch_records_repositories_without_readme_as_skipped(
    tmp_path: Path, monkeypatch
) -> None:
    _mock_git_clone(monkeypatch)
    markdown = tmp_path / "results.md"
    json_report = tmp_path / "results.json"
    result = CliRunner().invoke(
        app,
        [
            "batch",
            str(_repos_file(tmp_path, "https://github.com/owner/empty.git")),
            "--yes-run-untrusted",
            "--output",
            str(markdown),
            "--json",
            str(json_report),
        ],
    )
    payload = json.loads(json_report.read_text(encoding="utf-8"))
    row = payload["results"][0]

    assert result.exit_code == 0
    assert row["verdict"] == "Skipped: no README found"
    assert "No README.md" in row["skip_reason"]
    assert "Skipped: no README found" in markdown.read_text(encoding="utf-8")
    assert "Docker is not a perfect sandbox" in result.output


def test_batch_records_readmes_without_setup_commands_as_skipped(
    tmp_path: Path, monkeypatch
) -> None:
    _mock_git_clone(
        monkeypatch,
        lambda _: "# Project\n\nNo installation instructions here.\n",
    )
    json_report = tmp_path / "results.json"
    result = CliRunner().invoke(
        app,
        [
            "batch",
            str(_repos_file(tmp_path, "https://github.com/owner/no-setup.git")),
            "--yes-run-untrusted",
            "--output",
            str(tmp_path / "results.md"),
            "--json",
            str(json_report),
        ],
    )
    payload = json.loads(json_report.read_text(encoding="utf-8"))

    assert result.exit_code == 0
    assert payload["results"][0]["verdict"] == "Skipped: no setup commands found"
    assert payload["summary"]["repos_with_no_commands"] == 1


def test_batch_continues_after_failure_and_redacts_unknown_error_output(
    tmp_path: Path, monkeypatch
) -> None:
    urls = [
        "https://github.com/owner/first.git",
        "https://github.com/owner/second.git",
    ]
    cloned = _mock_git_clone(monkeypatch, lambda _: _install_readme())
    checked = _mock_successful_runner(monkeypatch, fail_first=True)
    json_report = tmp_path / "results.json"
    result = CliRunner().invoke(
        app,
        [
            "batch",
            str(_repos_file(tmp_path, *urls)),
            "--yes-run-untrusted",
            "--output",
            str(tmp_path / "results.md"),
            "--json",
            str(json_report),
        ],
    )
    payload = json.loads(json_report.read_text(encoding="utf-8"))

    assert result.exit_code == 0
    assert cloned == urls
    assert len(checked) == 2
    assert [row["verdict"] for row in payload["results"]] == [
        "README breaks at step 1",
        "README steps passed",
    ]
    unknown = payload["summary"]["no_known_fix_errors"][0]
    assert unknown["output_tail"].startswith("line 3")
    assert "line 1" not in unknown["output_tail"]
    assert "secret-value" not in unknown["output_tail"]
    assert "/home/local-user" not in unknown["output_tail"]
    assert "<local-path>" in unknown["output_tail"]


def test_batch_network_policy_is_reported_and_passed_to_runner(
    tmp_path: Path, monkeypatch
) -> None:
    _mock_git_clone(monkeypatch, lambda _: _install_readme())
    network_policies: list[str] = []
    _mock_successful_runner(monkeypatch, network_policies=network_policies)
    markdown = tmp_path / "results.md"
    json_report = tmp_path / "results.json"

    result = CliRunner().invoke(
        app,
        [
            "batch",
            str(_repos_file(tmp_path, "https://github.com/owner/repo.git")),
            "--yes-run-untrusted",
            "--network",
            "off",
            "--output",
            str(markdown),
            "--json",
            str(json_report),
        ],
    )
    payload = json.loads(json_report.read_text(encoding="utf-8"))

    assert result.exit_code == 0
    assert payload["network_policy"] == "off"
    assert payload["results"][0]["network_policy"] == "off"
    assert network_policies == ["off"]
    assert "Network policy: off" in markdown.read_text(encoding="utf-8")


def test_batch_ctrl_c_writes_partial_results_and_stops(
    tmp_path: Path, monkeypatch
) -> None:
    urls = [
        "https://github.com/owner/first.git",
        "https://github.com/owner/second.git",
        "https://github.com/owner/third.git",
    ]
    clone_count = 0

    def clone(command, **_kwargs):
        nonlocal clone_count
        clone_count += 1
        _ = _kwargs
        if clone_count == 2:
            raise KeyboardInterrupt
        checkout = Path(command[-1])
        checkout.mkdir(parents=True)
        (checkout / "README.md").write_text(_install_readme(), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(batch.subprocess, "run", clone)
    _mock_successful_runner(monkeypatch)
    json_report = tmp_path / "results.json"
    markdown = tmp_path / "results.md"
    result = CliRunner().invoke(
        app,
        [
            "batch",
            str(_repos_file(tmp_path, *urls)),
            "--yes-run-untrusted",
            "--output",
            str(markdown),
            "--json",
            str(json_report),
        ],
    )
    payload = json.loads(json_report.read_text(encoding="utf-8"))

    assert result.exit_code == 130
    assert len(payload["results"]) == 2
    assert payload["results"][0]["verdict"] == "README steps passed"
    assert payload["results"][1]["verdict"] == "tool error"
    assert "Interrupted by user" in payload["results"][1]["tool_error"]
    assert "Batch interrupted" in result.output
    assert markdown.is_file()


def test_markdown_batch_table_contains_requested_columns_and_summary() -> None:
    row = batch.BatchRepoResult(
        repo="https://github.com/owner/repo.git",
        detected_image="python:3.12-slim",
        commands_found=2,
        passed=1,
        failed=1,
        skipped=0,
        environment=0,
        verdict="README breaks at step 2",
        first_failing_step="2. pip install bad",
        diagnosis_title="No known fix yet",
        total_duration=12.5,
    )
    payload = batch.build_batch_payload(
        [row],
        [
            {
                "repo": row.repo,
                "step": "2",
                "command": "pip install bad",
                "output_tail": "unknown failure",
            }
        ],
    )
    markdown = batch.render_markdown(payload)

    assert "| Repo | Network policy | Detected image | Commands found |" in markdown
    assert "| 2. pip install bad | No known fix yet | - | 12.50 |" in markdown
    assert "Broke at a README step: 1" in markdown
    assert "unknown failure" in markdown


def test_batch_reports_diagnosis_confidence() -> None:
    step = StepResult(
        command="python -c 'import django'",
        status="FAIL",
        diagnosis=diagnose(
            "python -c 'import django'",
            1,
            "ModuleNotFoundError: No module named 'django'",
        ),
    )

    assert batch._first_failure_confidence([step]) == "confirmed"

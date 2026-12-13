import json

from typer.testing import CliRunner

from setup_doctor import cli, runner
from setup_doctor.components import attribute_commands, detect_components
from setup_doctor.cli import app


def _monorepo(tmp_path) -> None:
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "pyproject.toml").write_text(
        '[project]\nname = "backend"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    (backend / "requirements.txt").write_text("Django>=5\n", encoding="utf-8")
    (backend / "manage.py").write_text("", encoding="utf-8")

    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "package.json").write_text(
        json.dumps(
            {
                "name": "frontend",
                "dependencies": {"react": "^19.0.0"},
                "engines": {"node": ">=20"},
            }
        ),
        encoding="utf-8",
    )
    (frontend / "src").mkdir()


def test_detects_django_and_react_components_and_ignores_build_directories(
    tmp_path,
) -> None:
    _monorepo(tmp_path)
    for ignored in (".venv", "node_modules", "vendor", "dist", "build"):
        nested = tmp_path / ignored / "fake"
        nested.mkdir(parents=True)
        (nested / "package.json").write_text("{}", encoding="utf-8")

    components = detect_components(tmp_path)

    assert [(item.path, item.type) for item in components] == [
        ("backend", "Python"),
        ("frontend", "Node"),
    ]
    assert components[0].manifests == ("pyproject.toml", "requirements.txt")


def test_component_detection_stops_at_three_levels(tmp_path) -> None:
    level_three = tmp_path / "one" / "two" / "three"
    level_three.mkdir(parents=True)
    (level_three / "go.mod").write_text("module example\n", encoding="utf-8")
    level_four = level_three / "four"
    level_four.mkdir()
    (level_four / "Cargo.toml").write_text("[package]\n", encoding="utf-8")

    components = detect_components(tmp_path)

    assert [(item.path, item.type) for item in components] == [
        ("one/two/three", "Go")
    ]


def test_maps_readme_cd_steps_and_runtime_install_commands(tmp_path) -> None:
    _monorepo(tmp_path)
    components = detect_components(tmp_path)
    commands = [
        "cd backend",
        "pip install -r requirements.txt",
        "cd ../frontend",
        "npm install",
    ]

    attributions = attribute_commands(commands, components)

    assert [item.component.path for item in attributions] == [
        "backend",
        "backend",
        "frontend",
        "frontend",
    ]
    assert [item.working_directory for item in attributions] == [
        ".",
        "backend",
        "backend",
        "frontend",
    ]
    compound = attribute_commands(
        ["cd frontend && npm install"],
        components,
    )
    assert compound[0].component is not None
    assert compound[0].component.path == "frontend"


def test_per_component_runs_django_and_react_in_separate_images(
    tmp_path,
    monkeypatch,
) -> None:
    _monorepo(tmp_path)
    readme = tmp_path / "README.md"
    readme.write_text(
        "# Installation\n\n"
        "```sh\n"
        "cd backend\n"
        "pip install -r requirements.txt\n"
        "cd ../frontend\n"
        "npm install\n"
        "```\n",
        encoding="utf-8",
    )
    calls: list[dict[str, object]] = []

    def fake_run_commands(commands: list[str], **kwargs: object) -> runner.RunResult:
        _ = commands
        selected_steps = kwargs["step_results"]
        calls.append(
            {
                "commands": commands,
                "selected_commands": [
                    step.command for step in selected_steps if step.status == "Not run"
                ],
                **kwargs,
            }
        )
        for step in selected_steps:
            if step.status == "Not run":
                step.status = "PASS"
                step.exit_code = 0
        return runner.RunResult(steps=selected_steps, completed=True)

    monkeypatch.setattr(cli, "run_commands", fake_run_commands)
    report_path = tmp_path / "per-component.md"
    result = CliRunner().invoke(
        app,
        [
            "run",
            str(readme),
            "--repo",
            str(tmp_path),
            "--per-component",
            "--yes",
            "--format",
            "json",
            "--report",
            str(report_path),
        ],
    )
    payload = json.loads(result.stdout)

    assert result.exit_code == 0
    assert [item["image"] for item in calls] == [
        "python:3.11-slim",
        "node:20-slim",
    ]
    assert calls[0]["selected_commands"] == [
        "cd backend",
        "pip install -r requirements.txt",
    ]
    assert calls[1]["selected_commands"] == ["cd ../frontend", "npm install"]
    assert all(
        call["commands"]
        == [
            "cd backend",
            "pip install -r requirements.txt",
            "cd ../frontend",
            "npm install",
        ]
        for call in calls
    )
    assert all(item["component_mode"] is True for item in calls)
    assert payload["verdict"] == "2 of 2 components passed"
    assert [item["path"] for item in payload["component_results"]] == [
        "backend",
        "frontend",
    ]
    report = report_path.read_text(encoding="utf-8")
    assert "python:3.11-slim" in report
    assert "node:20-slim" in report
    assert "2 of 2 components passed" in report
    assert "Detected components:" in result.stderr


def test_default_mode_keeps_one_root_container(tmp_path, monkeypatch) -> None:
    _monorepo(tmp_path)
    readme = tmp_path / "README.md"
    readme.write_text(
        "# Installation\n\n```sh\ncd backend\npip install -r requirements.txt\n```\n",
        encoding="utf-8",
    )
    calls: list[dict[str, object]] = []

    def fake_run_commands(commands: list[str], **kwargs: object) -> runner.RunResult:
        _ = commands
        calls.append({"commands": commands, **kwargs})
        selected_steps = kwargs["step_results"]
        for step in selected_steps:
            if step.status == "Not run":
                step.status = "PASS"
                step.exit_code = 0
        return runner.RunResult(steps=selected_steps, completed=True)

    monkeypatch.setattr(cli, "run_commands", fake_run_commands)
    result = CliRunner().invoke(
        app,
        ["run", str(readme), "--repo", str(tmp_path), "--yes"],
    )

    assert result.exit_code == 0
    assert len(calls) == 1
    assert calls[0]["image"] == "python:3.12-slim"
    assert calls[0].get("component_mode", False) is False


def test_uncovered_component_adds_readme_suggestion(tmp_path, monkeypatch) -> None:
    _monorepo(tmp_path)
    readme = tmp_path / "README.md"
    readme.write_text(
        "# Installation\n\n```sh\ncd backend\npip install -r requirements.txt\n```\n",
        encoding="utf-8",
    )

    def fake_run_commands(commands: list[str], **kwargs: object) -> runner.RunResult:
        _ = commands
        selected_steps = kwargs["step_results"]
        for step in selected_steps:
            if step.status == "Not run":
                step.status = "PASS"
                step.exit_code = 0
        return runner.RunResult(steps=selected_steps, completed=True)

    monkeypatch.setattr(cli, "run_commands", fake_run_commands)
    result = CliRunner().invoke(
        app,
        [
            "run",
            str(readme),
            "--repo",
            str(tmp_path),
            "--per-component",
            "--yes",
            "--format",
            "json",
        ],
    )
    payload = json.loads(result.stdout)

    assert result.exit_code == 2
    assert (
        "Component frontend (Node) has no setup steps in the README"
        in payload["what_to_fix_in_readme"]
    )
    frontend = next(
        item for item in payload["component_results"] if item["path"] == "frontend"
    )
    assert frontend["verdict"] == "No README setup steps"

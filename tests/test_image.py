import json

from setup_doctor.image import (
    choose_image,
    needs_node_prerequisite,
    node_engine_requirement,
)


def test_uses_python_version_file_before_other_metadata(tmp_path) -> None:
    (tmp_path / ".python-version").write_text("3.11.8\n", encoding="utf-8")
    (tmp_path / "runtime.txt").write_text("python-3.10.4\n", encoding="utf-8")

    image, reason = choose_image(tmp_path)

    assert image == "python:3.11-slim"
    assert ".python-version" in reason


def test_uses_runtime_txt_python_version(tmp_path) -> None:
    (tmp_path / "runtime.txt").write_text("python-3.10.12\n", encoding="utf-8")

    image, reason = choose_image(tmp_path)

    assert image == "python:3.10-slim"
    assert "runtime.txt" in reason


def test_uses_pyproject_requires_python(tmp_path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "sample"\nrequires-python = ">=3.9,<4"\n',
        encoding="utf-8",
    )

    image, reason = choose_image(tmp_path)

    assert image == "python:3.9-slim"
    assert "requires-python" in reason


def test_uses_pipfile_python_version(tmp_path) -> None:
    (tmp_path / "Pipfile").write_text(
        '[requires]\npython_version = "3.8"\n',
        encoding="utf-8",
    )

    image, reason = choose_image(tmp_path)

    assert image == "python:3.8-slim"
    assert "Pipfile" in reason


def test_uses_package_json_node_engine_without_python_files(tmp_path) -> None:
    package_json = tmp_path / "package.json"
    package_json.write_text(
        json.dumps({"engines": {"node": ">=20.8 <22"}}),
        encoding="utf-8",
    )

    image, reason = choose_image(tmp_path)

    assert image == "node:20-slim"
    assert "engines.node" in reason


def test_python_files_prevent_node_image_selection(tmp_path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"engines": {"node": ">=20"}}),
        encoding="utf-8",
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("", encoding="utf-8")

    image, reason = choose_image(tmp_path)

    assert image == "python:3.12-slim"
    assert "default image" in reason


def test_mixed_project_needs_node_prerequisite_when_python_image_selected(
    tmp_path,
) -> None:
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "manage.py").write_text("", encoding="utf-8")

    image, _ = choose_image(tmp_path)

    assert image == "python:3.12-slim"
    assert needs_node_prerequisite(tmp_path, image)


def test_node_prerequisite_is_only_needed_when_image_lacks_node(tmp_path) -> None:
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")

    assert not needs_node_prerequisite(tmp_path, "node:20-slim")
    assert needs_node_prerequisite(tmp_path, "python:3.12-slim")


def test_node_prerequisite_detects_nested_package_json_and_readme_commands(
    tmp_path,
) -> None:
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "package.json").write_text("{}", encoding="utf-8")

    assert needs_node_prerequisite(tmp_path, "python:3.12-slim")
    assert needs_node_prerequisite(
        tmp_path,
        "python:3.12-slim",
        commands=["npm install"],
    )
    assert needs_node_prerequisite(
        tmp_path / "empty-project",
        "python:3.12-slim",
        commands=["pnpm install"],
    )


def test_node_package_detection_ignores_node_modules(tmp_path) -> None:
    (tmp_path / "node_modules" / "dependency").mkdir(parents=True)
    (tmp_path / "node_modules" / "dependency" / "package.json").write_text(
        "{}",
        encoding="utf-8",
    )

    assert not needs_node_prerequisite(tmp_path, "python:3.12-slim")


def test_node_package_detection_checks_two_subfolder_levels(tmp_path) -> None:
    package_directory = tmp_path / "web" / "client"
    package_directory.mkdir(parents=True)
    (package_directory / "package.json").write_text("{}", encoding="utf-8")

    assert needs_node_prerequisite(tmp_path, "python:3.12-slim")


def test_reads_node_engine_requirement(tmp_path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"engines": {"node": ">=20"}}),
        encoding="utf-8",
    )

    assert node_engine_requirement(tmp_path) == ">=20"


def test_uses_default_python_image_without_runtime_metadata(tmp_path) -> None:
    image, reason = choose_image(tmp_path)

    assert image == "python:3.12-slim"
    assert "default image" in reason

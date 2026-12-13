"""Choose a container image from local project metadata."""

import json
import os
import re
from pathlib import Path
from typing import Optional


_DEFAULT_IMAGE = "python:3.12-slim"
_PYTHON_VERSION = re.compile(r"(?<!\d)(\d+)\.(\d+)")
_SKIP_DIRECTORIES = {".git", ".venv", "venv", "node_modules", "__pycache__", ".tox"}


def choose_image(project_root: Path) -> tuple[str, str]:
    """Return a suitable image and the metadata that informed the choice."""
    for filename, source in (
        (".python-version", "the .python-version file"),
        ("runtime.txt", "runtime.txt"),
    ):
        path = project_root / filename
        if path.is_file():
            version = _python_version_in(path.read_text(encoding="utf-8"))
            if version is not None:
                return f"python:{version}-slim", f"selected from {source}."

    pyproject = project_root / "pyproject.toml"
    if pyproject.is_file():
        requirement = _field_in_section(
            pyproject.read_text(encoding="utf-8"),
            section="project",
            field="requires-python",
        )
        version = _python_version_in(requirement or "")
        if version is not None:
            return f"python:{version}-slim", "selected from pyproject.toml requires-python."

    pipfile = project_root / "Pipfile"
    if pipfile.is_file():
        version_value = _field_in_section(
            pipfile.read_text(encoding="utf-8"),
            section="requires",
            field="python_version",
        )
        version = _python_version_in(version_value or "")
        if version is not None:
            return f"python:{version}-slim", "selected from Pipfile [requires]."

    package_json = project_root / "package.json"
    if package_json.is_file() and not _has_python_files(project_root):
        try:
            package_data = json.loads(package_json.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return _DEFAULT_IMAGE, (
                "package.json is invalid JSON and no Python version was found; "
                "using the default image."
            )
        if not isinstance(package_data, dict):
            return _DEFAULT_IMAGE, (
                "package.json has an invalid structure; using the default image."
            )
        engines = package_data.get("engines", {})
        node_engine = engines.get("node") if isinstance(engines, dict) else None
        if isinstance(node_engine, str):
            match = re.search(r"\d+", node_engine)
            if match is not None:
                return (
                    f"node:{match.group()}-slim",
                    f"selected from package.json engines.node ({node_engine}).",
                )
        return _DEFAULT_IMAGE, (
            "package.json has no usable engines.node version; using the default image."
        )

    return _DEFAULT_IMAGE, "no supported runtime version was found; using the default image."


def needs_node_prerequisite(
    project_root: Path,
    image: str,
    commands: Optional[list[str]] = None,
) -> bool:
    """Return whether README commands need Node in an image that lacks it."""
    has_readme_node_command = any(
        re.match(r"^\s*(?:npm|npx|yarn|pnpm)(?:\s|$)", command, re.IGNORECASE)
        is not None
        for command in commands or []
    )
    return (
        "node" not in image.casefold()
        and (_has_node_package_json(project_root) or has_readme_node_command)
    )


def node_engine_requirement(project_root: Path) -> Optional[str]:
    """Read package.json engines.node when it is a usable string."""
    package_json = project_root / "package.json"
    if not package_json.is_file():
        return None
    try:
        package_data = json.loads(package_json.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(package_data, dict):
        return None
    engines = package_data.get("engines")
    if not isinstance(engines, dict):
        return None
    node_engine = engines.get("node")
    return node_engine if isinstance(node_engine, str) else None


def _python_version_in(value: str) -> Optional[str]:
    match = _PYTHON_VERSION.search(value)
    if match is None:
        return None
    return f"{match.group(1)}.{match.group(2)}"


def _field_in_section(text: str, section: str, field: str) -> Optional[str]:
    active_section = False
    field_pattern = re.compile(
        rf"^\s*{re.escape(field)}\s*=\s*['\"]([^'\"]+)['\"]"
    )
    for raw_line in text.splitlines():
        line = raw_line.split("#", maxsplit=1)[0].strip()
        if line.startswith("[") and line.endswith("]"):
            active_section = line.strip("[]").strip() == section
            continue
        if active_section:
            match = field_pattern.match(line)
            if match is not None:
                return match.group(1)
    return None


def _has_python_files(project_root: Path) -> bool:
    for root, directories, filenames in os.walk(project_root):
        _ = root
        directories[:] = [
            name for name in directories if name not in _SKIP_DIRECTORIES
        ]
        if any(filename.endswith(".py") for filename in filenames):
            return True
    return False


def _has_node_package_json(project_root: Path) -> bool:
    for root, directories, filenames in os.walk(project_root):
        relative = Path(root).relative_to(project_root)
        depth = len(relative.parts)
        directories[:] = [
            name
            for name in directories
            if name.casefold() != "node_modules" and name not in _SKIP_DIRECTORIES
        ]
        if depth <= 2 and "package.json" in filenames:
            return True
        if depth >= 2:
            directories.clear()
    return False

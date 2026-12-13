"""Discover local sub-projects and associate README commands with them."""

import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Optional


_MANIFEST_TYPES = {
    "pyproject.toml": "Python",
    "requirements.txt": "Python",
    "setup.py": "Python",
    "package.json": "Node",
    "go.mod": "Go",
    "cargo.toml": "Rust",
    "pom.xml": "Java",
    "build.gradle": "Java",
    "composer.json": "PHP",
}
_IGNORED_DIRECTORIES = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "vendor",
    "dist",
    "build",
    "__pycache__",
}
_CD_PREFIX = re.compile(r"^\s*cd(?:\s+|$)")


@dataclass(frozen=True)
class Component:
    """A project directory and the runtime inferred from its manifests."""

    path: str
    type: str
    manifests: tuple[str, ...]


@dataclass(frozen=True)
class CommandAttribution:
    """Component and repository-relative working directory for a README step."""

    component: Optional[Component]
    working_directory: str


def detect_components(project_root: Path) -> list[Component]:
    """Find manifest-bearing project directories through three nested levels."""
    manifests_by_directory: dict[str, list[str]] = {}
    for root, directories, filenames in os.walk(project_root):
        relative = Path(root).relative_to(project_root)
        depth = len(relative.parts)
        directories[:] = sorted(
            directory
            for directory in directories
            if directory.casefold() not in _IGNORED_DIRECTORIES
            and depth < 3
        )
        if depth > 3:
            directories.clear()
            continue
        matching = sorted(
            filename
            for filename in filenames
            if filename.casefold() in _MANIFEST_TYPES
            and not (Path(root) / filename).is_symlink()
        )
        if matching:
            path = relative.as_posix() if relative.parts else "."
            manifests_by_directory[path] = matching

    components = []
    for path, manifests in sorted(manifests_by_directory.items()):
        types = {_MANIFEST_TYPES[name.casefold()] for name in manifests}
        component_type = next(
            (
                preferred
                for preferred in ("Python", "Node", "Go", "Rust", "Java", "PHP")
                if preferred in types
            ),
            "Unknown",
        )
        components.append(Component(path, component_type, tuple(manifests)))
    return components


def _component_for_path(
    path: str,
    components: list[Component],
    component_type: Optional[str] = None,
) -> Optional[Component]:
    normalized = PurePosixPath(path).as_posix()
    if normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized or "."
    matches = [
        component
        for component in components
        if (component_type is None or component.type == component_type)
        and (
            component.path == "."
            or normalized == component.path
            or normalized.startswith(component.path + "/")
        )
    ]
    return max(matches, key=lambda item: len(item.path), default=None)


def _simple_cd_target(command: str) -> Optional[str]:
    if not _CD_PREFIX.match(command):
        return None
    try:
        parts = shlex.split(command)
    except ValueError:
        return None
    if len(parts) != 2 or parts[0] != "cd":
        return None
    return parts[1]


def _compound_cd(command: str) -> Optional[tuple[str, str]]:
    match = re.match(r"^\s*cd\s+(.+?)\s*(?:&&|;)\s*(.+)$", command)
    if match is None:
        return None
    try:
        target_parts = shlex.split(match.group(1))
    except ValueError:
        return None
    if len(target_parts) != 1:
        return None
    return target_parts[0], match.group(2).strip()


def _resolve_directory(current: str, target: str) -> Optional[str]:
    if target.startswith(("/", "~")) or re.search(r"[;&|`$]", target):
        return None
    resolved = os.path.normpath(os.path.join(current, target)).replace(os.sep, "/")
    if resolved == ".." or resolved.startswith("../"):
        return None
    return resolved or "."


def _component_for_install_command(
    command: str,
    current: str,
    components: list[Component],
) -> Optional[Component]:
    try:
        parts = shlex.split(command)
    except ValueError:
        return None
    if not parts:
        return None

    executable = Path(parts[0]).name.casefold()
    runtime_type: Optional[str] = None
    manifest_path: Optional[str] = None
    if executable in {"npm", "npx", "yarn", "pnpm"}:
        runtime_type = "Node"
        for index, value in enumerate(parts[:-1]):
            if value in {"--prefix", "-C", "--cwd"}:
                target = _resolve_directory(current, parts[index + 1])
                if target is not None:
                    return _component_for_path(target, components, "Node")
    elif executable in {"pip", "pip3", "python", "python3"}:
        if executable in {"python", "python3"} and not any(
            value == "install" for value in parts
        ):
            return _component_for_path(current, components)
        runtime_type = "Python"
        for index, value in enumerate(parts[:-1]):
            if value in {"-r", "--requirement"}:
                manifest_path = _resolve_directory(current, parts[index + 1])
                break
    elif executable in {"go", "cargo", "mvn", "gradle", "composer"}:
        runtime_type = {
            "go": "Go",
            "cargo": "Rust",
            "mvn": "Java",
            "gradle": "Java",
            "composer": "PHP",
        }[executable]

    if manifest_path is not None:
        return _component_for_path(manifest_path, components, runtime_type)
    if runtime_type is None:
        return _component_for_path(current, components)

    current_component = _component_for_path(current, components, runtime_type)
    if current_component is not None:
        return current_component
    candidates = [item for item in components if item.type == runtime_type]
    return candidates[0] if len(candidates) == 1 else None


def attribute_commands(
    commands: list[str],
    components: list[Component],
) -> list[CommandAttribution]:
    """Attribute setup commands and `cd` steps using the README's directory flow."""
    current = "."
    attributed: list[CommandAttribution] = []
    for command in commands:
        compound_cd = _compound_cd(command)
        if compound_cd is not None:
            target, following_command = compound_cd
            resolved = _resolve_directory(current, target)
            if resolved is not None:
                working_directory = current
                current = resolved
                component = _component_for_install_command(
                    following_command,
                    current,
                    components,
                )
                attributed.append(
                    CommandAttribution(
                        component or _component_for_path(current, components),
                        working_directory,
                    )
                )
                continue
        target = _simple_cd_target(command)
        if target is not None:
            resolved = _resolve_directory(current, target)
            if resolved is not None:
                working_directory = current
                current = resolved
                attributed.append(
                    CommandAttribution(
                        _component_for_path(current, components),
                        working_directory,
                    )
                )
                continue
        component = _component_for_install_command(command, current, components)
        working_directory = current
        if (
            component is not None
            and _component_for_path(current, components) is None
            and component.type in {"Node", "Python"}
            and not re.search(r"(?:-r|--requirement|--prefix|--cwd)\s", command)
        ):
            working_directory = component.path
        attributed.append(CommandAttribution(component, working_directory))
    return attributed

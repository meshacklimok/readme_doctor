"""Rule-based diagnoses for common Python setup failures."""

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional, Pattern


DiagnosisConfidence = Literal["confirmed", "likely", "hypothesis"]


@dataclass(frozen=True)
class Diagnosis:
    """A plain-English explanation and a suggested next step."""

    title: str
    explanation: str
    fix: str
    confidence: DiagnosisConfidence
    readme_suggestion: Optional[str] = None


@dataclass(frozen=True)
class _Rule:
    pattern: Pattern[str]
    title: str
    explanation: str
    fix: str
    confidence: DiagnosisConfidence
    exit_codes: tuple[int, ...] = ()


_RULES = [
    _Rule(
        re.compile(r".*"),
        "Command timed out",
        "The command did not finish within the five-minute per-command limit.",
        "Check whether the command is waiting on input or taking too long, then retry.",
        confidence="likely",
        exit_codes=(124,),
    ),
    _Rule(
        re.compile(r"\bpg_config\b.*\bnot found\b", re.IGNORECASE),
        "PostgreSQL development files are missing",
        "This package needs PostgreSQL client headers to build its Python bindings.",
        "Install the PostgreSQL development package: apt-get install libpq-dev",
        confidence="confirmed",
    ),
    _Rule(
        re.compile(
            r"(?:Python\.h.*(?:not found|no such file)|"
            r"(?:gcc|cc):\s*(?:command not found|not found)|"
            r"error: command ['\"](?:gcc|cc)['\"] failed.*No such file)",
            re.IGNORECASE,
        ),
        "Python build tools are missing",
        "A native extension needs the Python headers and a C compiler to build.",
        "Install the build tools and Python headers: "
        "apt-get install build-essential python3-dev",
        confidence="confirmed",
    ),
    _Rule(
        re.compile(r"\bpip(?:3)?\s*:\s*(?:command )?not found\b", re.IGNORECASE),
        "pip is not installed",
        "The container does not have the pip command available.",
        "Install pip for the active Python: python -m ensurepip --upgrade",
        confidence="confirmed",
    ),
    _Rule(
        re.compile(
            r"\bpython(?:3(?:\.\d+)?)?\s*:\s*(?:command )?not found\b",
            re.IGNORECASE,
        ),
        "Python is not installed",
        "The container does not have the Python command available.",
        "Use an image that includes Python 3, such as python:3.12-slim.",
        confidence="confirmed",
    ),
    _Rule(
        re.compile(r"\bgit\s*:\s*(?:command )?not found\b", re.IGNORECASE),
        "Git is not installed",
        "The setup command needs Git, but it is not available in the container.",
        "Install Git in the container: apt-get update && apt-get install -y git",
        confidence="confirmed",
    ),
    _Rule(
        re.compile(
            r"(?:requires a different Python|requires Python\s*['\"]?[><=!\d.]+|"
            r"Python version .* is not supported|Python \d+(?:\.\d+)+ or newer is required)",
            re.IGNORECASE,
        ),
        "Python version is too old",
        "The package's supported Python versions do not include this container's Python.",
        "Use a Python image with a version supported by the package.",
        confidence="confirmed",
    ),
    _Rule(
        re.compile(
            r"(?:Could not find a version that satisfies the requirement|"
            r"No matching distribution found)",
            re.IGNORECASE,
        ),
        "No compatible package version was found",
        "pip could not find a release matching the requested package and environment.",
        "Check the package name and version, and confirm the Python version is supported.",
        confidence="likely",
    ),
    _Rule(
        re.compile(
            r"(?:could not connect to server|connection to server .* failed|"
            r"failed to connect to (?:the )?database|database connection failed|"
            r"database .* does not exist|can't connect to .* server|"
            r"unable to connect to (?:the )?database|connection refused)",
            re.IGNORECASE,
        ),
        "Database connection failed",
        "The application could not reach its database or the configured database is unavailable.",
        "Start the database service and verify the application's database connection settings.",
        confidence="likely",
    ),
    _Rule(
        re.compile(r"\bPermission denied\b", re.IGNORECASE),
        "Permission denied",
        "The command cannot read or write one of the files or directories it needs.",
        "Use a writable location or adjust access to the affected path.",
        confidence="confirmed",
    ),
    _Rule(
        re.compile(r"externally-managed-environment", re.IGNORECASE),
        "Python environment is externally managed",
        "The system Python environment blocks direct package installation.",
        "Create and use a virtual environment: python -m venv .venv",
        confidence="confirmed",
    ),
]

_MISSING_PYTHON_MODULE = re.compile(
    r"No module named ['\"]?([A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
_IMPORT_TO_DISTRIBUTION: dict[str, str] = {
    "rest_framework": "djangorestframework",
    "yaml": "PyYAML",
    "pil": "Pillow",
    "cv2": "opencv-python",
    "bs4": "beautifulsoup4",
    "sklearn": "scikit-learn",
    "dotenv": "python-dotenv",
    "jwt": "PyJWT",
    "mysqldb": "mysqlclient",
    "psycopg2": "psycopg2-binary",
    "corsheaders": "django-cors-headers",
    "crispy_forms": "django-crispy-forms",
    "django_filters": "django-filter",
    "storages": "django-storages",
    "decouple": "python-decouple",
    "environ": "django-environ",
    "magic": "python-magic",
    "dateutil": "python-dateutil",
    "attr": "attrs",
    "google.protobuf": "protobuf",
    "openssl": "pyOpenSSL",
    "crypto": "pycryptodome",
    "serial": "pyserial",
    "usb": "pyusb",
    "skimage": "scikit-image",
    "socks": "PySocks",
    "django": "Django",
    "flask": "Flask",
    "numpy": "numpy",
    "pandas": "pandas",
    "pytest": "pytest",
    "requests": "requests",
    "sqlalchemy": "SQLAlchemy",
}
_REQUIREMENTS_SKIP_DIRECTORIES = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
}
_ENVIRONMENT_VARIABLE_NAME = r"([A-Z][A-Z0-9_]{2,})"
_KEY_ERROR_VARIABLE_NAME = r"([A-Z][A-Z0-9_]*)"
_ENVIRONMENT_VARIABLE_PATTERNS = (
    re.compile(
        rf"\b{_ENVIRONMENT_VARIABLE_NAME}\s+"
        r"(?i:must be set|is not set|is required|is missing)\b"
    ),
    re.compile(
        rf"(?i:\benvironment variable)\s*[:=]?\s*"
        rf"{_ENVIRONMENT_VARIABLE_NAME}\b"
    ),
    re.compile(
        rf"\b{_ENVIRONMENT_VARIABLE_NAME}\s+(?i:environment variable)\b"
    ),
    re.compile(
        rf"(?i:\bKeyError):\s*['\"]{_KEY_ERROR_VARIABLE_NAME}['\"]"
    ),
)
_MISSING_ENVIRONMENT_CONTEXT = re.compile(
    r"(?:environment variable|KeyError|must be set|is not set|is required|is missing|"
    r"must not be empty|not configured|ImproperlyConfigured)",
    re.IGNORECASE,
)
_MISSING_TOOL_CONTEXT = re.compile(
    r"(?:command\s+not found|not found|no such file(?: or directory)?|"
    r"executable file not found|could not be found)",
    re.IGNORECASE,
)
_MISSING_TOOL_NAMES = {
    "npm": "Node.js",
    "node": "Node.js",
    "npx": "Node.js",
    "yarn": "Node.js",
    "pnpm": "Node.js",
    "go": "Go",
    "cargo": "Rust",
    "rustc": "Rust",
    "java": "Java",
    "javac": "Java",
    "mvn": "Maven",
    "gradle": "Gradle",
    "php": "PHP",
    "composer": "Composer",
    "ruby": "Ruby",
    "gem": "RubyGems",
    "bundle": "Ruby",
    "dotnet": ".NET",
    "swift": "Swift",
    "mix": "Elixir",
}


def missing_environment_variable(output: str) -> Optional[str]:
    """Extract a valid uppercase environment variable name from an error."""
    for pattern in _ENVIRONMENT_VARIABLE_PATTERNS:
        match = pattern.search(output)
        if match is not None:
            return match.group(1)
    return None


def _distribution_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).casefold()


def _distribution_for_import(import_name: str) -> tuple[str, Optional[str]]:
    first_segment = import_name.split(".", maxsplit=1)[0]
    normalized_import = import_name.casefold().replace("_", "-")
    mappings = sorted(
        _IMPORT_TO_DISTRIBUTION.items(),
        key=lambda item: len(item[0]),
        reverse=True,
    )
    for mapped_import, distribution in mappings:
        normalized_mapping = mapped_import.casefold().replace("_", "-")
        if (
            normalized_import == normalized_mapping
            or normalized_import.startswith(normalized_mapping + ".")
        ):
            return first_segment, distribution
    return first_segment, None


def _requirement_name(line: str) -> Optional[str]:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    egg = re.search(r"#egg=([A-Za-z0-9._-]+)", line, re.IGNORECASE)
    if egg is not None:
        return egg.group(1)
    line = re.split(r"\s+#", line, maxsplit=1)[0].strip()
    if line.startswith("-e "):
        line = line[3:].strip()
    elif line.startswith("-"):
        return None
    if line.startswith(("git+", "http://", "https://")):
        return None
    match = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)", line)
    return match.group(1) if match is not None else None


def _requirement_file_names(project_root: Path) -> dict[str, set[str]]:
    files: dict[str, set[str]] = {}
    for root, directories, filenames in os.walk(project_root):
        directories[:] = [
            name
            for name in directories
            if name.casefold() not in _REQUIREMENTS_SKIP_DIRECTORIES
        ]
        for filename in filenames:
            normalized_filename = filename.casefold()
            if not normalized_filename.startswith("requirements") or not normalized_filename.endswith(
                ".txt"
            ):
                continue
            path = Path(root) / filename
            if path.is_symlink():
                continue
            package_names: set[str] = set()
            for line in path.read_text(encoding="utf-8").splitlines():
                package = _requirement_name(line)
                if package is not None:
                    package_names.add(_distribution_name(package))
            relative_path = path.relative_to(project_root).as_posix()
            files[relative_path] = package_names
    return files


def _pyproject_package_names(project_root: Path) -> set[str]:
    path = project_root / "pyproject.toml"
    if not path.is_file() or path.is_symlink():
        return set()
    text = path.read_text(encoding="utf-8")
    package_names: set[str] = set()
    for match in re.finditer(
        r"(?ims)^\s*(?:dependencies|dev-dependencies)\s*=\s*\[(.*?)\]",
        text,
    ):
        for item in re.findall(r"['\"]([^'\"]+)['\"]", match.group(1)):
            package = _requirement_name(item)
            if package is not None:
                package_names.add(_distribution_name(package))

    section = ""
    for line in text.splitlines():
        table = re.match(r"\s*\[([^\]]+)\]", line)
        if table is not None:
            section = table.group(1).casefold()
            continue
        if (
            section == "tool.poetry.dependencies"
            or section.startswith("tool.poetry.group.")
            and section.endswith(".dependencies")
        ):
            entry = re.match(r"\s*[\"']?([A-Za-z0-9._-]+)[\"']?\s*=", line)
            if entry is not None and entry.group(1).casefold() != "python":
                package_names.add(_distribution_name(entry.group(1)))
    return package_names


def _pipfile_package_names(project_root: Path) -> set[str]:
    path = project_root / "Pipfile"
    if not path.is_file() or path.is_symlink():
        return set()
    package_names: set[str] = set()
    section = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        table = re.match(r"\s*\[([^\]]+)\]", line)
        if table is not None:
            section = table.group(1).casefold()
            continue
        if section not in {"packages", "dev-packages"}:
            continue
        entry = re.match(r"\s*[\"']?([A-Za-z0-9._-]+)[\"']?\s*=", line)
        if entry is not None:
            package_names.add(_distribution_name(entry.group(1)))
    return package_names


def _requirements_diagnosis(
    package: str,
    project_root: Path,
    readme_commands: list[str],
) -> tuple[str, str]:
    requirement_files = _requirement_file_names(project_root)
    package_key = _distribution_name(package)
    listed_files = [
        filename
        for filename, names in requirement_files.items()
        if package_key in names
    ]
    listed_elsewhere = (
        package_key in _pyproject_package_names(project_root)
        or package_key in _pipfile_package_names(project_root)
    )
    dev_file = next(
        (
            filename
            for filename in listed_files
            if Path(filename).name.casefold() == "requirements-dev.txt"
        ),
        None,
    )
    if dev_file is not None and not any(
        re.search(
            r"\bpip(?:\d+(?:\.\d+)?)?\s+install\b.*"
            r"(?:-r|--requirements?)(?:\s+|=)[^\s]*requirements-dev\.txt",
            command,
            re.IGNORECASE | re.DOTALL,
        )
        for command in readme_commands
    ):
        explanation = (
            f"{package} is listed in {Path(dev_file).name} but the README does "
            "not install that file"
        )
        suggestion = (
            f"Document installing {dev_file}, for example: "
            f"python -m pip install -r {dev_file}."
        )
    elif not listed_files and not listed_elsewhere:
        explanation = f"requirements.txt does not list {package}"
        suggestion = f"Add {package} to requirements.txt and document its installation."
    else:
        explanation = f"{package} is listed but failed to install"
        suggestion = (
            f"Check the README's install step for {package} and verify that it "
            "installs the listed requirements."
        )
    return explanation, suggestion


def _missing_tool(output: str) -> Optional[tuple[str, str]]:
    if _MISSING_TOOL_CONTEXT.search(output) is None:
        return None
    for command, runtime in _MISSING_TOOL_NAMES.items():
        name = re.escape(command)
        patterns = (
            rf"(?<![\w.-]){name}(?![\w.-])\s*:\s*"
            r"(?:(?:command|executable file)\s+)?not found\b",
            rf"(?<![\w.-]){name}(?![\w.-])\s+"
            r"(?:command\s+)?not found\b",
            rf"\b(?:command\s+)?not found\s*:?\s*['\"]?{name}(?![\w.-])",
            rf"(?<![\w.-]){name}(?![\w.-])\s*:\s*"
            r"no such file(?: or directory)?\b",
            rf"\bno such file(?: or directory)?\b[^:\n]*:\s*['\"]?{name}(?![\w.-])",
            rf"['\"]?{name}['\"]?[^:\n]*executable file not found",
            rf"['\"]?{name}['\"]?[^:\n]*could not be found",
        )
        if any(re.search(pattern, output, re.IGNORECASE) for pattern in patterns):
            return command, runtime
    return None


def diagnose(
    command: str,
    exit_code: int,
    output: str,
    project_root: Optional[Path] = None,
    readme_commands: Optional[list[str]] = None,
    network_policy: Literal["on", "off"] = "on",
) -> Optional[Diagnosis]:
    """Return the first matching common failure diagnosis, if any."""
    _ = command
    if exit_code not in {0, 124} and _MISSING_ENVIRONMENT_CONTEXT.search(output):
        variable = missing_environment_variable(output)
        if variable is not None:
            return Diagnosis(
                title=f"Required environment variable {variable} is missing",
                explanation=(
                    f"The application requires {variable}, but it was not provided."
                ),
                fix=(
                    f"Pass it with --env {variable}=<value> for testing, and add it "
                    "to the README (and an .env.example)."
                ),
                confidence="confirmed",
            )
        return Diagnosis(
            "Required environment variable is missing",
            "The application expects a configuration value that was not provided.",
            "Configure the required variable in the application's environment or settings.",
            confidence="likely",
        )

    if exit_code not in {0, 124}:
        missing_tool = _missing_tool(output)
        if missing_tool is not None:
            command_name, runtime = missing_tool
            return Diagnosis(
                title=f"The container image does not include {runtime}",
                explanation=(
                    f"The setup command needs {command_name}, but that runtime/tool "
                    "is not available in the container image."
                ),
                fix=(
                    f"Use an image that includes {runtime}, or add it as a documented "
                    "container prerequisite."
                ),
                confidence="confirmed",
            )

    if exit_code not in {0, 124}:
        module_match = _MISSING_PYTHON_MODULE.search(output)
        if module_match is not None:
            import_name = module_match.group(1)
            import_root, package = _distribution_for_import(import_name)
            if package is None:
                message = (
                    f"The package that provides {import_root} is not known; "
                    "check its PyPI name."
                )
                return Diagnosis(
                    "A Python dependency is missing",
                    f"The command tried to import {import_root}, but it is not installed.",
                    message,
                    confidence="confirmed",
                )

            if project_root is not None and project_root.is_dir():
                explanation, suggestion = _requirements_diagnosis(
                    package,
                    project_root,
                    readme_commands or [],
                )
                return Diagnosis(
                    "A Python dependency is missing",
                    explanation,
                    suggestion,
                    confidence="confirmed",
                    readme_suggestion=suggestion,
                )
            return Diagnosis(
                "A Python dependency is missing",
                f"The command tried to import {import_root}, but its PyPI package "
                f"{package} is not installed.",
                f"Install its PyPI package with: python -m pip install {package}",
                confidence="confirmed",
            )

    if exit_code not in {0, 124} and re.search(
        r"(?:Temporary failure in name resolution|"
        r"Failed to establish a new connection|"
        r"Network is unreachable|Could not resolve host|"
        r"Name or service not known|Temporary failure resolving|"
        r"\bEAI_AGAIN\b|\bENOTFOUND\b|"
        r"Connection timed out|nodename nor servname provided)",
        output,
        re.IGNORECASE,
    ):
        if network_policy == "off":
            return Diagnosis(
                title="The container has no network access (--network off)",
                explanation=(
                    "Container networking was disabled, so this command could not "
                    "reach the package host."
                ),
                fix="Rerun with --network on to test steps that need downloads.",
                confidence="likely",
            )
        return Diagnosis(
            title="The container could not reach the network",
            explanation=(
                "The command's network or DNS error indicates that the container "
                "could not reach the package host."
            ),
            fix="Check the host connection and Docker DNS, then retry the command.",
            confidence="likely",
        )

    for rule in _RULES:
        if rule.exit_codes:
            if exit_code not in rule.exit_codes:
                continue
            return Diagnosis(
                rule.title,
                rule.explanation,
                rule.fix,
                confidence=rule.confidence,
            )

        match = rule.pattern.search(output)
        if match is None:
            continue

        return Diagnosis(
            rule.title,
            rule.explanation,
            rule.fix,
            confidence=rule.confidence,
        )
    return None

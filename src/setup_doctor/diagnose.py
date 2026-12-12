"""Rule-based diagnoses for common Python setup failures."""

import re
from dataclasses import dataclass
from typing import Optional, Pattern


@dataclass(frozen=True)
class Diagnosis:
    """A plain-English explanation and a suggested next step."""

    title: str
    explanation: str
    fix: str


@dataclass(frozen=True)
class _Rule:
    pattern: Pattern[str]
    title: str
    explanation: str
    fix: str
    exit_codes: tuple[int, ...] = ()


_RULES = [
    _Rule(
        re.compile(r".*"),
        "Command timed out",
        "The command did not finish within the five-minute per-command limit.",
        "Check whether the command is waiting on input or taking too long, then retry.",
        exit_codes=(124,),
    ),
    _Rule(
        re.compile(r"\bpg_config\b.*\bnot found\b", re.IGNORECASE),
        "PostgreSQL development files are missing",
        "This package needs PostgreSQL client headers to build its Python bindings.",
        "Install the PostgreSQL development package: apt-get install libpq-dev",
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
    ),
    _Rule(
        re.compile(r"No module named ['\"]?([A-Za-z0-9_.-]+)", re.IGNORECASE),
        "A Python dependency is missing",
        "The command tried to import a Python module that is not installed.",
        "Install the missing package with: python -m pip install {capture}",
    ),
    _Rule(
        re.compile(r"\bpip(?:3)?\s*:\s*(?:command )?not found\b", re.IGNORECASE),
        "pip is not installed",
        "The container does not have the pip command available.",
        "Install pip for the active Python: python -m ensurepip --upgrade",
    ),
    _Rule(
        re.compile(
            r"\bpython(?:3(?:\.\d+)?)?\s*:\s*(?:command )?not found\b",
            re.IGNORECASE,
        ),
        "Python is not installed",
        "The container does not have the Python command available.",
        "Use an image that includes Python 3, such as python:3.12-slim.",
    ),
    _Rule(
        re.compile(r"\bgit\s*:\s*(?:command )?not found\b", re.IGNORECASE),
        "Git is not installed",
        "The setup command needs Git, but it is not available in the container.",
        "Install Git in the container: apt-get update && apt-get install -y git",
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
    ),
    _Rule(
        re.compile(
            r"Could not find a version that satisfies the requirement",
            re.IGNORECASE,
        ),
        "No compatible package version was found",
        "pip could not find a release matching the requested package and environment.",
        "Check the package name and version, and confirm the Python version is supported.",
    ),
    _Rule(
        re.compile(
            r"(?:Temporary failure in name resolution|Name or service not known|"
            r"Could not resolve host|Network is unreachable|"
            r"Connection timed out|nodename nor servname provided)",
            re.IGNORECASE,
        ),
        "Network or DNS failure",
        "The container could not reach the package host to download a dependency.",
        "Check the network and DNS configuration, then retry the command.",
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
    ),
    _Rule(
        re.compile(r"\bPermission denied\b", re.IGNORECASE),
        "Permission denied",
        "The command cannot read or write one of the files or directories it needs.",
        "Use a writable location or adjust access to the affected path.",
    ),
    _Rule(
        re.compile(r"externally-managed-environment", re.IGNORECASE),
        "Python environment is externally managed",
        "The system Python environment blocks direct package installation.",
        "Create and use a virtual environment: python -m venv .venv",
    ),
]

_ENVIRONMENT_VARIABLE_PATTERNS = (
    re.compile(r"\bKeyError:\s*['\"]([A-Z_][A-Z0-9_]*)['\"]"),
    re.compile(r"\bSet\s+the\s+([A-Z_][A-Z0-9_]*)\s+environment variable\b", re.IGNORECASE),
    re.compile(
        r"\b([A-Z_][A-Z0-9_]*)\s+environment variable\s+"
        r"(?:is\s+)?(?:missing|required|not set|must be set)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\benvironment variable\s*[:=]?\s*([A-Z_][A-Z0-9_]*)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b([A-Z_][A-Z0-9_]*)\b"
        r"(?:\s+(?:setting|value|configuration))?\s+"
        r"(?:must be set|is not set|is required|is missing|must not be empty)\b",
        re.IGNORECASE,
    ),
)
_MISSING_ENVIRONMENT_CONTEXT = re.compile(
    r"(?:environment variable|KeyError|must be set|is not set|is required|is missing|"
    r"must not be empty|not configured|ImproperlyConfigured)",
    re.IGNORECASE,
)


def diagnose(command: str, exit_code: int, output: str) -> Optional[Diagnosis]:
    """Return the first matching common failure diagnosis, if any."""
    if exit_code != 0 and _MISSING_ENVIRONMENT_CONTEXT.search(output):
        variable = next(
            (
                match.group(1)
                for pattern in _ENVIRONMENT_VARIABLE_PATTERNS
                if (match := pattern.search(output)) is not None
            ),
            None,
        )
        if variable is None and re.search(r"\bSECRET_KEY\b", output, re.IGNORECASE):
            variable = "SECRET_KEY"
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
            )
        return Diagnosis(
            "Required environment variable is missing",
            "The application expects a configuration value that was not provided.",
            "Configure the required variable in the application's environment or settings.",
        )

    for rule in _RULES:
        if rule.exit_codes:
            if exit_code not in rule.exit_codes:
                continue
            return Diagnosis(rule.title, rule.explanation, rule.fix)

        match = rule.pattern.search(output)
        if match is None:
            continue

        fix = rule.fix
        if "{capture}" in fix and match.lastindex:
            module = match.group(1).replace("-", "_")
            fix = fix.format(capture=module)
        return Diagnosis(rule.title, rule.explanation, fix)
    return None

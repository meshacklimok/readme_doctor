import pytest

from setup_doctor.diagnose import diagnose


@pytest.mark.parametrize(
    ("output", "title", "fix_fragment"),
    [
        (
            "Error: pg_config executable not found.",
            "PostgreSQL development files are missing",
            "libpq-dev",
        ),
        (
            "fatal error: Python.h: No such file or directory",
            "Python build tools are missing",
            "build-essential python3-dev",
        ),
        (
            "error: command 'gcc' failed: No such file or directory",
            "Python build tools are missing",
            "build-essential python3-dev",
        ),
        (
            "ModuleNotFoundError: No module named 'yaml'",
            "A Python dependency is missing",
            "pip install yaml",
        ),
        (
            "sh: pip: not found",
            "pip is not installed",
            "ensurepip",
        ),
        (
            "sh: python3: not found",
            "Python is not installed",
            "python:3.12-slim",
        ),
        (
            "sh: git: not found",
            "Git is not installed",
            "install -y git",
        ),
        (
            "ERROR: Package 'newlib' requires a different Python: 3.8.10 not in '>=3.10'",
            "Python version is too old",
            "Python image",
        ),
        (
            "ERROR: Could not find a version that satisfies the requirement unknown-package",
            "No compatible package version was found",
            "package name and version",
        ),
        (
            "Temporary failure in name resolution",
            "Network or DNS failure",
            "DNS configuration",
        ),
        (
            "RuntimeError: SECRET_KEY environment variable is not set",
            "Required environment variable SECRET_KEY is missing",
            "--env SECRET_KEY=<value>",
        ),
        (
            "Missing required environment variable: API_TOKEN",
            "Required environment variable API_TOKEN is missing",
            "--env API_TOKEN=<value>",
        ),
        (
            "psycopg.OperationalError: could not connect to server: Connection refused",
            "Database connection failed",
            "Start the database service",
        ),
        (
            "PermissionError: [Errno 13] Permission denied: '/usr/local/lib/site-packages'",
            "Permission denied",
            "writable location",
        ),
        (
            "error: externally-managed-environment",
            "Python environment is externally managed",
            "python -m venv .venv",
        ),
    ],
)
def test_diagnoses_common_errors(output: str, title: str, fix_fragment: str) -> None:
    result = diagnose("pip install package", 1, output)

    assert result is not None
    assert result.title == title
    assert result.explanation
    assert fix_fragment in result.fix


def test_diagnoses_timeout_using_exit_status() -> None:
    result = diagnose("slow-command", 124, "Command completed textually without timeout.")

    assert result is not None
    assert result.title == "Command timed out"


def test_does_not_infer_timeout_from_output_text() -> None:
    assert diagnose("slow-command", 1, "The command timed out.") is None


def test_returns_none_for_unknown_error() -> None:
    assert diagnose("setup", 9, "Unexpected failure while parsing a config file.") is None


@pytest.mark.parametrize(
    ("output", "variable"),
    [
        (
            "django.core.exceptions.ImproperlyConfigured: "
            "Set the SECRET_KEY environment variable.",
            "SECRET_KEY",
        ),
        (
            "RuntimeError: INTASEND_WEBHOOK_SECRET must be set via "
            "environment variable in production.",
            "INTASEND_WEBHOOK_SECRET",
        ),
        ("KeyError: 'DATABASE_URL'", "DATABASE_URL"),
        ("KeyError: 'X'", "X"),
        ("RuntimeError: FLASK_SECRET is not set", "FLASK_SECRET"),
        (
            "Error: API_TOKEN environment variable must be set",
            "API_TOKEN",
        ),
        ("Error: environment variable NODE_API_KEY is required", "NODE_API_KEY"),
    ],
)
def test_names_missing_environment_variable(output: str, variable: str) -> None:
    result = diagnose("python manage.py runserver", 1, output)

    assert result is not None
    assert result.title == f"Required environment variable {variable} is missing"
    assert (
        f"Pass it with --env {variable}=<value> for testing, and add it "
        "to the README (and an .env.example)."
    ) == result.fix


@pytest.mark.parametrize(
    "output",
    [
        "KeyError: 'secret_key'",
        "RuntimeError: variable in is missing via environment variable.",
    ],
)
def test_missing_environment_without_valid_uppercase_name_stays_generic(
    output: str,
) -> None:
    result = diagnose("flask run", 1, output)

    assert result is not None
    assert result.title == "Required environment variable is missing"
    assert "secret_key" not in result.title


@pytest.mark.parametrize(
    ("output", "runtime"),
    [
        ("bash: npm: command not found", "Node.js"),
        ("sh: 1: node: not found", "Node.js"),
        ("yarn: No such file or directory", "Node.js"),
        ("pnpm: command not found", "Node.js"),
        ("go: command not found", "Go"),
        ("cargo: command not found", "Rust"),
        ("java: command not found", "Java"),
        ("mvn: No such file or directory", "Maven"),
        ("php: command not found", "PHP"),
        ("composer: command not found", "Composer"),
        ("ruby: command not found", "Ruby"),
        ("gem: command not found", "RubyGems"),
    ],
)
def test_missing_runtime_is_diagnosed_as_container_environment(
    output: str, runtime: str
) -> None:
    result = diagnose("install frontend dependencies", 127, output)

    assert result is not None
    assert result.title == f"The container image does not include {runtime}"
    assert runtime in result.fix


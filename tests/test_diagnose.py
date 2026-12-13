import pytest

from setup_doctor.diagnose import diagnose


PIP_NETWORK_FAILURE_OUTPUT = (
    "WARNING: Retrying after connection broken by 'Temporary failure in name "
    "resolution'\n"
    "WARNING: Retrying after connection broken by 'Failed to establish a new "
    "connection'\n"
    "ERROR: Could not find a version that satisfies the requirement requests\n"
    "ERROR: No matching distribution found for requests"
)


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
            "pip install PyYAML",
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


@pytest.mark.parametrize(
    ("output", "network_policy", "title"),
    [
        (
            PIP_NETWORK_FAILURE_OUTPUT,
            "on",
            "The container could not reach the network",
        ),
        (
            PIP_NETWORK_FAILURE_OUTPUT,
            "off",
            "The container has no network access (--network off)",
        ),
        (
            "npm ERR! request to https://registry.npmjs.org/example failed, "
            "reason: getaddrinfo EAI_AGAIN registry.npmjs.org",
            "on",
            "The container could not reach the network",
        ),
        (
            "npm ERR! request to https://registry.npmjs.org/example failed, "
            "reason: getaddrinfo ENOTFOUND registry.npmjs.org",
            "on",
            "The container could not reach the network",
        ),
        (
            "E: Failed to fetch package: Temporary failure resolving "
            "'archive.ubuntu.com'",
            "on",
            "The container could not reach the network",
        ),
        (
            "Failed to establish a new connection: Network is unreachable",
            "on",
            "The container could not reach the network",
        ),
        (
            "Could not resolve host: example.org; Name or service not known",
            "on",
            "The container could not reach the network",
        ),
    ],
)
def test_network_errors_precede_package_version_diagnosis(
    output: str, network_policy: str, title: str
) -> None:
    result = diagnose(
        "pip install requests",
        1,
        output,
        network_policy=network_policy,
    )

    assert result is not None
    assert result.title == title
    assert result.confidence == "likely"
    assert "host connection" in result.fix or "network on" in result.fix


def test_missing_package_version_without_network_errors_stays_version_diagnosis() -> None:
    result = diagnose(
        "pip install requests==99.99",
        1,
        "ERROR: Could not find a version that satisfies the requirement "
        "requests==99.99\nERROR: No matching distribution found for requests",
    )

    assert result is not None
    assert result.title == "No compatible package version was found"
    assert "package name and version" in result.fix


@pytest.mark.parametrize(
    "network_error",
    [
        "Temporary failure in name resolution",
        "Failed to establish a new connection",
        "Network is unreachable",
        "Could not resolve host",
        "Name or service not known",
        "getaddrinfo EAI_AGAIN registry.npmjs.org",
        "getaddrinfo ENOTFOUND registry.npmjs.org",
        "Temporary failure resolving 'archive.ubuntu.com'",
    ],
)
def test_network_error_signals_are_recognized(network_error: str) -> None:
    result = diagnose("install dependencies", 1, network_error)

    assert result is not None
    assert result.title == "The container could not reach the network"


def test_diagnoses_timeout_using_exit_status() -> None:
    result = diagnose("slow-command", 124, "Command completed textually without timeout.")

    assert result is not None
    assert result.title == "Command timed out"
    assert result.confidence == "likely"


def test_does_not_infer_timeout_from_output_text() -> None:
    assert diagnose("slow-command", 1, "The command timed out.") is None


def test_returns_none_for_unknown_error() -> None:
    assert diagnose("setup", 9, "Unexpected failure while parsing a config file.") is None


@pytest.mark.parametrize(
    ("exit_code", "output", "confidence"),
    [
        (1, "ModuleNotFoundError: No module named 'django'", "confirmed"),
        (1, "Connection refused while connecting to the database", "likely"),
    ],
)
def test_diagnosis_confidence_matches_rule_evidence(
    exit_code: int,
    output: str,
    confidence: str,
) -> None:
    result = diagnose("python manage.py check", exit_code, output)

    assert result is not None
    assert result.confidence == confidence


@pytest.mark.parametrize(
    ("import_name", "package"),
    [
        ("rest_framework.serializers", "djangorestframework"),
        ("yaml", "PyYAML"),
        ("PIL.Image", "Pillow"),
        ("cv2", "opencv-python"),
        ("bs4", "beautifulsoup4"),
        ("sklearn.metrics", "scikit-learn"),
        ("dotenv", "python-dotenv"),
        ("jwt", "PyJWT"),
        ("MySQLdb", "mysqlclient"),
        ("psycopg2", "psycopg2-binary"),
        ("corsheaders", "django-cors-headers"),
        ("crispy_forms", "django-crispy-forms"),
        ("django_filters", "django-filter"),
        ("storages", "django-storages"),
        ("decouple", "python-decouple"),
        ("environ", "django-environ"),
        ("magic", "python-magic"),
        ("dateutil", "python-dateutil"),
        ("attr", "attrs"),
        ("google.protobuf", "protobuf"),
        ("OpenSSL", "pyOpenSSL"),
        ("Crypto", "pycryptodome"),
        ("serial", "pyserial"),
        ("usb", "pyusb"),
        ("skimage", "scikit-image"),
        ("socks", "PySocks"),
    ],
)
def test_missing_module_maps_to_its_pypi_distribution(
    import_name: str, package: str
) -> None:
    result = diagnose(
        "python -c 'import module'",
        1,
        f"ModuleNotFoundError: No module named '{import_name}'",
    )

    assert result is not None
    assert result.title == "A Python dependency is missing"
    assert f"python -m pip install {package}" in result.fix


def test_unknown_missing_module_does_not_guess_a_pypi_name() -> None:
    result = diagnose(
        "python -c 'import obscure_pkg.submodule'",
        1,
        "ModuleNotFoundError: No module named 'obscure_pkg.submodule'",
    )

    assert result is not None
    assert "package that provides obscure_pkg is not known" in result.fix
    assert "pip install obscure_pkg" not in result.fix


def test_missing_module_cross_checks_requirements_and_readme_commands(tmp_path) -> None:
    (tmp_path / "requirements-dev.txt").write_text(
        "DJANGORESTFRAMEWORK>=3\n",
        encoding="utf-8",
    )
    output = "ModuleNotFoundError: No module named 'rest_framework.serializers'"

    diagnosis = diagnose(
        "python manage.py check",
        1,
        output,
        project_root=tmp_path,
        readme_commands=["python -m pip install -r requirements.txt"],
    )

    assert diagnosis is not None
    assert diagnosis.explanation == (
        "djangorestframework is listed in requirements-dev.txt but the README "
        "does not install that file"
    )
    assert "python -m pip install -r requirements-dev.txt" in diagnosis.fix
    assert diagnosis.readme_suggestion == diagnosis.fix


def test_missing_module_not_listed_recommends_requirements_txt(tmp_path) -> None:
    diagnosis = diagnose(
        "python -c 'import rest_framework'",
        1,
        "ModuleNotFoundError: No module named 'rest_framework'",
        project_root=tmp_path,
    )

    assert diagnosis is not None
    assert diagnosis.explanation == (
        "requirements.txt does not list djangorestframework"
    )
    assert diagnosis.fix == (
        "Add djangorestframework to requirements.txt and document its installation."
    )


@pytest.mark.parametrize(
    ("filename", "contents"),
    [
        ("requirements.txt", "PYTHON_DOTENV>=1.0\n"),
        ("backend/requirements.txt", "PYTHON_DOTENV>=1.0\n"),
        (
            "pyproject.toml",
            '[project]\ndependencies = ["PyYAML>=6"]\n',
        ),
        ("Pipfile", '[packages]\nPyYAML = ">=6"\n'),
    ],
)
def test_missing_module_detects_packages_in_supported_manifests(
    tmp_path, filename: str, contents: str
) -> None:
    manifest = tmp_path / filename
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(contents, encoding="utf-8")
    import_name = "dotenv" if "DOTENV" in contents else "yaml"
    output = f"ModuleNotFoundError: No module named '{import_name}'"

    diagnosis = diagnose(
        "python -c 'import module'",
        1,
        output,
        project_root=tmp_path,
        readme_commands=["python -m pip install -r requirements.txt"],
    )

    assert diagnosis is not None
    package = "python-dotenv" if import_name == "dotenv" else "PyYAML"
    assert diagnosis.explanation == f"{package} is listed but failed to install"
    assert diagnosis.readme_suggestion == diagnosis.fix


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


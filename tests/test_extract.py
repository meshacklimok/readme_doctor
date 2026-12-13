from pathlib import Path

import pytest
from typer.testing import CliRunner

from setup_doctor import extract_commands
from setup_doctor.extract import (
    extract_commands_with_fallback,
    extract_commands_with_source,
)
from setup_doctor.cli import app


def test_extracts_commands_from_install_section() -> None:
    readme = """\
# Install

```bash
python -m pip install .
pytest
```
"""

    assert extract_commands(readme) == ["python -m pip install .", "pytest"]


def test_strips_shell_prompts_and_skips_comments() -> None:
    readme = """\
## Getting Started
```console
$ # install the package
$ pip install -e .
$ pytest
```
"""

    assert extract_commands(readme) == ["pip install -e .", "pytest"]


def test_joins_backslash_continuations() -> None:
    readme = """\
## Setup
```sh
pip install \\
  -e . \\
  --no-deps
echo done
```
"""

    assert extract_commands(readme) == [
        "pip install -e . --no-deps",
        "echo done",
    ]


def test_joins_backslash_continuation_in_compound_command() -> None:
    readme = """\
# Install
```sh
python -m pip install . && \\
  pytest
```
"""

    assert extract_commands(readme) == ["python -m pip install . && pytest"]


def test_returns_no_commands_without_relevant_heading() -> None:
    readme = """\
# Overview
The project is installed elsewhere.
"""

    assert extract_commands(readme) == []


@pytest.mark.parametrize(
    "heading",
    [
        "Install",
        "Installation",
        "Setup",
        "Getting Started",
        "Quickstart",
        "Running",
        "Run Locally",
        "Usage",
        "Development",
        "Dependencies",
        "Requirements",
        "Build",
        "How to Run",
        "Prerequisites",
    ],
)
def test_accepts_additional_setup_headings_case_insensitively(heading: str) -> None:
    readme = f"## {heading.upper()}\n\n```sh\necho setup\n```\n"

    assert extract_commands(readme) == ["echo setup"]


def test_falls_back_to_shell_blocks_outside_matching_headings() -> None:
    readme = """\
# Examples
```bash
pip install example
```
"""

    commands, used_fallback = extract_commands_with_fallback(readme)

    assert commands == ["pip install example"]
    assert used_fallback


def test_matching_heading_blocks_take_precedence_over_fallback_blocks() -> None:
    readme = """\
# Usage
```sh
echo usage
```
# Examples
```sh
echo example
```
"""

    assert extract_commands(readme) == ["echo usage"]


def test_install_sections_take_precedence_over_usage_examples() -> None:
    readme = """\
# Usage
```sh
setup-doctor batch repos.txt
setup-doctor clean
```
# Install
```sh
pip install example
```
"""

    commands, fallback_section, _ = extract_commands_with_source(readme)

    assert commands == ["pip install example"]
    assert fallback_section is None


def test_usage_section_is_used_only_when_no_preferred_section_has_commands(
) -> None:
    readme = """\
# Usage
```sh
setup-doctor batch repos.txt
```
"""

    commands, fallback_section, _ = extract_commands_with_source(readme)

    assert commands == ["setup-doctor batch repos.txt"]
    assert fallback_section == "usage"


def test_setup_doctors_own_readme_does_not_select_batch_or_clean_examples() -> None:
    readme_path = Path(__file__).parents[1] / "README.md"
    commands = extract_commands(readme_path.read_text(encoding="utf-8"))

    assert "setup-doctor batch repos.txt --yes-run-untrusted" not in commands
    assert "setup-doctor clean" not in commands


def test_extract_cli_notes_shell_blocks_outside_install_sections(tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    readme.write_text(
        "# Examples\n```sh\necho outside\n```\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(app, ["extract", str(readme)])

    assert result.exit_code == 0
    assert "found outside an install section" in result.stdout
    assert "echo outside" in result.stdout


def test_run_plan_labels_commands_from_usage_fallback(tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    readme.write_text(
        "# Usage\n\n```sh\nnpm install\n```\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        app,
        ["run", str(readme), "--no-prereqs"],
        input="n\n",
    )

    assert result.exit_code == 2
    assert "1. npm install [from a usage section]" in result.stdout


def test_collects_commands_from_multiple_code_blocks_in_order() -> None:
    readme = """\
# Quickstart
```bash
python -m venv .venv
```
Some instructions.
```sh
pip install -r requirements.txt
```
"""

    assert extract_commands(readme) == [
        "python -m venv .venv",
        "pip install -r requirements.txt",
    ]


def test_extracts_commands_from_fenced_block_without_language() -> None:
    readme = """\
## Quickstart
```
pip install package
```
"""

    assert extract_commands(readme) == ["pip install package"]


def test_ignores_unsupported_languages_and_nested_heading_scope() -> None:
    readme = """\
# Install
```bash
pip install core
```
```python
print("not a shell command")
```
### Details
```bash
pip install package
```
# Reference
```bash
run-app
```
"""

    assert extract_commands(readme) == ["pip install core", "pip install package"]

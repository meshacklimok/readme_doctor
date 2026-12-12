from setup_doctor import extract_commands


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


def test_returns_no_commands_without_relevant_heading() -> None:
    readme = """\
# Usage
```bash
pip install example
```
"""

    assert extract_commands(readme) == []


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
```python
print("not a shell command")
```
### Details
```bash
pip install package
```
# Usage
```bash
run-app
```
"""

    assert extract_commands(readme) == ["pip install package"]

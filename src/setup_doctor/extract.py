"""Extract installation commands from Markdown documentation."""

from typing import Optional

from markdown_it import MarkdownIt

_RELEVANT_HEADINGS = (
    "install",
    "setup",
    "getting started",
    "quickstart",
    "running",
    "run locally",
    "usage",
    "development",
    "dependencies",
    "requirements",
    "build",
    "how to run",
    "prerequisites",
)
_SUPPORTED_LANGUAGES = {"", "bash", "sh", "shell", "console"}


def extract_commands(readme_text: str) -> list[str]:
    """Return shell commands in fenced blocks under setup-related headings."""
    commands, _ = extract_commands_with_fallback(readme_text)
    return commands


def extract_commands_with_fallback(readme_text: str) -> tuple[list[str], bool]:
    """Return commands and whether they came from outside matching headings."""
    tokens = MarkdownIt().parse(readme_text)
    active_section_levels: list[int] = []
    section_commands: list[str] = []
    all_shell_commands: list[str] = []
    found_section_shell_block = False
    found_any_shell_block = False
    heading_level: Optional[int] = None

    for token in tokens:
        if token.type == "heading_open":
            heading_level = int(token.tag[1:])
            active_section_levels = [
                level for level in active_section_levels if level < heading_level
            ]
        elif token.type == "inline" and heading_level is not None:
            title = (token.content or "").casefold()
            if any(phrase in title for phrase in _RELEVANT_HEADINGS):
                active_section_levels.append(heading_level)
        elif token.type == "heading_close":
            heading_level = None
        elif token.type == "fence":
            info_parts = (token.info or "").strip().casefold().split(maxsplit=1)
            if not info_parts or info_parts[0] in _SUPPORTED_LANGUAGES:
                found_any_shell_block = True
                block_commands = _commands_from_block(token.content)
                all_shell_commands.extend(block_commands)
                if active_section_levels:
                    found_section_shell_block = True
                    section_commands.extend(block_commands)

    if found_section_shell_block:
        return section_commands, False
    return all_shell_commands, found_any_shell_block


def _commands_from_block(content: str) -> list[str]:
    commands: list[str] = []
    pending = ""

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if line.startswith("$ "):
            line = line[2:].strip()
        if not line or line.startswith("#"):
            continue

        if pending:
            pending = f"{pending} {line}"
        else:
            pending = line

        if pending.endswith("\\"):
            pending = pending[:-1].rstrip()
        else:
            commands.append(pending)
            pending = ""

    if pending:
        commands.append(pending)

    return commands

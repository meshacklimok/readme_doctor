"""Extract installation commands from Markdown documentation."""

import re
from typing import Optional

from markdown_it import MarkdownIt

_PREFERRED_HEADINGS = (
    "install",
    "installation",
    "setup",
    "getting started",
    "quickstart",
)
_FALLBACK_HEADINGS = ("usage", "development", "running")
_SUPPORTED_LANGUAGES = {"", "bash", "sh", "shell", "console"}


def _has_heading_phrase(title: str, phrases: tuple[str, ...]) -> bool:
    return any(
        re.search(
            rf"(?<![A-Za-z0-9_-]){re.escape(phrase)}(?![A-Za-z0-9_-])",
            title,
        )
        is not None
        for phrase in phrases
    )


def extract_commands(readme_text: str) -> list[str]:
    """Return shell commands in fenced blocks under setup-related headings."""
    commands, _ = extract_commands_with_fallback(readme_text)
    return commands


def extract_commands_with_fallback(readme_text: str) -> tuple[list[str], bool]:
    """Return commands and whether they came from outside matching headings."""
    commands, fallback_section, found_shell_block = extract_commands_with_source(
        readme_text
    )
    return commands, fallback_section is not None or found_shell_block


def extract_commands_with_source(
    readme_text: str,
) -> tuple[list[str], Optional[str], bool]:
    """Return commands, their fallback heading if any, and outside-section status."""
    tokens = MarkdownIt().parse(readme_text)
    active_section_levels: list[int] = []
    active_section_titles: dict[int, str] = {}
    preferred_commands: list[str] = []
    fallback_commands: dict[str, list[str]] = {
        heading: [] for heading in _FALLBACK_HEADINGS
    }
    all_shell_commands: list[str] = []
    found_any_shell_block = False
    found_preferred_shell_block = False
    found_fallback_shell_blocks: set[str] = set()
    heading_level: Optional[int] = None

    for token in tokens:
        if token.type == "heading_open":
            heading_level = int(token.tag[1:])
            active_section_levels = [
                level for level in active_section_levels if level < heading_level
            ]
            active_section_titles = {
                level: title
                for level, title in active_section_titles.items()
                if level < heading_level
            }
        elif token.type == "inline" and heading_level is not None:
            title = (token.content or "").casefold()
            if _has_heading_phrase(title, _PREFERRED_HEADINGS + _FALLBACK_HEADINGS):
                active_section_levels.append(heading_level)
                active_section_titles[heading_level] = title
        elif token.type == "heading_close":
            heading_level = None
        elif token.type == "fence":
            info_parts = (token.info or "").strip().casefold().split(maxsplit=1)
            if not info_parts or info_parts[0] in _SUPPORTED_LANGUAGES:
                found_any_shell_block = True
                block_commands = _commands_from_block(token.content)
                all_shell_commands.extend(block_commands)
                section_titles = [
                    active_section_titles[level]
                    for level in active_section_levels
                    if level in active_section_titles
                ]
                preferred_section = next(
                    (
                        title
                        for title in section_titles
                        if _has_heading_phrase(title, _PREFERRED_HEADINGS)
                    ),
                    None,
                )
                if preferred_section is not None:
                    found_preferred_shell_block = True
                    preferred_commands.extend(block_commands)
                    continue
                fallback_section = next(
                    (
                        heading
                        for heading in _FALLBACK_HEADINGS
                        if any(heading in title for title in section_titles)
                    ),
                    None,
                )
                if fallback_section is not None:
                    found_fallback_shell_blocks.add(fallback_section)
                    fallback_commands[fallback_section].extend(block_commands)

    if found_preferred_shell_block:
        return preferred_commands, None, False
    if found_fallback_shell_blocks:
        selected_heading = next(
            heading
            for heading in _FALLBACK_HEADINGS
            if heading in found_fallback_shell_blocks
        )
        return fallback_commands[selected_heading], selected_heading, False
    return all_shell_commands, None, found_any_shell_block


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

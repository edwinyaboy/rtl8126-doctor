"""Small helpers for friendly human-readable reports.

Reports are always complete and readable without colour. ANSI colour is only
added when the caller explicitly enables it and the output is an interactive
terminal.
"""

from __future__ import annotations

import os
import sys
import textwrap


RESET = "\x1b[0m"


class HumanStyle:
    """No-op when colour is disabled, ANSI escapes when enabled."""

    def __init__(self, color: bool = False):
        self.color = bool(color)

    def _wrap(self, code: str, text: str) -> str:
        if not self.color:
            return str(text)
        return f"\x1b[{code}m{text}{RESET}"

    def title(self, text: str) -> str:
        return self._wrap("1;97", text)

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def dim(self, text: str) -> str:
        return self._wrap("2", text)

    def heading(self, text: str) -> str:
        return self._wrap("1;36", text)

    def label(self, text: str) -> str:
        return self._wrap("1;34", text)

    def ok(self, text: str) -> str:
        return self._wrap("32", text)

    def info(self, text: str) -> str:
        return self._wrap("36", text)

    def warning(self, text: str) -> str:
        return self._wrap("33", text)

    def critical(self, text: str) -> str:
        return self._wrap("1;31", text)

    def accent(self, text: str) -> str:
        return self._wrap("35", text)


def color_enabled(stream=None) -> bool:
    """Return True only for an interactive terminal that accepts colour."""
    if os.environ.get("NO_COLOR") is not None:
        return False
    if str(os.environ.get("TERM", "")).lower() == "dumb":
        return False
    target = stream if stream is not None else sys.stdout
    try:
        return bool(target.isatty())
    except Exception:
        return False


def wrap_lines(
    text,
    *,
    width: int = 84,
    initial: str = "",
    subsequent: str = "",
) -> list[str]:
    """Wrap plain text (never ANSI-coloured) into terminal-friendly lines."""
    value = "" if text is None else str(text)
    if not value.strip():
        return [initial.rstrip()] if initial else []
    result: list[str] = []
    paragraphs = value.splitlines() or [value]
    for paragraph in paragraphs:
        if not paragraph.strip():
            result.append("")
            continue
        wrapped = textwrap.wrap(
            paragraph.strip(),
            width=width,
            initial_indent=initial,
            subsequent_indent=subsequent or initial,
            break_long_words=False,
            break_on_hyphens=False,
        )
        result.extend(wrapped or [initial.rstrip()])
    return result

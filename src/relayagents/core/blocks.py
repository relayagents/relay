"""Text of any length as Slack Block Kit. Slack refuses a whole message when one part of it is too
long, so long text is divided over several parts rather than cut."""

from __future__ import annotations

from typing import Any

MAX_TEXT = 3000  # characters in one section, or in one input of a modal


def divide(text: str) -> list[str]:
    """``text`` in parts of at most ``MAX_TEXT``, divided at line breaks. A line that is longer by
    itself is divided at spaces, and stays quoted if it was."""
    lines: list[str] = []
    for line in text.split("\n"):
        quote = "> " if line.startswith("> ") else ""
        while len(line) > MAX_TEXT:
            end = line.rfind(" ", len(quote) + 1, MAX_TEXT) + 1 or MAX_TEXT
            lines.append(line[:end])
            line = quote + line[end:]
        lines.append(line)
    parts = lines[:1]
    for line in lines[1:]:
        if len(parts[-1]) + 1 + len(line) <= MAX_TEXT:
            parts[-1] += "\n" + line
        else:
            parts.append(line)
    return parts


def sections(text: str) -> list[dict[str, Any]]:
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": part}}
        for part in divide(text)
        if part.strip()  # Slack refuses an empty one
    ]


def quote(text: str) -> str:
    """Someone else's words, every line of them marked as such."""
    return "\n".join(f"> {line}" for line in text.split("\n"))

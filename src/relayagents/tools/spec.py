from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from relayagents.tools.context import ToolContext

Handler = Callable[[ToolContext, Any], Awaitable[BaseModel]]


def rows(lines: Iterable[str]) -> str:
    """Results as the CLI prints them, one to a line whatever their fields hold.

    Anything a caller stored may be in them. A line break would start a line that looks like another
    result, and some characters move the terminal's cursor or show text in another order than it is
    in, so those are written out, as ``\\n``. Only the two that join letters and emoji stay.
    """
    return "\n".join(
        "".join(
            c if c.isprintable() or c in "\u200c\u200d" else c.encode("unicode_escape").decode()
            for c in line
        )
        for line in lines
    )


def one_line(text: str) -> str:
    """Text whose line breaks do not matter, for one of the ``rows``."""
    return " ".join(text.split())


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    handler: Handler
    read_only: bool = True
    action_type: str | None = field(
        default=None
    )  # policy key when the tool touches an external system
    positional: tuple[str, ...] = ()  # CLI: fields taken as positional arguments, in order
    # CLI: human-readable output. Takes this tool's own output_model, which Callable cannot
    # express per spec, hence Any.
    render: Callable[[Any], str] | None = None

    @property
    def title(self) -> str:
        return self.name.replace("_", " ")

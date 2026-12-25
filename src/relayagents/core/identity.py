"""What a GitHub login may look like.

Relay hands a member's ``github_login`` to other people's agents, which put it in a ``gh`` command
(ADR-0014). So it is checked where it is set, and again where it is read, because a row written
before the check existed can hold anything.
"""

from __future__ import annotations

import re

_GITHUB_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")


def is_github_login(value: str) -> bool:
    """Could GitHub have issued this login? ``fullmatch``, so a trailing newline does not pass."""
    return _GITHUB_LOGIN.fullmatch(value) is not None

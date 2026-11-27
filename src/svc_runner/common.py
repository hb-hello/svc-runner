"""Bits shared by config and units."""

import re

NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class SvcError(Exception):
    """A user-facing error; frontends show the message as-is."""


def check_name(name: str) -> str:
    if not NAME_RE.match(name):
        raise SvcError(f"invalid name {name!r}: use letters, digits, '-' and '_'")
    return name

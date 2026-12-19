"""Parsing shared by everything that reads a ``.env`` file."""

from __future__ import annotations


def strip_quotes(value: str) -> str:
    """Remove one pair of matching quotes around a ``.env`` value.

    The server and the CLI must agree on this: a ``SECRET_KEY`` read with its
    quotes on one side only signs and encrypts with a different key.
    """
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value

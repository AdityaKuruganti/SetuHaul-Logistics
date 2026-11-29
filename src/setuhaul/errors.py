"""Errors that are the CALLER's fault (bad input) and safe to describe to them. Any other ValueError is an internal
bug and surfaces as a 500 with an outcome code and request id only (no message)."""


class InputError(ValueError):
    """Invalid user input; the message is written for the user and may be shown."""

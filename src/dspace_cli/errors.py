"""Exceptions. Each carries the exit code the command line tool uses for it."""


class DSpaceCliError(Exception):
    """Base class: a clean message for the user, and an exit code."""

    exit_code = 1

    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


class UsageError(DSpaceCliError):
    """Bad input given by the user (a file, an option, a record)."""

    exit_code = 2


class ConfigError(DSpaceCliError):
    """No repository configured, unknown profile, unreadable config file."""

    exit_code = 2


class AuthRequired(DSpaceCliError):
    """Not logged in, the token expired, or DSpace refused the credentials."""

    exit_code = 3


class DSpaceError(DSpaceCliError):
    """A DSpace request failed."""

    def __init__(
        self,
        message: str,
        status: int | None = None,
        hint: str | None = None,
        body: object = None,
    ):
        super().__init__(message, hint)
        self.status = status
        self.body = body


class NotFound(DSpaceError):
    exit_code = 4


class AccessDenied(DSpaceError):
    exit_code = 3

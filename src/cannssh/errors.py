"""Safe operational errors shared by the CLI and runtime boundaries."""


class ConnectError(Exception):
    """An error requiring user action; its message is safe to display."""


class RetryableError(ConnectError):
    """A temporary failure for which reconnecting may succeed without user action."""

class CopilotTuiError(Exception):
    """Base error with a message safe to show to the user."""
    exit_code = 1


class AuthError(CopilotTuiError):
    exit_code = 3


class NotLoggedInError(AuthError):
    pass


class AuthExpiredError(AuthError):
    pass


class CopilotError(CopilotTuiError):
    pass


class CopilotConnectionError(CopilotError):
    pass

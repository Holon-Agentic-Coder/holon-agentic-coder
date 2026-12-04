from __future__ import annotations

__all__ = ["CliRefusal", "FlowRunLockRefused", "HolonExitError", "MissingAntigravitySessionError"]


class HolonExitError(Exception):
    def __init__(self, message: str = "", *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code


class MissingAntigravitySessionError(HolonExitError):
    pass


class FlowRunLockRefused(HolonExitError):
    pass


class CliRefusal(HolonExitError):
    pass

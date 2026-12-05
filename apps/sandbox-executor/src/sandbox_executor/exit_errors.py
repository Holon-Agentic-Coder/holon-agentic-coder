from __future__ import annotations

__all__ = ["CliRefusal", "FlowRunLockRefused", "HolonExitError", "MissingAntigravitySessionError"]


# why: a SystemExit like the sys.exit it replaces, so `except Exception` passes it but `except SystemExit` holds it.
class HolonExitError(SystemExit):
    def __init__(self, message: str = "", *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.code = exit_code
        self.message = message
        self.exit_code = exit_code


class MissingAntigravitySessionError(HolonExitError):
    pass


class FlowRunLockRefused(HolonExitError):
    pass


class CliRefusal(HolonExitError):
    pass

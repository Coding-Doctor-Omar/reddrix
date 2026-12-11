class FatalAntiBotBlockError(Exception):
    """Legacy base for terminal access and session initialization failures."""
    pass


class BootstrapError(FatalAntiBotBlockError):
    """Session setup failed. Inspect stage, reason, HTTP metadata and __cause__.

    The legacy base class preserves existing exception handlers. Its name
    alone is not evidence that a site detected automation.
    """

    def __init__(self, stage: str, reason: str, *, status_code: int | None = None,
                 retry_after: str | None = None):
        # BaseException reconstructs an exception from args when unpickling.
        super().__init__(stage, reason)
        self.stage = stage
        self.reason = reason
        self.status_code = status_code
        self.retry_after = retry_after

    def __str__(self) -> str:
        status = f" (HTTP {self.status_code})" if self.status_code is not None else ""
        return f"Session bootstrap failed during {self.stage}: {self.reason}{status}"


class AntiBotBlockError(Exception):
    """Raised when the scraper is blocked once."""
    pass

class NotInitializedError(Exception):
    """Raised when the scraper is used without being initialized."""
    pass

class InvalidRequestError(Exception):
    """Raised when the standalone get and post methods receive invalid requests."""
    pass

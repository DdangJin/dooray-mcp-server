"""Exception types whose message is shown to the MCP caller as the tool result."""

from __future__ import annotations

from typing import Any


class ToolError(Exception):
    """Base class: the message is exactly the text the caller sees (isError=true)."""


class InputError(ToolError):
    """The arguments are malformed or form an invalid combination."""


class GuardRefusal(ToolError):
    """A safety guard refused the call before (or instead of) sending it."""


class OwnershipMismatch(GuardRefusal):
    """An id does not belong to the parent object the call named."""


class ResponseShapeError(ToolError):
    """A Dooray response did not have the shape this server's code expects (API drift or a server defect)."""


class DoorayApiError(ToolError):
    """The Dooray API failed: a non-2xx status, or a 2xx whose header reports failure."""

    def __init__(
        self,
        status: int,
        code: int | None,
        api_message: str | None,
        method: str,
        path: str,
        *,
        result: Any = None,
        body_text: str | None = None,
        detail: str | None = None,
    ) -> None:
        self.status = status
        self.code = code
        self.api_message = api_message
        self.method = method.upper()
        self.path = path
        self.result = result
        self.body_text = body_text
        super().__init__(detail if detail is not None else self._compose())

    @property
    def soft(self) -> bool:
        """True when HTTP itself succeeded but the response header reported failure."""
        return 200 <= self.status < 300

    def _compose(self) -> str:
        message = self.api_message or ""
        if self.soft:
            return (
                f"Dooray API answered HTTP {self.status} but reported failure for {self.method} {self.path}: "
                f'resultCode {self.code}, "{message}"'
            )
        text = f"Dooray API returned HTTP {self.status} for {self.method} {self.path}: {message or '(no message)'}"
        if self.code is not None:
            text += f" (resultCode {self.code})"
        return text

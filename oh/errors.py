"""Transport errors, shared by every layer.

Kept in their own module so the CLI can map them without importing the transport
implementations (and so `oh.targets` stays a thin re-export for callers/tests).
"""

from __future__ import annotations

import re
from typing import Any

import httpx


class TargetError(Exception):
    """Any failure talking to a host."""

    def __init__(self, message: str = "", status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class InvalidArgument(TargetError):
    """A value that can't be a conversation id, rejected before any request."""


class AmbiguousId(InvalidArgument):
    """A prefix matched more than one conversation."""

    def __init__(self, prefix: str, matches: list[Any]) -> None:
        super().__init__(f"{prefix!r} matches {len(matches)} conversations")
        self.prefix = prefix
        self.matches = matches


class NotFound(TargetError):
    """The host answered 404."""


class AuthRejected(TargetError):
    """The host rejected the credential."""


class AuthError(TargetError):
    """Login or verification failed (exit code 4)."""


class NotReady(TargetError):
    """The conversation or its sandbox is not in a state that accepts this call."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _validation_messages(detail: list) -> str:
    """FastAPI's validation errors are a list of dicts; keep only their messages.

    A 422 from the app server is `{"detail": [{"loc": [...], "msg": "...", ...}]}`,
    whose repr is unreadable. The `msg` already names what was wrong ("Tag key
    'acpserver' is managed by the server and cannot be changed"), so flatten it.
    """
    messages = []
    for item in detail:
        if isinstance(item, dict):
            message = " ".join(str(item.get("msg") or "").split())
            message = re.sub(r"^Value error,\s*", "", message)
            if message:
                messages.append(message)
    return "; ".join(messages)


def error_detail(response: httpx.Response) -> str:
    """Best-effort human-readable reason from an error response."""
    content_type = response.headers.get("content-type", "")
    if "json" in content_type:
        try:
            body = response.json()
        except ValueError:
            return ""
        if isinstance(body, dict):
            detail = body.get("detail") or body.get("message") or body.get("error") or ""
        else:
            detail = body
        if isinstance(detail, list):
            text = _validation_messages(detail) or repr(detail)
        else:
            text = detail if isinstance(detail, str) else repr(detail)
        return " ".join(text.split())[:200]
    title = re.search(r"<title>(.*?)</title>", response.text or "", re.S | re.I)
    label = " ".join((title.group(1) if title else "").split()) or "non-JSON response"
    return f"{label} (the server returned HTML, not JSON)"


def raise_for_error(response: httpx.Response, path: str) -> None:
    """Map a non-2xx response onto the error hierarchy."""
    if response.status_code in (401, 403):
        detail = error_detail(response)
        # The code travels with the error because the two mean different things to
        # a caller that reads several routes: a 401 is the credential, a 403 is one
        # route's gate, which may be worth a note rather than a failed command.
        raise AuthRejected(
            "credential rejected" + (f": {detail}" if detail else ""),
            status_code=response.status_code,
        )
    if response.status_code == 404:
        detail = error_detail(response)
        raise NotFound(
            f"not found: {path}" + (f": {detail}" if detail else ""),
            status_code=response.status_code,
        )
    if response.status_code in (409, 410, 503):
        detail = error_detail(response)
        raise NotReady(
            f"{path} returned {response.status_code}: {detail or 'not ready'}",
            status_code=response.status_code,
        )
    if response.status_code >= 400:
        detail = error_detail(response)
        suffix = f": {detail}" if detail else ""
        raise TargetError(
            f"{path} returned {response.status_code}{suffix}",
            status_code=response.status_code,
        )

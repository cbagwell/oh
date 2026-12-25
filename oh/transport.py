"""HTTP plumbing shared by `Target` and `Sandbox`.

One place maps httpx failures onto `TargetError`, so a dropped connection is a
clean error whichever request it hit. Redirects are followed by hand: a 3xx to
another origin drops the credential headers instead of forwarding them, because
httpx only strips `Authorization` (not `X-Session-API-Key`) on a cross-origin
hop, and download URLs routinely redirect to signed storage.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from .errors import TargetError
from .errors import raise_for_error as _raise_for_error

DEBUG = False

MAX_REDIRECTS = 3
CREDENTIAL_HEADERS = frozenset({"authorization", "x-session-api-key"})


def set_debug(enabled: bool) -> None:
    """Turn on plane/URL logging (never logs credentials)."""
    global DEBUG
    DEBUG = enabled


def log_request(method: str, url: str) -> None:
    if DEBUG:
        print(f"→ {method} {url}", file=sys.stderr)


def _crossed_origin(current: str, target: str) -> bool:
    return urlsplit(current).netloc != urlsplit(target).netloc


def _redirect(response: httpx.Response, url: str, headers: Mapping[str, str]) -> tuple[str, dict]:
    """Where a redirect goes, with credentials dropped if the origin changes."""
    location = response.headers.get("location") or ""
    target = urljoin(url, location)
    updated = dict(headers)
    if _crossed_origin(url, target):
        updated = {
            key: value for key, value in updated.items() if key.lower() not in CREDENTIAL_HEADERS
        }
    return target, updated


def _timeout_message(method: str, path: str, hint: str) -> str:
    return f"{method} {path} timed out{hint}"


def _require_json(response: httpx.Response, path: str) -> None:
    """A 200 that is not JSON is a wrong host or a captive portal, not an `oh` bug."""
    try:
        response.json()
    except ValueError:
        content_type = response.headers.get("content-type", "no content type")
        raise TargetError(
            f"{path} answered HTTP {response.status_code} with {content_type}, not JSON"
        ) from None


def send(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    params: object = None,
    json_body: dict | None = None,
    files: dict | None = None,
    timeout: object = None,
    path: str = "",
    timeout_hint: str = "",
    reach: str = "",
) -> httpx.Response:
    """One request, mapped onto `TargetError`, following redirects safely."""
    current = url
    current_headers = dict(headers or {})
    for hop in range(MAX_REDIRECTS + 1):
        log_request(method, current)
        try:
            response = client.request(
                method,
                current,
                params=params if hop == 0 else None,
                json=json_body,
                files=files,
                headers=current_headers,
                timeout=timeout,
                follow_redirects=False,
            )
        except httpx.TimeoutException as exc:
            raise TargetError(_timeout_message(method, path, timeout_hint)) from exc
        except httpx.HTTPError as exc:
            raise TargetError(f"cannot reach {reach}: {exc}") from exc
        if not response.is_redirect or not response.headers.get("location"):
            break
        if hop == MAX_REDIRECTS:
            raise TargetError(f"{method} {path} redirected too many times")
        current, current_headers = _redirect(response, current, current_headers)
        if response.status_code == 303:
            method, json_body, files = "GET", None, None
    _raise_for_error(response, path)
    if response.content:
        _require_json(response, path or str(response.request.url))
    return response


@contextmanager
def stream(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    params: object = None,
    timeout: object = None,
    path: str = "",
    timeout_hint: str = "",
    reach: str = "",
) -> Iterator[httpx.Response]:
    """A streaming request, mapped onto `TargetError` like `send`."""
    current = url
    current_headers = dict(headers or {})
    for hop in range(MAX_REDIRECTS + 1):
        log_request(method, current)
        try:
            with client.stream(
                method,
                current,
                params=params if hop == 0 else None,
                headers=current_headers,
                timeout=timeout,
                follow_redirects=False,
            ) as response:
                if response.is_redirect and response.headers.get("location"):
                    if hop == MAX_REDIRECTS:
                        raise TargetError(f"{method} {path} redirected too many times")
                    current, current_headers = _redirect(response, current, current_headers)
                    continue
                if response.status_code >= 400:
                    # The body has not been read yet, and the error path parses it
                    # for the server's detail; read it before mapping the error.
                    response.read()
                _raise_for_error(response, path)
                yield response
                return
        except httpx.TimeoutException as exc:
            raise TargetError(_timeout_message(method, path, timeout_hint)) from exc
        except httpx.HTTPError as exc:
            raise TargetError(f"cannot reach {reach}: {exc}") from exc


def download_name(response: httpx.Response, conversation_id: str) -> str:
    """Filename for a download, taken from content-disposition when present.

    The header is server-controlled: keep only the final path component so a
    hostile or buggy host cannot write outside the requested directory.
    """
    disposition = response.headers.get("content-disposition") or ""
    match = re.search(r'filename="?([^";]+)"?', disposition)
    name = Path(match.group(1)).name if match else ""
    if not name or name in (".", ".."):
        name = f"{conversation_id}.zip"
    return name


def stream_to_file(
    response: httpx.Response, dest: Path, conversation_id: str, chunk_size: int = 1 << 20
) -> Path:
    """Write a streamed response to disk without buffering it in memory."""
    directory = Path(dest).expanduser()
    if directory.exists() and not directory.is_dir():
        raise TargetError(f"{directory} is a file; -o/--output takes a directory")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / download_name(response, conversation_id)
    partial = directory / f".{path.name}.part"
    try:
        with open(partial, "wb") as handle:
            for chunk in response.iter_bytes(chunk_size):
                handle.write(chunk)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    os.replace(partial, path)
    return path

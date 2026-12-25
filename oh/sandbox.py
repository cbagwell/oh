"""The agent server running inside a conversation's sandbox."""

from __future__ import annotations

import io

import httpx

from .config import normalize_url
from .errors import TargetError
from .models import LifecycleOutcome
from .transport import send, stream

#: What `/api/file/archive` may answer with. `octet-stream` covers proxies that
#: relabel the body; anything else is not the archive we asked for.
ARCHIVE_CONTENT_TYPES = frozenset(
    {"application/gzip", "application/x-gzip", "application/octet-stream"}
)


class Sandbox:
    """The agent server running inside a conversation's sandbox.

    Local hosts *are* this server; on cloud the coordinates come from the
    conversation record (`conversation_url` + `session_api_key`).
    """

    # Statuses the loop endpoints act on: /pause and /interrupt need a live
    # loop, /run needs a paused (or idle) one.
    LOOP_STATUSES = ("idle", "running", "paused")

    def __init__(
        self,
        base: str,
        key: str,
        conversation_id: str,
        client: httpx.Client | None = None,
        exposed_urls: dict[str, str] | None = None,
        default_timeout: float = 300.0,
    ) -> None:
        self.base = normalize_url(base)
        self.key = key
        self.conversation_id = conversation_id
        self._client = client
        self._owns = client is None
        # Sandbox work (exec, file transfer) routinely outlives the app server's
        # 30s default, so this layer carries its own budget.
        self.default_timeout = default_timeout
        # Public URLs published by the platform (cloud): {"VSCODE": "...", "AGENT_SERVER": "..."}.
        self.exposed_urls = exposed_urls or {}

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=120.0, follow_redirects=True)
        return self._client

    def close(self) -> None:
        if self._owns and self._client is not None:
            self._client.close()

    def __enter__(self) -> Sandbox:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | list | None = None,
        json_body: dict | None = None,
        files: dict | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        url = f"{self.base}{path}"
        effective = timeout if timeout is not None else self.default_timeout
        return send(
            self.client,
            method,
            url,
            params=params,
            json_body=json_body,
            files=files,
            headers=self._headers(),
            timeout=effective,
            path=path,
            timeout_hint=f" after {effective:g}s in the sandbox",
            reach=f"sandbox at {self.base}",
        )

    # -- workspace operations -------------------------------------------
    def exec(self, command: str, cwd: str | None = None, timeout: float | None = None) -> dict:
        body: dict = {"command": command}
        if cwd:
            body["cwd"] = cwd
        seconds = int(timeout) if timeout else 0
        if seconds > 0:
            body["timeout"] = seconds
        # The server kills the command at `timeout`; the HTTP call must outlive it.
        http_timeout = (seconds + 15) if seconds > 0 else self.default_timeout
        return self._request(
            "POST",
            "/api/bash/execute_bash_command",
            json_body=body,
            timeout=http_timeout,
        ).json()

    def read_file(self, path: str) -> bytes:
        return b"".join(self.iter_file(path))

    def info(self, conversation_id: str) -> dict:
        """The conversation record, as the sandbox's agent server reports it.

        Carries `persistence_dir`, which is where the conversation's store — and its
        `subagents/` tree — lives. The cloud app server does not report it, so this is
        the one lookup that answers on both planes.
        """
        return self._request("GET", f"/api/conversations/{conversation_id}").json()

    def _headers(self) -> dict[str, str]:
        return {"X-Session-API-Key": self.key} if self.key else {}

    def iter_file(self, path: str, chunk_size: int = 1 << 20):
        """Yield a sandbox file in chunks (never buffers the whole file)."""
        with stream(
            self.client,
            "GET",
            f"{self.base}/api/file/download",
            params={"path": path},
            headers=self._headers(),
            timeout=self.default_timeout,
            path="/api/file/download",
            timeout_hint=f" after {self.default_timeout:g}s",
            reach=f"sandbox at {self.base}",
        ) as response:
            yield from response.iter_bytes(chunk_size)

    def iter_archive(self, path: str, archive_format: str = "tar.gz", chunk_size: int = 1 << 20):
        """Yield a sandbox directory archive in chunks.

        `/api/file/archive` answers `application/gzip`, so it cannot go through
        `_request` (which insists on JSON); `stream` is the same path `iter_file`
        takes. A missing directory is a 404, which `stream` raises as `NotFound`, and
        a 2xx that is not an archive (a captive portal, a proxy error page) is refused
        the way `_require_json` refuses a non-JSON answer, so the caller never parses
        an HTML body as a tarball.
        """
        with stream(
            self.client,
            "GET",
            f"{self.base}/api/file/archive",
            params={"path": path, "format": archive_format},
            headers=self._headers(),
            timeout=self.default_timeout,
            path="/api/file/archive",
            timeout_hint=f" after {self.default_timeout:g}s",
            reach=f"sandbox at {self.base}",
        ) as response:
            content_type = response.headers.get("content-type", "").split(";")[0].strip()
            if content_type and content_type not in ARCHIVE_CONTENT_TYPES:
                raise TargetError(
                    f"/api/file/archive answered HTTP {response.status_code} with "
                    f"{content_type}, not an archive"
                )
            yield from response.iter_bytes(chunk_size)

    def upload_file(self, path: str, fileobj) -> None:
        """Upload from a file-like object, streaming rather than reading it whole."""
        self._request(
            "POST",
            "/api/file/upload",
            params={"path": path},
            files={"file": ("upload", fileobj, "application/octet-stream")},
        )

    def write_file(self, path: str, data: bytes) -> None:
        self.upload_file(path, io.BytesIO(data))

    # -- agent loop ------------------------------------------------------
    # /pause lets the current step finish; /interrupt cancels the in-flight
    # request. Both answer 200 without transitioning anything when there is no
    # loop to act on, so the status is checked first.
    def _execution_status(self, conversation_id: str) -> str:
        item = self._request("GET", f"/api/conversations/{conversation_id}").json()
        return (item.get("execution_status") or "").lower()

    def pause(self, conversation_id: str) -> LifecycleOutcome:
        status = self._execution_status(conversation_id)
        if status not in self.LOOP_STATUSES:
            return LifecycleOutcome(
                False, f"nothing to pause: the conversation is {status or 'unknown'}"
            )
        self._request("POST", f"/api/conversations/{conversation_id}/pause")
        if status == "running":
            return LifecycleOutcome(True, "the current step finishes first")
        return LifecycleOutcome(True)

    def resume(self, conversation_id: str) -> LifecycleOutcome:
        # /run starts the loop, so it only makes sense from paused (or idle with
        # a queued message); a finished conversation needs a new message instead.
        status = self._execution_status(conversation_id)
        if status not in ("paused", "idle"):
            return LifecycleOutcome(
                False,
                f"nothing to resume: the conversation is {status or 'unknown'}; "
                "send it a message with `oh conv send`",
            )
        self._request("POST", f"/api/conversations/{conversation_id}/run")
        return LifecycleOutcome(True)

    def interrupt(self, conversation_id: str) -> LifecycleOutcome:
        # With no run in progress the server falls back to a plain pause.
        status = self._execution_status(conversation_id)
        if status not in self.LOOP_STATUSES:
            return LifecycleOutcome(
                False, f"nothing to interrupt: the conversation is {status or 'unknown'}"
            )
        self._request("POST", f"/api/conversations/{conversation_id}/interrupt")
        return LifecycleOutcome(True)

    def vscode_url(self) -> str | None:
        # The platform publishes a public editor URL; the agent server only knows
        # the sandbox-internal one (localhost:<port>), which is useless outside it.
        if self.exposed_urls.get("VSCODE"):
            return self.exposed_urls["VSCODE"]
        payload = self._request("GET", "/api/vscode/url").json()
        return payload.get("url") if isinstance(payload, dict) else None

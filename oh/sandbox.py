"""The agent server running inside a conversation's sandbox."""

from __future__ import annotations

import io
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from .config import normalize_url
from .errors import InvalidArgument, TargetError
from .models import LifecycleOutcome
from .transport import send, stream

#: What `/api/file/archive` may answer with. `octet-stream` covers proxies that
#: relabel the body; anything else is not the archive we asked for.
ARCHIVE_CONTENT_TYPES = frozenset(
    {"application/gzip", "application/x-gzip", "application/octet-stream"}
)


def _editor_token(url: str | None) -> str | None:
    """The `tkn` an agent-server `/api/vscode/url` answer advertises."""
    if not isinstance(url, str) or not url:
        return None
    return dict(parse_qsl(urlsplit(url).query)).get("tkn") or None


def _with_editor_token(url: str, token: str) -> str:
    """`url` carrying `token` as its `tkn`, every other query value untouched.

    Mirrors `withEditorToken` in the web UI: the editor's proxy hands out a
    cookie and redirects for `?tkn=`, so the parameter leads the query.
    """
    parts = urlsplit(url)
    query = [("tkn", token)]
    query.extend(
        (name, value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
        if name != "tkn"
    )
    return urlunsplit(parts._replace(query=urlencode(query)))


def parse_vscode_base(value: str) -> str:
    """A `--vscode-base` value, normalised, as an origin plus optional path.

    A query or fragment is refused rather than silently dropped: only scheme,
    host and path can survive into the printed URL.
    """
    base = normalize_url(value)
    parts = urlsplit(base)
    if parts.query or parts.fragment:
        raise InvalidArgument(
            f"--vscode-base {value!r} must be an origin, optionally with the "
            "editor's path; drop the query and fragment"
        )
    return base


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _served_at(url: str, base: str) -> str:
    """`url` moved to `base`'s origin, keeping the path the server served it at.

    The agent server appends its own `vscode_base_path` to whatever origin it is
    given (`VSCodeService.get_vscode_url`), and the deployment in front of it —
    agent-canvas routes `<origin>/vscode` to the editor port — is the only thing
    that knows that origin. Swapping the origin and keeping the path means the
    prefix can never be doubled or invented; a path the server does not serve is
    refused instead of guessed at, since it would 404.
    """
    target = urlsplit(base)
    served = urlsplit(url)
    served_path = served.path.rstrip("/") or "/"
    if target.path.rstrip("/") not in ("", served_path):
        raise InvalidArgument(
            f"--vscode-base {base} has the path {target.path!r}, but this editor "
            f"is served at {served_path!r}; pass {target.scheme}://{target.netloc} "
            f"or {target.scheme}://{target.netloc}{served_path.rstrip('/')}"
        )
    return urlunsplit(served._replace(scheme=target.scheme, netloc=target.netloc))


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
        working_dir: str | None = None,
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
        # The conversation's own workspace, which is the folder its editor should
        # open; without it `/api/vscode/url` falls back to a relative `workspace`.
        self.working_dir = working_dir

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

    def vscode_url(self, base: str | None = None) -> str | None:
        """The sandbox editor's URL, carrying the editor's own `tkn`.

        The public URL the platform publishes ("exposed URL") is the one the
        browser can reach, but its `tkn` is the sandbox's *session API key* —
        what the editor accepted as its connection token before the switch to
        code-server, and the proxy now answers 401 to. Only the running editor
        knows the token it was started with, so the public URL keeps its host
        and `folder` and takes the `tkn` of the agent server's own
        `/api/vscode/url`, as the web UI does.

        A local host has no exposed URL, so the origin is the one the call above
        just succeeded against: a browser reaches the same one, and a container
        that does not publish the editor's port routes `<origin><path>` to it.
        Scheme, host and port come from `self.base` and the path, `tkn` and
        `folder` stay what the server answered, so no prefix is invented or
        doubled — the rewrite the UI makes with
        `base_url=window.location.origin`.

        The gate is the prefix itself: a server that advertises one
        (`<port>/vscode/?tkn=…`, which is what a container serves) is assumed to
        be fronted by the origin `oh` was given. One that advertises none
        (`<port>/?tkn=…`, a bare agent server with no `vscode_base_path`) keeps
        its own URL — that port is reachable where `oh` runs, and there is no
        editor path at the origin to point at. `--vscode-base` names an origin
        `oh` was not given either way.
        """
        params = {"workspace_dir": self.working_dir} if self.working_dir else None
        payload = self._request("GET", "/api/vscode/url", params=params).json()
        internal = payload.get("url") if isinstance(payload, dict) else None
        public = self.exposed_urls.get("VSCODE")
        if public:
            token = _editor_token(internal)
            if not token:
                return None
            url = _with_editor_token(public, token)
        elif isinstance(internal, str) and internal:
            url = internal
        else:
            return None
        # Only a server that advertises a prefix is assumed to be fronted by the
        # origin `oh` was given; without one there is no editor path to point at
        # and its own port is reachable where `oh` runs.
        fronted = bool(urlsplit(url).path.strip("/"))
        base = base or (_origin(self.base) if fronted and not public else None)
        return _served_at(url, base) if base else url

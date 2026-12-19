"""Authentication: kind probing, credential discovery, device flow, verification.

Kind inference is pre-auth and unambiguous:

  GET /server_info      200 + JSON with a version  -> local (agent server)
  GET /api/v1/users/me  401/403 (or 200)           -> cloud (app server)

A 401 proves the cloud route exists; the key just hasn't been presented yet.
"""

from __future__ import annotations

import os
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path

import httpx

from .config import LOCAL_CANDIDATES, Host, normalize_url
from .errors import AuthError, TargetError

SESSION_KEY_ENV = "LOCAL_BACKEND_API_KEY"
SESSION_KEY_FILE = Path("~/.openhands/agent-canvas/api-key.txt")
DEFAULT_LOCAL_KEY_PATH_ENV = "OH_SESSION_API_KEY_PATH"


def local_key_candidates() -> list[tuple[str, str]]:
    """Ordered (source, key) pairs for a local agent-server session key."""
    found: list[tuple[str, str]] = []
    env_key = os.environ.get(SESSION_KEY_ENV)
    if env_key:
        found.append((f"env:{SESSION_KEY_ENV}", env_key.strip()))
    override = os.environ.get(DEFAULT_LOCAL_KEY_PATH_ENV)
    paths = [Path(override).expanduser()] if override else []
    paths.append(SESSION_KEY_FILE.expanduser())
    for path in paths:
        try:
            key = path.read_text().strip()
        except OSError:
            continue
        if key:
            found.append((f"file:{path}", key))
    return found


def discover_local_key() -> tuple[str, str] | None:
    found = local_key_candidates()
    return found[0] if found else None


def resolve_key(host: Host) -> str | None:
    """Current credential for a host, honouring file/env indirection."""
    source = host.source or ""
    if source.startswith("file:"):
        try:
            return Path(source[5:]).expanduser().read_text().strip() or None
        except OSError:
            return None
    if source.startswith("env:"):
        return os.environ.get(source[4:]) or None
    return host.api_key


def auth_headers(host: Host, key: str | None) -> dict[str, str]:
    if not key:
        return {}
    if host.kind == "cloud":
        return {"Authorization": f"Bearer {key}"}
    return {"X-Session-API-Key": key}


def probe(client: httpx.Client, url: str) -> tuple[str | None, dict]:
    """Return ("local"|"cloud"|None, detail) for a base URL."""
    base = normalize_url(url)
    try:
        response = client.get(f"{base}/server_info")
        if response.status_code == 200:
            try:
                body = response.json()
            except ValueError:
                body = None
            if isinstance(body, dict) and body.get("version"):
                return "local", body
    except httpx.HTTPError:
        pass
    try:
        response = client.get(f"{base}/api/v1/users/me")
        if response.status_code in (401, 403):
            # The route exists and wants credentials: this is a cloud app server.
            return "cloud", _json_or_empty(response)
        if response.status_code == 200:
            body = _json_or_empty(response)
            if body:
                return "cloud", body
    except httpx.HTTPError:
        pass
    return None, {}


def _json_or_empty(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def find_local_hosts(client: httpx.Client) -> list[tuple[str, dict]]:
    candidates: list[str] = []
    env_base = os.environ.get("AGENT_CANVAS_BACKEND")
    for url in [env_base, *LOCAL_CANDIDATES]:
        if url and url not in candidates:
            candidates.append(url)
    found: list[tuple[str, dict]] = []
    for url in candidates:
        kind, detail = probe(client, url)
        if kind == "local":
            found.append((normalize_url(url), detail))
    return found


def verify(
    host: Host,
    key: str | None = None,
    timeout: float = 20.0,
    client: httpx.Client | None = None,
) -> dict:
    """Check the credential against the host and return what we learned."""
    key = key if key is not None else resolve_key(host)
    base = normalize_url(host.host)
    owns_client = client is None
    client = client or httpx.Client(timeout=timeout, follow_redirects=True)
    try:
        if host.kind == "cloud":
            if not key:
                raise AuthError(f"no credential for cloud host {host.name!r}")
            response = client.get(f"{base}/api/v1/users/me", headers=auth_headers(host, key))
            if response.status_code in (401, 403):
                raise AuthError(f"cloud key rejected by {base}")
            if response.status_code >= 400:
                raise AuthError(f"{base}/api/v1/users/me returned {response.status_code}")
            body = response.json() if response.content else {}
            # `/saas` is a top-level route (not under /api/v1); best effort.
            is_saas = None
            try:
                probe_saas = client.get(f"{base}/saas")
                if probe_saas.status_code == 200:
                    payload = probe_saas.json()
                    if isinstance(payload, dict):
                        is_saas = payload.get("saas")
            except (httpx.HTTPError, ValueError):
                pass
            return {"kind": "cloud", "user": body, "is_saas": is_saas}

        headers = auth_headers(host, key)
        response = client.get(f"{base}/api/settings", headers=headers)
        if response.status_code in (401, 403):
            raise AuthError(f"session key rejected by {base}")
        if response.status_code >= 400:
            raise AuthError(f"{base}/api/settings returned {response.status_code}")
        info = client.get(f"{base}/server_info", headers=headers).json()
        return {
            "kind": "local",
            "version": info.get("version"),
            "title": info.get("title"),
            "idle": info.get("idle_time"),
        }
    except httpx.HTTPError as exc:
        raise TargetError(f"cannot reach {base}: {exc}") from exc
    except ValueError as exc:
        raise TargetError(f"{base} answered with something that is not JSON") from exc
    finally:
        if owns_client:
            client.close()


def device_login(
    url: str,
    *,
    echo: Callable[[str], None] = print,
    open_browser: bool = True,
    timeout: float | None = None,
    client: httpx.Client | None = None,
) -> str:
    """OAuth 2.0 device flow (RFC 8628). Returns the API key."""
    base = normalize_url(url)
    owns_client = client is None
    client = client or httpx.Client(timeout=30.0, follow_redirects=True)
    try:
        try:
            start = client.post(f"{base}/oauth/device/authorize", json={})
        except httpx.HTTPError as exc:
            raise AuthError(f"cannot reach {base}: {exc}") from exc
        if start.status_code >= 400:
            raise AuthError(
                f"{base}/oauth/device/authorize returned {start.status_code}; "
                "this host may not support device flow (use --api-key)"
            )
        auth = start.json()

        complete = auth.get("verification_uri_complete") or auth.get("verification_uri")
        echo(f"Open {complete} and confirm the code: {auth.get('user_code')}")
        if open_browser and auth.get("verification_uri_complete"):
            try:
                webbrowser.open(auth["verification_uri_complete"])
            except Exception:  # pragma: no cover - best effort
                pass

        interval = float(auth.get("interval") or 5)
        deadline = time.time() + float(timeout or auth.get("expires_in") or 600)
        while time.time() < deadline:
            try:
                response = client.post(
                    f"{base}/oauth/device/token", data={"device_code": auth["device_code"]}
                )
            except httpx.HTTPError as exc:
                raise AuthError(f"network error while polling: {exc}") from exc
            if response.status_code == 200:
                token = response.json().get("access_token")
                if not token:
                    raise AuthError("device flow returned no access_token")
                return token
            try:
                error = response.json()
            except ValueError:
                error = {}
            code = error.get("error")
            if code == "authorization_pending":
                time.sleep(interval)
                continue
            if code == "slow_down":
                interval = float(error.get("interval") or interval + 5)
                time.sleep(interval)
                continue
            raise AuthError(
                f"device login failed: {code or response.status_code}"
                f"{': ' + error['error_description'] if error.get('error_description') else ''}"
            )
        raise AuthError("device login timed out")
    finally:
        if owns_client:
            client.close()

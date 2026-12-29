import httpx
import pytest

from oh import auth as authlib
from oh.config import Host


def make_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_probe_local():
    def handler(request):
        if request.url.path == "/server_info":
            return httpx.Response(
                200, json={"version": "1.72.0", "title": "OpenHands Agent Server"}
            )
        return httpx.Response(404, json={"detail": "Not Found"})

    with make_client(handler) as client:
        kind, detail = authlib.probe(client, "http://localhost:8000")
    assert kind == "local"
    assert detail["version"] == "1.72.0"


def test_probe_cloud_uses_401_as_proof():
    def handler(request):
        if request.url.path == "/server_info":
            return httpx.Response(404, json={"detail": "Not Found"})
        if request.url.path == "/api/v1/users/me":
            return httpx.Response(401, json={"detail": "Not authenticated"})
        return httpx.Response(404)

    with make_client(handler) as client:
        kind, _ = authlib.probe(client, "https://app.all-hands.dev")
    assert kind == "cloud"


def test_probe_neither():
    def handler(request):
        return httpx.Response(404, json={"detail": "Not Found"})

    with make_client(handler) as client:
        kind, detail = authlib.probe(client, "http://example.com")
    assert kind is None
    assert detail == {}


def test_html_200_is_not_a_local_host():
    def handler(request):
        return httpx.Response(200, text="<html>spa</html>", headers={"content-type": "text/html"})

    with make_client(handler) as client:
        kind, _ = authlib.probe(client, "http://example.com")
    assert kind is None


def test_local_candidates_offer_only_the_ingress():
    """18000 is the agent server's own port: REST works there, `/vscode` does not."""
    from oh.config import LOCAL_CANDIDATES

    assert LOCAL_CANDIDATES == ("http://localhost:8000",)


def test_find_local_hosts_picks_first_match():
    seen = []

    def handler(request):
        seen.append(request.url.port)
        if request.url.host == "localhost" and request.url.port == 8000:
            if request.url.path == "/server_info":
                return httpx.Response(200, json={"version": "1.0"})
        return httpx.Response(404, json={})

    with make_client(handler) as client:
        found = authlib.find_local_hosts(client)
    assert [url for url, _ in found] == ["http://localhost:8000"]
    assert 18000 not in seen, "the bare agent server is reached only by an explicit --host"


def test_find_local_hosts_ignores_a_live_agent_server_on_18000():
    """Even one that answers `/server_info` there is not suggested."""

    def handler(request):
        if request.url.port == 18000 and request.url.path == "/server_info":
            return httpx.Response(200, json={"version": "1.0"})
        return httpx.Response(404, json={})

    with make_client(handler) as client:
        assert authlib.find_local_hosts(client) == []
        # Explicit `--host` support is untouched: probing it still works.
        kind, detail = authlib.probe(client, "http://localhost:18000")
    assert kind == "local"
    assert detail["version"] == "1.0"


def test_resolve_key_file_and_env(tmp_path, monkeypatch):
    key_file = tmp_path / "api-key.txt"
    key_file.write_text("from-file\n")
    host = Host(name="h", kind="local", host="http://x", source=f"file:{key_file}")
    assert authlib.resolve_key(host) == "from-file"

    monkeypatch.setenv("SOME_TOKEN", "from-env")
    host.source = "env:SOME_TOKEN"
    assert authlib.resolve_key(host) == "from-env"

    host.source = None
    host.api_key = "inline"
    assert authlib.resolve_key(host) == "inline"


def test_local_key_candidates_prefers_env(tmp_path, monkeypatch):
    key_file = tmp_path / "key.txt"
    key_file.write_text("file-key")
    monkeypatch.setenv("LOCAL_BACKEND_API_KEY", "env-key")
    monkeypatch.setenv("OH_SESSION_API_KEY_PATH", str(key_file))
    candidates = authlib.local_key_candidates()
    assert candidates[0] == ("env:LOCAL_BACKEND_API_KEY", "env-key")
    assert candidates[1] == (f"file:{key_file}", "file-key")


def test_device_login_polls_until_authorized(monkeypatch):
    calls = {"token": 0}

    def handler(request):
        if request.url.path == "/oauth/device/authorize":
            return httpx.Response(
                200,
                json={
                    "device_code": "dev-123",
                    "user_code": "ABCD-EFGH",
                    "verification_uri": "https://cloud/device",
                    "verification_uri_complete": "https://cloud/device?code=ABCD-EFGH",
                    "expires_in": 60,
                    "interval": 0,
                },
            )
        if request.url.path == "/oauth/device/token":
            calls["token"] += 1
            if calls["token"] == 1:
                return httpx.Response(400, json={"error": "authorization_pending"})
            return httpx.Response(200, json={"access_token": "api-key-123", "token_type": "Bearer"})
        return httpx.Response(404)

    monkeypatch.setattr(authlib.time, "sleep", lambda _seconds: None)
    messages = []
    with make_client(handler) as client:
        key = authlib.device_login(
            "https://app.all-hands.dev",
            echo=messages.append,
            open_browser=False,
            client=client,
        )
    assert key == "api-key-123"
    assert calls["token"] == 2
    assert "ABCD-EFGH" in messages[0]


def test_device_login_reports_denial():
    def handler(request):
        if request.url.path == "/oauth/device/authorize":
            return httpx.Response(
                200,
                json={
                    "device_code": "d",
                    "user_code": "u",
                    "verification_uri": "https://cloud/device",
                    "verification_uri_complete": "https://cloud/device?code=u",
                    "expires_in": 60,
                    "interval": 0,
                },
            )
        return httpx.Response(
            400, json={"error": "access_denied", "error_description": "user said no"}
        )

    with make_client(handler) as client:
        with pytest.raises(authlib.AuthError) as exc:
            authlib.device_login(
                "https://cloud", echo=lambda _m: None, open_browser=False, client=client
            )
    assert "access_denied" in str(exc.value)
    assert "user said no" in str(exc.value)


def test_verify_cloud_accepts_200_and_rejects_401():
    host = Host(name="c", kind="cloud", host="https://cloud", api_key="k")

    def ok(request):
        if request.url.path == "/saas":
            return httpx.Response(200, json={"saas": True})
        assert request.headers["authorization"] == "Bearer k"
        return httpx.Response(200, json={"email": "a@b.c"})

    with make_client(ok) as client:
        info = authlib.verify(host, client=client)
    assert info["kind"] == "cloud"
    assert info["is_saas"] is True

    def denied(request):
        return httpx.Response(401, json={"detail": "nope"})

    with make_client(denied) as client:
        with pytest.raises(authlib.AuthError):
            authlib.verify(host, client=client)


def test_verify_local_uses_session_header():
    host = Host(name="l", kind="local", host="http://localhost:8000", api_key="sess")

    def handler(request):
        assert request.headers.get("x-session-api-key") == "sess"
        if request.url.path == "/api/settings":
            return httpx.Response(200, json={})
        if request.url.path == "/server_info":
            return httpx.Response(
                200, json={"version": "1.72.0", "title": "OpenHands Agent Server"}
            )
        return httpx.Response(404)

    with make_client(handler) as client:
        info = authlib.verify(host, client=client)
    assert info["version"] == "1.72.0"

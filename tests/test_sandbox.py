import json

import httpx
import pytest

from oh.config import Host
from oh.targets import CloudTarget, LocalTarget, NotReady, Sandbox


def make_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def cloud_host():
    return Host(name="cloud", kind="cloud", host="https://cloud", api_key="k")


def local_host():
    return Host(name="local", kind="local", host="http://localhost:8000", api_key="s")


def test_sandbox_exec_posts_command():
    captured = {}

    def handler(request):
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.read())
        captured["key"] = request.headers.get("x-session-api-key")
        return httpx.Response(200, json={"exit_code": 0, "stdout": "hi\n", "stderr": None})

    with make_client(handler) as client:
        sandbox = Sandbox("https://sbx", "sk", "c1", client=client)
        result = sandbox.exec("echo hi", cwd="/tmp", timeout=5)

    assert result["stdout"] == "hi\n"
    assert captured["path"] == "/api/bash/execute_bash_command"
    assert captured["body"] == {"command": "echo hi", "cwd": "/tmp", "timeout": 5}
    assert captured["key"] == "sk"


def test_sandbox_exec_timeout_outlives_server_timeout():
    """The HTTP call must not be capped by the app server's 30s client default."""
    captured = {}

    class FakeClient:
        def request(self, method, url, **kwargs):
            captured.update(kwargs)
            return httpx.Response(200, json={"exit_code": 0, "stdout": "", "stderr": None})

    sandbox = Sandbox("https://sbx", "sk", "c1", client=FakeClient())
    sandbox.exec("sleep 40", timeout=45)
    assert captured["timeout"] >= 45

    sandbox.exec("echo hi")
    assert captured["timeout"] == sandbox.default_timeout


def test_sandbox_file_roundtrip():
    seen = {}

    def handler(request):
        if request.method == "GET":
            seen["params"] = dict(request.url.params)
            return httpx.Response(200, content=b"payload")
        seen["content_type"] = request.headers.get("content-type", "")
        seen["body"] = request.read()
        return httpx.Response(200, json={})

    with make_client(handler) as client:
        sandbox = Sandbox("https://sbx", "sk", "c1", client=client)
        assert sandbox.read_file("/work/a.txt") == b"payload"
        sandbox.write_file("/work/a.txt", b"new-bytes")

    assert seen["params"]["path"] == "/work/a.txt"
    assert seen["content_type"].startswith("multipart/form-data")
    assert b"new-bytes" in seen["body"]


def test_sandbox_vscode_prefers_public_url():
    sandbox = Sandbox("https://sbx", "sk", "c1", exposed_urls={"VSCODE": "https://public/?tkn=1"})
    assert sandbox.vscode_url() == "https://public/?tkn=1"


def test_sandbox_vscode_falls_back_to_agent_server():
    def handler(request):
        return httpx.Response(200, json={"url": "http://localhost:60001/?tkn=x"})

    with make_client(handler) as client:
        sandbox = Sandbox("https://sbx", "sk", "c1", client=client)
        assert sandbox.vscode_url() == "http://localhost:60001/?tkn=x"


CONV = {
    "id": "c1",
    "sandbox_id": "sbx1",
    "sandbox_status": "RUNNING",
    "conversation_url": "https://rt.example/api/conversations/c1",
    "session_api_key": "sk1",
}


def test_cloud_sandbox_handoff():
    def handler(request):
        if request.url.path == "/api/v1/app-conversations":
            return httpx.Response(200, json=[CONV])
        if request.url.path == "/api/v1/sandboxes":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "sbx1",
                        "exposed_urls": [
                            {"name": "VSCODE", "url": "https://vscode.example/?tkn=1"}
                        ],
                    }
                ],
            )
        return httpx.Response(404, json={})

    with make_client(handler) as client:
        sandbox = CloudTarget(cloud_host(), client).sandbox("c1")

    assert sandbox.base == "https://rt.example"
    assert sandbox.key == "sk1"
    assert sandbox.exposed_urls["VSCODE"] == "https://vscode.example/?tkn=1"


def test_cloud_sandbox_not_running_raises_not_ready():
    conv = {
        "id": "c1",
        "sandbox_id": "sb1",
        "sandbox_status": "PAUSED",
        "conversation_url": None,
    }

    def handler(request):
        return httpx.Response(200, json=[conv])

    with make_client(handler) as client:
        with pytest.raises(NotReady) as exc:
            CloudTarget(cloud_host(), client).sandbox("c1")
    assert exc.value.status_code == 409
    assert "oh conv start c1" in str(exc.value)


def test_local_sandbox_uses_host_credentials():
    def handler(request):
        return httpx.Response(200, json={"id": "c1", "execution_status": "idle"})

    with make_client(handler) as client:
        sandbox = LocalTarget(local_host(), client).sandbox("c1")

    assert sandbox.base == "http://localhost:8000"
    assert sandbox.key == "s"


def test_sandbox_record_tolerates_failure():
    def handler(request):
        return httpx.Response(500, json={"detail": "boom"})

    with make_client(handler) as client:
        assert CloudTarget(cloud_host(), client).sandbox_record("sbx1") == {}


def test_sandbox_record_tolerates_a_null_row():
    """The endpoint can answer `[null]`; callers unpack the dict, so give them one."""

    def handler(request):
        return httpx.Response(200, json=[None])

    with make_client(handler) as client:
        assert CloudTarget(cloud_host(), client).sandbox_record("sbx1") == {}

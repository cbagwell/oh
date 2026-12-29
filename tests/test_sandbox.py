import json

import httpx
import pytest

from oh.config import Host
from oh.targets import CloudTarget, InvalidArgument, LocalTarget, NotReady, Sandbox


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


def test_sandbox_vscode_cloud_swaps_the_session_key_for_the_editor_token():
    """The shape `conv open --vscode` prints on cloud.

    The exposed URL's `tkn` is the sandbox session API key, which the editor's
    proxy 401s; the public host and `folder` stay, the `tkn` comes from the
    agent server's own `/api/vscode/url`.
    """
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["key"] = request.headers.get("x-session-api-key")
        return httpx.Response(
            200,
            json={"url": "http://localhost:60001/vscode/?tkn=editor-token&folder=workspace"},
        )

    exposed = (
        "https://vscode-lxqwedasixbvbnni.prod-runtime.all-hands.dev/"
        "?tkn=session-api-key&folder=%2Fworkspace%2Fproject"
    )
    with make_client(handler) as client:
        sandbox = Sandbox(
            "https://sbx", "sk", "c1", client=client, exposed_urls={"VSCODE": exposed}
        )
        url = sandbox.vscode_url()

    assert url == (
        "https://vscode-lxqwedasixbvbnni.prod-runtime.all-hands.dev/"
        "?tkn=editor-token&folder=%2Fworkspace%2Fproject"
    )
    assert "session-api-key" not in url
    assert seen == {"path": "/api/vscode/url", "key": "sk"}


def test_sandbox_vscode_cloud_without_an_editor_token_has_no_url():
    """No editor, or one that advertises no token: nothing openable, not a 401 link."""

    def handler(request):
        return httpx.Response(200, json={"url": None})

    with make_client(handler) as client:
        sandbox = Sandbox(
            "https://sbx",
            "sk",
            "c1",
            client=client,
            exposed_urls={"VSCODE": "https://public/?tkn=k"},
        )
        assert sandbox.vscode_url() is None


def test_sandbox_vscode_public_url_without_a_tkn_gains_one():
    def handler(request):
        return httpx.Response(200, json={"url": "http://localhost:60001/?tkn=editor-token"})

    with make_client(handler) as client:
        sandbox = Sandbox(
            "https://sbx",
            "sk",
            "c1",
            client=client,
            exposed_urls={"VSCODE": "https://public/?folder=%2Fworkspace"},
        )
        url = sandbox.vscode_url()

    assert url == "https://public/?tkn=editor-token&folder=%2Fworkspace"


def test_sandbox_vscode_base_is_an_origin():
    """`--vscode-base` swaps the origin only; the served path comes with it.

    A container that routes `<origin>/vscode` to the editor port is the setup
    this is for: the agent server's own answer says the editor lives at
    `/vscode` and the deployment says which origin serves it.
    """
    editor_url = "http://localhost:19000/vscode/?tkn=editor-token&folder=%2Fworkspace"

    def handler(request):
        return httpx.Response(200, json={"url": editor_url})

    with make_client(handler) as client:
        sandbox = Sandbox(
            "http://localhost:18000",
            "sk",
            "c1",
            client=client,
            working_dir="/workspace",
        )
        url = sandbox.vscode_url("http://localhost:8000")

    assert url == "http://localhost:8000/vscode/?tkn=editor-token&folder=%2Fworkspace"


def test_sandbox_vscode_base_accepts_the_served_path():
    """`http://host/vscode` normalises to the same URL as `http://host`."""
    editor_url = "http://localhost:19000/vscode/?tkn=editor-token&folder=%2Fworkspace"

    def handler(request):
        return httpx.Response(200, json={"url": editor_url})

    with make_client(handler) as client:
        sandbox = Sandbox("http://localhost:18000", "sk", "c1", client=client)
        with_base = sandbox.vscode_url("http://localhost:8000")
        with_path = sandbox.vscode_url("http://localhost:8000/vscode")

    assert with_path == with_base
    assert with_path == "http://localhost:8000/vscode/?tkn=editor-token&folder=%2Fworkspace"


def test_sandbox_vscode_base_refuses_a_path_the_editor_is_not_served_at():
    """A prefix `oh` would have to invent is refused, not guessed at."""

    def handler(request):
        return httpx.Response(200, json={"url": "http://localhost:19000/vscode/?tkn=t"})

    with make_client(handler) as client:
        sandbox = Sandbox("http://localhost:18000", "sk", "c1", client=client)
        with pytest.raises(InvalidArgument) as exc:
            sandbox.vscode_url("http://localhost:8000/editor")

    assert "'/editor'" in str(exc.value)
    assert "'/vscode'" in str(exc.value)
    assert "http://localhost:8000/vscode" in str(exc.value)


def test_sandbox_vscode_base_keeps_the_exposed_path_on_cloud():
    """One flag, both planes: cloud keeps the exposed path and its folder."""
    exposed = (
        "https://vscode-abc.prod-runtime.all-hands.dev/vscode/"
        "?tkn=session-api-key&folder=%2Fworkspace%2Fproject"
    )

    def handler(request):
        return httpx.Response(200, json={"url": "http://localhost:60001/vscode/?tkn=editor-token"})

    with make_client(handler) as client:
        sandbox = Sandbox("https://rt", "sk", "c1", client=client, exposed_urls={"VSCODE": exposed})
        url = sandbox.vscode_url("https://editor.example.com")

    assert url == (
        "https://editor.example.com/vscode/?tkn=editor-token&folder=%2Fworkspace%2Fproject"
    )


def test_sandbox_vscode_local_keeps_its_own_port_without_a_prefix():
    """A server advertising no prefix keeps its own URL: nothing is fronted.

    `http://localhost:<port>/?tkn=…` is what a bare agent server answers when no
    `vscode_base_path` is configured — its port is reachable where `oh` runs and
    the origin `oh` was given mounts no editor path, so rewriting would 404.
    """
    seen = {}

    def handler(request):
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"url": "http://localhost:60001/?tkn=x"})

    with make_client(handler) as client:
        sandbox = Sandbox("https://sbx", "sk", "c1", client=client)
        assert sandbox.vscode_url() == "http://localhost:60001/?tkn=x"

    assert seen["params"] == {}


def test_sandbox_vscode_local_opens_the_conversations_workspace():
    """The folder is the record's, not the endpoint's relative `workspace` default."""
    seen = {}

    def handler(request):
        seen["params"] = dict(request.url.params)
        return httpx.Response(
            200,
            json={"url": "http://localhost:19000/vscode/?tkn=t&folder=%2Fworkspace%2Fproject"},
        )

    with make_client(handler) as client:
        sandbox = Sandbox(
            "http://localhost:8000",
            "sk",
            "c1",
            client=client,
            working_dir="/workspace/project",
        )
        url = sandbox.vscode_url()

    assert seen["params"] == {"workspace_dir": "/workspace/project"}
    assert url == "http://localhost:8000/vscode/?tkn=t&folder=%2Fworkspace%2Fproject"


def test_sandbox_vscode_local_rewrites_to_the_host_origin():
    """The container rule: origin from the host `oh` was given, path from the answer.

    The agent server answers with its own internal editor port, which a
    container does not publish; the origin that just served `/api/vscode/url` is
    the one a browser reaches and the one that routes the editor's path.
    """
    seen = []
    editor_url = "http://localhost:19000/vscode/?tkn=editor-token&folder=%2Fworkspace%2Fproject"

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"url": editor_url})

    with make_client(handler) as client:
        sandbox = Sandbox("http://localhost:8000", "sk", "c1", client=client)
        url = sandbox.vscode_url()

    assert url == "http://localhost:8000/vscode/?tkn=editor-token&folder=%2Fworkspace%2Fproject"
    # One request: the rewrite is arithmetic, not another call.
    assert seen == ["http://localhost:8000/api/vscode/url"]


def test_sandbox_vscode_local_rewrites_a_named_host_and_port():
    """Scheme, host and a non-default port all come from the configured host."""

    def handler(request):
        return httpx.Response(200, json={"url": "http://localhost:19000/vscode/?tkn=t&folder=%2Fw"})

    with make_client(handler) as client:
        sandbox = Sandbox("https://build-host.example:8443", "sk", "c1", client=client)
        assert sandbox.vscode_url() == ("https://build-host.example:8443/vscode/?tkn=t&folder=%2Fw")


def test_sandbox_vscode_local_rewrites_from_the_origin_only():
    """A host URL with a path contributes its origin, not its path."""

    def handler(request):
        return httpx.Response(200, json={"url": "http://localhost:19000/vscode/?tkn=t&folder=%2Fw"})

    with make_client(handler) as client:
        sandbox = Sandbox("http://host.example/canvas", "sk", "c1", client=client)
        assert sandbox.vscode_url() == "http://host.example/vscode/?tkn=t&folder=%2Fw"


def test_sandbox_vscode_base_overrides_a_foreign_origin():
    """The flag names an origin `oh` was not given, prefixed or not."""
    editor_url = "http://localhost:19000/vscode/?tkn=t&folder=%2Fw"

    def handler(request):
        return httpx.Response(200, json={"url": editor_url})

    with make_client(handler) as client:
        sandbox = Sandbox("http://localhost:18000", "sk", "c1", client=client)
        assert sandbox.vscode_url("https://editor.example.com") == (
            "https://editor.example.com/vscode/?tkn=t&folder=%2Fw"
        )

    def bare_handler(request):
        return httpx.Response(200, json={"url": "http://localhost:19000/?tkn=t"})

    with make_client(bare_handler) as client:
        sandbox = Sandbox("http://localhost:18000", "sk", "c1", client=client)
        assert sandbox.vscode_url("https://editor.example.com") == (
            "https://editor.example.com/?tkn=t"
        )


def test_sandbox_vscode_cloud_makes_one_request_and_keeps_the_exposed_host():
    """Cloud's exposed URL is already the browser-reachable one; nothing moves."""
    paths = []

    def handler(request):
        paths.append(request.url.path)
        return httpx.Response(200, json={"url": "http://localhost:60001/?tkn=editor-token"})

    exposed = "https://vscode-abc.prod-runtime.all-hands.dev/?tkn=session&folder=%2Fw"
    with make_client(handler) as client:
        sandbox = Sandbox("https://rt", "sk", "c1", client=client, exposed_urls={"VSCODE": exposed})
        assert sandbox.vscode_url() == (
            "https://vscode-abc.prod-runtime.all-hands.dev/?tkn=editor-token&folder=%2Fw"
        )

    assert paths == ["/api/vscode/url"]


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
        return httpx.Response(
            200,
            json={
                "id": "c1",
                "execution_status": "idle",
                "workspace": {"working_dir": "/workspace/project"},
            },
        )

    with make_client(handler) as client:
        sandbox = LocalTarget(local_host(), client).sandbox("c1")

    assert sandbox.base == "http://localhost:8000"
    assert sandbox.key == "s"
    # The editor opens the conversation's own folder, as the web UI does.
    assert sandbox.working_dir == "/workspace/project"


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

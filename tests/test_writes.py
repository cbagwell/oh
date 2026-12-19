import io
import json

import httpx
import pytest

from oh.config import Host
from oh.targets import (
    CloudTarget,
    InvalidArgument,
    LocalTarget,
    NotFound,
    NotReady,
    Sandbox,
    TargetError,
)


def make_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def cloud_host():
    return Host(name="cloud", kind="cloud", host="https://cloud", api_key="k")


def local_host():
    return Host(name="local", kind="local", host="http://localhost:8000", api_key="s")


CONV = {
    "id": "abc123",
    "title": "New",
    "execution_status": "running",
    "sandbox_status": "RUNNING",
    "sandbox_id": "sbx1",
}


def test_cloud_start_posts_body_and_polls_start_task():
    seen = {}

    def handler(request):
        if request.url.path == "/api/v1/app-conversations" and request.method == "POST":
            seen["body"] = json.loads(request.read())
            return httpx.Response(201, json={"id": "task1", "status": "STARTING"})
        if request.url.path == "/api/v1/app-conversations/start-tasks":
            seen["ids"] = request.url.params["ids"]
            return httpx.Response(
                200,
                json=[{"id": "task1", "status": "READY", "app_conversation_id": "abc123"}],
            )
        if request.url.path == "/api/v1/app-conversations":
            return httpx.Response(200, json=[CONV])
        return httpx.Response(404, json={"detail": "no"})

    with make_client(handler) as client:
        result = CloudTarget(cloud_host(), client).create(
            "do a thing", repo="acme/api", branch="main"
        )

    assert result.ready
    assert result.conversation.id == "abc123"
    assert seen["ids"] == "task1"
    body = seen["body"]
    assert body["selected_repository"] == "acme/api"
    assert body["selected_branch"] == "main"
    assert body["initial_message"]["run"] is True
    assert body["initial_message"]["content"][0]["text"] == "do a thing"


def test_cloud_start_no_wait_returns_task():
    def handler(request):
        if request.method == "POST":
            return httpx.Response(201, json={"id": "task1", "status": "STARTING"})
        raise AssertionError("should not poll")

    with make_client(handler) as client:
        result = CloudTarget(cloud_host(), client).create("x", wait=False)

    assert not result.ready
    assert result.task_id == "task1"
    assert result.status == "STARTING"


def test_cloud_start_failure_raises():
    def handler(request):
        if request.method == "POST":
            return httpx.Response(201, json={"id": "task1", "status": "STARTING"})
        return httpx.Response(
            200, json=[{"id": "task1", "status": "ERROR", "detail": "no capacity"}]
        )

    with make_client(handler) as client:
        with pytest.raises(TargetError) as exc:
            CloudTarget(cloud_host(), client).create("x", timeout=5)
    assert "no capacity" in str(exc.value)


def test_cloud_send_body_and_not_ready():
    captured = {}

    def ok(request):
        captured["body"] = json.loads(request.read())
        return httpx.Response(200, json={})

    with make_client(ok) as client:
        CloudTarget(cloud_host(), client).send("abc123", "hello", run=False)
    body = captured["body"]
    assert body["role"] == "user"
    assert body["run"] is False
    assert body["content"][0]["text"] == "hello"

    def conflict(request):
        return httpx.Response(409, json={"detail": "Sandbox is not running"})

    with make_client(conflict) as client:
        with pytest.raises(NotReady) as exc:
            CloudTarget(cloud_host(), client).send("abc123", "hello")
    assert exc.value.status_code == 409


def test_cloud_send_starts_a_stopped_sandbox_then_sends():
    paths = []
    sends = {"n": 0}

    def handler(request):
        paths.append((request.method, request.url.path))
        if request.url.path.endswith("/send-message"):
            sends["n"] += 1
            if sends["n"] == 1:
                return httpx.Response(409, json={"detail": "Sandbox is PAUSED"})
            return httpx.Response(200, json={})
        if request.url.path.endswith("/resume"):
            return httpx.Response(200, json={})
        if request.url.path == "/api/v1/app-conversations":
            return httpx.Response(200, json=[dict(CONV, sandbox_status="RUNNING")])
        return httpx.Response(200, json={})

    with make_client(handler) as client:
        resumed = CloudTarget(cloud_host(), client).send("abc123", "hello")

    assert resumed is True
    assert paths[0] == ("POST", "/api/v1/app-conversations/abc123/send-message")
    assert ("POST", "/api/v1/sandboxes/sbx1/resume") in paths
    assert paths[-1] == ("POST", "/api/v1/app-conversations/abc123/send-message")


def test_cloud_send_does_not_start_on_a_non_paused_409():
    paths = []

    def handler(request):
        paths.append((request.method, request.url.path))
        return httpx.Response(409, json={"detail": "Sandbox is not running"})

    with make_client(handler) as client:
        with pytest.raises(NotReady) as exc:
            CloudTarget(cloud_host(), client).send("abc123", "hello")

    assert exc.value.status_code == 409
    assert not [path for path in paths if path[0] == "POST" and "resume" in path[1]]


def test_cloud_send_gives_up_if_the_sandbox_never_runs():
    def handler(request):
        if request.url.path.endswith("/send-message"):
            return httpx.Response(409, json={"detail": "Sandbox is PAUSED"})
        if request.url.path.endswith("/resume"):
            return httpx.Response(200, json={})
        return httpx.Response(200, json=[dict(CONV, sandbox_status="STARTING")])

    with make_client(handler) as client:
        target = CloudTarget(cloud_host(), client)
        with pytest.raises(TargetError) as exc:
            target._wait_for_sandbox("abc123", timeout=0.2)
    assert "timed out" in str(exc.value)


def test_cloud_send_calls_on_start_only_when_it_starts():
    calls = []
    sends = {"n": 0}

    def handler(request):
        if request.url.path.endswith("/send-message"):
            sends["n"] += 1
            if sends["n"] == 1:
                return httpx.Response(409, json={"detail": "Sandbox is PAUSED"})
            return httpx.Response(200, json={})
        if request.url.path == "/api/v1/app-conversations":
            return httpx.Response(200, json=[dict(CONV, sandbox_status="RUNNING")])
        return httpx.Response(200, json={})

    with make_client(handler) as client:
        CloudTarget(cloud_host(), client).send("abc123", "hello", on_start=lambda: calls.append(1))
    assert calls == [1]

    def fine(request):
        return httpx.Response(200, json={})

    with make_client(fine) as client:
        CloudTarget(cloud_host(), client).send("abc123", "hello", on_start=lambda: calls.append(1))
    assert calls == [1]


def test_sandbox_stop_takes_a_sandbox_id_directly():
    paths = []

    def handler(request):
        paths.append((request.method, request.url.path))
        if request.url.path == "/api/v1/app-conversations":
            return httpx.Response(400, json={"detail": "Invalid UUID format for ids"})
        return httpx.Response(200, json={})

    with make_client(handler) as client:
        CloudTarget(cloud_host(), client).sandbox_stop("sbx9")

    assert paths == [("POST", "/api/v1/sandboxes/sbx9/pause")]


def test_sandbox_start_allows_for_a_cold_start():
    captured = {}

    def handler(request):
        captured["timeout"] = request.extensions.get("timeout")
        return httpx.Response(200, json={})

    with make_client(handler) as client:
        CloudTarget(cloud_host(), client).sandbox_start("sbx9")

    assert captured["timeout"]["read"] == 300.0


def test_cloud_stop_uses_sandbox_id():
    paths = []

    def handler(request):
        paths.append((request.method, request.url.path))
        if request.url.path == "/api/v1/app-conversations":
            return httpx.Response(200, json=[CONV])
        return httpx.Response(200, json={})

    with make_client(handler) as client:
        CloudTarget(cloud_host(), client).stop("abc123")

    assert ("POST", "/api/v1/sandboxes/sbx1/pause") in paths


def test_cloud_stop_without_sandbox_errors():
    conv = dict(CONV, sandbox_id=None, sandbox_status="RUNNING")

    def handler(request):
        return httpx.Response(200, json=[conv])

    with make_client(handler) as client:
        with pytest.raises(TargetError) as exc:
            CloudTarget(cloud_host(), client).stop("abc123")
    assert "no sandbox" in str(exc.value)


def test_cloud_stop_on_an_archived_conversation_says_so():
    conv = dict(CONV, sandbox_id=None, sandbox_status="MISSING")

    def handler(request):
        return httpx.Response(200, json=[conv])

    with make_client(handler) as client:
        with pytest.raises(TargetError) as exc:
            CloudTarget(cloud_host(), client).stop("abc123")
    assert "archived" in str(exc.value)


def test_local_start_uses_active_profile_and_workspace():
    captured = {}

    def handler(request):
        if request.url.path == "/api/settings":
            return httpx.Response(200, json={"active_agent_profile_id": "prof1"})
        if request.url.path == "/api/conversations" and request.method == "POST":
            captured["body"] = json.loads(request.read())
            return httpx.Response(201, json={"id": "loc1", "execution_status": "idle"})
        return httpx.Response(404, json={})

    with make_client(handler) as client:
        result = LocalTarget(local_host(), client).create("hi", workspace="/tmp/ws")

    assert result.conversation.id == "loc1"
    body = captured["body"]
    assert body["agent_profile_id"] == "prof1"
    assert body["workspace"]["working_dir"] == "/tmp/ws"
    assert body["initial_message"]["content"][0]["text"] == "hi"


def test_local_start_rejects_repo():
    with make_client(lambda request: httpx.Response(500)) as client:
        with pytest.raises(TargetError) as exc:
            LocalTarget(local_host(), client).create("hi", repo="acme/api")
    assert "workspace" in str(exc.value)


def test_resolve_sandbox_passes_through_sandbox_id():
    """`oh sandbox` may name a sandbox directly; `oh conv` may not (see below)."""
    paths = []

    def handler(request):
        paths.append((request.method, request.url.path))
        if request.url.path == "/api/v1/app-conversations":
            # The app server validates `ids` as UUIDs: a sandbox id is a 400.
            return httpx.Response(400, json={"detail": "Invalid UUID format for ids: ['sbx9']"})
        return httpx.Response(200, json={})

    with make_client(handler) as client:
        assert CloudTarget(cloud_host(), client).resolve_sandbox("sbx9") == "sbx9"

    assert ("POST", "/api/v1/sandboxes/sbx9/pause") not in paths


def test_resolve_sandbox_still_fails_on_other_errors():
    def handler(request):
        return httpx.Response(500, json={"detail": "boom"})

    with make_client(handler) as client:
        with pytest.raises(TargetError):
            CloudTarget(cloud_host(), client).resolve_sandbox("sbx9")


def test_cloud_stop_does_not_treat_an_unknown_id_as_a_sandbox():
    """`oh conv stop <sandbox id>` must fail, not silently stop that sandbox."""
    paths = []

    def handler(request):
        paths.append((request.method, request.url.path))
        return httpx.Response(404, json={"detail": "Conversation not found"})

    with make_client(handler) as client:
        with pytest.raises(NotFound):
            CloudTarget(cloud_host(), client).stop("sbx9")

    assert not [path for path in paths if path[0] == "POST"]


def _cloud_loop_handler(status, paths, runtime="rt.example"):
    """Cloud app server plus the sandbox's own agent server (the runtime)."""
    conv = dict(
        CONV,
        conversation_url=f"https://{runtime}/api/conversations/abc123",
        session_api_key="sk",
    )

    def handler(request):
        paths.append((request.method, request.url.host, request.url.path))
        if request.url.host == runtime:
            return httpx.Response(200, json={"id": "abc123", "execution_status": status})
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"items": []})
        if request.url.path.endswith("/sandboxes/sbx1"):
            return httpx.Response(200, json={"id": "sbx1", "exposed_urls": []})
        return httpx.Response(200, json=[conv])

    return handler


def test_cloud_pause_goes_to_the_runtime_not_the_sandbox():
    """Cloud pause is the graceful one: the pod keeps running, so recovery is instant."""
    paths = []

    with make_client(_cloud_loop_handler("running", paths)) as client:
        outcome = CloudTarget(cloud_host(), client).pause("abc123")

    assert outcome.done is True
    assert ("POST", "rt.example", "/api/conversations/abc123/pause") in paths
    assert not [p for p in paths if p[0] == "POST" and "sandboxes" in p[2]]


def test_cloud_interrupt_goes_to_the_runtime():
    paths = []

    with make_client(_cloud_loop_handler("running", paths)) as client:
        outcome = CloudTarget(cloud_host(), client).interrupt("abc123")

    assert outcome.done is True
    assert ("POST", "rt.example", "/api/conversations/abc123/interrupt") in paths


def test_cloud_pause_on_a_finished_conversation_is_a_no_op():
    paths = []

    with make_client(_cloud_loop_handler("finished", paths)) as client:
        outcome = CloudTarget(cloud_host(), client).pause("abc123")

    assert outcome.done is False
    assert "finished" in outcome.detail
    assert not [p for p in paths if p[0] == "POST"]


def test_cloud_pause_needs_a_running_sandbox():
    conv = dict(CONV, sandbox_status="PAUSED", conversation_url=None, session_api_key=None)

    def handler(request):
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"items": []})
        return httpx.Response(200, json=[conv])

    with make_client(handler) as client:
        with pytest.raises(NotReady, match="oh conv start abc123"):
            CloudTarget(cloud_host(), client).pause("abc123")


def test_local_stop_and_start_point_at_the_loop_verbs():
    target = LocalTarget(local_host())
    with pytest.raises(InvalidArgument, match="oh conv pause"):
        target.stop("loc1")
    with pytest.raises(InvalidArgument, match="oh conv resume"):
        target.start("loc1")


def test_local_interrupt_posts_the_interrupt_route():
    paths = []

    with make_client(_local_status_handler("running", paths)) as client:
        outcome = LocalTarget(local_host(), client).interrupt("loc1")

    assert outcome.done is True
    assert ("POST", "/api/conversations/loc1/interrupt") in paths


def test_local_interrupt_on_a_finished_conversation_is_a_no_op():
    paths = []

    with make_client(_local_status_handler("finished", paths)) as client:
        outcome = LocalTarget(local_host(), client).interrupt("loc1")

    assert outcome.done is False
    assert "finished" in outcome.detail
    assert not [path for path in paths if path[0] == "POST"]


def _local_status_handler(status, paths):
    def handler(request):
        paths.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json={"id": "loc1", "execution_status": status})
        return httpx.Response(200, json={})

    return handler


def test_local_resume_uses_run_route():
    paths = []

    with make_client(_local_status_handler("paused", paths)) as client:
        outcome = LocalTarget(local_host(), client).resume("loc1")

    assert outcome.done is True
    assert ("POST", "/api/conversations/loc1/run") in paths


def test_local_pause_on_a_finished_conversation_is_a_no_op():
    paths = []

    with make_client(_local_status_handler("finished", paths)) as client:
        outcome = LocalTarget(local_host(), client).pause("loc1")

    assert outcome.done is False
    assert "finished" in outcome.detail
    assert not [path for path in paths if path[0] == "POST"]


def test_local_pause_on_a_running_conversation_says_the_step_finishes_first():
    paths = []

    with make_client(_local_status_handler("running", paths)) as client:
        outcome = LocalTarget(local_host(), client).pause("loc1")

    assert outcome.done is True
    assert "step finishes first" in outcome.detail
    assert ("POST", "/api/conversations/loc1/pause") in paths


def test_local_pause_on_an_idle_conversation_pauses():
    paths = []

    with make_client(_local_status_handler("idle", paths)) as client:
        outcome = LocalTarget(local_host(), client).pause("loc1")

    assert outcome.done is True
    assert outcome.detail is None
    assert ("POST", "/api/conversations/loc1/pause") in paths


def test_local_resume_on_a_finished_conversation_is_a_no_op():
    paths = []

    with make_client(_local_status_handler("finished", paths)) as client:
        outcome = LocalTarget(local_host(), client).resume("loc1")

    assert outcome.done is False
    assert "oh conv send" in outcome.detail
    assert not [path for path in paths if path[0] == "POST"]


def test_download_streams_without_partial_file(tmp_path):
    def handler(request):
        return httpx.Response(
            200,
            content=b"x" * 5000,
            headers={
                "content-type": "application/octet-stream",
                "content-disposition": 'attachment; filename="traj.zip"',
            },
        )

    with make_client(handler) as client:
        path = LocalTarget(local_host(), client).download("loc1", tmp_path)

    assert path.read_bytes() == b"x" * 5000
    assert list(tmp_path.iterdir()) == [path]  # no .part left behind


def test_sandbox_iter_file_yields_chunks():
    def handler(request):
        return httpx.Response(200, content=b"abcdef")

    with make_client(handler) as client:
        sandbox = Sandbox("https://sbx", "sk", "c1", client=client)
        chunks = list(sandbox.iter_file("/work/a.txt", chunk_size=2))

    assert b"".join(chunks) == b"abcdef"
    assert all(len(chunk) <= 2 for chunk in chunks)


def test_sandbox_upload_file_streams_from_handle():
    seen = {}

    def handler(request):
        seen["body"] = request.read()
        seen["content_type"] = request.headers.get("content-type", "")
        return httpx.Response(200, json={})

    with make_client(handler) as client:
        sandbox = Sandbox("https://sbx", "sk", "c1", client=client)
        sandbox.upload_file("/work/a.txt", io.BytesIO(b"streamed-bytes"))

    assert seen["content_type"].startswith("multipart/form-data")
    assert b"streamed-bytes" in seen["body"]


def test_download_rejects_traversal_filename(tmp_path):
    def handler(request):
        return httpx.Response(
            200,
            content=b"PK",
            headers={
                "content-type": "application/octet-stream",
                "content-disposition": 'attachment; filename="../../escaped.txt"',
            },
        )

    with make_client(handler) as client:
        path = LocalTarget(local_host(), client).download("loc1", tmp_path)

    assert path.parent == tmp_path
    assert path.name == "escaped.txt"
    assert tmp_path in path.resolve().parents


def test_download_saves_disposition_filename(tmp_path):
    def handler(request):
        return httpx.Response(
            200,
            content=b"PK\x03\x04data",
            headers={
                "content-type": "application/octet-stream",
                "content-disposition": 'attachment; filename="conv.zip"',
            },
        )

    with make_client(handler) as client:
        path = LocalTarget(local_host(), client).download("loc1", tmp_path)

    assert path.name == "conv.zip"
    assert path.read_bytes().startswith(b"PK")


def test_download_to_existing_file_is_a_clear_error(tmp_path):
    dest = tmp_path / "not-a-directory"
    dest.write_text("already here")

    with make_client(lambda request: httpx.Response(200, content=b"PK")) as client:
        with pytest.raises(TargetError) as exc:
            LocalTarget(local_host(), client).download("loc1", dest)

    assert "takes a directory" in str(exc.value)
    assert dest.read_text() == "already here"

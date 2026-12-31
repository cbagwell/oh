import json

import httpx
import pytest

from oh.config import Host
from oh.errors import TargetError
from oh.targets import CloudTarget, LocalTarget


def make_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def cloud_host():
    return Host(name="cloud", kind="cloud", host="https://cloud", api_key="k")


def local_host():
    return Host(name="local", kind="local", host="http://localhost:8000", api_key="s")


def test_cloud_tags_merge_and_delete_with_null():
    state = {"tags": {"keep": "yes", "drop": "no"}}
    seen = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": "c1", "tags": dict(state["tags"])}])
        body = json.loads(request.read())
        seen.append(body)
        for key, value in (body.get("tags") or {}).items():
            if value is None:
                state["tags"].pop(key, None)
            else:
                state["tags"][key] = value
        return httpx.Response(200, json={})

    with make_client(handler) as client:
        tags = CloudTarget(cloud_host(), client).update_tags("c1", {"drop": None, "add": "1"})

    # Only the edits are sent; null is the delete instruction.
    assert seen == [{"tags": {"drop": None, "add": "1"}}]
    assert tags == {"keep": "yes", "add": "1"}


def test_local_tags_replace_with_merged_map():
    state = {"tags": {"keep": "yes", "drop": "no"}}
    seen = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"id": "c1", "tags": dict(state["tags"])})
        body = json.loads(request.read())
        seen.append(body)
        state["tags"] = dict(body.get("tags") or {})
        return httpx.Response(200, json={})

    with make_client(handler) as client:
        tags = LocalTarget(local_host(), client).update_tags("c1", {"drop": None, "add": "1"})

    # The whole surviving map is sent, because this server replaces.
    assert seen == [{"tags": {"keep": "yes", "add": "1"}}]
    assert tags == {"keep": "yes", "add": "1"}


def test_a_managed_key_is_the_servers_own_error():
    """Cloud refuses a managed key with a 422 whose message already reads well."""

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": "c1", "tags": {}}])
        return httpx.Response(
            422,
            json={
                "detail": [
                    {
                        "type": "value_error",
                        "loc": ["body", "tags", "acpserver"],
                        "msg": "Value error, Tag key 'acpserver' is managed by the server "
                        "and cannot be changed",
                        "input": {"acpserver": "x"},
                    }
                ]
            },
        )

    with make_client(handler) as client:
        with pytest.raises(TargetError) as exc:
            CloudTarget(cloud_host(), client).update_tags("c1", {"acpserver": "x"})

    assert exc.value.status_code == 422
    assert "Tag key 'acpserver' is managed by the server and cannot be changed" in str(exc.value)
    # One line: no dict repr, no Python quoting around the payload.
    assert "{" not in str(exc.value)
    assert "\\n" not in str(exc.value)

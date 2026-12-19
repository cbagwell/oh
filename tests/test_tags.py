import json

import httpx

from oh.config import Host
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
        tags, missed = CloudTarget(cloud_host(), client).update_tags(
            "c1", {"drop": None, "add": "1"}
        )

    # Only the edits are sent; null is the delete instruction.
    assert seen == [{"tags": {"drop": None, "add": "1"}}]
    assert tags == {"keep": "yes", "add": "1"}
    assert missed == []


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
        tags, missed = LocalTarget(local_host(), client).update_tags(
            "c1", {"drop": None, "add": "1"}
        )

    # The whole surviving map is sent, because this server replaces.
    assert seen == [{"tags": {"keep": "yes", "add": "1"}}]
    assert tags == {"keep": "yes", "add": "1"}
    assert missed == []


def test_update_tags_reports_keys_the_server_kept():
    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": "c1", "tags": {"owned": "server-value"}}])
        return httpx.Response(200, json={})

    with make_client(handler) as client:
        tags, missed = CloudTarget(cloud_host(), client).update_tags("c1", {"owned": "mine"})

    assert missed == ["owned"]
    assert tags == {"owned": "server-value"}

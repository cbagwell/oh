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


def test_cloud_secret_set_and_unset():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, json.loads(request.read() or b"{}")))
        return httpx.Response(201, json={"message": "ok"})

    with make_client(handler) as client:
        target = CloudTarget(cloud_host(), client)
        target.set_secret("MY_TOKEN", "s3cret", "desc")
        target.unset_secret("MY_TOKEN")

    assert seen[0] == (
        "POST",
        "/api/v1/secrets",
        {"name": "MY_TOKEN", "value": "s3cret", "description": "desc"},
    )
    assert seen[1] == ("DELETE", "/api/v1/secrets/MY_TOKEN", {})


def test_local_secret_set_and_list():
    seen = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"secrets": [{"name": "A", "description": "a"}]})
        seen.append((request.method, request.url.path, json.loads(request.read() or b"{}")))
        return httpx.Response(200, json={})

    with make_client(handler) as client:
        target = LocalTarget(local_host(), client)
        target.set_secret("MY_TOKEN", "s3cret")
        items = target.secrets()

    assert seen[0] == (
        "PUT",
        "/api/settings/secrets",
        {"name": "MY_TOKEN", "value": "s3cret"},
    )
    assert items == [{"name": "A", "description": "a"}]


def test_cloud_api_keys_crud():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": 1, "name": "k"}])
        if request.method == "POST":
            return httpx.Response(200, json={"id": 2, "name": "new", "key": "oh_secret"})
        return httpx.Response(200, json={})

    with make_client(handler) as client:
        target = CloudTarget(cloud_host(), client)
        assert target.api_keys()[0]["name"] == "k"
        created = target.create_api_key("new")
        target.delete_api_key(created["id"])

    assert created["key"] == "oh_secret"
    assert ("POST", "/api/keys") in seen
    assert ("DELETE", "/api/keys/2") in seen


def test_llm_key_endpoints():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        if request.url.path.endswith("/permitted"):
            return httpx.Response(200, json={"permitted": True})
        return httpx.Response(200, json={"key": "sk-byor"})

    with make_client(handler) as client:
        target = CloudTarget(cloud_host(), client)
        assert target.llm_byor_permitted() is True
        assert target.llm_key() == "sk-byor"
        assert target.llm_rotate() == "sk-byor"

    assert ("GET", "/api/keys/llm/byor/permitted") in seen
    assert ("GET", "/api/keys/llm/byor") in seen
    assert ("POST", "/api/keys/llm/byor/refresh") in seen


def test_llm_base_url_only_for_saas():
    assert (
        CloudTarget(Host(name="c", kind="cloud", host="https://app.all-hands.dev")).llm_base_url()
        == "https://llm-proxy.app.all-hands.dev/v1"
    )
    assert (
        CloudTarget(
            Host(name="e", kind="cloud", host="https://openhands.acme.internal")
        ).llm_base_url()
        is None
    )

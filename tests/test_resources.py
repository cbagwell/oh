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


def test_cloud_create_api_key_sends_only_the_name_by_default():
    """No expiry asked for means no `expires_at` in the body, exactly as before."""
    seen = []

    def handler(request):
        seen.append(json.loads(request.read()))
        return httpx.Response(200, json={"id": 2, "name": "new", "key": "oh_secret"})

    with make_client(handler) as client:
        CloudTarget(cloud_host(), client).create_api_key("new")

    assert seen == [{"name": "new"}]


def test_cloud_create_api_key_sends_the_expiry_as_a_utc_instant():
    from datetime import datetime, timedelta, timezone

    seen = []

    def handler(request):
        seen.append(json.loads(request.read()))
        return httpx.Response(200, json={"id": 2, "name": "new", "key": "oh_secret"})

    with make_client(handler) as client:
        CloudTarget(cloud_host(), client).create_api_key(
            "new", expires_at=datetime(2027, 1, 31, 2, 0, tzinfo=timezone(timedelta(hours=2)))
        )

    assert seen == [{"name": "new", "expires_at": "2027-01-31T00:00:00Z"}]


def test_cloud_create_api_key_sends_the_access_level():
    seen = []

    def handler(request):
        seen.append(json.loads(request.read()))
        return httpx.Response(200, json={"id": 2, "name": "new", "key": "oh_secret"})

    with make_client(handler) as client:
        CloudTarget(cloud_host(), client).create_api_key("new", token_role="agent_runner")

    assert seen == [{"name": "new", "token_role": "agent_runner"}]


def test_cloud_create_api_key_sends_both_expiry_and_level():
    from datetime import datetime, timezone

    seen = []

    def handler(request):
        seen.append(json.loads(request.read()))
        return httpx.Response(200, json={"id": 2, "name": "new", "key": "oh_secret"})

    with make_client(handler) as client:
        CloudTarget(cloud_host(), client).create_api_key(
            "new",
            expires_at=datetime(2027, 1, 31, tzinfo=timezone.utc),
            token_role="read_only",
        )

    assert seen == [
        {"name": "new", "expires_at": "2027-01-31T00:00:00Z", "token_role": "read_only"}
    ]


def test_cloud_my_permissions_reads_the_account():
    def handler(request):
        assert request.url.path == "/api/v1/users/me"
        return httpx.Response(200, json={"permissions": ["view_org_conversations", 7]})

    with make_client(handler) as client:
        assert CloudTarget(cloud_host(), client).my_permissions() == [
            "view_org_conversations",
            "7",
        ]


def test_cloud_my_permissions_is_best_effort():
    """An unreadable `/users/me` must not fail a command; the server decides instead."""

    def handler(request):
        return httpx.Response(401, json={"detail": "expired"})

    with make_client(handler) as client:
        assert CloudTarget(cloud_host(), client).my_permissions() is None


def test_cloud_organization_names_maps_ids_to_names():
    def handler(request):
        assert request.url.path == "/api/organizations"
        return httpx.Response(
            200,
            json={
                "items": [{"id": "o1", "name": "acme"}, {"id": "o2"}, {"name": "nameless"}],
                "current_org_id": "o1",
            },
        )

    with make_client(handler) as client:
        assert CloudTarget(cloud_host(), client).organization_names() == {
            "o1": "acme",
            "o2": "o2",
        }


def test_cloud_organization_names_is_best_effort():
    def handler(request):
        return httpx.Response(500, json={"detail": "boom"})

    with make_client(handler) as client:
        assert CloudTarget(cloud_host(), client).organization_names() == {}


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


def test_cloud_current_api_key_is_best_effort():
    """An expired token 401s and cookie auth 400s: neither is an error here."""

    def handler(request):
        return httpx.Response(401, json={"detail": "expired"})

    with make_client(handler) as client:
        assert CloudTarget(cloud_host(), client).current_api_key() is None


def test_cloud_current_api_key_returns_the_record():
    def handler(request):
        assert request.url.path == "/api/keys/current"
        return httpx.Response(200, json={"id": 7, "name": "k", "auth_type": "bearer"})

    with make_client(handler) as client:
        assert CloudTarget(cloud_host(), client).current_api_key()["id"] == 7


def test_cloud_api_key_record_matches_ids_as_text():
    """Ids come back as ints but are typed as strings on the command line."""
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json=[{"id": 1, "name": "a"}, {"id": 2, "name": "b"}])

    with make_client(handler) as client:
        target = CloudTarget(cloud_host(), client)
        assert target.api_key_record("2")["name"] == "b"
        assert target.api_key_record(3) is None

    assert seen == ["/api/keys", "/api/keys"]

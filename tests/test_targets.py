from datetime import datetime, timezone

import httpx
import pytest

from oh.config import Host
from oh.targets import (
    AmbiguousId,
    AuthRejected,
    CloudTarget,
    Conversation,
    Filters,
    InvalidArgument,
    LocalTarget,
    NotFound,
    TargetError,
    cloud_status,
    event_summary,
    event_text,
    is_archived,
    sandbox_label,
    target_for,
)


def make_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


CLOUD_ITEM = {
    "id": "abc123",
    "title": "Fix the bug",
    "execution_status": "running",
    "sandbox_status": "RUNNING",
    "selected_repository": "acme/api",
    "selected_branch": "main",
    "llm_model": "openhands/glm-5.2",
    "created_at": "2026-12-01T10:00:00Z",
    "updated_at": "2026-12-01T10:05:00Z",
    "conversation_ui_url": "https://cloud/canvas/conversations/abc123",
    "conversation_url": "https://sandbox/api/conversations/abc123",
}

LOCAL_ITEM = {
    "id": "loc1",
    "title": "Local work",
    "execution_status": "finished",
    "workspace": {"working_dir": "/tmp/proj"},
    "agent": {"llm": {"model": "router"}},
    "created_at": "2026-12-02T10:00:00Z",
    "updated_at": "2026-12-02T11:00:00Z",
}


def test_cloud_list_maps_envelope():
    def handler(request):
        assert request.url.path == "/api/v1/app-conversations/search"
        assert request.headers["authorization"] == "Bearer key"
        return httpx.Response(200, json={"items": [CLOUD_ITEM], "next_page_id": None})

    host = Host(name="cloud", kind="cloud", host="https://cloud", api_key="key")
    with make_client(handler) as client:
        items = CloudTarget(host, client).list(limit=5)
    assert len(items) == 1
    item = items[0]
    assert item.repo == "acme/api"
    assert item.branch == "main"
    assert item.ui_url.endswith("/canvas/conversations/abc123")
    assert item.agent_server_url == "https://sandbox/api/conversations/abc123"


def test_cloud_get_uses_ids_batch():
    def handler(request):
        assert request.url.path == "/api/v1/app-conversations"
        assert request.url.params["ids"] == "abc123"
        return httpx.Response(200, json=[CLOUD_ITEM])

    host = Host(name="cloud", kind="cloud", host="https://cloud", api_key="key")
    with make_client(handler) as client:
        item = CloudTarget(host, client).get("abc123")
    assert item.title == "Fix the bug"


def test_cloud_get_missing_raises():
    def handler(request):
        return httpx.Response(200, json=[])

    host = Host(name="cloud", kind="cloud", host="https://cloud", api_key="key")
    with make_client(handler) as client:
        with pytest.raises(NotFound):
            CloudTarget(host, client).get("nope")


def test_local_list_maps_workspace_and_model():
    def handler(request):
        assert request.url.path == "/api/conversations/search"
        assert request.headers["x-session-api-key"] == "sess"
        return httpx.Response(200, json={"items": [LOCAL_ITEM], "broken_items": []})

    host = Host(name="local", kind="local", host="http://localhost:8000", api_key="sess")
    with make_client(handler) as client:
        items = LocalTarget(host, client).list()
    assert items[0].workspace == "/tmp/proj"
    assert items[0].model == "router"
    assert items[0].ui_url == "http://localhost:8000/conversations/loc1"


def test_kind_filter_param_differs_by_plane():
    seen = {}

    def cloud_handler(request):
        seen["cloud"] = dict(request.url.params)
        return httpx.Response(200, json={"items": []})

    def local_handler(request):
        seen["local"] = dict(request.url.params)
        return httpx.Response(200, json={"items": []})

    cloud = Host(name="c", kind="cloud", host="https://cloud", api_key="k")
    local = Host(name="l", kind="local", host="http://localhost:8000", api_key="k")
    with make_client(cloud_handler) as client:
        CloudTarget(cloud, client).events("id1", kind="MessageEvent")
    with make_client(local_handler) as client:
        LocalTarget(local, client).events("id1", kind="MessageEvent")

    assert seen["cloud"]["kind__eq"] == "MessageEvent"
    assert seen["local"]["kind"] == "MessageEvent"


def test_auth_rejected_maps_to_401():
    def handler(request):
        return httpx.Response(401, json={"detail": "nope"})

    host = Host(name="c", kind="cloud", host="https://cloud", api_key="k")
    with make_client(handler) as client:
        with pytest.raises(AuthRejected):
            CloudTarget(host, client).list()


def test_target_for_picks_plane():
    assert isinstance(target_for(Host(name="c", kind="cloud", host="https://cloud")), CloudTarget)
    assert isinstance(
        target_for(Host(name="l", kind="local", host="http://localhost:8000")), LocalTarget
    )


def test_error_detail_from_json_and_html():
    def json_handler(request):
        return httpx.Response(400, json={"detail": "bad request thing"})

    host = Host(name="c", kind="cloud", host="https://cloud", api_key="k")
    with make_client(json_handler) as client:
        with pytest.raises(Exception) as exc:
            CloudTarget(host, client).list()
    assert "bad request thing" in str(exc.value)

    def html_handler(request):
        return httpx.Response(
            500,
            text="<html><head><title>Service Temporarily Unavailable</title></head></html>",
            headers={"content-type": "text/html"},
        )

    with make_client(html_handler) as client:
        with pytest.raises(Exception) as exc:
            CloudTarget(host, client).list()
    assert "Service Temporarily Unavailable" in str(exc.value)


def test_ensure_id_accepts_real_shapes_and_rejects_ellipsis():
    from oh.targets import InvalidArgument, ensure_id

    assert ensure_id("68c7d7ad0dcf4bb1b5ae5d70ed91ef7c")
    assert ensure_id("b5ba06b1-1859-4d74-aea2-38f3250d67d1")
    for bad in ("68c7d7ad…", "abc", "", "with space", "a/b"):
        with pytest.raises(InvalidArgument):
            ensure_id(bad)


def _search_handler(items, calls=None):
    def handler(request):
        if calls is not None:
            calls.append(dict(request.url.params))
        return httpx.Response(200, json={"items": items, "next_page_id": None})

    return handler


def _cloud_host():
    return Host(name="cloud", kind="cloud", host="https://cloud", api_key="k")


def test_resolve_id_full_id_skips_lookup():
    def handler(request):  # pragma: no cover - must not be called
        raise AssertionError("no request expected for a full id")

    with make_client(handler) as client:
        resolved = CloudTarget(_cloud_host(), client).resolve_id("68c7d7ad0dcf4bb1b5ae5d70ed91ef7c")
    assert resolved == "68c7d7ad0dcf4bb1b5ae5d70ed91ef7c"


def test_resolve_id_expands_unique_prefix_and_strips_ellipsis():
    calls = []
    with make_client(_search_handler([CLOUD_ITEM], calls)) as client:
        resolved = CloudTarget(_cloud_host(), client).resolve_id("abc1…")
    assert resolved == "abc123"
    assert calls and calls[0]["limit"] == "100"


def test_resolve_id_ambiguous_lists_candidates():
    first = dict(CLOUD_ITEM, id="abcd111", title="One")
    second = dict(CLOUD_ITEM, id="abcd999", title="Two")
    with make_client(_search_handler([first, second])) as client:
        with pytest.raises(AmbiguousId) as exc:
            CloudTarget(_cloud_host(), client).resolve_id("abcd")
    assert exc.value.prefix == "abcd"
    assert len(exc.value.matches) == 2


def test_resolve_id_too_short_and_no_match():
    with make_client(_search_handler([])) as client:
        with pytest.raises(InvalidArgument):
            CloudTarget(_cloud_host(), client).resolve_id("abc")
    with make_client(_search_handler([CLOUD_ITEM])) as client:
        with pytest.raises(InvalidArgument):
            CloudTarget(_cloud_host(), client).resolve_id("ffff")


def _target_whose_resolve_raises(exc):
    class Fake(CloudTarget):
        def resolve_id(self, value, max_scan=500):
            raise exc

    return Fake(_cloud_host())


def test_conversation_passes_auth_failures_through():
    """A 401 is not a "no such conversation": the CLI must not hide it."""
    from oh.errors import AuthRejected

    original = AuthRejected("401 after 30s")
    with pytest.raises(AuthRejected) as exc:
        _target_whose_resolve_raises(original).conversation("abcd")
    assert exc.value is original


def test_resolve_id_points_a_sandbox_id_at_oh_sandbox():
    with make_client(_search_handler([])) as client:
        with pytest.raises(InvalidArgument) as exc:
            CloudTarget(_cloud_host(), client).resolve_id("3RJQQE41sPjfTcI9JBXAXg")
    assert "`oh sandbox`" in str(exc.value)


def test_resolve_id_keeps_an_ordinary_miss_short():
    with make_client(_search_handler([])) as client:
        with pytest.raises(InvalidArgument) as exc:
            CloudTarget(_cloud_host(), client).resolve_id("ffff")
    assert "`oh sandbox`" not in str(exc.value)


def test_conversation_keeps_ambiguous_matches():
    from oh.errors import AmbiguousId

    first = dict(CLOUD_ITEM, id="abcd111")
    second = dict(CLOUD_ITEM, id="abcd999")
    with make_client(_search_handler([first, second])) as client:
        with pytest.raises(AmbiguousId) as exc:
            CloudTarget(_cloud_host(), client).conversation("abcd")
    assert len(exc.value.matches) == 2


def test_resolve_id_says_how_many_it_scanned_when_the_cap_bites():
    with make_client(_search_handler([CLOUD_ITEM])) as client:
        with pytest.raises(InvalidArgument) as exc:
            CloudTarget(_cloud_host(), client).resolve_id("ffff", max_scan=1)
    assert "newest 1" in str(exc.value)
    assert "full id" in str(exc.value)


def test_resolve_conversation_returns_the_row_the_prefix_scan_already_had():
    """A short id needs no extra request: the scan hands back the whole row."""
    calls: list[dict] = []
    with make_client(_search_handler([dict(CLOUD_ITEM, id="abcd111")], calls)) as client:
        found = CloudTarget(_cloud_host(), client).resolve_conversation("abcd")

    assert found.id == "abcd111"
    # One search, and nothing else: the record came with it.
    assert len(calls) == 1


def test_resolve_conversation_reads_a_full_id_once():
    """A full id skips the scan, so the record has to be fetched — exactly once."""
    seen: list[str] = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json=[dict(CLOUD_ITEM, id="a" * 32)])

    with make_client(handler) as client:
        found = CloudTarget(_cloud_host(), client).resolve_conversation("a" * 32)

    assert found.id == "a" * 32
    assert len(seen) == 1  # the record read, no scan


def test_resolve_id_paginates():
    page2 = dict(CLOUD_ITEM, id="zzz999", title="Older")
    pages = {
        None: {"items": [CLOUD_ITEM], "next_page_id": "p2"},
        "p2": {"items": [page2], "next_page_id": None},
    }

    def handler(request):
        return httpx.Response(200, json=pages[request.url.params.get("page_id")])

    with make_client(handler) as client:
        resolved = CloudTarget(_cloud_host(), client).resolve_id("zzz9")
    assert resolved == "zzz999"


def test_find_filters_within_the_window():
    """One window: a client-side filter narrows what was fetched, it does not widen it."""
    page1 = [dict(CLOUD_ITEM, id="a1", execution_status="running")]
    page2 = [
        dict(CLOUD_ITEM, id="b1", execution_status="finished"),
        dict(CLOUD_ITEM, id="b2", execution_status="finished"),
    ]
    pages = {
        None: {"items": page1, "next_page_id": "p2"},
        "p2": {"items": page2, "next_page_id": None},
    }

    def handler(request):
        return httpx.Response(200, json=pages[request.url.params.get("page_id")])

    with make_client(handler) as client:
        items = CloudTarget(_cloud_host(), client).find(Filters(status="finished"), limit=2)

    # The 2-row window is a1 + b1; b2 is out of reach until `--limit` grows.
    assert [item.id for item in items] == ["b1"]


def test_find_without_filters_uses_one_page():
    calls = []

    def handler(request):
        calls.append(dict(request.url.params))
        return httpx.Response(200, json={"items": [CLOUD_ITEM], "next_page_id": None})

    with make_client(handler) as client:
        CloudTarget(_cloud_host(), client).find(limit=1)

    assert len(calls) == 1


def test_event_summary_cases():
    assert (
        event_summary(
            {
                "kind": "MessageEvent",
                "llm_message": {"content": [{"type": "text", "text": "hi\nthere"}]},
            }
        )
        == "hi there"
    )
    assert (
        event_summary(
            {"kind": "ActionEvent", "tool_name": "terminal", "action": {"command": "ls -la"}}
        )
        == "terminal ls -la"
    )
    assert (
        event_summary(
            {
                "kind": "ActionEvent",
                "tool_name": "file_editor",
                "action": {"command": "str_replace", "path": "/tmp/x"},
            }
        )
        == "file_editor str_replace /tmp/x"
    )
    assert (
        event_summary(
            {
                "kind": "ObservationEvent",
                "tool_name": "file_editor",
                "observation": {"content": [{"type": "text", "text": "edited /tmp/x"}]},
            }
        )
        == "file_editor: edited /tmp/x"
    )
    assert (
        event_summary({"kind": "ConversationStateUpdateEvent", "key": "full_state", "value": {}})
        == ""
    )
    assert event_summary(
        {"kind": "ConversationStateUpdateEvent", "key": "execution_status", "value": "running"}
    ) == ("execution_status = running")
    assert event_summary({"kind": "SomethingElse"}) == ""


def test_cloud_find_sends_title_tags_and_time_server_side():
    from datetime import datetime, timezone

    calls = []

    def handler(request):
        calls.append(dict(request.url.params))
        return httpx.Response(200, json={"items": [CLOUD_ITEM], "next_page_id": None})

    since = datetime(2026, 12, 1, tzinfo=timezone.utc)
    filters = Filters(title_contains="Fix", tags={"team": "platform"}, since=since)

    with make_client(handler) as client:
        CloudTarget(_cloud_host(), client).find(filters, limit=5)

    assert len(calls) == 1  # no client-side pass needed
    params = calls[0]
    assert params["title__contains"] == "Fix"
    assert params["tags__contains"] == "team=platform"
    assert params["updated_at__gte"] == since.isoformat()
    assert "status" not in params


def test_cloud_find_with_status_stays_client_side():
    calls = []

    def handler(request):
        calls.append(dict(request.url.params))
        return httpx.Response(200, json={"items": [CLOUD_ITEM], "next_page_id": None})

    with make_client(handler) as client:
        items = CloudTarget(_cloud_host(), client).find(
            Filters(status="running", title_contains="Fix"), limit=5
        )

    # title goes to the server, status does not (the app server has no such filter)
    assert calls[0]["title__contains"] == "Fix"
    assert "status" not in calls[0]
    assert [item.id for item in items] == ["abc123"]


def test_local_find_sends_status_and_filters_title_client_side():
    calls = []

    def handler(request):
        calls.append(dict(request.url.params))
        return httpx.Response(
            200, json={"items": [LOCAL_ITEM, dict(LOCAL_ITEM, id="loc2", title="Other")]}
        )

    host = Host(name="local", kind="local", host="http://localhost:8000", api_key="s")
    with make_client(handler) as client:
        items = LocalTarget(host, client).find(
            Filters(status="finished", title_contains="local work"), limit=5
        )

    assert calls[0]["status"] == "finished"
    assert "title__contains" not in calls[0]
    assert [item.id for item in items] == ["loc1"]


def test_local_find_applies_tag_and_since_client_side():
    from datetime import datetime, timezone

    item = dict(LOCAL_ITEM, tags={"team": "platform"})

    def handler(request):
        return httpx.Response(200, json={"items": [item]})

    host = Host(name="local", kind="local", host="http://localhost:8000", api_key="s")
    since = datetime(2026, 12, 2, tzinfo=timezone.utc)
    with make_client(handler) as client:
        target = LocalTarget(host, client)
        assert target.find(Filters(tags={"team": "platform"}), limit=5)
        assert not target.find(Filters(tags={"team": "other"}), limit=5)
        assert target.find(Filters(since=since), limit=5)
        assert not target.find(Filters(until=since), limit=5)


def test_local_search_messages_uses_body_count_and_search():
    paths = []

    def handler(request):
        paths.append((request.url.path, dict(request.url.params)))
        if request.url.path.endswith("/count"):
            return httpx.Response(200, json=3)
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "kind": "MessageEvent",
                        "llm_message": {
                            "content": [{"type": "text", "text": "please squash them"}]
                        },
                    }
                ]
            },
        )

    host = Host(name="local", kind="local", host="http://localhost:8000", api_key="s")
    with make_client(handler) as client:
        found = LocalTarget(host, client).search_messages("loc1", "squash", max_matches=1)

    assert found.count == 1
    assert len(found.events) == 1
    assert found.truncated is True  # the server counted 3, we inspected 1
    assert paths[0][0] == "/api/conversations/loc1/events/count"
    assert paths[0][1]["body"] == "squash"
    assert paths[1][0] == "/api/conversations/loc1/events/search"
    assert paths[1][1]["body"] == "squash"


def test_local_search_messages_ignores_injected_context_only_matches():
    """The server's `body` also matches extended_content (skill docs); don't report those."""

    def handler(request):
        if request.url.path.endswith("/count"):
            return httpx.Response(200, json=1)
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "kind": "MessageEvent",
                        "llm_message": {"content": [{"type": "text", "text": "unrelated request"}]},
                        "extended_content": [
                            {"type": "text", "text": "skill docs mention merge_method=squash"}
                        ],
                    }
                ]
            },
        )

    host = Host(name="local", kind="local", host="http://localhost:8000", api_key="s")
    with make_client(handler) as client:
        found = LocalTarget(host, client).search_messages("loc1", "squash")

    assert found.count == 0
    assert not found.hit


def test_local_search_messages_skips_fetch_when_count_is_zero():
    paths = []

    def handler(request):
        paths.append(request.url.path)
        return httpx.Response(200, json=0)

    host = Host(name="local", kind="local", host="http://localhost:8000", api_key="s")
    with make_client(handler) as client:
        found = LocalTarget(host, client).search_messages("loc1", "nothing")

    assert found.count == 0
    assert not found.hit
    assert len(paths) == 1


def test_cloud_search_messages_scans_message_events_only():
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "kind": "MessageEvent",
                        "llm_message": {
                            "role": "user",
                            "content": [{"type": "text", "text": "Please SQUASH the commits"}],
                        },
                    },
                    {
                        "kind": "MessageEvent",
                        "llm_message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "unrelated"}],
                        },
                    },
                ],
                "next_page_id": None,
            },
        )

    with make_client(handler) as client:
        found = CloudTarget(_cloud_host(), client).search_messages("abc123", "squash")

    assert found.count == 1
    assert found.scanned == 2
    assert found.events[0]["llm_message"]["role"] == "user"
    assert seen[0]["kind__eq"] == "MessageEvent"
    assert seen[0]["sort_order"] == "TIMESTAMP"
    assert seen[0]["exclude_full_state"] == "true"


def test_cloud_search_messages_marks_truncation():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "items": [{"kind": "MessageEvent", "llm_message": {"content": []}}],
                "next_page_id": "next",
            },
        )

    with make_client(handler) as client:
        found = CloudTarget(_cloud_host(), client).search_messages(
            "abc123", "anything", max_events=2
        )

    assert found.truncated is True


def test_cloud_events_rejects_body_filter():
    from oh.targets import TargetError

    def handler(request):  # pragma: no cover - must not be called
        raise AssertionError("no request expected")

    with make_client(handler) as client:
        with pytest.raises(TargetError):
            CloudTarget(_cloud_host(), client).events("abc123", body="squash")


def test_list_pages_past_the_100_row_cap():
    pages = {
        None: {"items": [dict(CLOUD_ITEM, id=f"a{i}") for i in range(100)], "next_page_id": "p2"},
        "p2": {"items": [dict(CLOUD_ITEM, id="b1")], "next_page_id": None},
    }
    calls = []

    def handler(request):
        calls.append(dict(request.url.params))
        return httpx.Response(200, json=pages[request.url.params.get("page_id")])

    with make_client(handler) as client:
        items = CloudTarget(_cloud_host(), client).list(limit=150)

    assert len(items) == 101
    assert [call["limit"] for call in calls] == ["100", "50"]


def test_event_text_joins_content_and_reasoning():
    event = {
        "llm_message": {
            "content": [
                {"type": "text", "text": "first"},
                {"type": "image_url", "image_url": {"url": "x"}},
                {"type": "text", "text": "second"},
            ]
        },
        "reasoning_content": "because",
    }
    assert event_text(event) == "first\nsecond\nbecause"
    assert event_text({"llm_message": {"content": "plain"}}) == "plain"
    assert event_text({}) == ""


def test_local_find_filters_tag_presence_client_side():
    archived = dict(LOCAL_ITEM, id="arch", tags={"archived": "true"})
    pinned = dict(LOCAL_ITEM, id="pin", tags={"pinned": "true"})
    plain = dict(LOCAL_ITEM, id="plain", tags={})
    items = [archived, pinned, plain]

    def handler(request):
        return httpx.Response(200, json={"items": items})

    host = Host(name="local", kind="local", host="http://localhost:8000", api_key="s")
    with make_client(handler) as client:
        target = LocalTarget(host, client)
        without = target.find(Filters(without_tags=("archived",)), limit=10)
        has = target.find(Filters(has_tags=("pinned",)), limit=10)
        both = target.find(Filters(has_tags=("pinned",), without_tags=("archived",)), limit=10)

    assert [item.id for item in without] == ["pin", "plain"]
    assert [item.id for item in has] == ["pin"]
    assert [item.id for item in both] == ["pin"]


def test_local_find_filters_automations_client_side():
    by_id = dict(LOCAL_ITEM, id="auto-id", tags={"automationid": "a1"})
    by_trigger = dict(LOCAL_ITEM, id="auto-trig", tags={"automationtrigger": "cron"})
    manual = dict(LOCAL_ITEM, id="manual", tags={"clientsource": "agentcanvas"})
    items = [by_id, by_trigger, manual]

    def handler(request):
        return httpx.Response(200, json={"items": items})

    host = Host(name="local", kind="local", host="http://localhost:8000", api_key="s")
    with make_client(handler) as client:
        target = LocalTarget(host, client)
        only = target.find(Filters(automations=True), limit=10)
        hidden = target.find(Filters(automations=False), limit=10)

    assert [item.id for item in only] == ["auto-id", "auto-trig"]
    assert [item.id for item in hidden] == ["manual"]


def test_cloud_find_filters_automations_by_trigger():
    automated = dict(CLOUD_ITEM, id="auto", trigger="automation")
    manual = dict(CLOUD_ITEM, id="manual", trigger="user")
    items = [automated, manual]

    def handler(request):
        return httpx.Response(200, json={"items": items})

    with make_client(handler) as client:
        target = CloudTarget(_cloud_host(), client)
        only = target.find(Filters(automations=True), limit=10)
        hidden = target.find(Filters(automations=False), limit=10)

    assert [item.id for item in only] == ["auto"]
    assert [item.id for item in hidden] == ["manual"]


def test_cloud_tag_presence_stays_client_side():
    """`tags__contains` needs key=value, so presence/absence must not be sent."""
    calls = []
    archived = dict(CLOUD_ITEM, id="arch", tags={"archived": "true"})
    plain = dict(CLOUD_ITEM, id="plain", tags={})

    def handler(request):
        calls.append(dict(request.url.params))
        return httpx.Response(200, json={"items": [archived, plain]})

    with make_client(handler) as client:
        items = CloudTarget(_cloud_host(), client).find(
            Filters(without_tags=("archived",), title_contains="Fix"), limit=10
        )

    assert calls[0]["title__contains"] == "Fix"  # the server-side part still goes
    assert "tags__contains" not in calls[0]
    assert [item.id for item in items] == ["plain"]


def test_local_search_requests_updated_at_ordering():
    """The server defaults to CREATED_AT_DESC, which makes `limit` cut the wrong rows."""
    calls = []

    def handler(request):
        calls.append(dict(request.url.params))
        return httpx.Response(200, json={"items": []})

    with make_client(handler) as client:
        LocalTarget(_local_host(), client).find(Filters(), limit=5)

    assert calls[0]["sort_order"] == "UPDATED_AT_DESC"


def test_is_archived_covers_the_sidebar_tag():
    assert is_archived(Conversation(id="a", tags={"archived": "true"}))
    assert is_archived(Conversation(id="a", tags={"archived": "True"}))
    assert not is_archived(Conversation(id="a", tags={"archived": "false"}))
    assert not is_archived(Conversation(id="a", tags={}))


def test_is_archived_covers_a_deleted_sandbox():
    """The cloud UI calls a conversation archived once its sandbox is MISSING."""
    assert is_archived(Conversation(id="a", sandbox_status="MISSING"))
    assert is_archived(Conversation(id="a", sandbox_status="missing"))
    assert not is_archived(Conversation(id="a", sandbox_status="RUNNING"))
    assert not is_archived(Conversation(id="a", sandbox_status=None))


def test_display_status_is_one_word_per_conversation():
    """Archived, then the live agent status, then the sandbox state in our words."""
    assert Conversation(id="a", sandbox_status="MISSING").display_status() == "archived"
    assert Conversation(id="a", tags={"archived": "true"}).display_status() == "archived"
    assert Conversation(id="a", status="finished", sandbox_status="PAUSED").display_status() == (
        "finished"
    )
    assert Conversation(id="a", status="paused", sandbox_status="RUNNING").display_status() == (
        "paused"
    )
    assert Conversation(id="a", sandbox_status="PAUSED").display_status() == "stopped"
    assert Conversation(id="a", sandbox_status="STARTING").display_status() == "starting"
    assert Conversation(id="a").display_status() is None


def test_sandbox_label_speaks_the_cli_vocabulary():
    assert sandbox_label("PAUSED") == "stopped"
    assert sandbox_label("paused") == "stopped"
    assert sandbox_label(" RUNNING ") == "running"
    assert sandbox_label(None) is None
    assert sandbox_label("") is None


def test_filters_active_fields_tracks_every_filter():
    assert Filters().empty
    assert Filters(automations=False).active_fields() == {"automations"}

    assert Filters(has_tags=("pinned",)).active_fields() == {"has_tags"}
    assert Filters(without_tags=("archived",)).active_fields() == {"without_tags"}
    assert Filters(archived=True).active_fields() == {"archived"}
    assert Filters(archived=False).active_fields() == {"archived"}
    assert Filters(workspace="/w/proj").active_fields() == {"workspace"}
    assert Filters().active_fields() == set()
    assert not Filters(automations=False).empty


def test_workspace_filter_matches_a_path_substring():
    item = Conversation(id="loc1", workspace="/Users/u/workspace/project/loc1")

    def handler(request):
        return httpx.Response(200, json={"items": [LOCAL_ITEM]})

    with make_client(handler) as client:
        target = LocalTarget(_local_host(), client)
        assert target._matches(item, Filters(workspace="PROJECT/loc1"))
        assert target._matches(item, Filters(workspace="/users/u/"))
        assert not target._matches(item, Filters(workspace="/w/other"))
        # A conversation with no workspace cannot match one.
        assert not target._matches(Conversation(id="x"), Filters(workspace="project"))


def _local_host():
    return Host(name="local", kind="local", host="http://localhost:8000", api_key="s")


def test_local_archived_filters_by_tag_only():
    """Archived is what the sidebar produces: the tag, nothing else."""
    tag_archived = dict(LOCAL_ITEM, id="tagarch", tags={"archived": "true"})
    plain = dict(LOCAL_ITEM, id="plain")

    def handler(request):
        return httpx.Response(200, json={"items": [tag_archived, plain]})

    with make_client(handler) as client:
        found = LocalTarget(_local_host(), client).find(Filters(archived=True), limit=10)

    assert [item.id for item in found] == ["tagarch"]


def test_local_ignores_the_server_archive_partition():
    """`/archive` exists but no UI uses it, so `oh` must not invent that state.

    A payload carrying `archived_at` (only the unused server partition sets it)
    is neither archived nor scanned for, and costs no extra request.
    """
    calls = []
    server_archived = dict(LOCAL_ITEM, id="srvarch", archived_at="2026-12-19T10:00:00Z")

    def handler(request):
        calls.append((request.url.path, dict(request.url.params)))
        return httpx.Response(200, json={"items": [server_archived, LOCAL_ITEM]})

    with make_client(handler) as client:
        target = LocalTarget(_local_host(), client)
        listed = target.find(Filters(), limit=10)
        found = target.find(Filters(archived=True), limit=10)

    assert not any(is_archived(item) for item in listed)
    assert found == []
    assert {path for path, _ in calls} == {"/api/conversations/search"}
    assert not any("archived" in params for _, params in calls)


def test_local_active_excludes_tag_archived():
    tag_archived = dict(LOCAL_ITEM, id="tagarch", tags={"archived": "true"})
    plain = dict(LOCAL_ITEM, id="plain")

    def handler(request):
        return httpx.Response(200, json={"items": [tag_archived, plain]})

    with make_client(handler) as client:
        found = LocalTarget(_local_host(), client).find(Filters(archived=False), limit=10)

    assert [item.id for item in found] == ["plain"]


def test_local_default_makes_one_shallow_search_request():
    """One window, one request: the server sorts, and the client re-sort is a no-op."""
    calls = []

    def handler(request):
        calls.append((request.url.path, dict(request.url.params)))
        return httpx.Response(200, json={"items": [LOCAL_ITEM]})

    with make_client(handler) as client:
        listed = LocalTarget(_local_host(), client).find(Filters(), limit=10)

    assert [item.id for item in listed] == [LOCAL_ITEM["id"]]
    assert [path for path, _ in calls] == ["/api/conversations/search"]
    assert calls[0][1]["sort_order"] == "UPDATED_AT_DESC"
    assert calls[0][1]["limit"] == "10"


def test_cloud_sorts_the_window_by_updated():
    """Creation order is the server's; the window is re-sorted by activity."""
    old_but_resumed = dict(
        CLOUD_ITEM, id="old1", created_at="2026-01-01T00:00:00Z", updated_at="2026-12-19T09:00:00Z"
    )
    new_and_idle = dict(
        CLOUD_ITEM, id="new1", created_at="2026-12-18T00:00:00Z", updated_at="2026-12-18T00:00:00Z"
    )
    calls = []

    def handler(request):
        calls.append(dict(request.url.params))
        return httpx.Response(200, json={"items": [new_and_idle, old_but_resumed]})

    with make_client(handler) as client:
        found = CloudTarget(_cloud_host(), client).find(Filters(), limit=2)

    assert [item.id for item in found] == ["old1", "new1"]
    assert calls[0]["limit"] == "2"  # the window is the knob


def test_cloud_limit_pages_past_the_100_cap():
    """A page is capped at 100; a wider --limit is what reaches further back."""
    calls = []

    def handler(request):
        calls.append(dict(request.url.params))
        items = [dict(CLOUD_ITEM, id=f"c{i}") for i in range(100)]
        return httpx.Response(200, json={"items": items, "next_page_id": "more"})

    with make_client(handler) as client:
        found = CloudTarget(_cloud_host(), client).find(Filters(), limit=250)

    assert [call["limit"] for call in calls] == ["100", "100", "50"]
    assert len(found) == 250


def test_find_with_no_limit_walks_every_page():
    """`limit=None` (conv find's default --scan 0) keeps paging until the server runs out."""
    calls = []

    def handler(request):
        page = request.url.params.get("page_id")
        calls.append(page)
        if page is None:
            items = [dict(CLOUD_ITEM, id=f"a{i}") for i in range(100)]
            return httpx.Response(200, json={"items": items, "next_page_id": "p2"})
        items = [dict(CLOUD_ITEM, id=f"b{i}") for i in range(7)]
        return httpx.Response(200, json={"items": items, "next_page_id": None})

    with make_client(handler) as client:
        found = CloudTarget(_cloud_host(), client).find(limit=None)

    assert len(found) == 107
    assert calls == [None, "p2"]


def test_cloud_count_uses_the_same_server_filters():
    """The count covers rows the window never fetched, so it takes the search's filters."""
    calls = []

    def handler(request):
        calls.append((request.url.path, dict(request.url.params)))
        return httpx.Response(200, json=143)

    with make_client(handler) as client:
        total = CloudTarget(_cloud_host(), client).count(Filters(title_contains="api"))

    assert total == 143
    assert calls[0][0] == "/api/v1/app-conversations/count"
    assert calls[0][1]["title__contains"] == "api"


def test_local_count_asks_the_agent_server():
    calls = []

    def handler(request):
        calls.append((request.url.path, dict(request.url.params)))
        return httpx.Response(200, json=22)

    with make_client(handler) as client:
        total = LocalTarget(_local_host(), client).count(Filters(status="running"))

    assert total == 22
    assert calls[0][0] == "/api/conversations/count"
    assert calls[0][1]["status"] == "running"


def test_cloud_status_never_borrows_the_sandbox_lifecycle():
    """STATUS is the agent's state; a stopped sandbox is the SANDBOX column's job."""
    assert cloud_status({"execution_status": "finished", "sandbox_status": "RUNNING"}) == "finished"
    assert cloud_status({"execution_status": None, "sandbox_status": "PAUSED"}) is None
    assert cloud_status({"execution_status": None, "sandbox_status": "STARTING"}) is None
    assert cloud_status({"execution_status": None, "sandbox_status": "MISSING"}) is None
    assert cloud_status({"execution_status": "", "sandbox_status": "RUNNING"}) is None
    assert cloud_status({}) is None


def test_cloud_find_keeps_sandbox_state_out_of_status():
    """End to end: no execution status means no status, but the sandbox still reports."""

    def handler(request):
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "paused1",
                        "title": "Initial Greeting",
                        "execution_status": None,
                        "sandbox_status": "PAUSED",
                    }
                ]
            },
        )

    with make_client(handler) as client:
        items = CloudTarget(_cloud_host(), client).find(Filters(), limit=10)

    assert [(item.id, item.status, item.sandbox_status) for item in items] == [
        ("paused1", None, "PAUSED")
    ]


def test_cloud_archived_is_a_deleted_sandbox():
    """Cloud archiving is the sandbox being gone; the UI cannot restore it."""

    def handler(request):
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "gone",
                        "title": "Old",
                        "sandbox_status": "MISSING",
                        "sandbox_id": "sb1",
                    },
                    {
                        "id": "live",
                        "title": "New",
                        "sandbox_status": "RUNNING",
                        "sandbox_id": "sb2",
                    },
                ]
            },
        )

    with make_client(handler) as client:
        target = CloudTarget(_cloud_host(), client)
        archived = target.find(Filters(archived=True), limit=10)
        active = target.find(Filters(archived=False), limit=10)

    assert [item.id for item in archived] == ["gone"]
    assert [item.id for item in active] == ["live"]


def test_cloud_resume_refuses_an_archived_conversation():
    conv = {"id": "abc", "title": "Old", "sandbox_id": "sb1", "sandbox_status": "MISSING"}

    def handler(request):
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"items": []})
        return httpx.Response(200, json=[conv])

    with make_client(handler) as client:
        target = CloudTarget(_cloud_host(), client)
        with pytest.raises(TargetError, match="archived"):
            target.resume("abc")


def test_cloud_archived_filters_by_tag():
    """A hand-set `archived=true` tag counts too, even where the UI does not use one."""

    def handler(request):
        return httpx.Response(
            200,
            json={
                "items": [
                    {"id": "arch", "title": "Old", "tags": {"archived": "true"}},
                    {"id": "live", "title": "New", "tags": {}},
                ]
            },
        )

    with make_client(handler) as client:
        found = CloudTarget(_cloud_host(), client).find(Filters(archived=True), limit=10)

    assert [item.id for item in found] == ["arch"]


def test_resolve_id_scans_the_visible_partition():
    full = "b5ba06b1" + "0" * 24
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"items": [dict(LOCAL_ITEM, id=full)]})

    with make_client(handler) as client:
        resolved = LocalTarget(_local_host(), client).resolve_id("b5ba06b1")

    assert resolved == full
    assert calls == ["/api/conversations/search"]


def test_resolve_id_reports_a_missing_prefix():
    def handler(request):
        return httpx.Response(200, json={"items": [LOCAL_ITEM]})

    with make_client(handler) as client:
        with pytest.raises(InvalidArgument, match="starts with 'deadbeef'"):
            LocalTarget(_local_host(), client).resolve_id("deadbeef")


def test_conversation_as_dict_includes_trigger_but_no_server_partition_state():
    payload = Conversation(id="c1", trigger="automation").as_dict()
    assert payload["trigger"] == "automation"
    assert "archived_at" not in payload


def test_a_200_that_is_not_json_is_a_clean_error():
    """A proxy or captive portal answering 200 text/html must not raise JSONDecodeError."""
    from oh.transport import send

    def handler(request):
        return httpx.Response(
            200, headers={"content-type": "text/html"}, text="<html>sign in</html>"
        )

    with make_client(handler) as client:
        with pytest.raises(TargetError, match="text/html, not JSON"):
            send(
                client,
                "GET",
                "http://fake/api/conversations",
                path="/api/conversations",
                reach="http://fake",
            )


def test_an_empty_body_is_not_checked_for_json():
    from oh.transport import send

    def handler(request):
        return httpx.Response(204)

    with make_client(handler) as client:
        response = send(client, "POST", "http://fake/api/x", path="/api/x", reach="http://fake")

    assert response.status_code == 204


def test_api_key_status_matches_the_cloud_ui():
    from oh.models import api_key_status

    now = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
    assert api_key_status({"expires_at": "2026-12-24T03:40:49Z"}, now) == "expired"
    assert api_key_status({"expires_at": "2026-12-31T22:28:25Z"}, now) == "active"
    assert api_key_status({"not_before": "2027-01-01T00:00:00Z"}, now) == "pending"
    assert api_key_status({}, now) == "active"


def test_api_key_status_lets_expiry_beat_not_before():
    """The UI checks expiry first, so a key that is both reads as expired."""
    from oh.models import api_key_status

    now = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
    record = {"expires_at": "2026-12-24T03:00:00Z", "not_before": "2027-01-01T00:00:00Z"}
    assert api_key_status(record, now) == "expired"


def test_api_key_status_treats_a_naive_timestamp_as_utc():
    from oh.models import api_key_status

    now = datetime(2026, 12, 24, tzinfo=timezone.utc)
    assert api_key_status({"expires_at": "2020-01-01T00:00:00"}, now) == "expired"


def _conv(cid, parent=None, updated="2026-12-20T00:00:00Z"):
    return Conversation(id=cid, title=cid, parent_id=parent, updated_at=updated)


def test_nest_conversations_keeps_the_parent_where_its_own_timestamp_put_it():
    """Nesting must not reorder: a busy child does not pull its parent up.

    This mirrors `nestSubConversations` in the cloud UI, which sorts the flat
    list first and then moves children under their parent.
    """
    from oh.models import nest_conversations

    items = [
        _conv("newest"),
        _conv("parent"),
        _conv("child-a", parent="parent"),
        _conv("child-b", parent="parent"),
        _conv("older"),
    ]

    rows = nest_conversations(items)

    assert [row.conversation.id for row in rows] == [
        "newest",
        "parent",
        "child-a",
        "child-b",
        "older",
    ]
    assert [row.prefix for row in rows] == ["", "", "├─ ", "└─ ", ""]
    assert rows[1].child_count == 2
    assert rows[2].child_count == 0


def test_nest_conversations_indents_grandchildren_under_their_branch():
    from oh.models import nest_conversations

    items = [
        _conv("root"),
        _conv("a", parent="root"),
        _conv("a1", parent="a"),
        _conv("b", parent="root"),
    ]

    rows = nest_conversations(items)

    assert [(row.conversation.id, row.prefix) for row in rows] == [
        ("root", ""),
        ("a", "├─ "),
        ("a1", "│  └─ "),
        ("b", "└─ "),
    ]


def test_nest_conversations_leaves_an_orphan_at_the_top_level():
    """A parent outside the window keeps its row: pagination must not hide it."""
    from oh.models import nest_conversations

    rows = nest_conversations([_conv("first"), _conv("lost", parent="not-loaded")])

    assert [(row.conversation.id, row.prefix) for row in rows] == [
        ("first", ""),
        ("lost", ""),
    ]


def test_nest_conversations_survives_a_parent_cycle():
    from oh.models import nest_conversations

    items = [_conv("a", parent="b"), _conv("b", parent="a")]

    rows = nest_conversations(items)

    assert [row.conversation.id for row in rows] == ["a", "b"]
    assert all(row.prefix == "" for row in rows)


def test_nest_conversations_treats_a_self_parent_as_a_root():
    from oh.models import nest_conversations

    rows = nest_conversations([_conv("loop", parent="loop")])

    assert rows[0].prefix == ""
    assert rows[0].child_count == 0


def test_conversation_json_carries_the_parent_link():
    payload = Conversation(id="c1", parent_id="p1", child_ids=["c2", "c3"]).as_dict()

    assert payload["parent_conversation_id"] == "p1"
    assert payload["sub_conversation_ids"] == ["c2", "c3"]


def test_filters_count_the_parent_fields_but_not_the_include_flag():
    from oh.models import Filters

    assert Filters(children=False).active_fields() == {"children"}
    assert Filters(parent_id="p1").active_fields() == {"parent_id"}
    # `with_children` shapes the request; it is not a filter, so it must not
    # make the total dishonest.
    assert Filters(with_children=True).active_fields() == set()


def test_cloud_maps_the_parent_link():
    item = dict(CLOUD_ITEM, parent_conversation_id="p1", sub_conversation_ids=["c2"])

    def handler(request):
        return httpx.Response(200, json={"items": [item], "next_page_id": None})

    with make_client(handler) as client:
        conversations, _ = CloudTarget(_cloud_host(), client)._search(10)

    assert conversations[0].parent_id == "p1"
    assert conversations[0].child_ids == ["c2"]


def test_cloud_asks_for_sub_conversations_only_when_asked():
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"items": [], "next_page_id": None})

    with make_client(handler) as client:
        target = CloudTarget(_cloud_host(), client)
        target.list(limit=1, params=target._server_params(Filters()))
        target.list(limit=1, params=target._server_params(Filters(with_children=True)))

    assert "include_sub_conversations" not in seen[0]
    assert seen[1]["include_sub_conversations"] == "true"


def test_resolve_id_scans_with_children_included():
    """A child's prefix must resolve even where a search hides children."""
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"items": [], "next_page_id": None})

    with make_client(handler) as client:
        with pytest.raises(InvalidArgument):
            CloudTarget(_cloud_host(), client).resolve_id("deadbeef")

    assert seen[0]["include_sub_conversations"] == "true"


# -- the organization list, the one cloud route that still returns a deleted row

ORG_ITEM = {
    "id": "9de72ac4-b7b8-4d67-baa6-1fb5d18c2c02",
    "title": "Deleted probe",
    "llm_model": "openhands/deepseek-v4.1-flash",
    "agent_kind": "openhands",
    "user_id": "u1",
    "user_email": "a@example.com",
    "created_at": "2026-12-31T23:20:22.049931",
    "updated_at": "2026-12-31T23:20:31.670932",
    "sandbox_id": "sbx1",
    "sandbox_status": None,
    "runtime_url": None,
    "execution_status": "finished",
    "selected_repository": None,
    "selected_branch": None,
    "git_provider": None,
    "trigger": "openhands_api",
    "pr_number": [],
    "pr_merged": None,
    "tags": {"archiveworkspacepath": "/workspace/project"},
    "accumulated_cost": 0.0,
    "prompt_tokens": 94565,
    "completion_tokens": 1342,
    "total_tokens": 95907,
    "cache_read_tokens": 86400,
    "cache_write_tokens": 0,
}


def _org_client(handler):
    return make_client(handler)


def test_org_row_becomes_a_conversation_with_its_totals():
    """The row carries what `metrics` carries, so the usage folds read it unchanged."""
    seen = {}

    def handler(request):
        if request.url.path == "/api/v1/users/me":
            return httpx.Response(
                200, json={"org_id": "org1", "permissions": ["view_org_conversations"]}
            )
        assert request.url.path == "/api/organizations/org1/conversations"
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"items": [ORG_ITEM], "total_items": 1, "total_pages": 1})

    with _org_client(handler) as client:
        records, rows = CloudTarget(_cloud_host(), client).find_with_deleted(
            Filters(with_children=True), limit=10
        )

    assert rows == 1
    assert len(records) == 1
    item = records[0]
    # Dashed on this route, undashed everywhere else in `oh`; a mismatch would
    # make `--by conversation` and every id lookup disagree with `conv list`.
    assert item.id == "9de72ac4b7b84d67baa61fb5d18c2c02"
    assert item.model == "openhands/deepseek-v4.1-flash"
    assert item.status == "finished"
    assert item.tags == {"archiveworkspacepath": "/workspace/project"}
    usage = item.usage
    assert usage is not None
    assert usage.tokens.prompt == 94565
    assert usage.tokens.completion == 1342
    assert usage.tokens.cache_read == 86400
    assert usage.tokens.total == 95907
    assert usage.cost_by_currency == {}
    # `oh usage` always asks for the tree, and this route needs telling.
    assert seen["params"]["include_sub_conversations"] == "true"
    assert seen["params"]["per_page"] == "100"


def test_find_with_deleted_refuses_a_key_without_the_org_permission():
    def handler(request):
        assert request.url.path == "/api/v1/users/me"
        return httpx.Response(200, json={"org_id": "org1", "permissions": ["view_org_settings"]})

    with _org_client(handler) as client:
        with pytest.raises(InvalidArgument) as exc:
            CloudTarget(_cloud_host(), client).find_with_deleted(Filters(), limit=5)
    assert "org admin or owner role" in str(exc.value)


def test_find_with_deleted_turns_a_403_into_the_role_it_needs():
    """Without a permission list the server decides; a 403 must not read as a bad key."""

    def handler(request):
        if request.url.path == "/api/v1/users/me":
            return httpx.Response(200, json={"org_id": "org1"})
        return httpx.Response(403, json={"detail": "Insufficient permissions"})

    with _org_client(handler) as client:
        with pytest.raises(InvalidArgument) as exc:
            CloudTarget(_cloud_host(), client).find_with_deleted(Filters(), limit=5)
    assert "organization conversation list" in str(exc.value)


def test_find_with_deleted_skips_the_tree_filters_the_row_cannot_answer():
    """The org row has no parent field, so a tree filter must not empty the window."""

    def handler(request):
        if request.url.path == "/api/v1/users/me":
            return httpx.Response(
                200, json={"org_id": "org1", "permissions": ["view_org_conversations"]}
            )
        return httpx.Response(200, json={"items": [ORG_ITEM], "total_items": 1, "total_pages": 1})

    with _org_client(handler) as client:
        records, _rows = CloudTarget(_cloud_host(), client).find_with_deleted(
            Filters(children=True), limit=5
        )
    assert len(records) == 1


def test_find_with_deleted_pages_and_filters_the_window_client_side():
    """The route takes no date filter, so the window runs here — and it pages."""
    pages = {}

    def handler(request):
        if request.url.path == "/api/v1/users/me":
            return httpx.Response(
                200, json={"org_id": "org1", "permissions": ["view_org_conversations"]}
            )
        page = request.url.params["page"]
        pages[page] = True
        item = dict(ORG_ITEM)
        item["id"] = f"{page}de72ac4-b7b8-4d67-baa6-1fb5d18c2c02"
        item["updated_at"] = "2026-12-01T00:00:00" if page == "1" else "2026-12-31T00:00:00"
        return httpx.Response(200, json={"items": [item], "total_items": 2, "total_pages": 2})

    since = datetime(2026, 12, 15, tzinfo=timezone.utc)
    with _org_client(handler) as client:
        records, rows = CloudTarget(_cloud_host(), client).find_with_deleted(
            Filters(since=since, with_children=True), limit=10
        )

    assert pages == {"1": True, "2": True}
    assert rows == 2
    assert [item.id for item in records] == ["2de72ac4b7b84d67baa61fb5d18c2c02"]

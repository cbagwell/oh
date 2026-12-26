"""Sub-agent timelines: archive parsing, addressing, and the two CLI views."""

from __future__ import annotations

import io
import json
import tarfile
from types import SimpleNamespace

import httpx
import pytest
from click.testing import CliRunner

from oh import render, subagents, ui
from oh import targets as targets_mod
from oh.cli import conv_read as conv_read_mod
from oh.cli import main
from oh.errors import InvalidArgument, NotFound, TargetError

CID = "c1" * 16
SUB_A = "aa" * 16
SUB_B = "bb" * 16


def _event(index: int, kind: str = "ActionEvent", **extra) -> bytes:
    payload = {"kind": kind, "timestamp": f"2026-01-01T00:00:{index:02d}", **extra}
    return json.dumps(payload).encode()


def _tar(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, payload in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def _whole_tree() -> bytes:
    """The archive of `<conv>/subagents`, with the noise a real one carries."""
    return _tar(
        {
            f"subagents/{SUB_A}/base_state.json": b"{}",
            f"subagents/{SUB_A}/events/event-00001-1.json": _event(1),
            f"subagents/{SUB_A}/events/event-00000-0.json": _event(0),
            f"subagents/{SUB_A}/events/.eventlog.lock": b"",
            "subagents/archive_manifest.json": b"{}",
            f"subagents/{SUB_B}/events/event-00000-0.json": _event(9),
            # A sub-agent that delegated again: not a top-level delegation.
            f"subagents/{SUB_A}/subagents/{'cc' * 16}/events/event-00000-0.json": _event(5),
        }
    )


def test_parse_archive_orders_by_event_prefix_and_skips_noise():
    subs = subagents.parse_archive(_whole_tree(), subagents.SUBAGENTS_DIR)

    assert [sub.id for sub in subs] == [SUB_A, SUB_B]
    assert [event["timestamp"][-2:] for event in subs[0].events] == ["00", "01"]
    assert subs[0].count == 2 and subs[1].count == 1
    assert subs[0].raw_bytes > 0


def test_parse_archive_reads_a_single_subagents_own_directory():
    data = _tar(
        {
            f"{SUB_A}/events/event-00000-0.json": _event(0),
            f"{SUB_A}/events/event-00001-1.json": _event(1),
        }
    )

    subs = subagents.parse_archive(data, SUB_A)

    assert len(subs) == 1 and subs[0].id == SUB_A and subs[0].count == 2


def test_split_address_separates_before_id_resolution():
    assert subagents.split_address("c1") == ("c1", None)
    assert subagents.split_address("c1/aa") == ("c1", "aa")
    with pytest.raises(InvalidArgument) as exc:
        subagents.split_address("c1/")
    assert "nothing after" in str(exc.value)
    with pytest.raises(InvalidArgument) as exc:
        subagents.split_address("c1/a/b")
    assert "too many parts" in str(exc.value)


def _subs(*names: str | None) -> list[subagents.SubAgent]:
    ids = [SUB_A, SUB_B, "dd" * 16]
    return [subagents.SubAgent(id=ids[i], name=name) for i, name in enumerate(names)]


def test_select_by_index_id_prefix_and_name():
    subs = _subs("bash-runner", "web-researcher", None)

    assert subagents.select("2", subs).id == SUB_B
    assert subagents.select(SUB_B, subs).id == SUB_B
    assert subagents.select("bbbb", subs).id == SUB_B
    assert subagents.select("web-researcher", subs).id == SUB_B


def test_select_reports_ambiguity_and_range():
    subs = _subs("bash-runner", "bash-runner", None)

    with pytest.raises(InvalidArgument) as exc:
        subagents.select("bash-runner", subs)
    assert "2 sub-agents are named bash-runner: 1 (aaaaaaaa), 2 (bbbbbbbb)" == str(exc.value)

    with pytest.raises(InvalidArgument) as exc:
        subagents.select("4", subs)
    assert "1-3" in str(exc.value)

    with pytest.raises(InvalidArgument) as exc:
        subagents.select("zzzz", subs)
    assert "no sub-agent named" in str(exc.value)

    with pytest.raises(InvalidArgument):
        subagents.select("1", [])


def _prompt_sub(prompt: str, sub_id: str = SUB_A) -> subagents.SubAgent:
    return subagents.SubAgent(
        id=sub_id,
        events=[
            {
                "kind": "MessageEvent",
                "llm_message": {"role": "user", "content": [{"type": "text", "text": prompt}]},
            }
        ],
    )


def _task_action(prompt: str, agent: str, action_id: str | None = None) -> dict:
    return {
        "kind": "ActionEvent",
        "id": action_id or f"action-{prompt}",
        "tool_name": "task",
        "action": {"kind": "TaskAction", "prompt": prompt, "subagent_type": agent},
    }


def test_name_subagents_matches_prompt_not_position():
    subs = [_prompt_sub("second", SUB_A), _prompt_sub("first", SUB_B)]
    actions = [_task_action("first", "web-researcher"), _task_action("second", "bash-runner")]

    subagents.name_subagents(subs, actions)

    assert [sub.name for sub in subs] == ["bash-runner", "web-researcher"]


def test_name_subagents_falls_back_to_order_unless_disabled():
    subs = [_prompt_sub("edited", SUB_A)]
    actions = [_task_action("original", "bash-runner")]

    subagents.name_subagents(subs, actions)
    assert subs[0].name == "bash-runner"

    subs[0].name = None
    subagents.name_subagents(subs, actions, fallback=False)
    assert subs[0].name is None


def test_pair_orders_matched_pairs_by_delegation():
    """Pairs come back in delegation order even when the subs are sorted otherwise."""
    subs = [_prompt_sub("b", SUB_B), _prompt_sub("a", SUB_A)]
    actions = [_task_action("a", "bash-runner"), _task_action("b", "web-researcher")]

    pairs = subagents.pair(subs, actions)

    assert [(action["action"]["subagent_type"], sub.id) for action, sub in pairs] == [
        ("bash-runner", SUB_A),
        ("web-researcher", SUB_B),
    ]


def test_pair_returns_a_subagent_with_no_delegation_last_and_unanchored():
    """A sub-agent whose delegation is gone (or was never seen) still comes back."""
    subs = [_prompt_sub("a", SUB_A), _prompt_sub("orphan", SUB_B)]
    actions = [_task_action("a", "bash-runner")]

    pairs = subagents.pair(subs, actions)

    assert [(bool(action), sub.id) for action, sub in pairs] == [(True, SUB_A), (False, SUB_B)]


def test_pair_keeps_one_anchor_per_action_id_and_drops_the_duplicate():
    """Two delegations sharing an action id: one keeps it, the other stays unpaired.

    Ids are UUIDs, so this is malformed input — but it must not attach one
    sub-agent's timeline to the other's step, which is the failure F3 fixed.
    """
    subs = [
        _delegated_sub(SUB_A, "first", "ran-first"),
        _delegated_sub(SUB_B, "second", "ran-second"),
    ]
    actions = [
        _task_action("first", "bash-runner", action_id="dup"),
        _task_action("second", "bash-runner", action_id="dup"),
    ]

    pairs = subagents.pair(subs, actions)

    assert [(bool(action), sub.id) for action, sub in pairs] == [(True, SUB_A), (False, SUB_B)]


class _PagedTarget:
    def __init__(self, pages: list[list[dict]]):
        self.pages = pages
        self.calls: list[dict] = []

    def events_page(self, conversation_id, **kwargs):
        self.calls.append(kwargs)
        index = int(kwargs.get("page_id") or 0)
        next_id = str(index + 1) if index + 1 < len(self.pages) else None
        return self.pages[index], next_id


def test_delegations_pages_and_keeps_only_task_actions():
    target = _PagedTarget(
        [
            [
                _task_action("one", "bash-runner"),
                {"kind": "ActionEvent", "tool_name": "terminal"},
            ],
            [
                {"kind": "ObservationEvent", "tool_name": "task"},
                _task_action("two", "web-researcher"),
            ],
        ]
    )

    actions = subagents.delegations(target, CID)

    assert [action["action"]["prompt"] for action in actions] == ["one", "two"]
    assert target.calls[0]["kind"] == "ActionEvent"
    assert target.calls[0]["limit"] == 100


def test_fetch_returns_none_when_the_directory_is_missing():
    sandbox = _FakeSandbox({})

    assert subagents.fetch(sandbox, "/store/c1/subagents") is None
    assert subagents.of(sandbox, "/store/c1") == []


def test_one_raises_when_that_subagent_is_gone():
    sandbox = _FakeSandbox({})

    with pytest.raises(NotFound):
        subagents.one(sandbox, "/store/c1", SUB_A)


class _FakeSandbox:
    """Stands in for `oh.sandbox.Sandbox` over a dict of archive bytes."""

    def __init__(self, archives: dict[str, bytes | None], directory: str = "/store/c1"):
        self.archives = archives
        self.directory = directory
        self.paths: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def info(self, conversation_id):
        return {"persistence_dir": self.directory}

    def iter_archive(self, path, archive_format="tar.gz", chunk_size=1 << 20):
        self.paths.append(path)
        data = self.archives.get(path)
        if data is None:
            raise NotFound(f"not found: {path}")
        yield data


def test_of_parses_the_whole_tree_from_one_archive():
    sandbox = _FakeSandbox({"/store/c1/subagents": _whole_tree()})

    subs = subagents.of(sandbox, "/store/c1")

    assert [sub.id for sub in subs] == [SUB_A, SUB_B]
    assert sandbox.paths == ["/store/c1/subagents"]


def test_one_fetches_only_that_directory():
    data = _tar({f"{SUB_A}/events/event-00000-0.json": _event(0)})
    sandbox = _FakeSandbox({f"/store/c1/subagents/{SUB_A}": data})

    subs = subagents.one(sandbox, "/store/c1", SUB_A)

    assert subs[0].id == SUB_A
    assert sandbox.paths == [f"/store/c1/subagents/{SUB_A}"]


def test_iter_archive_streams_the_directory_route():
    seen: dict = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["query"] = dict(request.url.params)
        seen["key"] = request.headers.get("x-session-api-key")
        return httpx.Response(200, content=b"tarball")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    sandbox = targets_mod.Sandbox("https://sbx", "sk", "c1", client=client)

    assert b"".join(sandbox.iter_archive("/store/c1/subagents")) == b"tarball"
    assert seen == {
        "path": "/api/file/archive",
        "query": {"path": "/store/c1/subagents", "format": "tar.gz"},
        "key": "sk",
    }


def test_iter_archive_maps_a_missing_directory_to_not_found():
    """A streamed 404 must carry the server's detail, not an httpx read error."""

    def handler(request):
        return httpx.Response(404, json={"detail": "Directory not found"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    sandbox = targets_mod.Sandbox("https://sbx", "sk", "c1", client=client)

    with pytest.raises(NotFound) as exc:
        b"".join(sandbox.iter_archive("/store/c1/subagents"))
    assert "Directory not found" in str(exc.value)


# -- CLI ------------------------------------------------------------------


class _FakeTarget:
    """The slice of `Target` the two commands use."""

    def __init__(self, events: list[dict], sandbox: _FakeSandbox, cid: str = CID):
        self.host = SimpleNamespace(name="fake", kind="local")
        self.base = "http://fake"
        self._client = None
        self._owns = False
        self.events = events
        self._sandbox = sandbox
        self.cid = cid

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def resolve_id(self, value):
        return self.cid

    def events_page(
        self,
        conversation_id,
        *,
        limit=100,
        kind=None,
        source=None,
        sort_order=None,
        page_id=None,
    ):
        events = [event for event in self.events if not kind or event.get("kind") == kind]
        start = int(page_id or 0)
        page = events[start : start + limit]
        next_id = str(start + limit) if start + limit < len(events) else None
        return page, next_id

    def sandbox(self, conversation_id):
        return self._sandbox


def _harness(monkeypatch, events, archives) -> _FakeTarget:
    target = _FakeTarget(events, _FakeSandbox(archives))
    monkeypatch.setattr(
        conv_read_mod,
        "load_resolved",
        lambda host_arg: SimpleNamespace(host=object(), source="test"),
    )
    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: target)
    return target


def _parent_events() -> list[dict]:
    action = _task_action("do the thing", "bash-runner", action_id="a1")
    action["timestamp"] = "2026-01-01T01:00:00+00:00"
    action["source"] = "agent"
    observation = {
        "kind": "ObservationEvent",
        "id": "o1",
        "action_id": "a1",
        "tool_name": "task",
        "source": "environment",
        "timestamp": "2026-01-01T01:05:00+00:00",
        "observation": {"subagent": "bash-runner", "status": "completed"},
    }
    message = {
        "kind": "MessageEvent",
        "source": "user",
        "timestamp": "2026-01-01T00:59:00+00:00",
        "llm_message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
    }
    return [message, action, observation]


def _sub_events() -> dict[str, bytes]:
    prompt = {
        "kind": "MessageEvent",
        "source": "user",
        "timestamp": "2026-01-01T00:59:30",
        "llm_message": {"role": "user", "content": [{"type": "text", "text": "do the thing"}]},
    }
    step = {
        "kind": "ActionEvent",
        "id": "sa1",
        "tool_name": "terminal",
        "source": "agent",
        "timestamp": "2026-01-01T01:00:10",
        "action": {"kind": "TerminalAction", "command": "ls"},
    }
    result = {
        "kind": "ObservationEvent",
        "id": "so1",
        "action_id": "sa1",
        "tool_name": "terminal",
        "source": "environment",
        "timestamp": "2026-01-01T01:00:20",
        "observation": {"exit_code": 0, "content": [{"type": "text", "text": "a b"}]},
    }
    return _tar(
        {
            f"subagents/{SUB_A}/events/event-00000-0.json": json.dumps(prompt).encode(),
            f"subagents/{SUB_A}/events/event-00001-1.json": json.dumps(step).encode(),
            f"subagents/{SUB_A}/events/event-00002-2.json": json.dumps(result).encode(),
        }
    )


def test_conv_subagents_lists_rows(monkeypatch):
    _harness(monkeypatch, _parent_events(), {"/store/c1/subagents": _sub_events()})

    result = CliRunner().invoke(main, ["conv", "subagents", CID[:8]])

    assert result.exit_code == 0, result.output
    assert f"{CID[:8]}/{SUB_A[:8]}" in result.output
    assert "bash-runner" in result.output
    assert "3 events" in result.output


def test_conv_subagents_json_shape(monkeypatch):
    _harness(monkeypatch, _parent_events(), {"/store/c1/subagents": _sub_events()})

    result = CliRunner().invoke(main, ["--json", "conv", "subagents", CID[:8]])

    records = json.loads(result.output)
    assert records == [
        {
            "address": f"{CID[:8]}/{SUB_A[:8]}",
            "conversation_id": SUB_A,
            "subagent": "bash-runner",
            "events": 3,
            "started_at": "2026-01-01T00:59:30",
            "ended_at": "2026-01-01T01:00:20",
            "raw_bytes": records[0]["raw_bytes"],
            # The one deliberate addition to this contract: per-sub-agent tokens,
            # null here because this archive saved no state. The text view prints
            # `-` for the same row, so null and 0 must not be conflated.
            "tokens": None,
        }
    ]


def test_conv_subagents_says_when_there_are_none(monkeypatch):
    _harness(monkeypatch, _parent_events(), {})

    result = CliRunner().invoke(main, ["conv", "subagents", CID[:8]])

    assert result.exit_code == 0
    assert "no sub-agents" in result.output


# -- usage: read from each sub-agent's own saved state, no extra request ------


def _state(prompt: int, completion: int, cost: float = 0.0) -> bytes:
    """A sub-agent's `base_state.json`, reduced to the part usage reads."""
    snapshot = {
        "accumulated_token_usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
        }
    }
    if cost:
        snapshot["accumulated_cost"] = cost
        snapshot["cost_by_currency"] = {"USD": cost}
    return json.dumps({"stats": {"usage_to_metrics": {"default": snapshot}}}).encode()


def _state_with_snapshot(tokens: dict) -> bytes:
    """A state whose token counters are whatever the caller passes (valid JSON)."""
    return json.dumps(
        {"stats": {"usage_to_metrics": {"default": {"accumulated_token_usage": tokens}}}}
    ).encode()


def _archive_with_state(*states: tuple[str, bytes | None]) -> bytes:
    """One delegation per entry: its events, plus its state when one was saved."""
    members: dict[str, bytes] = {}
    for sub_id, state in states:
        members[f"subagents/{sub_id}/events/event-00000-0.json"] = json.dumps(
            {
                "kind": "MessageEvent",
                "timestamp": "2026-01-01T00:59:30",
                "llm_message": {"role": "user", "content": [{"type": "text", "text": "go"}]},
            }
        ).encode()
        if state is not None:
            members[f"subagents/{sub_id}/base_state.json"] = state
    return _tar(members)


def test_parse_archive_reads_each_subagents_own_usage():
    data = _archive_with_state((SUB_A, _state(1_000, 10)), (SUB_B, _state(4_000, 40)))

    subs = {sub.id: sub for sub in subagents.parse_archive(data, subagents.SUBAGENTS_DIR)}

    assert subs[SUB_A].usage is not None
    assert subs[SUB_A].usage.tokens.total == 1_010
    assert subs[SUB_B].usage.tokens.total == 4_040


def test_parse_archive_keeps_a_state_only_directory_out_of_the_listing():
    """A delegation that died before writing an event stays invisible, as before."""
    data = _tar({f"subagents/{SUB_A}/base_state.json": _state(10, 1)})

    assert subagents.parse_archive(data, subagents.SUBAGENTS_DIR) == []


def test_parse_archive_survives_unreadable_state():
    data = _archive_with_state((SUB_A, b"not json"))

    subs = subagents.parse_archive(data, subagents.SUBAGENTS_DIR)

    assert len(subs) == 1
    assert subs[0].usage is None


def test_parse_archive_survives_state_whose_fields_cannot_be_read():
    """M1: valid JSON with a re-typed counter must not escape as a ValueError."""
    data = _archive_with_state((SUB_A, _state_with_snapshot({"prompt_tokens": "2.5"})))

    subs = subagents.parse_archive(data, subagents.SUBAGENTS_DIR)

    assert len(subs) == 1
    assert subs[0].usage is None


def test_conv_subagents_reports_a_corrupt_state_as_no_usage(monkeypatch):
    """M1, end to end: the row says `-`, the command does not traceback."""
    _harness(
        monkeypatch,
        _parent_events(),
        {
            "/store/c1/subagents": _archive_with_state(
                (SUB_A, _state(1_000, 0)),
                (SUB_B, _state_with_snapshot({"cache_read_tokens": "lots"})),
            )
        },
    )

    result = CliRunner().invoke(main, ["conv", "subagents", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "Traceback" not in result.output
    assert "1K tok" in result.output
    assert "       - tok" in result.output


def test_conv_subagents_keeps_a_long_agent_name_from_wrapping(monkeypatch):
    """M2: the label yields, not the row: rich wraps a Text, it never cuts one."""
    long_name = "a-very-long-agent-name"
    action = _task_action("do the thing", long_name, action_id="a1")
    action["timestamp"] = "2026-01-01T01:00:00+00:00"
    action["source"] = "agent"
    events = [_parent_events()[0], action]
    _harness(
        monkeypatch,
        events,
        {"/store/c1/subagents": _archive_with_state((SUB_A, _state(1_000, 0)))},
    )
    monkeypatch.setattr(ui, "console", _console(width=92))

    result = CliRunner().invoke(main, ["conv", "subagents", CID[:8]])

    assert result.exit_code == 0, result.output
    row = next(line for line in result.output.splitlines() if "events" in line)
    assert len(row) <= 92, row
    assert long_name not in row
    assert "a-very-long-ag…" in row


@pytest.mark.parametrize("kind", ["local", "cloud"])
def test_conv_subagents_shows_tokens_and_their_total(monkeypatch, kind):
    """Both planes read the same archive, so the column must not depend on one."""
    harness = _harness(
        monkeypatch,
        _parent_events(),
        {
            "/store/c1/subagents": _archive_with_state(
                (SUB_A, _state(100_000, 12_000)), (SUB_B, _state(60_000, 4_000))
            )
        },
    )
    harness.host = SimpleNamespace(name="fake", kind=kind)
    # Every request the command makes, so an extra one fails this test.
    events: list[str | None] = []
    original = harness.events_page

    def counting(*args, **kwargs):
        events.append(kwargs.get("kind"))
        return original(*args, **kwargs)

    harness.events_page = counting

    result = CliRunner().invoke(main, ["conv", "subagents", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "112K tok" in result.output
    assert "64K tok" in result.output
    assert "176K tokens in 2 sub-agents" in result.output
    # One archive read and the `task` walk: the same two calls as before usage.
    assert harness._sandbox.paths == ["/store/c1/subagents"]
    assert events == ["ActionEvent"]

    harness._sandbox.paths.clear()
    events.clear()

    result = CliRunner().invoke(main, ["--json", "conv", "subagents", CID[:8]])

    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    assert [row["tokens"] for row in rows] == [112_000, 64_000]
    # The JSON adds no request either: the numbers come from that same archive.
    assert harness._sandbox.paths == ["/store/c1/subagents"]
    assert events == ["ActionEvent"]


def test_conv_subagents_json_leaves_tokens_null_when_no_state_was_saved(monkeypatch):
    """A row with no saved state says null, matching the text view's `-`."""
    _harness(
        monkeypatch,
        _parent_events(),
        {"/store/c1/subagents": _archive_with_state((SUB_A, _state(1_000, 0)), (SUB_B, None))},
    )

    result = CliRunner().invoke(main, ["--json", "conv", "subagents", CID[:8]])

    assert result.exit_code == 0, result.output
    assert [row["tokens"] for row in json.loads(result.output)] == [1_000, None]


def test_conv_subagents_says_when_a_subagent_has_no_recorded_usage(monkeypatch):
    _harness(
        monkeypatch,
        _parent_events(),
        {"/store/c1/subagents": _archive_with_state((SUB_A, _state(1_000, 0)), (SUB_B, None))},
    )

    result = CliRunner().invoke(main, ["conv", "subagents", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "1K tok" in result.output
    # The row with no state must not read as "spent nothing".
    assert "       - tok" in result.output
    assert "1K tokens in 1 sub-agent" in result.output
    assert "1 with no recorded usage" in result.output


def test_conv_subagents_leaves_the_column_out_when_nothing_was_saved(monkeypatch):
    """No state anywhere: a column of dashes would be noise, so there is none."""
    _harness(monkeypatch, _parent_events(), {"/store/c1/subagents": _sub_events()})

    result = CliRunner().invoke(main, ["conv", "subagents", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "tok" not in result.output
    assert "recorded usage" not in result.output


def test_conv_subagents_drops_the_clock_range_before_the_token_column(monkeypatch):
    """Narrow terminal: tokens are the point, the time range is what gives way."""
    _harness(
        monkeypatch,
        _parent_events(),
        {"/store/c1/subagents": _archive_with_state((SUB_A, _state(1_000, 0)))},
    )
    monkeypatch.setattr(ui, "console", _console(width=80))

    result = CliRunner().invoke(main, ["conv", "subagents", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "1K tok" in result.output
    assert "00:59:30–" not in result.output


def _console(width: int):
    from rich.console import Console

    return Console(width=width, force_terminal=False)


def test_conv_logs_reads_one_subagent_and_keeps_json_flat(monkeypatch):
    _harness(monkeypatch, _parent_events(), {"/store/c1/subagents": _sub_events()})

    result = CliRunner().invoke(main, ["--json", "conv", "logs", f"{CID[:8]}/aaaa"])

    events = json.loads(result.output)
    assert isinstance(events, list)
    assert [event["kind"] for event in events] == [
        "MessageEvent",
        "ActionEvent",
        "ObservationEvent",
    ]
    assert all("_source" not in event for event in events)


def test_conv_logs_subagents_json_tags_injected_events_only(monkeypatch):
    _harness(monkeypatch, _parent_events(), {"/store/c1/subagents": _sub_events()})

    result = CliRunner().invoke(
        main, ["--json", "conv", "logs", CID[:8], "--sub-agents", "--from-start"]
    )

    events = json.loads(result.output)
    assert isinstance(events, list)
    tagged = [event for event in events if "_source" in event]
    assert len(tagged) == 3
    assert tagged[0]["_source"] == {"conversation_id": SUB_A, "subagent": "bash-runner"}
    assert len([event for event in events if "_source" not in event]) == 3


def test_conv_logs_subagents_rejects_follow_and_single_selection(monkeypatch):
    _harness(monkeypatch, _parent_events(), {"/store/c1/subagents": _sub_events()})

    runner = CliRunner()
    with_follow = runner.invoke(main, ["conv", "logs", CID[:8], "--sub-agents", "-f"])
    with_selector = runner.invoke(main, ["conv", "logs", f"{CID[:8]}/aa", "--sub-agents"])

    assert with_follow.exit_code != 0 and "snapshot" in with_follow.output
    assert with_selector.exit_code != 0 and "drop it" in with_selector.output


def test_conv_logs_hints_at_subagents_without_an_extra_request(monkeypatch):
    _harness(monkeypatch, _parent_events(), {})

    result = CliRunner().invoke(main, ["conv", "logs", CID[:8], "--from-start"])

    assert result.exit_code == 0
    assert "1 sub-agent delegation(s)" in result.output
    assert f"oh conv subagents {CID[:8]}" in result.output


# -- renderer -------------------------------------------------------------


def _render(events, **kwargs) -> str:
    out = io.StringIO()
    console = __import__("rich.console", fromlist=["Console"]).Console(
        file=out, width=100, force_terminal=False, no_color=True
    )
    render.render(events, console, **kwargs)
    return out.getvalue()


def test_action_label_names_the_subagent_and_prompt():
    label = render.action_label(
        {"kind": "TaskAction", "subagent_type": "bash-runner", "prompt": "run\nthe tests"}
    )
    assert label == "Ran a sub-agent `bash-runner`: run the tests"


def test_blocks_render_collapsed_and_expanded():
    block = render.Block(label="bash-runner", events=[{"kind": "ActionEvent"}], address="c1/aa")

    collapsed = _render(_parent_events(), blocks={"a1": block})
    assert "▸ bash-runner: 1 event" in collapsed
    assert "c1/aa" in collapsed

    expanded = _render(_parent_events(), blocks={"a1": block}, expand=True)
    assert "bash-runner sub-agent, 1 event" in expanded


# -- regressions from the code review -------------------------------------


def test_parse_archive_maps_a_non_archive_body_to_a_target_error():
    """F1: a 2xx that is not a tarball must not escape as a traceback."""
    with pytest.raises(TargetError) as exc:
        subagents.parse_archive(b"<html>portal</html>", subagents.SUBAGENTS_DIR)
    assert "not a readable tar.gz" in str(exc.value)


def test_parse_archive_maps_a_truncated_body_to_a_target_error():
    """F1: a body cut short is the same class of failure as a wrong one."""
    data = _whole_tree()

    with pytest.raises(TargetError) as exc:
        subagents.parse_archive(data[: len(data) // 2], subagents.SUBAGENTS_DIR)
    assert "not a readable tar.gz" in str(exc.value)


def test_iter_archive_refuses_a_non_archive_content_type():
    """F1: the streamed analogue of `_require_json`."""

    def handler(request):
        return httpx.Response(
            200, text="<html>portal</html>", headers={"content-type": "text/html"}
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    sandbox = targets_mod.Sandbox("https://sbx", "sk", "c1", client=client)

    with pytest.raises(TargetError) as exc:
        b"".join(sandbox.iter_archive("/store/c1/subagents"))
    assert "not an archive" in str(exc.value)


def test_conv_subagents_reports_a_bad_archive_without_a_traceback(monkeypatch):
    """F1, end to end: exit 1 and one line, not a Python traceback."""
    _harness(monkeypatch, _parent_events(), {"/store/c1/subagents": b"<html>portal</html>"})

    result = CliRunner().invoke(main, ["conv", "subagents", CID[:8]])

    assert result.exit_code == 1
    assert "not a readable tar.gz" in result.output
    assert "Traceback" not in result.output


def test_one_reports_a_subagent_directory_with_no_events():
    """F2: the directory exists, the delegation wrote nothing."""
    data = _tar({f"{SUB_A}/base_state.json": b"{}"})
    sandbox = _FakeSandbox({f"/store/c1/subagents/{SUB_A}": data})

    with pytest.raises(NotFound) as exc:
        subagents.one(sandbox, "/store/c1", SUB_A)
    assert "no recorded events" in str(exc.value)


def test_conv_logs_full_id_with_no_events_exits_cleanly(monkeypatch):
    """F2: the address `conv subagents --json` prints must not IndexError."""
    data = _tar({f"{SUB_A}/base_state.json": b"{}"})
    _harness(monkeypatch, _parent_events(), {f"/store/c1/subagents/{SUB_A}": data})

    result = CliRunner().invoke(main, ["conv", "logs", f"{CID[:8]}/{SUB_A}"])

    assert result.exit_code == 1
    assert "no recorded events" in result.output
    assert "Traceback" not in result.output


def _delegated_sub(sub_id: str, prompt: str, marker: str) -> subagents.SubAgent:
    return subagents.SubAgent(
        id=sub_id,
        events=[
            {
                "kind": "MessageEvent",
                "timestamp": "2026-01-01T00:59:30",
                "llm_message": {"role": "user", "content": [{"type": "text", "text": prompt}]},
            },
            {
                "kind": "ActionEvent",
                "id": f"step-{marker}",
                "tool_name": "terminal",
                "timestamp": "2026-01-01T00:59:40",
                "action": {"kind": "TerminalAction", "command": marker},
            },
        ],
    )


def test_pair_keeps_each_prompt_with_its_own_timeline():
    """F3: two delegations to the same agent type must not swap timelines."""
    first = _delegated_sub(SUB_A, "first", "ran-first")
    second = _delegated_sub(SUB_B, "second", "ran-second")
    actions = [_task_action("first", "bash-runner"), _task_action("second", "bash-runner")]

    # `pair` receives them in the order that made the old name-keyed matching swap.
    pairs = subagents.pair([second, first], actions)

    assert [(action["id"], sub.id) for action, sub in pairs] == [
        ("action-first", SUB_A),
        ("action-second", SUB_B),
    ]
    assert [sub.events[1]["action"]["command"] for _, sub in pairs] == ["ran-first", "ran-second"]


def test_conv_logs_subagents_json_filters_child_events(monkeypatch):
    """F4: `--tool` must mean the same thing for injected children as for the parent."""
    _harness(monkeypatch, _parent_events(), {"/store/c1/subagents": _sub_events()})

    result = CliRunner().invoke(
        main,
        [
            "--json",
            "conv",
            "logs",
            CID[:8],
            "--sub-agents",
            "--tool",
            "terminal",
            "--from-start",
        ],
    )

    events = json.loads(result.output)
    tagged = [event for event in events if "_source" in event]
    assert tagged, "the child's terminal step should still be injected"
    assert all(event.get("tool_name") == "terminal" for event in tagged)
    assert all(event.get("kind") != "MessageEvent" for event in tagged)


def test_conv_logs_subagents_block_says_how_much_a_filter_hid(monkeypatch):
    """F4: a filtered block keeps the sub-agent's true total."""
    _harness(monkeypatch, _parent_events(), {"/store/c1/subagents": _sub_events()})

    result = CliRunner().invoke(
        main, ["conv", "logs", CID[:8], "--sub-agents", "--source", "environment", "--from-start"]
    )

    assert "1 of 3 events" in result.output


def test_select_resolves_an_all_digit_address():
    """F5: `conv subagents` prints 8 hex characters; some are all digits."""
    digits = "12345678" + "00" * 12
    subs = [subagents.SubAgent(id=SUB_A), subagents.SubAgent(id=digits)]

    assert subagents.select("12345678", subs).id == digits
    assert subagents.select("1", subs).id == SUB_A
    assert subagents.select("2", subs).id == digits


def test_hint_marks_a_lower_bound_when_the_window_was_cut(monkeypatch):
    """F6: a `--limit` that stops the walk must show the count as `N+`."""
    events = [_task_action("one", "bash-runner")]
    events += [
        {
            "kind": "MessageEvent",
            "timestamp": f"2026-01-01T01:00:{index:02d}",
            "llm_message": {"role": "user", "content": []},
        }
        for index in range(12)
    ]
    events.append(_task_action("two", "bash-runner"))
    _harness(monkeypatch, events, {})

    # --limit 1 stops after the first match inside the first page of 10, so the walk
    # never reaches the second delegation.
    cut = CliRunner().invoke(main, ["conv", "logs", CID[:8], "--limit", "1", "--from-start"])
    whole = CliRunner().invoke(main, ["conv", "logs", CID[:8], "--from-start"])

    assert "1+ sub-agent delegation(s)" in cut.output
    assert "2 sub-agent delegation(s)" in whole.output


def test_merge_puts_child_events_on_the_parent_clock(monkeypatch):
    """The merge mode, previously untested, and its offset arithmetic."""
    _harness(monkeypatch, _parent_events(), {"/store/c1/subagents": _sub_events()})

    result = CliRunner().invoke(
        main, ["conv", "logs", CID[:8], "--sub-agents=merge", "--from-start"]
    )

    assert "[bash-runner]" in result.output
    # The delegation is at 01:00:00 and the child's first event at 00:59:30, so the
    # child's 01:00:10 step lands at 01:00:40 on the parent's clock.
    assert "01:00:40" in result.output
    assert "ordered approximately" in result.output


def test_merge_leaves_out_an_unanchored_subagent(monkeypatch):
    """F7: no parent step to anchor to is not an excuse for a 00:00:00 ordering."""
    _harness(
        monkeypatch,
        [
            {
                "kind": "MessageEvent",
                "timestamp": "2026-01-01T01:00:00",
                "llm_message": {"role": "user", "content": []},
            }
        ],
        {"/store/c1/subagents": _sub_events()},
    )

    result = CliRunner().invoke(
        main, ["conv", "logs", CID[:8], "--sub-agents=merge", "--from-start"]
    )

    assert "00:00:00" not in result.output
    assert "had no parent step to anchor to" in result.output


def test_raw_with_merge_is_refused(monkeypatch):
    """F8: the combination used to silently behave as blocks."""
    _harness(monkeypatch, _parent_events(), {"/store/c1/subagents": _sub_events()})

    result = CliRunner().invoke(main, ["conv", "logs", CID[:8], "--sub-agents=merge", "--raw"])

    assert result.exit_code == 2
    assert "--raw" in result.output and "=merge" in result.output


def test_block_prints_once_when_a_message_splits_the_delegation():
    """A block is attached to the task action and again to its observation."""
    events = _parent_events()
    events.insert(
        2,
        {
            "kind": "MessageEvent",
            "source": "agent",
            "timestamp": "2026-01-01T01:00:01+00:00",
            "llm_message": {"role": "assistant", "content": [{"type": "text", "text": "waiting"}]},
        },
    )
    block = render.Block(label="bash-runner", events=[{"kind": "ActionEvent"}], address="c1/aa")

    out = _render(events, blocks={"a1": block})

    assert out.count("bash-runner: 1 event") == 1


def test_block_owner_is_the_observation_when_a_message_splits_the_delegation():
    """The one line lands after the delegation's result, not before the message."""
    events = _parent_events()
    events.insert(
        2,
        {
            "kind": "MessageEvent",
            "source": "agent",
            "timestamp": "2026-01-01T01:00:01+00:00",
            "llm_message": {"role": "assistant", "content": [{"type": "text", "text": "waiting"}]},
        },
    )
    block = render.Block(label="bash-runner", events=[{"kind": "ActionEvent"}], address="c1/aa")

    lines = _render(events, blocks={"a1": block}).splitlines()

    block_line = next(index for index, line in enumerate(lines) if "bash-runner: 1 event" in line)
    waiting_line = next(index for index, line in enumerate(lines) if "waiting" in line)
    assert block_line > waiting_line


def test_split_delegation_json_keeps_every_event(monkeypatch):
    """N1 dedupes printing only: --json must not gain or lose an event."""
    events = _parent_events()
    events.insert(
        2,
        {
            "kind": "MessageEvent",
            "source": "agent",
            "timestamp": "2026-01-01T01:00:01+00:00",
            "llm_message": {"role": "assistant", "content": [{"type": "text", "text": "waiting"}]},
        },
    )
    _harness(monkeypatch, events, {"/store/c1/subagents": _sub_events()})

    result = CliRunner().invoke(
        main, ["--json", "conv", "logs", CID[:8], "--sub-agents", "--from-start"]
    )

    payload = json.loads(result.output)
    assert len(payload) == 4 + 3  # four parent events, three child events
    assert len([event for event in payload if "_source" in event]) == 3

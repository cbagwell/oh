"""What `oh conv logs` shows for the events a real server sends.

The samples below are not invented: each error payload is a
`model_dump(mode="json", exclude_none=True)` of the SDK/agent-server class named
in its comment (SDK 1.73.1), so a fixture cannot quietly describe a shape no
server produces -- which is exactly how `oh/render.py` matched `"ErrorEvent"`, a
kind nothing has ever emitted, and stayed green.
"""

import io

import pytest
from rich.console import Console

from oh import render
from oh.models import (
    ERROR_EVENT_KINDS,
    KNOWN_EVENT_KINDS,
    error_parts,
    event_summary,
)

# openhands.sdk.event.conversation_error.ConversationErrorEvent
LLM_AUTH = {
    "id": "9fa75a9e-1696-4dd2-ac50-0e0d84cbfde2",
    "timestamp": "2026-12-26T21:42:27.662802+00:00",
    "source": "environment",
    "code": "LLMAuthenticationError",
    "detail": "Your LLM API key appears to be invalid or has expired.",
    "classification": {"kind": "auth", "retryable": False, "user_action": "settings"},
    "kind": "ConversationErrorEvent",
}
# Same class, a run limit: no user action, nothing to retry.
MAX_ITERATIONS = {
    "id": "f3ce76e5-9924-4afb-9902-8ece3178854f",
    "timestamp": "2026-12-26T21:42:27.662845+00:00",
    "source": "environment",
    "code": "MaxIterationsReached",
    "detail": "Agent reached maximum iterations limit (500).",
    "classification": {"kind": "agent_action", "retryable": False, "user_action": "none"},
    "kind": "ConversationErrorEvent",
}
# openhands.sdk.event.llm_convertible.observation.AgentErrorEvent -- the shape a
# real store holds (93d3353c): a tool-validation failure the run recovered from.
AGENT_ERROR = {
    "id": "be57e0fb-ea65-4451-95a5-c341071162aa",
    "timestamp": "2026-12-26T21:42:27.662874+00:00",
    "source": "agent",
    "tool_name": "file_editor",
    "tool_call_id": "call_abc",
    "error": "Error validating tool 'file_editor': 1 validation error for FileEditorAction path",
    "classification": {"kind": "agent_action", "retryable": True, "user_action": "retry"},
    "kind": "AgentErrorEvent",
}
# openhands.agent_server.models.ServerErrorEvent -- sent over the event socket.
SERVER_ERROR = {
    "id": "449f2978-f4ca-4b5c-91ff-001a2719f543",
    "timestamp": "2026-12-26T21:42:27.662902+00:00",
    "source": "environment",
    "code": "WebSocketDisconnect",
    "detail": "Event websocket disconnected",
    "kind": "ServerErrorEvent",
}

#: One event per kind the servers can send, so the renderer is exercised against
#: the whole inventory. Kinds with no dedicated treatment need only their kind:
#: the view must still name them (that is the assertion below), and inventing a
#: payload for a shape nothing reads would be the mistake this file exists to
#: avoid. `test_every_known_kind_has_a_sample` keeps the two in step.
SAMPLES = {
    "MessageEvent": {
        "kind": "MessageEvent",
        "source": "agent",
        "llm_message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "Done — see `main.py`."}],
        },
    },
    "ActionEvent": {
        "kind": "ActionEvent",
        "id": "a1",
        "source": "agent",
        "tool_name": "terminal",
        "action": {"kind": "TerminalAction", "command": "ls -la"},
    },
    "ObservationEvent": {
        "kind": "ObservationEvent",
        "action_id": "a1",
        "source": "environment",
        "tool_name": "terminal",
        "observation": {
            "kind": "TerminalObservation",
            "exit_code": 0,
            "content": [{"type": "text", "text": "file1"}],
        },
    },
    "ConversationErrorEvent": LLM_AUTH,
    "AgentErrorEvent": AGENT_ERROR,
    "ServerErrorEvent": SERVER_ERROR,
}
for _kind in KNOWN_EVENT_KINDS - set(SAMPLES):
    SAMPLES[_kind] = {"kind": _kind, "source": "environment", "timestamp": "2026-12-26T21:42:27"}


def _chat(events, **kwargs) -> str:
    out = io.StringIO()
    console = Console(file=out, width=80, force_terminal=False, no_color=True)
    render.ConversationRenderer(console, **kwargs).render(events)
    return out.getvalue()


def _stream(events, **kwargs) -> str:
    out = io.StringIO()
    console = Console(file=out, width=80, force_terminal=False, no_color=True)
    render.StreamRenderer(console, **kwargs).feed(events)
    return out.getvalue()


# -- the inventory -------------------------------------------------------


def test_every_known_kind_has_a_sample():
    """A kind added to the inventory forces a sample here, not a silent default."""
    assert set(SAMPLES) == set(KNOWN_EVENT_KINDS)


def test_the_inventory_matches_the_sdk_kinds_this_cli_was_built_against():
    """Compare the hand-typed inventory with the SDK's own event classes.

    What this covers: the *names*. When `openhands.sdk` is importable, every
    concrete `Event` subclass it defines must be in `KNOWN_EVENT_KINDS`, and the
    inventory must not name a kind the SDK has dropped -- so a kind added to a
    newer SDK fails here, by name, instead of reaching the renderer unannounced.

    What it does not cover: the payload shapes (a fixture still has to come from
    a real event), and `ServerErrorEvent`, which the agent server sends over its
    socket and no SDK import can confirm -- it is added here by hand, so that one
    name rests on the transcription alone.

    `oh` speaks REST and does not depend on the SDK, so for most contributors and
    for CI this skips; the guard that always runs is the sample/inventory
    equality in `test_every_known_kind_has_a_sample`.
    """
    pytest.importorskip("openhands.sdk", reason="oh has no SDK dependency; see the docstring")
    from openhands.sdk.event import Event
    from openhands.sdk.utils.models import get_known_concrete_subclasses

    sdk = {cls.__name__ for cls in get_known_concrete_subclasses(Event)}
    sdk.add("ServerErrorEvent")
    missing = sorted(sdk - KNOWN_EVENT_KINDS)
    stale = sorted(KNOWN_EVENT_KINDS - sdk)

    assert not missing and not stale, (
        "oh.models.KNOWN_EVENT_KINDS is out of step with the installed SDK: "
        f"missing from the inventory (add a sample in SAMPLES too): {missing}; "
        f"no longer emitted by the SDK (remove): {stale}"
    )


def test_the_inventory_contains_the_error_kinds():
    """The three kinds whose substance an empty view would swallow, without the SDK."""
    assert {"ConversationErrorEvent", "AgentErrorEvent", "ServerErrorEvent"} <= KNOWN_EVENT_KINDS
    assert ERROR_EVENT_KINDS <= KNOWN_EVENT_KINDS


def test_noise_is_a_subset_of_the_inventory():
    """Plumbing must be a kind a server sends: hiding an invented kind protects nothing."""
    invented = sorted(render.NOISE - KNOWN_EVENT_KINDS)

    assert not invented, f"NOISE hides kinds no server emits: {invented}"


def test_no_error_kind_can_be_silenced():
    """Hiding an error by adding it to NOISE must fail loudly."""
    assert ERROR_EVENT_KINDS & render.NOISE == set()


@pytest.mark.parametrize("kind", sorted(KNOWN_EVENT_KINDS))
def test_no_supported_kind_renders_to_nothing(kind):
    """The whole point: an event either shows something or is plumbing by decision.

    Every kind was checked against both renderers, because `-f` uses a different
    one and an event invisible in only one of them is still an event the user
    cannot see.
    """
    event = SAMPLES[kind]
    chat = _chat([event])
    stream = _stream([event])
    if kind in render.NOISE:
        assert chat == "" and stream == "", f"{kind} is plumbing and must stay hidden"
    else:
        assert chat.strip(), f"{kind} rendered nothing in the chat view"
        assert stream.strip(), f"{kind} rendered nothing in the live view"


def test_an_unknown_kind_still_names_itself():
    """A kind invented after this release is visible, not silent."""
    future = {"kind": "SomeFutureEvent", "source": "environment", "timestamp": "2027-01-01"}

    chat = _chat([future])

    assert "SomeFutureEvent" in chat
    assert "SomeFutureEvent" in _stream([future])


# -- the error kinds -----------------------------------------------------


def test_a_conversation_error_says_what_broke_how_bad_and_what_it_said():
    out = _chat([LLM_AUTH])

    assert out.splitlines() == [
        "✗ LLMAuthenticationError · the run ended · auth · fix: settings",
        "Your LLM API key appears to be invalid or has expired.",
    ]


def test_an_error_line_fits_in_80_columns():
    for event in (LLM_AUTH, MAX_ITERATIONS, AGENT_ERROR, SERVER_ERROR):
        for line in _chat([event]).splitlines():
            assert len(line) <= 80, line


def test_an_actionable_classification_is_carried_but_a_useless_one_is_dropped():
    # `agent_action` with nothing to do: no `retryable`, no `fix:`, no `unknown`.
    out = _chat([MAX_ITERATIONS])

    assert "agent_action" in out
    assert "retryable" not in out
    assert "fix:" not in out
    assert "unknown" not in out


def test_an_agent_error_is_not_reported_as_having_ended_the_run():
    """`AgentErrorEvent` is a tool failure the run continues past - say so by silence."""
    out = _chat([AGENT_ERROR])

    assert "file_editor failed" in out
    assert "agent_action" in out
    assert "retryable" in out
    assert "the run ended" not in out


def test_a_server_error_is_marked_as_the_server_and_needs_no_classification():
    out = _chat([SERVER_ERROR])

    assert "WebSocketDisconnect" in out
    assert "server" in out
    assert "Event websocket disconnected" in out


def test_an_error_detail_is_escaped_not_interpreted_as_markup():
    """The old branch escaped a bare detail; the new one must not lose that."""
    event = {
        **LLM_AUTH,
        "code": "[bold red]boom[/]",
        "detail": "[not-a-tag] and [bold]this[/]",
    }

    out = _chat([event])

    assert "[not-a-tag] and [bold]this[/]" in out
    assert "[bold red]boom[/]" in out


def test_a_very_long_error_detail_is_capped():
    event = {**LLM_AUTH, "detail": "x" * 500}

    out = _chat([event])

    assert "…" in out
    assert len(out) < 400


def test_an_error_without_a_detail_still_names_what_failed():
    out = _chat([{**SERVER_ERROR, "detail": ""}])

    assert out.strip() == "✗ WebSocketDisconnect · server"


# -- the `--raw` line ----------------------------------------------------


def test_raw_shows_the_code_and_the_message():
    assert event_summary(LLM_AUTH) == (
        "LLMAuthenticationError: Your LLM API key appears to be invalid or has expired."
    )


def test_raw_names_the_tool_that_failed():
    assert event_summary(AGENT_ERROR).startswith("file_editor failed: Error validating tool")


def test_raw_never_returns_an_empty_line_for_an_error_kind():
    for kind in ERROR_EVENT_KINDS:
        assert event_summary({"kind": kind}).strip()


# -- error_parts is the one place that decides ---------------------------


def test_error_parts_is_none_for_a_kind_that_is_not_an_error():
    assert error_parts(SAMPLES["MessageEvent"]) is None
    assert error_parts(SAMPLES["ActionEvent"]) is None


def test_error_parts_collapses_newlines_so_a_message_stays_one_line():
    parts = error_parts({**AGENT_ERROR, "error": "line one\n\nline two"})

    assert parts is not None
    assert parts.detail == "line one line two"

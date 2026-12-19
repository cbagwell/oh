import io

from rich.console import Console

from oh import render

USER = {
    "kind": "MessageEvent",
    "source": "user",
    "llm_message": {"role": "user", "content": [{"type": "text", "text": "please **check** this"}]},
}
ASSISTANT = {
    "kind": "MessageEvent",
    "source": "agent",
    "llm_message": {
        "role": "assistant",
        "content": [{"type": "text", "text": "Done — see `main.py`."}],
    },
}
ACTION = {
    "kind": "ActionEvent",
    "id": "a1",
    "source": "agent",
    "tool_name": "terminal",
    "action": {"kind": "TerminalAction", "command": "ls -la"},
}
OBSERVATION = {
    "kind": "ObservationEvent",
    "action_id": "a1",
    "source": "environment",
    "tool_name": "terminal",
    "observation": {
        "kind": "TerminalObservation",
        "exit_code": 0,
        "content": [{"type": "text", "text": "file1\nfile2"}],
    },
}
STATE = {"kind": "ConversationStateUpdateEvent", "key": "stats", "value": {"x": 1}}


def _render(events, **kwargs) -> str:
    out = io.StringIO()
    console = Console(file=out, width=80, force_terminal=False, no_color=True)
    render.render(events, console, **kwargs)
    return out.getvalue()


def test_classify_matches_ui_categories():
    assert render.classify({"kind": "TerminalAction"}) == "command"
    assert render.classify({"kind": "FileEditorAction", "command": "view"}) == "read"
    assert render.classify({"kind": "FileEditorAction", "command": "str_replace"}) == "edit"
    assert render.classify({"kind": "GrepAction"}) == "search"
    assert render.classify({"kind": "InvokeSkillAction"}) == "tool"
    assert render.classify(None, "terminal") == "command"


def test_action_label_voice():
    assert (
        render.action_label({"kind": "TerminalAction", "command": "grep foo *"})
        == "Ran `grep foo *`"
    )
    assert (
        render.action_label({"kind": "FileEditorAction", "command": "view", "path": "/x"})
        == "Read `/x`"
    )
    assert render.action_label({"kind": "FileEditorAction", "command": "create", "path": "/x"}) == (
        "Edited `/x`"
    )
    assert render.action_label({"kind": "InvokeSkillAction", "name": "openhands-api"}) == (
        "Invoked skill `openhands-api`"
    )
    long_command = "x" * 200
    label = render.action_label({"kind": "TerminalAction", "command": long_command})
    assert label.endswith("…`") and len(label) < 100


def test_group_summary_pluralisation_and_thoughts():
    assert render.group_summary({"command": 1}) == "Ran 1 command"
    assert render.group_summary({"command": 3, "read": 2}) == "Ran 3 commands, Read 2 files"
    assert render.group_summary({"command": 2}, thoughts=1) == "Ran 2 commands, 1 thought"
    assert render.group_summary({"edit": 2}, thoughts=3) == "Made 2 edits, 3 thoughts"


def test_observation_status():
    assert render.observation_status(None) is None
    assert render.observation_status({"exit_code": 0}) == "ok"
    assert render.observation_status({"exit_code": 2}) == "exit 2"
    assert render.observation_status({"is_error": True}) == "failed"


def test_render_hides_plumbing_and_shows_chat_and_summary():
    text = _render([USER, ACTION, OBSERVATION, STATE, ASSISTANT])

    assert "please" in text and "check" in text  # markdown rendered
    assert "user" in text and "agent" in text
    assert "Ran `ls -la`" in text
    assert "ConversationStateUpdateEvent" not in text
    assert "stats" not in text


def test_render_groups_consecutive_steps():
    text = _render([USER, ACTION, OBSERVATION, ACTION, OBSERVATION])
    assert "Ran 2 commands" in text


def test_render_expand_shows_output_preview():
    text = _render([ACTION, OBSERVATION], expand=True)
    assert "Ran 1 command" in text
    assert "file1" in text and "file2" in text


def test_render_is_copy_friendly():
    """Rule headers, not boxes: no side borders and no padding on the body."""
    text = _render([USER, ACTION, OBSERVATION, ASSISTANT], expand=True)
    lines = text.splitlines()

    for border in ("│", "╭", "╮", "╰", "╯", "┃"):
        assert border not in text

    body = [line for line in lines if line.startswith("please")]
    assert body, lines
    assert not body[0].startswith(" ")

    preview = [line for line in lines if line.startswith("file1")]
    assert preview, lines
    assert not preview[0].startswith(" ")

    assert any(line.endswith("user") for line in lines)
    assert any(line.startswith("agent") for line in lines)
    # A closing rule is a full line of ─ with no title.
    assert any(line and set(line) == {"─"} for line in lines)


def _long_observation(lines: int = 10) -> dict:
    return {
        **OBSERVATION,
        "observation": {
            **OBSERVATION["observation"],
            "content": [
                {"type": "text", "text": "\n".join(f"line {n}" for n in range(1, lines + 1))}
            ],
        },
    }


def test_render_caps_an_expanded_preview_by_default():
    buf = io.StringIO()
    render.render(
        [ACTION, _long_observation()], Console(file=buf, width=80, no_color=True), expand=True
    )

    assert "line 6" in buf.getvalue()
    assert "more lines" in buf.getvalue()
    assert "line 10" not in buf.getvalue()


def test_render_can_show_a_whole_observation():
    """`-xx` lifts the preview cap: preview_lines=0 means everything."""
    buf = io.StringIO()
    render.render(
        [ACTION, _long_observation()],
        Console(file=buf, width=80, no_color=True),
        expand=True,
        preview_lines=0,
    )

    assert "line 10" in buf.getvalue()
    assert "more lines" not in buf.getvalue()


def _stream(events, **kwargs) -> str:
    out = io.StringIO()
    console = Console(file=out, width=80, force_terminal=False, no_color=True)
    render.StreamRenderer(console, **kwargs).feed(events)
    return out.getvalue()


def test_stream_renderer_prints_a_step_then_its_output():
    out = _stream([ACTION])
    assert "Ran `ls -la`" in out
    assert "file1" not in out

    out = _stream([OBSERVATION])
    assert "file1" in out
    assert "Ran `" not in out  # the action line already said what ran


def test_stream_renderer_reports_a_failed_exit_after_the_output():
    failed = {
        **OBSERVATION,
        "observation": {**OBSERVATION["observation"], "exit_code": 1},
    }
    out = _stream([failed])

    assert out.index("file1") < out.index("exit 1")


def test_stream_renderer_skips_plumbing():
    assert _stream([STATE]) == ""

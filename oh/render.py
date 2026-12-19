"""Human-centric rendering of conversation events.

Mirrors the Agent Canvas chat: user and agent messages become bubbles with
markdown, tool steps collapse to one line each (or one summary per run of
steps), and plumbing events are hidden. `--json` keeps the raw events and
`--raw` keeps the old line-per-event view.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from rich.console import Console
from rich.markdown import Markdown
from rich.rule import Rule
from rich.text import Text

from . import ui

# Events that carry no user-facing meaning.
NOISE = {
    "ConversationStateUpdateEvent",
    "StreamingDeltaEvent",
    "TokenEvent",
    "ReasoningDeltaEvent",
    "SystemPromptEvent",
    "SecurityAnalysisEvent",
}

# Mirrors the UI's step categories (event-group-summary.ts).
STEP_LABELS = {
    "command": ("Ran {n} command", "Ran {n} commands"),
    "read": ("Read {n} file", "Read {n} files"),
    "edit": ("Made {n} edit", "Made {n} edits"),
    "search": ("Ran {n} search", "Ran {n} searches"),
    "hook": ("Ran {n} hook", "Ran {n} hooks"),
    "tool": ("Used {n} tool", "Used {n} tools"),
}

FILE_VIEW_COMMANDS = {"view", "read"}


def blocks_text(content) -> str:
    """Join the text blocks of a message/observation content list."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text") or "")
    return "\n".join(parts).strip()


def message_text(event: dict) -> str:
    return blocks_text((event.get("llm_message") or {}).get("content"))


def reasoning_text(action_event: dict) -> str:
    reasoning = action_event.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning.strip():
        return reasoning.strip()
    return blocks_text(action_event.get("thought"))


def classify(action: dict | None, tool_name: str | None = None) -> str:
    """Step category for an action, matching the UI's grouping."""
    action = action or {}
    kind = action.get("kind") or ""
    command = str(action.get("command") or "")
    if kind in ("TerminalAction", "ExecuteBashAction", "TerminalObservation"):
        return "command"
    if kind in ("FileEditorAction", "StrReplaceEditorAction", "FileEditorObservation"):
        return "read" if command in FILE_VIEW_COMMANDS else "edit"
    if kind in ("GrepAction", "GlobAction", "GrepObservation", "GlobObservation"):
        return "search"
    if kind == "HookExecutionEvent":
        return "hook"
    if tool_name == "terminal":
        return "command"
    if tool_name == "file_editor":
        return "read" if command in FILE_VIEW_COMMANDS else "edit"
    return "tool"


def action_label(action: dict | None, tool_name: str | None = None) -> str:
    """One-line description of what the agent did, in the UI's voice."""
    action = action or {}
    kind = action.get("kind") or ""
    path = action.get("path")
    if kind in ("TerminalAction", "ExecuteBashAction") or tool_name == "terminal":
        command = " ".join(str(action.get("command") or "").split())
        if len(command) > 80:
            command = command[:79] + "…"
        return f"Ran `{command}`" if command else "Ran a command"
    if kind in ("FileEditorAction", "StrReplaceEditorAction") or tool_name == "file_editor":
        command = str(action.get("command") or "")
        verb = "Read" if command in FILE_VIEW_COMMANDS else "Edited"
        return f"{verb} `{path}`" if path else f"{verb} a file"
    if kind in ("GrepAction", "GlobAction"):
        pattern = action.get("pattern") or action.get("query") or ""
        return f"Searched `{pattern}`" if pattern else "Searched files"
    if kind == "InvokeSkillAction":
        return f"Invoked skill `{action.get('name') or tool_name}`"
    if kind == "TaskAction" or tool_name == "task":
        return "Ran a sub-agent"
    if tool_name == "task_tracker":
        return "Updated the plan"
    if tool_name == "browser":
        return "Browsed the web"
    return f"Used `{tool_name or kind or 'tool'}`"


def observation_status(observation: dict | None) -> str | None:
    if not observation:
        return None
    if observation.get("is_error"):
        return "failed"
    exit_code = observation.get("exit_code")
    if isinstance(exit_code, int) and exit_code != 0:
        return f"exit {exit_code}"
    return "ok"


def observation_preview(observation: dict | None, max_lines: int = 6) -> str:
    """The observation's text, capped at `max_lines` (0 = everything)."""
    if not observation:
        return ""
    text = blocks_text(observation.get("content"))
    if not text:
        return ""
    lines = [line for line in text.splitlines() if line.strip()]
    if not max_lines or len(lines) <= max_lines:
        return "\n".join(lines)
    shown = lines[:max_lines]
    shown.append(f"… ({len(lines) - len(shown)} more lines)")
    return "\n".join(shown)


def group_summary(counts: dict[str, int], thoughts: int = 0) -> str:
    """'Ran 3 commands, read 2 files' — ordered by first appearance."""
    parts = []
    for kind, count in counts.items():
        one, many = STEP_LABELS[kind]
        parts.append((one if count == 1 else many).format(n=count))
    if thoughts:
        parts.append(f"{thoughts} thought" + ("" if thoughts == 1 else "s"))
    return ", ".join(parts)


@dataclass
class _Step:
    action: dict | None
    tool_name: str | None = None
    action_id: str | None = None
    observation: dict | None = None
    thought: str = ""

    @property
    def kind(self) -> str:
        return classify(self.action, self.tool_name)


@dataclass
class ConversationRenderer:
    """Render events the way the Agent Canvas chat reads."""

    console: Console
    expand: bool = False
    preview_lines: int = 6
    _steps: list[_Step] = field(default_factory=list)
    _thoughts: int = 0

    # -- public ---------------------------------------------------------
    def render(self, events: list[dict]) -> None:
        action_by_id = {
            event.get("id"): event for event in events if event.get("kind") == "ActionEvent"
        }
        for event in events:
            kind = event.get("kind")
            if kind in NOISE:
                continue
            if kind == "MessageEvent":
                self._flush()
                self._message(event)
            elif kind == "ActionEvent":
                step = _Step(
                    action=event.get("action") or {},
                    tool_name=event.get("tool_name"),
                    action_id=event.get("id"),
                )
                thought = reasoning_text(event)
                if thought:
                    step.thought = thought
                    self._thoughts += 1
                self._steps.append(step)
            elif kind == "ObservationEvent":
                self._observe(event, action_by_id)
            elif kind == "ErrorEvent":
                self._flush()
                detail = event.get("detail") or event.get("message") or "error"
                self.console.print(f"[err]✗[/] {ui.escape(detail)}")
            # everything else is plumbing
        self._flush()

    # -- internals ------------------------------------------------------
    def _observe(self, event: dict, action_by_id: dict) -> None:
        action_id = event.get("action_id") or event.get("tool_call_id")
        observation = event.get("observation") or {}
        if action_id:
            for step in reversed(self._steps):
                if step.action_id == action_id and step.observation is None:
                    step.observation = observation
                    return
        for step in reversed(self._steps):
            if step.observation is None and step.tool_name == event.get("tool_name"):
                step.observation = observation
                return
        # Observation with no matching action: show it as its own step.
        action = action_by_id.get(action_id or "")
        self._steps.append(
            _Step(
                action=(action or {}).get("action"),
                tool_name=event.get("tool_name"),
                observation=observation,
            )
        )

    def _flush(self) -> None:
        if not self._steps:
            if self._thoughts and self.expand:
                self.console.print(f"[dim]💭 {self._thoughts} thought(s)[/]")
            self._thoughts = 0
            return

        if len(self._steps) == 1 and not self.expand:
            step = self._steps[0]
            self._print_step(step, detail=False)
        else:
            counts: dict[str, int] = {}
            for step in self._steps:
                counts[step.kind] = counts.get(step.kind, 0) + 1
            summary = group_summary(counts, self._thoughts)
            self.console.print(f"[dim]▸ {summary}[/]")
            if self.expand:
                for step in self._steps:
                    self._print_step(step, detail=True)
                    if step.thought:
                        self.console.print(Text(step.thought, style="dim italic"))
        self._steps = []
        self._thoughts = 0

    def _print_step(self, step: _Step, detail: bool) -> None:
        status = observation_status(step.observation)
        mark = "[ok]✓[/]" if status in (None, "ok") else f"[err]✗ {status}[/]"
        line = Text.from_markup(f"{mark} {ui.escape(action_label(step.action, step.tool_name))}")
        self.console.print(line)
        if detail:
            preview = observation_preview(step.observation, self.preview_lines)
            if preview:
                # A capped preview is context; uncapped output is the transcript.
                self.console.print(Text(preview, style="dim" if self.preview_lines else ""))

    def _message(self, event: dict) -> None:
        message_block(self.console, event)


def message_block(console: Console, event: dict) -> None:
    """One message with rule headers, so its body copies without box characters."""
    role = (event.get("llm_message") or {}).get("role") or event.get("source")
    text = message_text(event)
    if not text:
        return
    if role == "user":
        title, align, style = "user", "right", "blue"
    else:
        title, align, style = "agent", "left", "green"
    console.print(Rule(title, align=align, style=style))
    console.print(Markdown(text))
    console.print(Rule(style=style))


@dataclass
class StreamRenderer:
    """Render events as they arrive, for `conv logs --follow`.

    `ConversationRenderer` groups a whole window and so knows each step's
    outcome; a stream cannot wait for that. A step prints when its action
    arrives (▸) and its output when the observation does, with a non-zero exit
    reported after the output, where the shell would have shown it.
    """

    console: Console
    preview_lines: int = 0

    def feed(self, events: list[dict]) -> None:
        for event in events:
            kind = event.get("kind")
            if kind in NOISE:
                continue
            if kind == "MessageEvent":
                message_block(self.console, event)
            elif kind == "ActionEvent":
                label = ui.escape(action_label(event.get("action"), event.get("tool_name")))
                self.console.print(Text.from_markup(f"[{ui.META_STYLE}]▸[/] {label}"))
            elif kind == "ObservationEvent":
                observation = event.get("observation") or {}
                preview = observation_preview(observation, self.preview_lines)
                if preview:
                    self.console.print(Text(preview, style="dim" if self.preview_lines else ""))
                status = observation_status(observation)
                if status not in (None, "ok"):
                    self.console.print(f"[err]✗ {ui.escape(status)}[/]")
            elif kind == "ErrorEvent":
                detail = event.get("detail") or event.get("message") or "error"
                self.console.print(f"[err]✗[/] {ui.escape(detail)}")


def render(
    events: list[dict],
    console: Console,
    *,
    expand: bool = False,
    preview_lines: int = 6,
) -> None:
    ConversationRenderer(console, expand=expand, preview_lines=preview_lines).render(events)

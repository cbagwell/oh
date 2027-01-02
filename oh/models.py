"""Conversations, filters and the pure helpers both planes share.

Nothing here talks to the network, so these types can be imported by the CLI
and by `render.py` without pulling in httpx.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .errors import InvalidArgument
from .usage import Usage, usage_of


@dataclass(frozen=True)
class LifecycleOutcome:
    """What a stop/start/pause/resume/interrupt did.

    Every one of these endpoints answers 200 whether or not it acts: the agent
    server's `/pause` only transitions IDLE and RUNNING (it is a no-op on
    finished, stuck, error or waiting-for-confirmation conversations).
    """

    done: bool
    detail: str | None = None


@dataclass
class StartResult:
    """Outcome of a start request: the task, and the conversation once it exists."""

    task: dict
    conversation: Conversation | None = None

    @property
    def ready(self) -> bool:
        return self.conversation is not None

    @property
    def status(self) -> str | None:
        return self.task.get("status") or (self.conversation.status if self.conversation else None)

    @property
    def task_id(self) -> str | None:
        return self.task.get("id")

    @property
    def conversation_id(self) -> str | None:
        return self.task.get("app_conversation_id") or (
            self.conversation.id if self.conversation else None
        )


ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{3,63}$")
MIN_PREFIX = 4
FULL_ID_LENGTH = 32
# Cloud sandbox ids are 22 base62 characters: long enough to look like a prefix,
# but no conversation matches them.
SANDBOX_ID_LENGTH = 22
ELLIPSIS_RE = re.compile(r"[…\.]+$")


def clean_id(value: str) -> str:
    """Normalise a pasted id: strip quotes/space and a trailing ellipsis.

    `oh conv list` shows short ids and truncates titles with `…`, so people copy
    things like `68c7d7ad…`. Treat that as `68c7d7ad`.
    """
    text = value.strip().strip("'\"")
    text = ELLIPSIS_RE.sub("", text).strip()
    return text


def ensure_id(value: str) -> str:
    """Reject anything that cannot be a conversation id or prefix."""
    if not ID_RE.match(value):
        raise InvalidArgument(
            f"{value!r} does not look like a conversation id "
            "(expected 4-64 characters of letters, digits, '-' or '_'); "
            "copy the id from `oh conv list`"
        )
    return value


# The sandbox lifecycle calls its resting state PAUSED, but here "pause" already
# means the agent loop (`oh conv pause`); the sandbox verb is `stop`.
SANDBOX_LABELS = {"paused": "stopped"}


def sandbox_label(status: str | None) -> str | None:
    """The CLI's word for a sandbox lifecycle state, matched case-insensitively."""
    raw = (status or "").strip().lower()
    if not raw:
        return None
    return SANDBOX_LABELS.get(raw, raw)


@dataclass
class Conversation:
    id: str
    title: str | None = None
    status: str | None = None
    sandbox_status: str | None = None
    sandbox_id: str | None = None
    repo: str | None = None
    branch: str | None = None
    model: str | None = None
    workspace: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    ui_url: str | None = None
    agent_server_url: str | None = None
    trigger: str | None = None
    parent_id: str | None = None
    child_ids: list[str] = field(default_factory=list)
    tags: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "sandbox_status": self.sandbox_status,
            "sandbox_id": self.sandbox_id,
            "repo": self.repo,
            "branch": self.branch,
            "model": self.model,
            "workspace": self.workspace,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "ui_url": self.ui_url,
            "trigger": self.trigger,
            "parent_conversation_id": self.parent_id,
            "sub_conversation_ids": self.child_ids,
            "tags": self.tags,
        }

    def display_status(self) -> str | None:
        """The one word a conversation gets in `conv list`.

        Archived wins (it is a state the user produced), then the agent's own
        execution status, then the sandbox state: a stopped sandbox is all the
        cloud app server reports once the agent is no longer running, and
        `stopped` is the CLI's word for it. Local conversations have no sandbox,
        so they show their execution status alone.
        """
        if is_archived(self):
            return "archived"
        return self.status or sandbox_label(self.sandbox_status)

    @property
    def usage(self) -> Usage | None:
        """What the conversation consumed, from the record already fetched.

        Never a request of its own: `raw` is the payload the list and show calls
        already returned. None when the record carries no metrics, which an older
        conversation or an unsynced cloud row legitimately does.
        """
        return usage_of(self.raw)


# The tags the Agent Canvas UI stamps on conversations, and the ones the SDK's
# automation workspace attaches at creation (`sdk/automation`, `workspace/remote`)
# and the agent server groups projects by (`conversation_service._AUTOMATION_TAG_KEYS`).
AUTOMATION_TAG_KEYS = ("automationtrigger", "automationid", "automationname", "automationrunid")


@dataclass
class Filters:
    """Conversation filters. Each plane applies the subset it can server-side."""

    status: str | None = None
    repo: str | None = None
    workspace: str | None = None
    title_contains: str | None = None
    tags: dict[str, str] = field(default_factory=dict)
    since: datetime | None = None
    until: datetime | None = None
    has_tags: tuple[str, ...] = ()
    without_tags: tuple[str, ...] = ()
    # None: no filter. True: only automation runs. False: hide them.
    automations: bool | None = None
    # None: every partition. True: archived only. False: active only.
    archived: bool | None = None
    # None: no filter. True: only sub-conversations. False: only roots.
    children: bool | None = None
    # Only the direct children of this conversation id.
    parent_id: str | None = None

    @property
    def empty(self) -> bool:
        return not self.active_fields()

    def active_fields(self) -> set[str]:
        """Names of the filters that are set, for the per-plane server/client split."""
        active = set()
        for name in (
            "status",
            "repo",
            "workspace",
            "title_contains",
            "tags",
            "since",
            "until",
            "parent_id",
        ):
            if getattr(self, name):
                active.add(name)
        if self.has_tags:
            active.add("has_tags")
        if self.without_tags:
            active.add("without_tags")
        if self.automations is not None:
            active.add("automations")
        if self.archived is not None:
            active.add("archived")
        if self.children is not None:
            active.add("children")
        return active


def is_archived(conversation: Conversation) -> bool:
    """Archived as a UI shows it: the sidebar tag, or a deleted cloud sandbox.

    Both are states a user can see and produce in a UI. The agent server also has
    an archive partition (`/api/conversations/{id}/archive`), but no UI uses it —
    the sidebar archives with a tag — so `oh` ignores it rather than inventing a
    third state no user can reach.
    """
    if str(conversation.tags.get("archived", "")).lower() == "true":
        return True
    return (conversation.sandbox_status or "").upper() == "MISSING"


def is_automation_conversation(conversation: Conversation) -> bool:
    """Cloud stamps `trigger`; local agent servers stamp automation tags."""
    if conversation.trigger == "automation":
        return True
    tags = conversation.tags or {}
    return any(tags.get(key) for key in AUTOMATION_TAG_KEYS)


# The states the cloud UI gives an API key, in its precedence order.
API_KEY_STATUSES = ("active", "pending", "expired")

#: The `token_role` values the app server defines for an API key, in the order the
#: console lists them: most restrictive first, `full_access` last.
API_KEY_LEVELS = (
    "read_only",
    "agent_runner",
    "automation_builder",
    "org_auditor",
    "org_admin",
    "provisioner",
    "full_access",
)

#: The org-role permission behind each level an *org role* can answer for, in the
#: console's order. `provisioner` is absent: no org-role permission gates it.
API_KEY_LEVEL_ORG_ROLE_PERMISSIONS = {
    "org_auditor": "view_org_conversations",
    "org_admin": "edit_org_settings",
}

#: The subset of those that `oh` enforces **locally**, before creating anything.
#: Only `org_admin` qualifies: `edit_org_settings` is in no super role, so
#: `/users/me`'s org-role answer is the whole truth. `org_auditor` is deliberately
#: excluded because a superadmin also gets `view_org_conversations` from
#: `SUPER_ADMIN_DASHBOARD_PERMISSIONS` while `ENABLE_SUPER_ADMIN` is on
#: (`server/auth/authorization.py:338-343`), and `/users/me` reports org-role
#: permissions only — gating it would refuse the level for super-admins who hold
#: it. `provisioner` is excluded for the same reason (`create_organization` lives
#: in `SUPER_ROLE_PERMISSIONS`). The console can show both because it reads the
#: org-scoped `/organizations/{id}/me`, whose permissions union the super role
#: (`server/routes/org_models.py:715-722`); `oh` lets the server answer instead.
API_KEY_LEVEL_ORG_ROLE_GATES = ("org_admin",)


def api_key_levels_available(permissions: list[str] | None) -> list[str]:
    """What an org-role permission set offers, in the console's order.

    Three levels are always offered, the org-role-gated ones follow in the
    console's order, and `full_access` closes the list. This is the *org-role*
    view only: callers must gate on :data:`API_KEY_LEVEL_ORG_ROLE_GATES` and pass
    everything else through, because a super role can hold what `org_auditor` and
    `provisioner` need and `/users/me` reports none of it. `None` (permissions
    unreadable) yields every level: refusing on no information is worse than a
    server refusal with its own reason.
    """
    if permissions is None:
        return list(API_KEY_LEVELS)
    held = set(permissions)
    levels = ["read_only", "agent_runner", "automation_builder"]
    levels += [level for level, need in API_KEY_LEVEL_ORG_ROLE_PERMISSIONS.items() if need in held]
    levels.append("full_access")
    return levels


def api_key_status(record: dict, now: datetime | None = None) -> str:
    """An API key's state, derived exactly as the cloud UI derives it.

    The server reports `expires_at`/`not_before` and no status, so this is the
    one place both `oh key list` and `oh auth refresh` decide what "expired"
    means. Precedence is the UI's (`api-keys-manager.tsx`): a key that is both
    past its expiry and not yet valid reads as expired.
    """
    now = now or datetime.now(timezone.utc)
    expires_at = parse_timestamp(record.get("expires_at"))
    if expires_at and expires_at < now:
        return "expired"
    not_before = parse_timestamp(record.get("not_before"))
    if not_before and not_before > now:
        return "pending"
    return "active"


@dataclass
class MessageMatches:
    """Result of a message-text search inside one conversation."""

    count: int
    events: list[dict] = field(default_factory=list)
    scanned: int = 0
    truncated: bool = False

    @property
    def hit(self) -> bool:
        return self.count > 0


def parse_timestamp(value: str | None) -> datetime | None:
    """Parse an API timestamp, treating a naive value as UTC."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _newest_first(conversation: Conversation) -> datetime:
    """Sort key for merged partitions; undated conversations go last."""
    return parse_timestamp(conversation.updated_at) or datetime.min.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class TreeRow:
    """One row of a parent/child tree: what to print and how to indent it."""

    conversation: Conversation
    #: Box-drawing indent ("   ├─ "), empty for a top-level row.
    prefix: str
    #: Children nested directly under this row (0 for a leaf).
    child_count: int
    #: True when this row's parent is not in the result set, so it prints as a
    #: root: indentation cannot show it is a sub-conversation.
    orphan: bool = False


def orphan_ids(items: list[Conversation]) -> set[str]:
    """Ids of conversations whose parent is not among `items`.

    The child's `parent_id` is the only half of the link both planes send: the
    cloud app server leaves `sub_conversation_ids` empty on every row, so a
    parent cannot report a child that a filter or a window dropped, but a child
    can always report the parent it lost.
    """
    present = {item.id for item in items}
    return {
        item.id
        for item in items
        if item.parent_id and item.parent_id != item.id and item.parent_id not in present
    }


def flat_rows(items: list[Conversation]) -> list[TreeRow]:
    """`items` as unindented rows, marking the ones whose parent is missing."""
    orphans = orphan_ids(items)
    return [TreeRow(item, "", 0, item.id in orphans) for item in items]


def nest_conversations(items: list[Conversation]) -> list[TreeRow]:
    """Order `items` as the parent/child tree the cloud UI shows.

    The caller's order is the sort order, and nesting does not change it: a
    parent keeps the position its own timestamp earned (a busy child does not
    pull it up) and siblings stay ordered among themselves. This mirrors
    `nestSubConversations` in the UI, so both agree about where a row belongs.

    A conversation whose parent is not in `items` stays at the top level rather
    than disappearing, which is what the UI does when a parent falls outside the
    loaded page. It carries `orphan` so a reader is not left to guess why a
    sub-conversation is unindented. Cycles cannot happen (the server creates
    parents first) but a malformed one degrades to a flat list instead of
    recursing forever.
    """
    by_id = {item.id: item for item in items}
    orphans = orphan_ids(items)
    children: dict[str, list[Conversation]] = {}
    roots: list[Conversation] = []
    for item in items:
        parent = item.parent_id
        if parent and parent != item.id and parent in by_id:
            children.setdefault(parent, []).append(item)
        else:
            roots.append(item)

    if not roots and items:
        return [TreeRow(item, "", 0, item.id in orphans) for item in items]

    rows: list[TreeRow] = []

    def walk(
        item: Conversation, indent: str, last: bool, is_root: bool, seen: frozenset[str]
    ) -> None:
        if is_root:
            prefix, child_indent = "", ""
        else:
            prefix = indent + ("└─ " if last else "├─ ")
            child_indent = indent + ("   " if last else "│  ")
        kids = [kid for kid in children.get(item.id, []) if kid.id not in seen]
        rows.append(TreeRow(item, prefix, len(kids), item.id in orphans))
        for index, kid in enumerate(kids):
            walk(kid, child_indent, index == len(kids) - 1, False, seen | {kid.id})

    for root in roots:
        walk(root, "", True, True, frozenset({root.id}))
    return rows


def event_text(event: dict) -> str:
    """Text of a message event (content blocks plus reasoning), for snippets."""
    message = event.get("llm_message") or {}
    content = message.get("content") if isinstance(message, dict) else None
    parts: list[str] = []
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text") or "")
    reasoning = event.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning.strip():
        parts.append(reasoning)
    return "\n".join(part for part in parts if part).strip()


#: Every event kind the OpenHands SDK 1.73.1 and agent server can send, transcribed
#: from `get_known_concrete_subclasses(Event)` plus the agent server's own
#: `ServerErrorEvent`. `oh` speaks REST and cannot import them, so this is the
#: inventory by hand -- and `tests/test_error_events.py` fails if a kind is added
#: here without a sample event, and if any of them renders to nothing.
KNOWN_EVENT_KINDS = frozenset(
    {
        "ACPToolCallEvent",
        "ActionEvent",
        "AgentErrorEvent",
        "AskUserAnswerEvent",
        "Condensation",
        "CondensationRequest",
        "CondensationSummaryEvent",
        "ConfirmationDecisionEvent",
        "ConversationErrorEvent",
        "ConversationStateUpdateEvent",
        "HookExecutionEvent",
        "InterruptEvent",
        "LLMCompletionLogEvent",
        "MessageEditEvent",
        "MessageEvent",
        "ObservationEvent",
        "PauseEvent",
        "ReactionEvent",
        "SecurityAnalysisEvent",
        "ServerErrorEvent",
        "StreamingDeltaEvent",
        "SystemPromptEvent",
        "TokenEvent",
        "UserRejectObservation",
    }
)

#: Kinds that report a failure and so carry a code/category and a message. Two come
#: from the SDK -- `ConversationErrorEvent` ends the run, `AgentErrorEvent` is a tool
#: failure the run continues past -- and one from the agent server, sent over its
#: event socket rather than stored. All three must show their substance: the
#: generic per-event line in `oh` used to drop them, which is why an errored
#: conversation read as an empty view.
ERROR_EVENT_KINDS = frozenset({"ConversationErrorEvent", "AgentErrorEvent", "ServerErrorEvent"})

#: How much of an error's message the compact views keep.
ERROR_TEXT_CHARS = 200


@dataclass(frozen=True)
class ErrorParts:
    """An error event, split into what the compact views show.

    `name` is what failed (a code, or the tool that raised), `qualifier` is the
    classification in the words a reader needs, and `detail` is the message. Built
    once so `--raw`'s one-line form and the chat view's two-line form cannot drift.
    """

    name: str
    qualifier: str
    detail: str


def error_parts(event: dict) -> ErrorParts | None:
    """The pieces of an error event, or None when `event` is not one.

    Only the fields that are actually present are used: a `ServerErrorEvent` has no
    classification, and an `AgentErrorEvent`'s is usually `unknown`, which says
    nothing and is therefore dropped rather than printed.
    """
    kind = event.get("kind")
    if kind not in ERROR_EVENT_KINDS:
        return None

    if kind == "AgentErrorEvent":
        tool = str(event.get("tool_name") or "").strip()
        name = f"{tool} failed" if tool else "the agent failed"
    else:
        name = str(event.get("code") or kind).strip() or kind

    detail = str(event.get("error") or event.get("detail") or "").strip()
    detail = " ".join(detail.split())
    if len(detail) > ERROR_TEXT_CHARS:
        detail = detail[: ERROR_TEXT_CHARS - 1] + "…"

    return ErrorParts(name=name, qualifier=_error_qualifier(kind, event), detail=detail)


def _error_qualifier(kind: str, event: dict) -> str:
    """What the classification adds: how bad, whether to retry, who fixes it.

    Each part is omitted when it would not say anything (`unknown` the reader
    cannot use, `retryable: false` is the default expectation, `user_action: none`
    asks nothing of them), so the line carries only actionable words.
    """
    classification = event.get("classification") or {}
    if not isinstance(classification, dict):
        classification = {}

    parts = []
    if kind == "ConversationErrorEvent":
        # Documented in the SDK: this event means the run loop could not continue.
        parts.append("the run ended")
    if kind == "ServerErrorEvent":
        parts.append("server")
    category = str(classification.get("kind") or "").strip()
    if category and category != "unknown":
        parts.append(category)
    if classification.get("retryable") is True:
        parts.append("retryable")
    action = str(classification.get("user_action") or "").strip()
    if action and action != "none":
        parts.append(f"fix: {action}")
    return " · ".join(parts)


def event_summary(event: dict) -> str:
    """One line describing an event, for `oh conv logs`."""
    kind = event.get("kind", "")
    if kind in ERROR_EVENT_KINDS:
        parts = error_parts(event)
        return f"{parts.name}: {parts.detail}"[:120] if parts else kind
    if kind == "MessageEvent":
        message = event.get("llm_message") or event.get("message") or {}
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            return content.replace("\n", " ")[:120]
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    return (part.get("text") or "").replace("\n", " ")[:120]
        return ""
    if kind == "ActionEvent":
        action = event.get("action") or {}
        if event.get("tool_name") == "task":
            agent = str(action.get("subagent_type") or "").strip()
            prompt = " ".join(str(action.get("prompt") or "").split())
            label = f"task {agent}" if agent else "task"
            return f"{label}: {prompt}"[:120] if prompt else label
        parts = [action[key] for key in ("command", "path") if action.get(key)]
        detail = " ".join(str(part) for part in parts)
        return f"{event.get('tool_name', '')} {detail}".strip()[:120]
    if kind == "ObservationEvent":
        observation = event.get("observation") or {}
        output = observation.get("stdout") or observation.get("content") or ""
        if isinstance(output, list):
            pieces = []
            for item in output:
                if isinstance(item, dict):
                    pieces.append(str(item.get("text") or item.get("type") or ""))
                else:
                    pieces.append(str(item))
            output = " ".join(pieces)
        text = " ".join(str(output).split())
        first = text[:120]
        return (
            f"{event.get('tool_name', '')}: {first}" if first else str(event.get("tool_name") or "")
        )
    if kind == "ConversationStateUpdateEvent":
        key = event.get("key")
        if key in ("full_state", "stats"):
            return ""
        return f"{key} = {str(event.get('value'))[:60]}"
    return ""

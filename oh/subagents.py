"""Sub-agent timelines read out of a conversation's `subagents/` archive.

A `task`-tool sub-agent runs its own conversation inside the parent's store, at
`<conversation_dir>/subagents/<sub_id>/`, and the agent server exposes no route for
its events (it is not in the conversation catalog). The one scoped read available is
the generic directory archive:

    GET {agent_server}/api/file/archive?path=<conversation_dir>/subagents&format=tar.gz

This module fetches that archive, parses it in memory, and resolves the address a user
types (`<conv>/<selector>`) to one of the sub-agents it found. Nothing here writes to
disk: the bytes live for the length of the call.
"""

from __future__ import annotations

import io
import json
import tarfile
import zlib
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from .errors import InvalidArgument, NotFound, TargetError
from .usage import Usage, usage_of

#: Directory under the conversation store that holds the sub-agent conversations.
SUBAGENTS_DIR = "subagents"

#: Prefix of the per-event files inside a sub-agent's `events/` directory.
EVENT_PREFIX = "event-"

#: The state file beside `events/`, which is where a sub-agent's own usage lives.
STATE_FILE = "base_state.json"

#: A sub-agent id is a UUID hex, like a conversation id.
FULL_ID_LENGTH = 32
MIN_PREFIX = 4


@dataclass
class SubAgent:
    """One sub-agent conversation: its id, events, and the label we show for it."""

    id: str
    events: list[dict] = field(default_factory=list)
    raw_bytes: int = 0
    name: str | None = None
    #: The `task` action this sub-agent was matched to, when the prompts line up.
    action_id: str | None = None
    #: What this sub-agent consumed, from its own saved state. None when the
    #: archive carries no readable `base_state.json` (an old one, or a task that
    #: never wrote state) — which the row says, rather than showing 0.
    usage: Usage | None = None

    @property
    def count(self) -> int:
        return len(self.events)

    @property
    def first(self) -> str:
        return str(self.events[0].get("timestamp") or "") if self.events else ""

    @property
    def last(self) -> str:
        return str(self.events[-1].get("timestamp") or "") if self.events else ""

    @property
    def label(self) -> str:
        return self.name or "sub-agent"

    def address(self, conversation_id: str) -> str:
        return f"{conversation_id[:8]}/{self.id[:8]}"


def _event_index(name: str) -> int:
    """The ordinal in `event-00042-<uuid>.json`; the log order on disk."""
    _, _, rest = name.partition("-")
    head = rest.partition("-")[0]
    return int(head) if head.isdigit() else 0


def _is_event_file(name: str) -> bool:
    return name.startswith(EVENT_PREFIX) and name.endswith(".json")


def parse_archive(data: bytes, root: str) -> list[SubAgent]:
    """Sub-agents in a `tar.gz` whose top directory is named `root`.

    `root` is `subagents` for the whole tree and the sub-agent id for a single one,
    which is how the archive route names the directory it was pointed at. Event files
    are ordered by their numeric prefix, not by timestamp: the prefix is the log
    order, and a sub-agent's clock is its own.
    """
    found: dict[str, SubAgent] = {}
    order: dict[str, list[tuple[int, dict]]] = {}
    states: dict[str, bytes] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for member in tar.getmembers():
                if not member.isfile():
                    continue
                parts = PurePosixPath(member.name).parts
                if not parts or parts[0] != root:
                    continue
                filename = parts[-1]
                # `subagents/<id>/base_state.json` in the whole tree, and
                # `<id>/base_state.json` when one sub-agent's directory was archived.
                if filename == STATE_FILE and len(parts) in (2, 3):
                    payload = tar.extractfile(member)
                    if payload is not None:
                        states[parts[-2]] = payload.read()
                    continue
                # `subagents/<id>/events/<file>` for the whole tree, and
                # `<id>/events/<file>` when one sub-agent's own directory was archived.
                if len(parts) not in (3, 4) or parts[0] != root:
                    continue
                if parts[-2] != "events" or not _is_event_file(filename):
                    continue
                sub_id = parts[-3]
                payload = tar.extractfile(member)
                if payload is None:
                    continue
                try:
                    event = json.loads(payload.read())
                except ValueError:
                    continue
                sub = found.setdefault(sub_id, SubAgent(id=sub_id))
                sub.raw_bytes += member.size
                order.setdefault(sub_id, []).append((_event_index(filename), event))
    except (tarfile.TarError, EOFError, OSError, zlib.error) as exc:
        # The route answers `application/gzip`, but a wrong host, a captive portal or
        # a body cut short are not `oh` bugs: report them, do not traceback.
        raise TargetError(f"the sub-agent archive is not a readable tar.gz: {exc}") from exc
    for sub_id, entries in order.items():
        entries.sort(key=lambda item: item[0])
        found[sub_id].events = [event for _, event in entries]
    # Usage binds to a sub-agent that has events: a directory holding only state is
    # a delegation that died before writing one, which the listing already omits.
    for sub_id, payload in states.items():
        sub = found.get(sub_id)
        if sub is None or not sub.events:
            continue
        try:
            state = json.loads(payload)
            if isinstance(state, dict):
                sub.usage = usage_of(state)
        except (ValueError, TypeError):
            # A state file is server data: unreadable JSON, or a field holding
            # something a reader cannot coerce, leaves the row without usage
            # rather than ending the listing in a traceback.
            sub.usage = None
    return sorted(found.values(), key=lambda sub: (sub.first, sub.id))


def fetch(sandbox, path: str) -> bytes | None:
    """The archive of `path`, or None when the directory does not exist."""
    try:
        return b"".join(sandbox.iter_archive(path))
    except NotFound:
        return None


def of(sandbox, conversation_dir: str) -> list[SubAgent]:
    """Every sub-agent of the conversation at `conversation_dir`."""
    data = fetch(sandbox, f"{conversation_dir}/{SUBAGENTS_DIR}")
    if data is None:
        return []
    return parse_archive(data, SUBAGENTS_DIR)


def one(sandbox, conversation_dir: str, sub_id: str) -> list[SubAgent]:
    """Just `sub_id` — one archive of its own directory, no listing first."""
    data = fetch(sandbox, f"{conversation_dir}/{SUBAGENTS_DIR}/{sub_id}")
    if data is None:
        raise NotFound(f"no sub-agent {sub_id[:8]} in this conversation")
    subs = parse_archive(data, sub_id)
    if not subs:
        # The directory exists but holds no readable event: a delegation that died
        # before writing one, or a layout this parser does not recognise.
        raise NotFound(f"sub-agent {sub_id[:8]} has no recorded events")
    return subs


def conversation_dir(sandbox, conversation_id: str) -> str:
    """Absolute path of the conversation's store, as the server reports it.

    `persistence_dir` is on `ConversationInfo` and works the same on both planes; the
    cloud app-conversation record does not carry it, so asking the sandbox is the one
    code path that always answers.
    """
    info = sandbox.info(conversation_id)
    directory = info.get("persistence_dir")
    if not directory:
        raise InvalidArgument(
            "this server does not report where it stores the conversation, so its "
            "sub-agents cannot be read"
        )
    return str(directory)


def split_address(value: str) -> tuple[str, str | None]:
    """`<conv>` or `<conv>/<selector>`, split before any id resolution.

    `ID_RE` rejects `/`, so the conversation part must be separated first.
    """
    conversation, sep, selector = value.partition("/")
    if not sep:
        return conversation, None
    if not selector:
        raise InvalidArgument(
            f"{value!r} has nothing after the '/'; use <conversation>/<sub-agent>"
        )
    if "/" in selector:
        raise InvalidArgument(f"{value!r} has too many parts; use <conversation>/<sub-agent-id>")
    return conversation, selector


def _prompt_of(sub: SubAgent) -> str:
    """The first user message of a sub-agent: the delegation prompt, verbatim."""
    for event in sub.events:
        if event.get("kind") != "MessageEvent":
            continue
        message = event.get("llm_message") or {}
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            text = "".join(part.get("text") or "" for part in content if isinstance(part, dict))
            if text:
                return text
    return ""


def name_subagents(subs: list[SubAgent], actions: list[dict], *, fallback: bool = True) -> None:
    """Label each sub-agent with the agent type of the delegation that started it.

    The match is on the delegation prompt, which the sub-agent's first user message
    repeats verbatim — the same text the parent's `task` action carries. Prompts that
    do not match (a truncated or edited action) fall back to the delegation order,
    which is the order `TaskManager` numbers its tasks in; `fallback=False` keeps a
    single, deliberately chosen sub-agent unlabelled instead of guessing.

    The matched action's id is kept on `SubAgent.action_id` so `pair` does not have to
    re-derive it: two delegations to the same agent type share a name but not a prompt,
    and re-matching by name would let their timelines swap.
    """
    pending = list(actions)
    unmatched: list[SubAgent] = []
    for sub in subs:
        prompt = _prompt_of(sub)
        match = None
        if prompt:
            for action in pending:
                if _action_prompt(action) == prompt:
                    match = action
                    break
        if match is None:
            unmatched.append(sub)
            continue
        pending.remove(match)
        sub.name = _action_name(match)
        sub.action_id = _action_id(match)
    if not fallback:
        return
    for sub, action in zip(unmatched, pending, strict=False):
        sub.name = _action_name(action)
        sub.action_id = _action_id(action)


def _action_payload(action: dict) -> dict:
    payload = action.get("action")
    return payload if isinstance(payload, dict) else {}


def _action_prompt(action: dict) -> str:
    return str(_action_payload(action).get("prompt") or "")


def _action_name(action: dict) -> str | None:
    name = _action_payload(action).get("subagent_type")
    return str(name) if name else None


def _action_id(action: dict) -> str | None:
    value = action.get("id")
    return str(value) if value else None


def delegations(target, conversation_id: str, max_pages: int = 20) -> list[dict]:
    """The parent's `task` ActionEvents, oldest first.

    The events API caps a page at 100 and can filter one kind, so this walks
    ActionEvents only — one page on most conversations, and the walk stops as soon as
    the cursor runs out.
    """
    actions: list[dict] = []
    page_id: str | None = None
    for _ in range(max_pages):
        batch, page_id = target.events_page(
            conversation_id,
            limit=100,
            kind="ActionEvent",
            sort_order="TIMESTAMP",
            page_id=page_id,
        )
        actions.extend(
            event
            for event in batch
            if event.get("kind") == "ActionEvent" and event.get("tool_name") == "task"
        )
        if not page_id:
            break
    return actions


def pair(subs: list[SubAgent], actions: list[dict]) -> list[tuple[dict, SubAgent]]:
    """Sub-agents paired with the delegation that started them, in delegation order.

    `name_subagents` has already matched each sub-agent to the action whose prompt it
    repeats, so the pair is read from that match (`SubAgent.action_id`). Re-deriving it
    from the agent name would let two delegations to the same agent type swap
    timelines, which is the failure the prompt match exists to prevent.

    A sub-agent with no match comes back against an empty action, in sub-agent order,
    so callers can still show it (and say it is unanchored) instead of dropping it.
    """
    name_subagents(subs, actions)
    by_id = {_action_id(action): action for action in actions if _action_id(action)}
    order = {_action_id(action): index for index, action in enumerate(actions)}
    pairs: list[tuple[dict, SubAgent]] = []
    matched: set[str] = set()
    paired: set[int] = set()
    for sub in subs:
        action = by_id.get(sub.action_id) if sub.action_id else None
        if action is None or sub.action_id in matched:
            continue
        matched.add(sub.action_id)
        paired.add(id(sub))
        pairs.append((action, sub))
    pairs.sort(key=lambda item: order.get(_action_id(item[0]), len(order)))
    # Identity, not action id: two subs that ended up with one id must not both vanish.
    pairs.extend(({}, sub) for sub in subs if id(sub) not in paired)
    return pairs


def select(selector: str, subs: list[SubAgent]) -> SubAgent:
    """Resolve a sub-agent selector against the sub-agents found.

    Accepts a full id, an id prefix, the index shown by `oh conv subagents`, or an
    agent name when exactly one sub-agent carries it — in that order.

    The prefix is tried before the index on purpose: `conv subagents` prints eight hex
    characters, which are all digits for roughly one address in fifty, and every
    printed address has to be usable. Only a selector shorter than the minimum prefix
    is read as an index, and the index range is bounded by the number of sub-agents.
    """
    if not subs:
        raise InvalidArgument("this conversation has no sub-agents")
    if len(selector) >= FULL_ID_LENGTH:
        for sub in subs:
            if sub.id == selector:
                return sub
        raise InvalidArgument(f"no sub-agent with id {selector}")
    hex_prefix = len(selector) >= MIN_PREFIX and all(
        char in "0123456789abcdef" for char in selector.lower()
    )
    if hex_prefix:
        hits = [sub for sub in subs if sub.id.startswith(selector.lower())]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise InvalidArgument(
                f"{selector!r} matches {len(hits)} sub-agents: {_listing(subs, hits)}"
            )
    if selector.isdigit() and len(selector) < MIN_PREFIX:
        index = int(selector)
        if 1 <= index <= len(subs):
            return subs[index - 1]
        raise InvalidArgument(
            f"no sub-agent {index}; this conversation has {len(subs)} (1-{len(subs)})"
        )
    if hex_prefix:
        raise InvalidArgument(f"no sub-agent id starts with {selector!r}")
    hits = [sub for sub in subs if sub.name == selector]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise InvalidArgument(
            f"{len(hits)} sub-agents are named {selector}: {_listing(subs, hits)}"
        )
    raise InvalidArgument(f"no sub-agent named {selector!r}")


def _listing(subs: list[SubAgent], hits: list[SubAgent]) -> str:
    return ", ".join(f"{subs.index(sub) + 1} ({sub.id[:8]})" for sub in hits)

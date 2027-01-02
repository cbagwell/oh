"""The abstract conversation target both planes implement."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import httpx

from .auth import auth_headers, resolve_key
from .config import Host, normalize_url
from .errors import AmbiguousId, InvalidArgument
from .models import (
    FULL_ID_LENGTH,
    MIN_PREFIX,
    SANDBOX_ID_LENGTH,
    Conversation,
    Filters,
    LifecycleOutcome,
    MessageMatches,
    StartResult,
    _newest_first,
    clean_id,
    ensure_id,
    is_archived,
    is_automation_conversation,
    parse_timestamp,
)
from .sandbox import Sandbox
from .transport import send, stream, stream_to_file


class Target:
    """Base transport. Subclasses supply routes and envelope mapping."""

    # Conversations on the cloud plane run in a sandbox with its own lifecycle;
    # local ones run in a workspace on the host, so the plane declares whether
    # there is a sandbox to show at all.
    HAS_SANDBOXES = False
    #: Conversations here are identified by the repository they work on
    #: (`--repo`); elsewhere they are identified by their workspace directory.
    HAS_REPOS = False
    #: Whether this plane can list conversations the user deleted. Cloud marks a
    #: deleted row with `deleted_at` and keeps it, and one organization route
    #: still returns it; the agent server has no such route, so a flag that asks
    #: for them is a cloud-only flag rather than a filter every plane can honour.
    HAS_DELETED = False
    #: Whether this plane keeps a spend ledger with a budget. Cloud reads LiteLLM
    #: through the organization routes, which outlive a deleted conversation and
    #: cannot be windowed by one; the agent server has no budget route at all.
    HAS_BUDGETS = False

    def __init__(self, host: Host, client: httpx.Client | None = None) -> None:
        self.host = host
        self.base = normalize_url(host.host)
        self._client = client
        self._owns = client is None

    # -- plumbing --------------------------------------------------------
    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=30.0, follow_redirects=True)
        return self._client

    def close(self) -> None:
        if self._owns and self._client is not None:
            self._client.close()

    def __enter__(self) -> Target:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _headers(self) -> dict[str, str]:
        return auth_headers(self.host, resolve_key(self.host))

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | list | None = None,
        json_body: dict | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        url = f"{self.base}{path}"
        hint = f" after {timeout:g}s" if timeout else ""
        return send(
            self.client,
            method,
            url,
            params=params,
            json_body=json_body,
            headers=self._headers(),
            timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
            path=path,
            timeout_hint=hint + "; a running conversation can lock its metadata",
            reach=self.base,
        )

    def _get(self, path: str, params: dict | list | None = None) -> httpx.Response:
        return self._request("GET", path, params=params)

    COUNT_PATH = ""
    #: Filters this plane applies in the request itself; the rest run client-side.
    SERVER_FILTERS: frozenset[str] = frozenset()

    def count(self, filters: Filters) -> int | None:
        """How many conversations the window draws from, or None if the plane cannot say.

        Takes the same server-side filters as the search, so the number covers
        rows the window did not reach; client-side filters are not reflected, so
        callers must not present it as a total when `SERVER_FILTERS` does not
        cover the active filters.
        """
        if not self.COUNT_PATH:
            return None
        return self._get(self.COUNT_PATH, self._server_params(filters)).json()

    def _stream_download(
        self, path: str, dest: Path, conversation_id: str, timeout: float = 600.0
    ) -> Path:
        url = f"{self.base}{path}"
        with stream(
            self.client,
            "GET",
            url,
            headers=self._headers(),
            timeout=timeout,
            path=path,
            timeout_hint=f" after {timeout:g}s",
            reach=self.base,
        ) as response:
            return stream_to_file(response, dest, conversation_id)

    # -- API -------------------------------------------------------------
    def _search(
        self, limit: int, page_id: str | None = None, params: dict | None = None
    ) -> tuple[list[Conversation], str | None]:
        raise NotImplementedError

    def _server_params(self, filters: Filters) -> dict:
        """The subset of `filters` this plane can apply in the request."""
        return {}

    def _matches(self, item: Conversation, filters: Filters) -> bool:
        """Client-side check for every filter (cheap to re-apply)."""
        if filters.status and (item.status or "") != filters.status:
            return False
        if filters.repo and (item.repo or "") != filters.repo:
            return False
        if filters.workspace and filters.workspace.lower() not in (item.workspace or "").lower():
            return False
        if filters.title_contains:
            if filters.title_contains.lower() not in (item.title or "").lower():
                return False
        tags = item.tags or {}
        for key, value in filters.tags.items():
            if str(tags.get(key)) != value:
                return False
        for key in filters.has_tags:
            if not tags.get(key):
                return False
        for key in filters.without_tags:
            if tags.get(key):
                return False
        if filters.automations is not None:
            if is_automation_conversation(item) != filters.automations:
                return False
        if filters.archived is not None and filters.archived != is_archived(item):
            return False
        if filters.children is not None and bool(item.parent_id) != filters.children:
            return False
        if filters.parent_id and item.parent_id != filters.parent_id:
            return False
        stamp = parse_timestamp(item.updated_at)
        if filters.since and (stamp is None or stamp < filters.since):
            return False
        if filters.until and (stamp is None or stamp >= filters.until):
            return False
        return True

    def list(self, limit: int | None = 30, params: dict | None = None) -> list[Conversation]:
        """List up to `limit` conversations, paging (the API caps a page at 100).

        `limit=None` walks every page. Pages are addressed by integer offset
        there (`page_id` is a row count, not a cursor) and the search has no
        secondary sort key, so two rows sharing a timestamp can land on two
        pages. A row already collected is dropped rather than returned twice: a
        deduplicated list is short by the repeat, and the source's own row count
        still counts both, which is why a caller treats "count > rows" as the
        plane overstating rather than a row being lost.
        """
        items: list[Conversation] = []
        seen: set[str] = set()
        page_id: str | None = None
        while limit is None or len(items) < limit:
            want = 100 if limit is None else min(100, limit - len(items))
            batch, page_id = self._search(want, page_id, params)
            if not batch:
                break
            fresh = 0
            for item in batch:
                if item.id in seen:
                    continue
                seen.add(item.id)
                items.append(item)
                fresh += 1
            # A page that adds nothing means the offset did not advance (or the
            # whole page repeated), and asking again would return it forever.
            if not fresh or not page_id:
                break
        return items if limit is None else items[:limit]

    def find(self, filters: Filters | None = None, limit: int | None = 30) -> list[Conversation]:
        """List conversations, newest activity first, over a window of `limit`.

        One window, one knob. The cloud app server's search declares no sort
        parameter at all, so it answers newest-*created* and the window is what
        decides reach: a conversation created long ago but resumed since needs a
        wider `--limit`. `limit=None` walks every conversation.
        """
        filters = filters or Filters()
        matches = [
            item
            for item in self.list(limit=limit, params=self._server_params(filters))
            if self._matches(item, filters)
        ]
        matches.sort(key=_newest_first, reverse=True)
        return matches if limit is None else matches[:limit]

    def find_with_deleted(
        self, filters: Filters | None = None, limit: int | None = 30
    ) -> tuple[list[Conversation], int | None]:
        """Conversations in the window, including the ones the user deleted.

        Returns `(records, rows)` where `rows` is the source's own row count when
        it reports one — it is the whole list, not the window, so a caller can
        only compare it against a count of the same list, never against a count
        of a filtered window.

        Only planes with `HAS_DELETED` answer: a deleted conversation is a row
        the ordinary read paths filter out, so this is a different route, not the
        same one with a flag.
        """
        raise NotImplementedError

    def iter_conversations(
        self, max_items: int = 500, page_size: int = 100, params: dict | None = None
    ):
        seen = 0
        page_id: str | None = None
        while seen < max_items:
            items, page_id = self._search(min(page_size, max_items - seen), page_id, params)
            if not items:
                return
            for item in items:
                seen += 1
                yield item
            if not page_id:
                return

    def _scan_prefix(
        self, prefix: str, max_scan: int, params: dict | None = None
    ) -> tuple[list[Conversation], int]:
        matches: list[Conversation] = []
        scanned = 0
        for item in self.iter_conversations(max_items=max_scan, params=params):
            scanned += 1
            if item.id.lower().startswith(prefix.lower()):
                matches.append(item)
        return matches, scanned

    def resolve_id(self, value: str, max_scan: int = 500) -> str:
        """Expand a short id prefix to a full id, like git does with SHAs."""
        return self._resolve(value, max_scan)[0]

    def _resolve(self, value: str, max_scan: int) -> tuple[str, Conversation | None]:
        """The id `value` names, plus the record when the scan that found it has it.

        A prefix is expanded by scanning the catalog, which returns whole rows, so
        the record comes back for nothing. A full id short-circuits without any
        request, and the caller has to read it if it needs the record.
        """
        candidate = clean_id(value)
        ensure_id(candidate)
        if len(candidate) >= FULL_ID_LENGTH:
            return candidate, None
        if len(candidate) < MIN_PREFIX:
            raise InvalidArgument(
                f"prefix {candidate!r} is too short; use at least {MIN_PREFIX} characters "
                "or the full id from `oh conv list`"
            )

        # A prefix must resolve to the conversation it names whether or not that
        # conversation is a child, and every plane's search returns children.
        matches, scanned = self._scan_prefix(
            candidate, max_scan, self._server_params(Filters())
        )
        if len(matches) == 1:
            return matches[0].id, matches[0]
        if not matches:
            # A cloud sandbox id is a plausible-looking prefix that matches
            # nothing; say where it belongs rather than "no such conversation".
            hint = (
                "; sandbox ids go to `oh sandbox`"
                if self.host.kind == "cloud" and len(candidate) == SANDBOX_ID_LENGTH
                else ""
            )
            if scanned >= max_scan:
                raise InvalidArgument(
                    f"no conversation on {self.host.name} starts with {candidate!r} in the "
                    f"newest {max_scan}; pass the full id from `oh conv list` to reach older ones"
                    f"{hint}"
                )
            raise InvalidArgument(
                f"no conversation on {self.host.name} starts with {candidate!r} "
                f"(scanned {scanned}){hint}"
            )
        raise AmbiguousId(candidate, matches)

    def conversation(self, value: str) -> Conversation:
        """One conversation by id or prefix (see `resolve_id` for the sandbox hint)."""
        return self.get(self.resolve_id(value))

    def resolve_conversation(self, value: str, max_scan: int = 500) -> Conversation:
        """The record `value` names, reusing the prefix scan when it already has it.

        `conv logs` reads this for its usage footer: a short id arrives with the
        scan that expanded it, so the footer costs nothing, while a full id has to
        be read because the record is the only place usage lives.
        """
        found_id, record = self._resolve(value, max_scan)
        return record if record is not None else self.get(found_id)

    def get(self, conversation_id: str) -> Conversation:
        raise NotImplementedError

    def events_page(
        self,
        conversation_id: str,
        *,
        limit: int = 100,
        kind: str | None = None,
        source: str | None = None,
        sort_order: str | None = None,
        page_id: str | None = None,
    ) -> tuple[list[dict], str | None]:
        """One page of events, plus the cursor for the next page (None at the end).

        `kind` and `source` are pushed down only where the plane honours them;
        callers must still filter client-side (see `oh conv logs`).
        """
        raise NotImplementedError

    def events(
        self,
        conversation_id: str,
        limit: int = 50,
        kind: str | None = None,
        sort_order: str | None = None,
        body: str | None = None,
        source: str | None = None,
    ) -> list[dict]:
        items, _next = self.events_page(
            conversation_id,
            limit=limit,
            kind=kind,
            source=source,
            sort_order=sort_order,
        )
        return items

    def count_events(
        self,
        conversation_id: str,
        kind: str | None = None,
        body: str | None = None,
    ) -> int:
        raise NotImplementedError

    def stats_events(
        self, conversation_id: str, max_events: int | None = None
    ) -> tuple[list[dict], int, bool]:
        """The conversation's cumulative `stats` snapshots, plus what the walk cost.

        `stats` is one `key` of `ConversationStateUpdateEvent`, so the API can
        filter the event kind but not the key: every state update is read and the
        rest discarded. Returns `(snapshots, state events read, cut short)`, where
        the last is True when `max_events` stopped the walk before the end.

        The walk asks for `TIMESTAMP_DESC`, which both planes default away from:
        asked plainly they answer oldest first, and a cut would then keep the
        *start* of the conversation and drop the recent spend. Newest first, a cut
        keeps the recent snapshots and leaves the older spend in the first
        snapshot's baseline — which is what every caller's note promises. Page
        cursors are order-agnostic, and `day_series` sorts what it gets.
        """
        snapshots: list[dict] = []
        page_id: str | None = None
        read = 0
        while max_events is None or read < max_events:
            want = 100 if max_events is None else min(100, max_events - read)
            items, page_id = self.events_page(
                conversation_id,
                kind="ConversationStateUpdateEvent",
                limit=want,
                sort_order="TIMESTAMP_DESC",
                page_id=page_id,
            )
            if not items:
                return snapshots, read, False
            for event in items:
                read += 1
                if event.get("key") == "stats":
                    snapshots.append(event)
            if not page_id:
                return snapshots, read, False
        return snapshots, read, page_id is not None

    def search_messages(
        self,
        conversation_id: str,
        text: str,
        *,
        max_matches: int = 3,
        max_events: int = 2000,
    ) -> MessageMatches:
        """Find message events containing `text` (case-insensitive).

        Local servers filter with `body=`; the cloud API has no text filter, so
        it scans `MessageEvent`s client-side (bounded by `max_events`).
        """
        raise NotImplementedError

    # -- writes ----------------------------------------------------------
    def create(
        self,
        message: str,
        *,
        repo: str | None = None,
        branch: str | None = None,
        run: bool = True,
        sandbox_id: str | None = None,
        workspace: str | None = None,
        wait: bool = True,
        timeout: float = 300.0,
        on_progress=None,
    ) -> StartResult:
        raise NotImplementedError

    def send(
        self,
        conversation_id: str,
        message: str,
        *,
        run: bool = True,
        on_start: Callable[[], None] | None = None,
    ) -> bool:
        """Send a message. Returns True if a stopped sandbox had to be started.

        `on_start` runs just before the (slow, blocking) start so callers can
        say why they are waiting.
        """
        raise NotImplementedError

    # The machine: on cloud the sandbox behind the conversation (the UI's
    # Stop/Start). Local conversations run in-process and have neither.
    def stop(self, conversation_id: str) -> LifecycleOutcome:
        raise NotImplementedError

    def start(self, conversation_id: str) -> LifecycleOutcome:
        raise NotImplementedError

    # The agent loop lives in the agent server, which both planes have: on
    # cloud it is the sandbox's runtime, locally it is the host itself.
    def pause(self, conversation_id: str) -> LifecycleOutcome:
        with self.sandbox(conversation_id) as sandbox:
            return sandbox.pause(conversation_id)

    def resume(self, conversation_id: str) -> LifecycleOutcome:
        with self.sandbox(conversation_id) as sandbox:
            return sandbox.resume(conversation_id)

    def interrupt(self, conversation_id: str) -> LifecycleOutcome:
        with self.sandbox(conversation_id) as sandbox:
            return sandbox.interrupt(conversation_id)

    def delete(self, conversation_id: str) -> None:
        raise NotImplementedError

    def download(self, conversation_id: str, dest: Path) -> Path:
        raise NotImplementedError

    def sandbox(self, conversation_id: str) -> Sandbox:
        raise NotImplementedError

    # -- tags ------------------------------------------------------------
    def _patch_tags(self, conversation_id: str, merged: dict, patch: dict) -> None:
        raise NotImplementedError

    def update_tags(self, conversation_id: str, patch: dict) -> dict:
        """Merge tag edits into the conversation and return the tags as stored.

        The planes differ: the app server *merges* tags and deletes with an
        explicit `null`, while the agent server *replaces* the whole map. Each
        `_patch_tags` sends the payload its server understands. A key the server
        will not take is an error from that server (cloud answers 422), never a
        value to be read back and compared.
        """
        current = self.get(conversation_id).tags or {}
        merged = dict(current)
        for key, value in patch.items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        self._patch_tags(conversation_id, merged, patch)
        return self.get(conversation_id).tags or {}

    # -- secrets ---------------------------------------------------------
    def secrets(self, limit: int = 50) -> list[dict]:
        raise NotImplementedError

    def set_secret(self, name: str, value: str, description: str | None = None) -> None:
        raise NotImplementedError

    def unset_secret(self, name: str) -> None:
        raise NotImplementedError

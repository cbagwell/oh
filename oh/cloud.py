"""The cloud app server plane: Bearer auth, `/api/v1/app-conversations`."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from .base import Target
from .budget import number
from .errors import AuthRejected, InvalidArgument, NotFound, NotReady, TargetError
from .models import (
    Conversation,
    Filters,
    LifecycleOutcome,
    MessageMatches,
    StartResult,
    _newest_first,
    event_text,
    is_archived,
)
from .sandbox import Sandbox


def cloud_status(item: dict) -> str | None:
    """What the agent is doing, straight from `execution_status`.

    `sandbox_status` is a separate lifecycle (STARTING, RUNNING, PAUSED) that
    `Conversation.display_status()` consults only when the agent reports nothing;
    it is never folded in here, because a stopped sandbox used to surface as
    "paused", which in this CLI means a paused agent loop.
    """
    return item.get("execution_status") or None


def _iso_utc(value: datetime) -> str:
    """An aware datetime as the UTC instant the app server expects (`...Z`)."""
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class CloudTarget(Target):
    """App server: Bearer auth, `/api/v1/app-conversations`."""

    HAS_SANDBOXES = True
    HAS_REPOS = True
    HAS_DELETED = True
    HAS_BUDGETS = True
    COUNT_PATH = "/api/v1/app-conversations/count"
    SERVER_FILTERS = frozenset({"title_contains", "tags", "since", "until"})

    #: The permission the organization conversation list needs; a key without it
    #: is refused here rather than by a 403 that would read as a bad credential.
    ORG_LIST_PERMISSION = "view_org_conversations"

    #: `/users/me`, read at most once per target (see `me`).
    _me: dict | None = None

    def _map(self, item: dict) -> Conversation:
        return Conversation(
            id=item.get("id", ""),
            title=item.get("title"),
            status=cloud_status(item),
            sandbox_status=item.get("sandbox_status"),
            sandbox_id=item.get("sandbox_id"),
            repo=item.get("selected_repository"),
            branch=item.get("selected_branch"),
            model=item.get("llm_model"),
            created_at=item.get("created_at"),
            updated_at=item.get("updated_at"),
            ui_url=item.get("conversation_ui_url")
            or f"{self.base}/canvas/conversations/{item.get('id')}",
            agent_server_url=item.get("conversation_url"),
            trigger=item.get("trigger"),
            parent_id=item.get("parent_conversation_id"),
            child_ids=item.get("sub_conversation_ids") or [],
            tags=item.get("tags") or {},
            raw=item,
        )

    def _server_params(self, filters: Filters) -> dict:
        # The app server filters titles, tags and timestamps in SQL; it has no
        # status filter, and `selected_repository` is not filterable.
        #
        # Sub-conversations are a root filter here: excluded unless asked, while
        # `/count` includes them. Asking on every read is what makes the search
        # and the count describe the same population (and the same one the agent
        # server always returns), so `--roots`, `--parent` and `--tree` narrow a
        # fetched set instead of changing what is fetched.
        params: dict = {"include_sub_conversations": "true"}
        if filters.title_contains:
            params["title__contains"] = filters.title_contains
        if filters.tags:
            params["tags__contains"] = [f"{key}={value}" for key, value in filters.tags.items()]
        if filters.since:
            params["updated_at__gte"] = filters.since.isoformat()
        if filters.until:
            params["updated_at__lt"] = filters.until.isoformat()
        return params

    def _search(
        self, limit: int, page_id: str | None = None, params: dict | None = None
    ) -> tuple[list[Conversation], str | None]:
        query: dict = {"limit": limit}
        if params:
            query.update(params)
        if page_id:
            query["page_id"] = page_id
        payload = self._get("/api/v1/app-conversations/search", query).json()
        return [self._map(item) for item in payload.get("items") or []], payload.get("next_page_id")

    # -- conversations the user deleted ----------------------------------
    def me(self) -> dict:
        """`/users/me` once per target: org, user id, role and org permissions.

        Read lazily and kept, because several calls want a field of it and the
        payload is large. Raises on a transport failure; callers that treat it as
        a hint (`my_permissions`) catch that themselves.
        """
        if self._me is None:
            payload = self._get("/api/v1/users/me").json()
            self._me = payload if isinstance(payload, dict) else {}
        return self._me

    def org_id(self) -> str:
        """The organization this key belongs to, for the org-scoped routes."""
        org = self.me().get("org_id")
        if not org:
            raise InvalidArgument(
                "this host did not report an organization for the key, so the "
                "organization list --include-deleted reads cannot be addressed"
            )
        return str(org)

    def require_org_conversations(self) -> None:
        """Refuse the org list before asking for it when the key cannot read it.

        `/users/me` reports the role's permissions, so a plain member is told why
        instead of getting a 403 the CLI would report as a rejected credential.
        A host that does not report permissions is left to the server's answer.
        """
        permissions = self.my_permissions()
        if permissions is not None and self.ORG_LIST_PERMISSION not in permissions:
            raise InvalidArgument(
                "--include-deleted reads the organization conversation list, which needs "
                "an org admin or owner role on this host; this key has neither"
            )

    def _org_page(self, page: int, per_page: int = 100, params: dict | None = None) -> dict:
        """One page of the organization conversation list, as the server sent it.

        This is the only cloud route that still returns a conversation the user
        deleted: `/api/v1/app-conversations` filters `deleted_at` out of both the
        search and the by-id read.
        """
        query: dict = {"page": page, "per_page": per_page}
        if params:
            query.update(params)
        try:
            return self._get(f"/api/organizations/{self.org_id()}/conversations", query).json()
        except AuthRejected as exc:
            # The permission check above is best effort; the server is the truth.
            raise InvalidArgument(
                "--include-deleted reads the organization conversation list, which "
                f"this key cannot read: {exc}"
            ) from exc

    def _org_map(self, item: dict) -> Conversation:
        """An organization-list row as a conversation the usage folds understand.

        The row carries the same totals as the app server's `metrics` snapshot, so
        they are re-shaped into one and `usage_of` reads it unchanged. Two
        differences matter: the id arrives dashed (everything else in `oh` uses
        the undashed form, so it is normalised), and there is no
        `parent_conversation_id` — `include_sub_conversations=true` already asks
        for the whole tree, so the tree filters have nothing to test against.
        """
        raw = dict(item)
        raw["metrics"] = {
            "accumulated_cost": item.get("accumulated_cost"),
            "accumulated_token_usage": {
                "prompt_tokens": item.get("prompt_tokens"),
                "completion_tokens": item.get("completion_tokens"),
                "cache_read_tokens": item.get("cache_read_tokens"),
                "cache_write_tokens": item.get("cache_write_tokens"),
            },
        }
        return Conversation(
            id=str(item.get("id") or "").replace("-", ""),
            title=item.get("title"),
            status=cloud_status(item),
            sandbox_status=item.get("sandbox_status"),
            sandbox_id=item.get("sandbox_id"),
            repo=item.get("selected_repository"),
            branch=item.get("selected_branch"),
            model=item.get("llm_model"),
            created_at=item.get("created_at"),
            updated_at=item.get("updated_at"),
            trigger=item.get("trigger"),
            tags=item.get("tags") or {},
            raw=raw,
        )

    def find_with_deleted(
        self, filters: Filters | None = None, limit: int | None = 30
    ) -> tuple[list[Conversation], int | None]:
        """Walk the organization list, which includes the conversations deleted.

        The window is the caller's: `--since`/`--until` run client-side because
        the route takes no date filter, and only a title search is pushed down.
        `children`/`parent_id` are dropped from the filter for the reason
        `_org_map` gives. The route orders by `last_updated_at desc` with a
        `conversation_id` tiebreaker (`sort_by`/`sort_order`, defaulting to that),
        so — like `find` — the window decides reach: a conversation created long
        ago but resumed since needs a wider `--limit`.
        """
        filters = filters or Filters()
        self.require_org_conversations()
        # Same population as the app search: children are a root filter here
        # too, so this list is asked for all of them.
        params: dict = {"include_sub_conversations": "true"}
        if filters.title_contains:
            params["search"] = filters.title_contains
        window = replace(filters, children=None, parent_id=None)
        found: list[Conversation] = []
        rows: int | None = None
        page = 1
        while limit is None or len(found) < limit:
            payload = self._org_page(page, 100, params)
            items = payload.get("items") or []
            if not items:
                break
            total = payload.get("total_items")
            rows = total if isinstance(total, int) else rows
            for item in items:
                record = self._org_map(item)
                if self._matches(record, window):
                    found.append(record)
            total_pages = payload.get("total_pages")
            if isinstance(total_pages, int) and page >= total_pages:
                break
            page += 1
        found.sort(key=_newest_first, reverse=True)
        return (found if limit is None else found[:limit]), rows

    def get(self, conversation_id: str) -> Conversation:
        payload = self._get("/api/v1/app-conversations", {"ids": conversation_id}).json()
        items = payload if isinstance(payload, list) else payload.get("items") or []
        for item in items:
            if item and item.get("id") == conversation_id:
                return self._map(item)
        raise NotFound(f"conversation {conversation_id} not found")

    def _events_page(
        self,
        conversation_id: str,
        *,
        kind: str | None = None,
        limit: int = 100,
        page_id: str | None = None,
        sort_order: str | None = None,
        exclude_full_state: bool = True,
    ) -> tuple[list[dict], str | None]:
        params: dict = {"limit": limit}
        if kind:
            params["kind__eq"] = kind
        if sort_order:
            params["sort_order"] = sort_order
        if exclude_full_state:
            params["exclude_full_state"] = "true"
        if page_id:
            params["page_id"] = page_id
        payload = self._get(f"/api/v1/conversation/{conversation_id}/events/search", params).json()
        return payload.get("items") or [], payload.get("next_page_id")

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
        # The app server silently ignores unknown filters (`source__eq`,
        # `tool_name__eq`), so `source` is not sent: callers filter client-side.
        return self._events_page(
            conversation_id,
            kind=kind,
            limit=limit,
            sort_order=sort_order,
            page_id=page_id,
            exclude_full_state=False,
        )

    def events(
        self,
        conversation_id: str,
        limit: int = 50,
        kind: str | None = None,
        sort_order: str | None = None,
        body: str | None = None,
        source: str | None = None,
    ) -> list[dict]:
        if body is not None:
            # The app server has no text filter; scan messages instead.
            raise TargetError("the cloud events API cannot filter by text; use `oh conv find`")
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
        if body is not None:
            raise TargetError("the cloud events API cannot filter by text")
        params: dict = {}
        if kind:
            params["kind__eq"] = kind
        payload = self._get(f"/api/v1/conversation/{conversation_id}/events/count", params).json()
        return int(payload) if isinstance(payload, int) else int(payload.get("count") or 0)

    def search_messages(
        self,
        conversation_id: str,
        text: str,
        *,
        max_matches: int = 3,
        max_events: int = 2000,
    ) -> MessageMatches:
        """Scan MessageEvents client-side; the app server cannot filter by text."""
        needle = text.lower()
        count = 0
        matches: list[dict] = []
        scanned = 0
        truncated = False
        page_id: str | None = None
        while True:
            if scanned >= max_events:
                truncated = page_id is not None
                break
            items, page_id = self._events_page(
                conversation_id,
                kind="MessageEvent",
                limit=min(100, max_events - scanned),
                page_id=page_id,
                sort_order="TIMESTAMP",
            )
            if not items:
                break
            for event in items:
                scanned += 1
                if needle in event_text(event).lower():
                    count += 1
                    if len(matches) < max_matches:
                        matches.append(event)
            if not page_id:
                break
        return MessageMatches(count, matches, scanned, truncated)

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
        body: dict = {
            "initial_message": {
                "role": "user",
                "content": [{"type": "text", "text": message}],
                "run": run,
            }
        }
        if repo:
            body["selected_repository"] = repo
        if branch:
            body["selected_branch"] = branch
        if sandbox_id:
            body["sandbox_id"] = sandbox_id
        task = self._request("POST", "/api/v1/app-conversations", json_body=body).json()
        result = StartResult(task=task if isinstance(task, dict) else {})
        if result.conversation_id:
            result.conversation = self.get(result.conversation_id)
            return result
        if not wait:
            return result

        deadline = time.time() + timeout
        last_status = result.task.get("status")
        while time.time() < deadline:
            time.sleep(1.5)
            payload = self._request(
                "GET",
                "/api/v1/app-conversations/start-tasks",
                params={"ids": result.task_id},
            ).json()
            items = payload if isinstance(payload, list) else payload.get("items") or []
            if not items:
                continue
            result.task = items[0]
            status = result.task.get("status")
            if status != last_status and on_progress:
                on_progress(result.task)
            last_status = status
            if result.conversation_id:
                result.conversation = self.get(result.conversation_id)
                return result
            if status in ("ERROR", "FAILED", "CANCELLED"):
                detail = result.task.get("detail") or ""
                raise TargetError(f"start failed: {status}" + (f": {detail}" if detail else ""))
        raise TargetError(
            f"timed out after {int(timeout)}s waiting for the sandbox "
            f"(last status {last_status}); the start task is {result.task_id}"
        )

    def _post_message(self, conversation_id: str, body: dict) -> None:
        self._request(
            "POST",
            f"/api/v1/app-conversations/{conversation_id}/send-message",
            json_body=body,
        )

    @staticmethod
    def _send_hint(exc: NotReady, conversation_id: str) -> NotReady:
        if exc.status_code == 409:
            hint = f"hint: the sandbox is not running; run `oh conv start {conversation_id}`"
        elif exc.status_code == 410:
            hint = "hint: the sandbox no longer exists, so this conversation is read-only"
        else:
            hint = "hint: the sandbox is unavailable; retry or check `oh conv show`"
        return NotReady(f"{exc}\n{hint}", status_code=exc.status_code)

    def _wait_for_sandbox(self, conversation_id: str, timeout: float = 300.0) -> None:
        deadline = time.time() + timeout
        status = None
        while time.time() < deadline:
            status = (self.get(conversation_id).sandbox_status or "").upper()
            if status == "RUNNING":
                return
            if status in ("MISSING", "ERROR", "FAILED"):
                raise TargetError(f"the sandbox for {conversation_id} is {status.lower()}")
            time.sleep(1.5)
        raise TargetError(
            f"timed out after {int(timeout)}s waiting for the sandbox "
            f"(last status {status or 'unknown'})"
        )

    def send(
        self,
        conversation_id: str,
        message: str,
        *,
        run: bool = True,
        on_start: Callable[[], None] | None = None,
    ) -> bool:
        """Send a message, starting a stopped sandbox first (the cloud UI does the same)."""
        body = {
            "role": "user",
            "content": [{"type": "text", "text": message}],
            "run": run,
        }
        try:
            self._post_message(conversation_id, body)
            return False
        except NotReady as exc:
            # Only PAUSED is recoverable here; other 409s mean not-ready or gone.
            if not (exc.status_code == 409 and "paused" in str(exc).lower()):
                raise self._send_hint(exc, conversation_id) from exc

        if on_start:
            on_start()
        self.start(conversation_id)
        self._wait_for_sandbox(conversation_id)
        try:
            self._post_message(conversation_id, body)
        except NotReady as exc:
            if exc.status_code == 409:
                raise NotReady(
                    f"{exc}\nhint: the sandbox was started but is not ready yet; retry in a moment",
                    status_code=409,
                ) from exc
            raise self._send_hint(exc, conversation_id) from exc
        return True

    def _live_sandbox(self, conversation_id: str) -> tuple[Conversation, str]:
        """The conversation record plus its sandbox id, refusing archived/gone ones."""
        conversation = self.get(conversation_id)
        if is_archived(conversation):
            raise TargetError(
                f"conversation {conversation_id} is archived: its sandbox was deleted and "
                "cannot be brought back (the cloud UI cannot restore it either)"
            )
        if not conversation.sandbox_id:
            raise TargetError(
                f"conversation {conversation_id} has no sandbox "
                f"(sandbox status {conversation.sandbox_status or 'unknown'})"
            )
        return conversation, conversation.sandbox_id

    def _sandbox_of(self, conversation_id: str) -> str:
        """The sandbox behind a conversation. `oh conv` only ever names conversations."""
        return self._live_sandbox(conversation_id)[1]

    def resolve_sandbox(self, identifier: str) -> str:
        """Map an identifier to a sandbox id for `oh sandbox`.

        Accepts either a sandbox id (passed through) or a conversation id (mapped
        through the conversation record), so callers never have to know which one
        they are holding.
        """
        try:
            return self._sandbox_of(identifier)
        except NotFound:
            return identifier
        except InvalidArgument:
            return identifier
        except TargetError as exc:
            # The app server validates `ids` as UUIDs and answers 400 for anything
            # else, which is exactly what a sandbox id looks like to it.
            if exc.status_code == 400:
                return identifier
            raise

    def sandbox_stop(self, sandbox_id: str) -> None:
        self._request("POST", f"/api/v1/sandboxes/{sandbox_id}/pause")

    def sandbox_start(self, sandbox_id: str) -> None:
        # Blocks until the sandbox is running; a cold start outlives the 30s default.
        self._request("POST", f"/api/v1/sandboxes/{sandbox_id}/resume", timeout=300.0)

    def stop(self, conversation_id: str) -> LifecycleOutcome:
        self.sandbox_stop(self._sandbox_of(conversation_id))
        return LifecycleOutcome(True)

    def start(self, conversation_id: str) -> LifecycleOutcome:
        self.sandbox_start(self._sandbox_of(conversation_id))
        return LifecycleOutcome(True)

    def delete(self, conversation_id: str) -> None:
        self._request("DELETE", f"/api/v1/app-conversations/{conversation_id}")

    def download(self, conversation_id: str, dest: Path) -> Path:
        return self._stream_download(
            f"/api/v1/app-conversations/{conversation_id}/download", dest, conversation_id
        )

    def sandbox(self, conversation_id: str) -> Sandbox:
        conversation, sandbox_id = self._live_sandbox(conversation_id)
        raw = conversation.raw or {}
        key = raw.get("session_api_key")
        url = raw.get("conversation_url")
        if not key or not url:
            raise NotReady(
                f"the sandbox for {conversation_id} is stopped "
                f"(status {conversation.sandbox_status or 'unknown'}); "
                f"run `oh conv start {conversation_id}`",
                status_code=409,
            )
        base = url.split("/api/conversations")[0]
        exposed: dict[str, str] = {}
        if sandbox_id:
            record = self.sandbox_record(sandbox_id)
            for entry in record.get("exposed_urls") or []:
                name = entry.get("name")
                if name and entry.get("url"):
                    exposed[name] = entry["url"]
        return Sandbox(base, key, conversation_id, client=self.client, exposed_urls=exposed)

    def _patch_tags(self, conversation_id: str, merged: dict, patch: dict) -> None:
        # The app server merges tags; a null value deletes a key.
        self._request(
            "PATCH",
            f"/api/v1/app-conversations/{conversation_id}",
            json_body={"tags": patch},
            timeout=10,
        )

    # -- secrets, keys, provider search ---------------------------------
    def secrets(self, limit: int = 50) -> list[dict]:
        payload = self._get("/api/v1/secrets/search", {"limit": limit}).json()
        return payload.get("items") or []

    def set_secret(self, name: str, value: str, description: str | None = None) -> None:
        # POST is an upsert here: re-posting an existing name updates it.
        body: dict = {"name": name, "value": value}
        if description:
            body["description"] = description
        self._request("POST", "/api/v1/secrets", json_body=body)

    def unset_secret(self, name: str) -> None:
        # The path segment accepts the name, not an id.
        self._request("DELETE", f"/api/v1/secrets/{name}")

    def api_keys(self) -> list[dict]:
        return self._request("GET", "/api/keys").json() or []

    def current_api_key(self) -> dict | None:
        """The key this credential is, or None when the host cannot say.

        Best effort: an expired token 401s, and cookie auth answers 400.
        """
        try:
            payload = self._get("/api/keys/current").json()
        except TargetError:
            return None
        return payload if isinstance(payload, dict) else None

    def api_key_record(self, key_id: int | str) -> dict | None:
        """One key's record, matched by id; None when it is already gone."""
        for item in self.api_keys():
            if str(item.get("id")) == str(key_id):
                return item
        return None

    def create_api_key(
        self,
        name: str,
        *,
        expires_at: datetime | None = None,
        token_role: str | None = None,
    ) -> dict:
        """Create a key; an omitted expiry means the server stores none (never expires).

        `token_role` is the key's access level. Omitted, the field is not sent at
        all, so the server's own default stands — exactly the request `oh` made
        before the flag existed.
        """
        body: dict = {"name": name}
        if expires_at is not None:
            body["expires_at"] = _iso_utc(expires_at)
        if token_role is not None:
            body["token_role"] = token_role
        return self._request("POST", "/api/keys", json_body=body).json() or {}

    def my_permissions(self) -> list[str] | None:
        """The account's *org-role* permissions in the effective org, or None.

        `/users/me` reports the role's permissions inside the organization. It does
        **not** include instance-level ("super") permissions: the console reads the
        org-scoped `/organizations/{id}/me` for those, and `oh` deliberately does
        not — a level gated by a super role is passed through to the server instead
        of being judged here. Best effort: an older server may not send the field,
        and a listing must not fail because a hint could not be computed.
        """
        try:
            payload = self.me()
        except TargetError:
            return None
        permissions = payload.get("permissions")
        return [str(item) for item in permissions] if isinstance(permissions, list) else None

    def organization_names(self) -> dict[str, str]:
        """Organization id -> name, best effort; an unreadable list yields `{}`."""
        try:
            payload = self._get("/api/organizations").json()
        except TargetError:
            return {}
        items = payload.get("items") if isinstance(payload, dict) else None
        return {
            str(org["id"]): str(org.get("name") or org["id"])
            for org in items or []
            if isinstance(org, dict) and org.get("id")
        }

    def delete_api_key(self, key_id: int | str) -> None:
        self._request("DELETE", f"/api/keys/{key_id}")

    # -- budgets and credits ---------------------------------------------
    #: All three read LiteLLM's ledger through the organization the key belongs
    #: to, so they survive a conversation's deletion and cannot be windowed by
    #: conversation or day. `/budgets` needs `edit_org_settings` (admin/owner);
    #: `/budgets/me` and the financial list have their own gates.
    def my_budget(self) -> dict:
        """`/budgets/me`: the caller's own cycle-to-date budget, and the org totals.

        `enabled: false` (with every figure null) is a normal answer — a personal
        workspace, or an organization that has not configured budgets — not an
        error.
        """
        payload = self._get(f"/api/organizations/{self.org_id()}/budgets/me").json()
        return payload if isinstance(payload, dict) else {}

    def org_budget(self, *, users_page: int = 1, users_per_page: int = 1) -> dict:
        """`/budgets`: the organization's policy, its spend, and a page of members."""
        params = {"users_page": users_page, "users_per_page": users_per_page}
        payload = self._get(f"/api/organizations/{self.org_id()}/budgets", params).json()
        return payload if isinstance(payload, dict) else {}

    def member_financials(
        self, *, limit: int = 10, page_id: str | None = None, email: str | None = None
    ) -> dict:
        """`/members/financial`: lifetime spend and remaining budget per member.

        A row's figures are null when the LiteLLM read had no entry for that
        member — a spend never observed is not reported as zero — so callers must
        not read a null as `$0`.
        """
        params: dict = {"limit": limit}
        if page_id:
            params["page_id"] = page_id
        if email:
            params["email"] = email
        payload = self._get(f"/api/organizations/{self.org_id()}/members/financial", params).json()
        return payload if isinstance(payload, dict) else {}

    def credits(self) -> float | None:
        """`/billing/credits`: what is left of the allocation, or None when unknown.

        The route sends its amount as a string (`"8.74"`) and clamps it at zero,
        so a spent-over-cap account reads as no credits rather than a negative.
        """
        payload = self._get("/api/billing/credits").json()
        return number(payload.get("credits")) if isinstance(payload, dict) else None

    # -- LLM keys (BYOR) -------------------------------------------------
    def llm_byor_permitted(self) -> bool:
        payload = self._get("/api/keys/llm/byor/permitted").json() or {}
        return bool(payload.get("permitted"))

    def llm_key(self) -> str | None:
        payload = self._get("/api/keys/llm/byor").json() or {}
        return payload.get("key")

    def llm_rotate(self) -> str | None:
        payload = self._request("POST", "/api/keys/llm/byor/refresh").json() or {}
        return payload.get("key")

    def llm_base_url(self) -> str | None:
        """The LLM proxy that pairs with a BYOR key, when the host is the SaaS one."""
        if self.base == "https://app.all-hands.dev":
            return "https://llm-proxy.app.all-hands.dev/v1"
        return None

    # -- sandbox resources ----------------------------------------------
    def sandbox_record(self, sandbox_id: str) -> dict:
        """Fetch one sandbox record (best effort: {} if unavailable)."""
        try:
            payload = self._get("/api/v1/sandboxes", [("id", sandbox_id)]).json()
        except TargetError:
            return {}
        if isinstance(payload, list):
            return (payload[0] if payload else None) or {}
        return payload if isinstance(payload, dict) else {}

    def sandboxes(self, limit: int = 30) -> list[dict]:
        payload = self._get("/api/v1/sandboxes/search", {"limit": limit}).json()
        return payload.get("items") or []

    def sandbox_specs(self, limit: int = 30) -> list[dict]:
        payload = self._get("/api/v1/sandbox-specs/search", {"limit": limit}).json()
        return payload.get("items") or []

    def sandbox_delete(self, sandbox_id: str) -> None:
        self._request("DELETE", f"/api/v1/sandboxes/{sandbox_id}")

"""The agent server plane: `X-Session-API-Key`, `/api/conversations`."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

from .auth import resolve_key
from .base import Target
from .errors import InvalidArgument, TargetError
from .models import (
    Conversation,
    Filters,
    LifecycleOutcome,
    MessageMatches,
    StartResult,
    event_text,
)
from .sandbox import Sandbox


class LocalTarget(Target):
    """Agent server: `X-Session-API-Key`, `/api/conversations`."""

    COUNT_PATH = "/api/conversations/count"
    SERVER_FILTERS = frozenset({"status"})

    def _map(self, item: dict) -> Conversation:
        workspace = item.get("workspace") or {}
        agent = item.get("agent") or {}
        llm = agent.get("llm") or {}
        return Conversation(
            id=item.get("id", ""),
            title=item.get("title"),
            status=item.get("execution_status"),
            model=llm.get("model"),
            workspace=workspace.get("working_dir"),
            created_at=item.get("created_at"),
            updated_at=item.get("updated_at"),
            ui_url=f"{self.base}/conversations/{item.get('id')}",
            parent_id=item.get("parent_conversation_id"),
            child_ids=item.get("sub_conversation_ids") or [],
            tags=item.get("tags") or {},
            raw=item,
        )

    def _server_params(self, filters: Filters) -> dict:
        # The agent server filters status and sorts; the archived predicate,
        # titles, tags and times stay client-side. Without the explicit sort the
        # server defaults to CREATED_AT_DESC, so `limit` would cut an arbitrary
        # subset instead of the most recently updated.
        params = {"sort_order": "UPDATED_AT_DESC"}
        if filters.status:
            params["status"] = filters.status
        return params

    def _search(
        self, limit: int, page_id: str | None = None, params: dict | None = None
    ) -> tuple[list[Conversation], str | None]:
        query: dict = {"limit": limit}
        if params:
            query.update(params)
        if page_id:
            query["page_id"] = page_id
        payload = self._get("/api/conversations/search", query).json()
        return [self._map(item) for item in payload.get("items") or []], payload.get("next_page_id")

    def get(self, conversation_id: str) -> Conversation:
        return self._map(self._get(f"/api/conversations/{conversation_id}").json())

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
        params: dict = {"limit": limit}
        if kind:
            params["kind"] = kind
        if source:
            params["source"] = source
        if sort_order:
            params["sort_order"] = sort_order
        if page_id:
            params["page_id"] = page_id
        payload = self._get(f"/api/conversations/{conversation_id}/events/search", params).json()
        return payload.get("items") or [], payload.get("next_page_id")

    def events(
        self,
        conversation_id: str,
        limit: int = 50,
        kind: str | None = None,
        sort_order: str | None = None,
        body: str | None = None,
        source: str | None = None,
    ) -> list[dict]:
        params: dict = {"limit": limit}
        if kind:
            params["kind"] = kind
        if source:
            params["source"] = source
        if sort_order:
            params["sort_order"] = sort_order
        if body:
            params["body"] = body
        payload = self._get(f"/api/conversations/{conversation_id}/events/search", params).json()
        return payload.get("items") or []

    def count_events(
        self,
        conversation_id: str,
        kind: str | None = None,
        body: str | None = None,
    ) -> int:
        params: dict = {}
        if kind:
            params["kind"] = kind
        if body:
            params["body"] = body
        payload = self._get(f"/api/conversations/{conversation_id}/events/count", params).json()
        return int(payload) if isinstance(payload, int) else int(payload.get("count") or 0)

    def search_messages(
        self,
        conversation_id: str,
        text: str,
        *,
        max_matches: int = 3,
        max_events: int = 2000,
    ) -> MessageMatches:
        """The agent server matches `body` itself, but also matches injected
        `extended_content` (skill docs, reminders). Re-check the matching events
        against the message text so boilerplate does not count as a hit.
        """
        raw_count = self.count_events(conversation_id, body=text)
        if raw_count <= 0:
            return MessageMatches(0)
        window = self.events(
            conversation_id,
            limit=100,
            body=text,
            sort_order="TIMESTAMP",
        )
        needle = text.lower()
        matches = [event for event in window if needle in event_text(event).lower()]
        if not matches:
            return MessageMatches(0)
        return MessageMatches(
            len(matches),
            matches[: max(1, min(max_matches, 100))],
            truncated=raw_count > len(window),
        )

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
        if repo:
            raise TargetError(
                "a local agent server works from a workspace directory, not --repo; "
                "pass --workspace (or clone the repository yourself first)"
            )
        settings = self._request("GET", "/api/settings").json()
        profile = settings.get("active_agent_profile_id")
        if not profile:
            raise TargetError("no active agent profile on this host; configure one in agent-canvas")
        working_dir = str(Path(workspace or os.getcwd()).expanduser())
        body = {
            "workspace": {"kind": "LocalWorkspace", "working_dir": working_dir},
            "agent_profile_id": profile,
            "initial_message": {
                "role": "user",
                "content": [{"type": "text", "text": message}],
                "run": run,
            },
        }
        conversation = self._request("POST", "/api/conversations", json_body=body).json()
        mapped = self._map(conversation)
        return StartResult(task={"id": mapped.id, "status": mapped.status}, conversation=mapped)

    def send(
        self,
        conversation_id: str,
        message: str,
        *,
        run: bool = True,
        on_start: Callable[[], None] | None = None,
    ) -> bool:
        self._request(
            "POST",
            f"/api/conversations/{conversation_id}/events",
            json_body={
                "role": "user",
                "content": [{"type": "text", "text": message}],
                "run": run,
            },
        )
        return False

    NO_SANDBOX = (
        "local conversations run in-process and have no sandbox to stop; use "
        "`oh conv pause` (finishes the current step) or `oh conv pause --interrupt`"
    )

    def stop(self, conversation_id: str) -> LifecycleOutcome:
        raise InvalidArgument(self.NO_SANDBOX)

    def start(self, conversation_id: str) -> LifecycleOutcome:
        raise InvalidArgument(
            "local conversations run in-process and have no sandbox to start; "
            "`oh conv resume` continues a paused agent"
        )

    def delete(self, conversation_id: str) -> None:
        self._request("DELETE", f"/api/conversations/{conversation_id}")

    def download(self, conversation_id: str, dest: Path) -> Path:
        return self._stream_download(
            f"/api/file/download-trajectory/{conversation_id}", dest, conversation_id
        )

    def sandbox(self, conversation_id: str) -> Sandbox:
        conversation = self.get(conversation_id)
        return Sandbox(
            self.base,
            resolve_key(self.host) or "",
            conversation.id,
            client=self.client,
            working_dir=conversation.workspace,
        )

    def _patch_tags(self, conversation_id: str, merged: dict, patch: dict) -> None:
        # The agent server replaces the whole tag map.
        self._request(
            "PATCH",
            f"/api/conversations/{conversation_id}",
            json_body={"tags": merged},
            timeout=10,
        )

    # -- secrets, provider search ---------------------------------------
    def secrets(self, limit: int = 50) -> list[dict]:
        payload = self._request("GET", "/api/settings/secrets").json()
        return (payload.get("secrets") or [])[:limit]

    def set_secret(self, name: str, value: str, description: str | None = None) -> None:
        body: dict = {"name": name, "value": value}
        if description:
            body["description"] = description
        self._request("PUT", "/api/settings/secrets", json_body=body)

    def unset_secret(self, name: str) -> None:
        self._request("DELETE", f"/api/settings/secrets/{name}")

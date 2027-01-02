"""Conversation access, normalized across the two protocols.

Cloud conversations live on the app server (`/api/v1/app-conversations/...`); local
ones on the agent server (`/api/conversations/...`). Event payloads are identical,
so only the routes and the conversation envelope differ.

This module is the public facade: the pieces live in `models` (pure types),
`transport` (HTTP plumbing), `sandbox` (the in-sandbox agent server), `base`
(the abstract target) and `cloud`/`local` (the two planes).
"""

from __future__ import annotations

import httpx

from .auth import auth_headers, resolve_key  # noqa: F401  (re-exported)
from .base import Target
from .cloud import CloudTarget, cloud_status  # noqa: F401  (re-exported)
from .config import Host, normalize_url  # noqa: F401  (re-exported)
from .errors import (  # noqa: F401  (re-exported for callers and tests)
    AmbiguousId,
    AuthError,
    AuthRejected,
    InvalidArgument,
    NotFound,
    NotReady,
    TargetError,
)
from .local import LocalTarget
from .models import (  # noqa: F401  (re-exported)
    FULL_ID_LENGTH,
    MIN_PREFIX,
    Conversation,
    Filters,
    LifecycleOutcome,
    MessageMatches,
    StartResult,
    TreeRow,
    ensure_id,
    event_summary,
    event_text,
    flat_rows,
    is_archived,
    is_automation_conversation,
    nest_conversations,
    orphan_ids,
    parse_timestamp,
    sandbox_label,
)
from .sandbox import Sandbox  # noqa: F401  (re-exported)
from .transport import set_debug  # noqa: F401  (re-exported)


def target_for(host: Host, client: httpx.Client | None = None) -> Target:
    return CloudTarget(host, client) if host.kind == "cloud" else LocalTarget(host, client)

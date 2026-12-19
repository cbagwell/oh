"""Command line interface for `oh`."""

from __future__ import annotations

import sys
from pathlib import Path

from .. import targets
from .common import (
    UsageError,
    main,
    truncate,
)


def _conversation_only(target, value: str) -> targets.Conversation:
    """A conversation by id or prefix. Sandbox ids are `oh sandbox`'s business."""
    return target.conversation(value)


@main.group()
def conv() -> None:
    """Work with conversations: lifecycle, messages, files and links."""


def _archived_partition(archived: bool, active: bool) -> bool | None:
    """Tri-state partition filter: None means both."""
    if archived and active:
        raise UsageError("--active and --archived are mutually exclusive")
    if archived:
        return True
    if active:
        return False
    return None


def _archived_label(item: targets.Conversation) -> str:
    if not targets.is_archived(item):
        return "-"
    tagged = str(item.tags.get("archived", "")).lower() == "true"
    return "yes (tag)" if tagged else "yes (no sandbox)"


def _snippet(text: str, needle: str, width: int = 100) -> str:
    """A one-line window of `text` around the first `needle`, so the match is visible."""
    flat = " ".join(text.split())
    index = flat.lower().find(needle.lower())
    if index < 0:
        return truncate(flat, width)
    start = max(0, index - width // 3)
    end = min(len(flat), start + width)
    return ("…" if start else "") + flat[start:end] + ("…" if end < len(flat) else "")


def _message_text(task: str | None, file: str | None) -> str:
    if task and file:
        raise UsageError("pass either --task or --file, not both")
    if file:
        try:
            return Path(file).expanduser().read_text()
        except OSError as exc:
            raise UsageError(f"cannot read {file}: {exc}") from exc
    if task:
        return task
    if not sys.stdin.isatty():
        piped = sys.stdin.read().strip()
        if piped:
            return piped
    raise UsageError("no message given; pass --task, --file, or pipe it on stdin")


def validate_start_flags(
    kind: str,
    *,
    repo: str | None,
    branch: str | None,
    workspace: str | None,
    sandbox_id: str | None,
) -> None:
    """Reject flags that do not apply to the target plane.

    These used to be silently ignored: `--branch` on a local host started a
    conversation without the branch, and `--workspace` on cloud did nothing.
    """
    if kind == "cloud":
        if workspace:
            raise UsageError(
                "--workspace is for local hosts; a cloud conversation clones --repo "
                "into its sandbox"
            )
        return

    cloud_only = [
        flag
        for flag, value in (
            ("--repo", repo),
            ("--branch", branch),
            ("--sandbox", sandbox_id),
        )
        if value
    ]
    if cloud_only:
        verb = "applies" if len(cloud_only) == 1 else "apply"
        raise UsageError(
            f"{' and '.join(cloud_only)} only {verb} to cloud hosts; a local conversation "
            "works from --workspace, and its repo is whatever is checked out there"
        )


# Imported last: the modules below register their commands on `conv`.
from . import conv_actions, conv_read  # noqa: E402,F401

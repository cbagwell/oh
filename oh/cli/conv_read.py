"""Command line interface for `oh`."""

from __future__ import annotations

import json as jsonlib
import time
from datetime import datetime, timezone

import click
from rich.text import Text

from .. import render, subagents, targets, ui
from ..days import dated_series, day_series
from ..errors import InvalidArgument, TargetError
from ..usage import (
    MONEY_DISCLAIMER,
    Tokens,
    Usage,
    abbr,
    amount_of,
    breakdown_unavailable,
    bucket_kind,
    budget_phrase,
    cost_json,
    hit_rate,
    model_label,
    money_text,
    split,
    tokens_json,
)
from .common import (
    UsageError,
    archived_partition,
    check_plane_filters,
    conversation_filters,
    conversation_json,
    handles_errors,
    load_resolved,
    short_time,
    short_workspace,
    truncate,
)
from .conv import _archived_label, _snippet, conv
from .workspace import _sandbox_for

#: Execution statuses in which a delegation may still be producing usage. The
#: parent's `task:<id>` bucket is written when the task ends, so on these the
#: `sub-agents:` figure is a floor rather than a total.
UNSETTLED_STATUSES = frozenset({"running", "waiting_for_confirmation", "paused"})


def _wants_footer(*, as_json: bool, follow: bool, console=None) -> bool:
    """Whether this log run should end with the usage footer.

    A footer is for a human watching a finished view: not under `--json`, not
    while following (the numbers are partial and the stream only ends on a
    signal), and not when stdout is a pipe — so `oh conv logs … > file` stays
    byte-identical and costs nothing extra.
    """
    sink = console if console is not None else ui.console
    return not as_json and not follow and sink.is_terminal


def _usage_footer(usage: Usage | None) -> str | None:
    """The usage recap printed under a log view, or None when the record has none."""
    if not usage:
        return None
    return f"── {usage.summary()} ──"


def _print_footer(footer: str | None, *, missing: str | None = None) -> None:
    """The usage line under a log view, or why it is not there.

    Both go at the same place — after the events — because a footer that says the
    record could not be read is still a footer: printed at the top, before the
    view it belongs to, it would look like the run had died.
    """
    if footer is not None:
        ui.console.print()
        ui.console.print(Text(footer, style="dim"))
    elif missing is not None:
        ui.warn(missing)


def _summary_line(
    *, shown: int, total: int | None, truncated: bool, outside: int
) -> str:
    """The one line under the table: what is here, and what is not.

    `truncated` comes from fetching one row past the window, so it is exact
    whatever the plane can count; `total` only refines it into "of N". The
    reason for an unknown total is a clause, not a sentence: it is dropped when
    the line would not fit, because a wrapped count reads as a table row.
    """
    plural = "" if shown == 1 else "s"
    if truncated and total is not None:
        line = f"showing {shown} of {total} — raise --limit to {total}"
    elif truncated:
        line = f"showing {shown} — more exist; total unknown"
        reason = " (the filters run after the window)"
        if len(line) + len(reason) <= ui.console.width:
            line += reason
    else:
        line = f"{shown} conversation{plural}"
    if outside:
        children = "" if outside == 1 else "s"
        clause = f" · {outside} sub-conversation{children} outside this list"
        if len(line) + len(clause) <= ui.console.width:
            line += clause
    return line


@conv.command("list")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.option("--status", "status_filter", help="Only conversations in this execution status.")
@click.option("--repo", "repo_filter", help="Cloud: only conversations for this repository.")
@click.option(
    "--workspace",
    "workspace_filter",
    help="Local: only conversations whose workspace path contains this text.",
)
@click.option("--title-contains", help="Only conversations whose title contains this text.")
@click.option(
    "--tag",
    "tag_filters",
    multiple=True,
    metavar="KEY=VALUE",
    help="Only conversations carrying this tag (repeatable).",
)
@click.option(
    "--has-tag",
    "has_tags",
    multiple=True,
    metavar="KEY",
    help="Only conversations with this tag set (repeatable).",
)
@click.option(
    "--without-tag",
    "without_tags",
    multiple=True,
    metavar="KEY",
    help="Only conversations without this tag (repeatable); e.g. --without-tag archived.",
)
@click.option(
    "--automations/--no-automations",
    "automations",
    default=None,
    help="Only automation runs, or hide them.",
)
@click.option(
    "--archived",
    is_flag=True,
    help="Only archived conversations (default: active and archived).",
)
@click.option(
    "--active",
    is_flag=True,
    help="Only active (non-archived) conversations.",
)
@click.option(
    "--since",
    help="Only conversations updated since this time (7d, 12h, 2m, mtd, ytd, ISO date).",
)
@click.option(
    "--until",
    help="Only conversations updated before this time (7d, 12h, 2m, ISO date; "
    "mtd/ytd belong to --since).",
)
@click.option(
    "--tree",
    "tree",
    is_flag=True,
    help="Nest sub-conversations under their parent (JSON already carries the links).",
)
@click.option(
    "--parent",
    "parent_filter",
    metavar="ID",
    help="Only the direct sub-conversations of this conversation.",
)
@click.option(
    "--roots",
    "roots",
    is_flag=True,
    help="Only conversations that have no parent.",
)
@click.option("--limit", default=30, show_default=True, type=click.IntRange(min=1))
@click.option("--wide", is_flag=True, help="Show every column regardless of terminal width.")
@click.option(
    "--ids",
    "ids_only",
    is_flag=True,
    help="Print ids only, one per line, for shell loops (no jq needed). "
    "Every conversation, sub-conversations included; --roots gives parents only.",
)
@click.pass_context
@handles_errors
def conv_list(
    ctx: click.Context,
    host_arg: str | None,
    status_filter: str | None,
    repo_filter: str | None,
    workspace_filter: str | None,
    title_contains: str | None,
    tag_filters: tuple[str, ...],
    has_tags: tuple[str, ...],
    without_tags: tuple[str, ...],
    automations: bool | None,
    archived: bool,
    active: bool,
    since: str | None,
    until: str | None,
    tree: bool,
    parent_filter: str | None,
    roots: bool,
    limit: int,
    wide: bool,
    ids_only: bool,
) -> None:
    """List conversations."""
    as_json = ctx.obj["json"]
    if roots and parent_filter:
        raise UsageError("--roots and --parent select different rows; pick one")
    # Every read returns children (`include_sub_conversations` is pinned on the
    # cloud search), so these flags narrow what was fetched rather than asking
    # the plane for a different set — the same rows local has always returned.
    filters = conversation_filters(
        status=status_filter,
        repo=repo_filter,
        workspace=workspace_filter,
        title_contains=title_contains,
        tag_pairs=tag_filters,
        since=since,
        until=until,
        has_tags=has_tags,
        without_tags=without_tags,
        automations=automations,
        archived=archived_partition(archived, active),
        children=False if roots else None,
    )
    resolved = load_resolved(host_arg)
    with targets.target_for(resolved.host) as target:
        check_plane_filters(target, repo=repo_filter, workspace=workspace_filter)
        if parent_filter:
            filters.parent_id = target.resolve_id(parent_filter)
        # One row past the window is what makes truncation exact: the count can
        # only say how big the population is, never whether this window reached
        # the end of it, and with a client-side filter the count is not even
        # about the same set.
        items = target.find(filters, limit=limit + 1)
        truncated = len(items) > limit
        items = items[:limit]
        total = target.count(filters)
        has_repos = target.HAS_REPOS
        kind = target.host.kind
        if filters.active_fields() - target.SERVER_FILTERS:
            # The plane counts before the client-side filters run, so the number
            # would overstate what this command can actually reach.
            total = None
        elif not truncated and total is not None and total != len(items):
            # The count and the rows disagree (a repeated row folded out of an
            # offset page, or a row the plane no longer returns): neither number
            # describes what is here, so claim neither.
            total = None

    # One row per line either way; `--tree` only decides whether children are
    # indented under their parent or listed flat in the same order.
    tree_rows = (
        targets.nest_conversations(items) if tree else targets.flat_rows(items)
    )
    if ids_only:
        if as_json:
            raise UsageError("--ids and --json are different outputs; pick one")
        for row in tree_rows:
            click.echo(row.conversation.id)
        # A loop over a silently truncated list skips rows, so say so on stderr:
        # stdout stays exactly one id per line. Without a total (client-side
        # filters hide it) a full window is all we can tell.
        if truncated:
            ui.warn(f"showing {len(items)} of {total} ids; raise --limit for the rest")
        elif total is None and len(items) >= limit:
            ui.warn(f"at most --limit={limit} ids; raise it to cover the rest")
        return
    if as_json:
        # `truncated` means the search had another row, and `total` is the
        # plane's own count of the same population: with children in the
        # search (and in the count) the two agree, so a consumer can trust
        # `total == len(conversations)` when `truncated` is false.
        payload = {
            "conversations": [conversation_json(item, kind) for item in items],
            "limit": limit,
            "total": total,
            "truncated": truncated,
        }
        click.echo(jsonlib.dumps(payload, indent=2))
        return
    if not items:
        ui.warn("no conversations found")
        return
    width = ui.console.width
    id_width = max([len(row.prefix) for row in tree_rows] + [0]) + 8
    cols = [ui.Col("ID", width=id_width), ui.Col("TITLE")]
    if wide or width >= 70:
        cols.append(ui.Col("STATUS", width=8))
    if wide or width >= 92:
        cols.append(ui.Col("UPDATED", width=16))
    project = ui.Col("REPO", width=24) if has_repos else ui.Col("WORKSPACE", width=32)
    if wide or width >= 120:
        cols.append(project)
    # Tokens last among the optional columns, so adding it never reorders what is
    # already there. 100 columns is where the count is worth the title it costs;
    # below that the table is byte-identical to before it existed.
    if wide or width >= 100:
        cols.append(ui.Col("TOKENS", width=8, justify="right"))
    if wide:
        cols.append(ui.Col("TAGS", width=24))

    if wide:
        title_budget = max([len(item.title or "") for item in items] + [12])
    else:
        title_budget = ui.budget(cols)

    rows = []
    show_status = any(col.header == "STATUS" for col in cols)
    for row in tree_rows:
        item = row.conversation
        archived = targets.is_archived(item)
        # The UI puts the count on a "Child conversations (N)" row because its
        # children are collapsed; a printed tree always shows them, so the count
        # rides on the parent's title instead.
        suffix = ""
        if row.child_count:
            plural = "ren" if row.child_count > 1 else ""
            suffix = f" ({row.child_count} child{plural})"
        # A sub-conversation whose parent fell outside the window prints as a
        # root, so mark it: indentation alone cannot say why it is not nested.
        mark = "↑ " if row.orphan else ""
        title = truncate(
            item.title or "(untitled)", max(8, title_budget - len(suffix) - len(mark))
        )
        if archived and not show_status:
            title += " (archived)"
        if mark or suffix:
            title_cell: ui.Cell = Text(mark, style="dim")
            title_cell.append(title, style="dim" if archived else "")
            if suffix:
                title_cell.append(suffix, style="dim")
        else:
            title_cell = (title, "dim" if archived else "")
        if row.prefix:
            id_cell: ui.Cell = Text(row.prefix, style="dim")
            id_cell.append(item.id[:8], style=ui.ID_STYLE)
        else:
            id_cell = (item.id[:8], ui.ID_STYLE)
        status = item.display_status() or "-"
        values: dict[str, ui.Cell] = {
            "ID": id_cell,
            "TITLE": title_cell,
            "STATUS": ui.cell(status, ui.status_style(status)),
            "UPDATED": (short_time(item.updated_at), ui.META_STYLE),
            "REPO": ui.cell(truncate(item.repo or "-", 24), ui.ID_STYLE),
            "WORKSPACE": ui.cell(short_workspace(item.workspace, 32), ui.ID_STYLE),
            # A dash, not `0`: a record with no metrics is unknown, not empty.
            "TOKENS": ui.cell(abbr(item.usage.tokens.total) if item.usage else "-", ui.META_STYLE),
            "TAGS": ui.cell(
                truncate(
                    ", ".join(f"{key}={value}" for key, value in sorted(item.tags.items())) or "-",
                    24,
                ),
                "dim",
            ),
        }
        rows.append([values[col.header] for col in cols])
    ui.table(
        cols,
        rows,
        width=ui.natural_width(cols, title_budget) if wide else None,
    )
    # A parent's child list is what the plane knows, not what this result holds:
    # `--limit` or a filter can keep some of its children out of the result, and
    # a stale id may name a child that no longer exists. Count the ids the
    # result set does not contain, so the number does not depend on `--tree`
    # (nesting is the only thing that fills `child_count`) and stays zero on a
    # cloud search row, which always carries an empty `sub_conversation_ids`.
    # `--roots`/`--parent` exclude children by design, so none are missing there.
    present = {item.id for item in items}
    outside = (
        0
        if roots or parent_filter
        else sum(1 for item in items for child in item.child_ids if child not in present)
    )
    ui.summary(
        _summary_line(shown=len(items), total=total, truncated=truncated, outside=outside)
    )
    if any(row.orphan for row in tree_rows):
        ui.console.print()
        ui.note("↑ = a sub-conversation whose parent is not in this list")


@conv.command("show")
@click.argument("conversation", required=True)
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def conv_show(ctx: click.Context, conversation: str, host_arg: str | None) -> None:
    """Show one conversation."""
    as_json = ctx.obj["json"]
    resolved = load_resolved(host_arg)
    with targets.target_for(resolved.host) as target:
        conversation = target.resolve_id(conversation)
        item = target.get(conversation)
        has_sandboxes = target.HAS_SANDBOXES
        has_repos = target.HAS_REPOS
        kind = target.host.kind

    if as_json:
        click.echo(jsonlib.dumps(conversation_json(item, kind), indent=2))
        return
    title = ui.escape(item.title or "(untitled)")
    ui.console.print(f"[{ui.ID_STYLE}]{item.id}[/]  [bold]{title}[/]")
    status = item.display_status() or "-"
    sandbox = targets.sandbox_label(item.sandbox_status)
    rows = [
        ("status", status, ui.status_style(status)),
    ]
    if has_sandboxes:
        rows.append(
            (
                "sandbox",
                (sandbox or "-") + (f" ({item.sandbox_id})" if item.sandbox_id else ""),
                ui.status_style(sandbox),
            )
        )
    if has_repos:
        rows.append(("repo", f"{item.repo}@{item.branch}" if item.repo else "-", ui.ID_STYLE))
    else:
        rows.append(("workspace", item.workspace or "-", ui.ID_STYLE))
    rows += [
        ("parent", item.parent_id or "-", ui.ID_STYLE),
        ("children", ", ".join(item.child_ids) or "-", ui.ID_STYLE),
    ]
    rows += [
        ("model", item.model or "-", ""),
    ]
    # Usage sits next to the model it was spent on, and only when the record has
    # it: an older conversation carries no metrics, and a row of dashes would
    # claim it spent nothing.
    usage = item.usage
    if usage:
        rows.append(("usage", usage.summary(), ""))
        delegated = usage.delegated()
        if delegated is not None:
            # The parent's `task:<id>` bucket is written when a delegation ends, so
            # a task still running is missing here while `conv subagents` may
            # already have its saved state. Name the instant instead of letting the
            # two commands look contradictory.
            if (item.status or "").lower() in UNSETTLED_STATUSES:
                delegated += " · a delegation may still be running"
            rows.append(("sub-agents", delegated, ""))
        # Deliberately no pending row when nothing has settled. "A delegation is
        # running" is not on the record: `task` sub-agents are not catalog children
        # (so `sub_conversation_ids` cannot see them), and their bucket only exists
        # once the task ends. Telling a running conversation that never delegated
        # apart from one mid-delegation would take an events read, which the
        # zero-request rule forbids -- and a row invented without it would be the
        # guess this module exists to avoid. `conv subagents` reads the archive and
        # does list a live delegation, so the reader has a truthful place to look.
    rows += [
        ("created", short_time(item.created_at), ui.META_STYLE),
        ("updated", short_time(item.updated_at), ui.META_STYLE),
        ("archived", _archived_label(item), "yellow" if targets.is_archived(item) else "dim"),
        (
            "tags",
            ", ".join(f"{key}={value}" for key, value in sorted(item.tags.items())) or "-",
            "dim",
        ),
        ("ui", item.ui_url or "-", ui.ID_STYLE),
    ]
    for label, value, style in rows:
        # Styled per append: a base style on the Text would also tint the value.
        line = Text()
        line.append(f"  - {label}: ", style="dim")
        line.append(value, style="dim" if value == "-" else style)
        ui.console.print(line)


@conv.command("find")
@click.argument("text")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.option(
    "--status", "status_filter", help="Only search conversations in this execution status."
)
@click.option("--repo", "repo_filter", help="Cloud: only search conversations for this repository.")
@click.option(
    "--workspace",
    "workspace_filter",
    help="Local: only search conversations whose workspace path contains this text.",
)
@click.option("--title-contains", help="Only search conversations whose title contains this text.")
@click.option(
    "--tag",
    "tag_filters",
    multiple=True,
    metavar="KEY=VALUE",
    help="Only search conversations carrying this tag (repeatable).",
)
@click.option(
    "--has-tag",
    "has_tags",
    multiple=True,
    metavar="KEY",
    help="Only search conversations with this tag set (repeatable).",
)
@click.option(
    "--without-tag",
    "without_tags",
    multiple=True,
    metavar="KEY",
    help="Only search conversations without this tag (repeatable).",
)
@click.option(
    "--automations/--no-automations",
    "automations",
    default=None,
    help="Only search automation runs, or skip them.",
)
@click.option(
    "--archived",
    is_flag=True,
    help="Only search archived conversations (default: active and archived).",
)
@click.option(
    "--active",
    is_flag=True,
    help="Only search active (non-archived) conversations.",
)
@click.option(
    "--since",
    help="Only search conversations updated since this time (7d, 12h, 2m, mtd, ytd, ISO date).",
)
@click.option(
    "--until",
    help="Only search conversations updated before this time (7d, 12h, 2m, ISO date; "
    "mtd/ytd belong to --since).",
)
@click.option(
    "--scan",
    default=30,
    show_default=True,
    type=click.IntRange(min=0),
    help="Conversations to examine (0 = all).",
)
@click.option(
    "--limit", default=30, show_default=True, type=click.IntRange(min=1), help="Matches to show."
)
@click.option("--first", is_flag=True, help="Stop at the first matching conversation.")
@click.option(
    "--max-events",
    default=2000,
    show_default=True,
    type=click.IntRange(min=0),
    help="Cloud: events to scan per conversation.",
)
@click.pass_context
@handles_errors
def conv_find(
    ctx: click.Context,
    text: str,
    host_arg: str | None,
    status_filter: str | None,
    repo_filter: str | None,
    workspace_filter: str | None,
    title_contains: str | None,
    tag_filters: tuple[str, ...],
    has_tags: tuple[str, ...],
    without_tags: tuple[str, ...],
    automations: bool | None,
    archived: bool,
    active: bool,
    since: str | None,
    until: str | None,
    scan: int,
    limit: int,
    first: bool,
    max_events: int,
) -> None:
    """Find conversations whose messages contain TEXT.

    A local agent server matches message text itself (injected context blocks are
    ignored); the cloud API has no text filter, so messages are scanned
    client-side (bounded by --max-events). Tool calls and their output are not
    searched on either plane.
    """
    as_json = ctx.obj["json"]
    needle = text.strip()
    if not needle:
        raise UsageError("TEXT must not be empty")
    filters = conversation_filters(
        status=status_filter,
        repo=repo_filter,
        workspace=workspace_filter,
        title_contains=title_contains,
        tag_pairs=tag_filters,
        since=since,
        until=until,
        has_tags=has_tags,
        without_tags=without_tags,
        automations=automations,
        archived=archived_partition(archived, active),
    )
    resolved = load_resolved(host_arg)
    hits: list[tuple[targets.Conversation, targets.MessageMatches]] = []
    with targets.target_for(resolved.host) as target:
        check_plane_filters(target, repo=repo_filter, workspace=workspace_filter)
        kind = target.host.kind
        candidates = target.find(filters, limit=scan or None)
        total = target.count(filters) if scan else None
        if filters.active_fields() - target.SERVER_FILTERS:
            total = None
        if candidates:
            with ui.console.status(f"Searching {len(candidates)} conversations…") as spinner:
                for index, item in enumerate(candidates, 1):
                    spinner.update(f"Searching {index}/{len(candidates)}…")
                    found = target.search_messages(
                        item.id, needle, max_matches=1, max_events=max_events
                    )
                    if not found.hit:
                        continue
                    hits.append((item, found))
                    if first or len(hits) >= limit:
                        break

    # A full window is all a plane that cannot count leaves us, and stopping
    # there is still a partial search.
    partial = bool(scan) and (total > scan if total is not None else len(candidates) >= scan)

    if as_json:
        click.echo(
            jsonlib.dumps(
                {
                    "text": needle,
                    "scanned": len(candidates),
                    "total": total,
                    "truncated": partial,
                    "matches": [
                        {
                            "conversation": conversation_json(item, kind),
                            "count": found.count,
                            "truncated": found.truncated,
                            "events": found.events,
                        }
                        for item, found in hits
                    ],
                },
                indent=2,
            )
        )
        return
    if not candidates:
        ui.warn("no conversations matched the filters")
    elif not hits:
        ui.warn(f"no message matched {needle!r} in {len(candidates)} conversation(s)")
    else:
        for item, found in hits:
            plural = "" if found.count == 1 else "es"
            header = Text()
            header.append(item.id[:8], style=f"bold {ui.ID_STYLE}")
            header.append(f"  {found.count}{'+' if found.truncated else ''} match{plural}  ")
            header.append(truncate(item.title or "(untitled)", 60))
            if targets.is_archived(item):
                header.append(" (archived)", style="dim")
            header.append(f"  ({short_time(item.updated_at)})", style=ui.META_STYLE)
            ui.console.print(header)
            for event in found.events[:1]:
                snippet = _snippet(targets.event_text(event), needle)
                if snippet:
                    ui.console.print(ui.highlight(f"  {snippet}", needle, base="dim"))
        if len(hits) >= limit and not first:
            ui.note(f"stopped at --limit {limit}; raise it or narrow the filters")
    if partial:
        ui.console.print()
        if total is None:
            ui.hint(f"searched {len(candidates)} — more may match; raise --scan")
        else:
            ui.hint(
                f"searched {len(candidates)} of {total} conversations — raise --scan to {total}"
            )


def _name_set(values: tuple[str, ...]) -> set[str]:
    """`--kind` and `--tool` take repeats and comma lists.

    Tool names are free-form on purpose: the enabled tool set is per
    conversation and per profile, so any fixed list would reject tools that
    exist.
    """
    return {part.strip() for value in values for part in value.split(",") if part.strip()}


def _event_matches(event: dict, tools: set[str], source: str | None, kinds: set[str]) -> bool:
    if kinds and event.get("kind") not in kinds:
        return False
    if source and event.get("source") != source:
        return False
    if tools:
        name = event.get("tool_name")
        return bool(name) and name in tools
    return True


#: `--limit all`: no cap on matching events, spelled like `--since all`.
ALL = "all"


def _limit_value(value: str) -> int | None:
    """`--limit` as a number, or None for `all` (no cap)."""
    text = (value or "").strip().lower()
    if text == ALL:
        return None
    try:
        count = int(text)
    except ValueError:
        raise UsageError(f"--limit takes a number or `all`, got {value!r}") from None
    if count < 1:
        raise UsageError(f"--limit must be at least 1, or `all` (got {value!r})")
    return count


def _scan_budget(limit: int | None, scan: int) -> int | None:
    """Events the walk may examine, or None for no cap.

    An explicit `--scan` below the limit is raised to it: stopping sooner could
    only return fewer events than `--limit` asked to see. `0` keeps the default
    of ten times the limit, and `--limit all` has no cap at all.
    """
    if limit is None:
        return None
    return max(scan, limit) if scan else limit * 10


def _collect_events(
    target: targets.Target,
    conversation_id: str,
    *,
    limit: int | None,
    scan: int | None,
    kinds: set[str],
    source: str | None,
    tools: set[str],
    sort_order: str,
) -> tuple[list[dict], int, bool, set[str], int, bool]:
    """Page until `limit` matching events are found or `scan` events are examined.

    `--kind` and `--source` go to the server where it honours them; the match
    test is applied client-side regardless, because the cloud API silently
    ignores filters it does not know. The last two elements are the number of
    `task` delegations seen and whether the walk reached the end of the stream:
    `False` means the counts are lower bounds, because `--limit` or `--scan` cut
    the window short.

    `limit` and `scan` are already resolved (`_limit_value`, `_scan_budget`):
    None means no cap, and a walk with no cap only ever ends at the end of the
    stream, so it can never report itself truncated.
    """
    # The events API takes one kind; a list has to be filtered client-side.
    push_kind = next(iter(kinds)) if len(kinds) == 1 else None
    matches: list[dict] = []
    seen_tools: set[str] = set()
    delegations = 0
    scanned = 0
    page_id = None
    exhausted = False
    while limit is None or len(matches) < limit:
        remaining = None if scan is None else scan - scanned
        if remaining is not None and remaining <= 0:
            break
        batch, page_id = target.events_page(
            conversation_id,
            limit=100 if remaining is None else min(100, remaining),
            kind=push_kind,
            source=source,
            sort_order=sort_order,
            page_id=page_id,
        )
        if not batch:
            exhausted = True
            break
        for event in batch:
            scanned += 1
            if event.get("tool_name"):
                seen_tools.add(event["tool_name"])
            if event.get("kind") == "ActionEvent" and event.get("tool_name") == "task":
                delegations += 1
            if _event_matches(event, tools, source, kinds):
                matches.append(event)
                if limit is not None and len(matches) >= limit:
                    break
        if not page_id:
            exhausted = True
            break
    return (
        matches,
        scanned,
        limit is not None and not exhausted and len(matches) < limit,
        seen_tools,
        delegations,
        exhausted,
    )


def _print_events(events: list[dict], *, as_json: bool, skip_deltas: bool) -> None:
    for event in events:
        kind = event.get("kind") or "?"
        if skip_deltas and kind == "StreamingDeltaEvent":
            continue
        if as_json:
            click.echo(jsonlib.dumps(event))
            continue
        stamp = str(event.get("timestamp") or "")[11:19]
        source = event.get("source") or "?"
        summary = ui.escape(targets.event_summary(event))
        line = f"[dim]{ui.escape(stamp)}[/]  {ui.escape(source):<11}"
        ui.console.print(
            f"{line} {ui.escape(kind):<30} {summary}",
            markup=True,
            soft_wrap=True,
        )


def _explain_empty(
    matches: list[dict],
    *,
    kinds: set[str],
    source: str | None,
    tools: set[str],
    seen_tools: set[str],
    truncated: bool,
    scanned: int,
) -> None:
    if not matches:
        if kinds:
            ui.warn(f"no events of kind {', '.join(sorted(kinds))}")
            ui.hint("tool steps are filtered with --tool (e.g. --tool terminal)")
        elif tools:
            ui.warn(f"no events from tool {', '.join(sorted(tools))}")
            seen = ", ".join(sorted(seen_tools)) or "none"
            ui.hint(f"tools in the scanned window: {seen}")
        elif source:
            ui.warn(f"no events from source {source}")
        else:
            ui.warn("no events")
        return
    if truncated:
        ui.hint(f"examined {scanned} event(s) and stopped; raise --scan or narrow the filters")


def _subagent_pairs(
    target: targets.Target, conversation_id: str, *, start: bool
) -> tuple[list[subagents.SubAgent], list[tuple[dict, subagents.SubAgent]]]:
    """The conversation's sub-agents and the delegations that started them.

    One archive read of `<conversation_dir>/subagents`, then one walk of the
    parent's `task` actions to label them. Empty when the agent delegated nothing.
    """
    with _sandbox_for(target, conversation_id, start) as sandbox:
        directory = subagents.conversation_dir(sandbox, conversation_id)
        subs = subagents.of(sandbox, directory)
    if not subs:
        return [], []
    actions = subagents.delegations(target, conversation_id)
    return subs, subagents.pair(subs, actions)


def _blocks(
    pairs: list[tuple[dict, subagents.SubAgent]],
    conversation_id: str,
    *,
    tools: set[str],
    source: str | None,
    kinds: set[str],
) -> dict[str, render.Block]:
    """Key each sub-agent timeline by the `task` action it belongs to.

    The user's filters apply inside a block as they do everywhere else: a block with
    no matching event is left out, and a filtered block keeps the true total so the
    collapsed line still says how much the sub-agent did.
    """
    blocks: dict[str, render.Block] = {}
    for action, sub in pairs:
        action_id = str(action.get("id") or "")
        if not action_id:
            continue
        matched = [event for event in sub.events if _event_matches(event, tools, source, kinds)]
        if not matched:
            continue
        blocks[action_id] = render.Block(
            label=sub.label,
            events=matched,
            address=sub.address(conversation_id),
            total=sub.count,
        )
    return blocks


def _with_sources(
    events: list[dict],
    pairs: list[tuple[dict, subagents.SubAgent]],
    *,
    tools: set[str],
    source: str | None,
    kinds: set[str],
) -> list[dict]:
    """Parent events with each sub-agent's events after its delegation, tagged.

    Additive by design: the list shape does not change, each injected event just
    gains `_source`, so a consumer that ignores unknown keys keeps working. Child
    events go through the same match test as the parent's, so `--tool` and `--kind`
    mean the same thing here as in `--sub-agents=merge`.
    """
    by_action = {str(action.get("id")): sub for action, sub in pairs}
    out: list[dict] = []
    placed: set[str] = set()
    for event in events:
        out.append(event)
        sub = None
        if event.get("kind") == "ObservationEvent" and event.get("tool_name") == "task":
            sub = by_action.get(str(event.get("action_id")))
        elif event.get("kind") == "ActionEvent" and event.get("tool_name") == "task":
            sub = by_action.get(str(event.get("id")))
        if sub is None or sub.id in placed:
            continue
        placed.add(sub.id)
        tag = {"conversation_id": sub.id, "subagent": sub.label}
        out.extend(
            {**child, "_source": tag}
            for child in sub.events
            if _event_matches(child, tools, source, kinds)
        )
    # A filter can hide the delegation itself; the children it matched still belong
    # in the answer, so they go after the parent's events rather than nowhere.
    for _action, sub in pairs:
        if sub.id in placed:
            continue
        placed.add(sub.id)
        tag = {"conversation_id": sub.id, "subagent": sub.label}
        out.extend(
            {**child, "_source": tag}
            for child in sub.events
            if _event_matches(child, tools, source, kinds)
        )
    return out


def _print_merged(
    events: list[dict],
    pairs: list[tuple[dict, subagents.SubAgent]],
    *,
    tools: set[str],
    source: str | None,
    kinds: set[str],
) -> None:
    """Interleave parent and sub-agent events on one clock.

    The two stores disagree about what a timestamp means — the events API serves
    server-local wall clock labelled `+00:00`, the archive is UTC — so each
    sub-agent block is shifted onto the parent's clock by the gap between its
    delegation and its first event. Ordering is therefore approximate, and the
    timestamps printed for sub-agent lines are the shifted ones.
    """
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    entries: list[tuple[datetime, int, str, dict]] = []
    for event in events:
        if _event_matches(event, tools, source, kinds):
            stamp = targets.parse_timestamp(str(event.get("timestamp") or "")) or epoch
            entries.append((stamp, 0, "", event))
    unanchored = 0
    for action, sub in pairs:
        if not sub.events:
            continue
        anchor = targets.parse_timestamp(str(action.get("timestamp") or "")) if action else None
        start = targets.parse_timestamp(sub.first)
        if anchor is None or start is None:
            # No delegation to shift this block onto the parent's clock: placing it at
            # the epoch would put it before the conversation started.
            unanchored += 1
            continue
        offset = anchor - start
        for child in sub.events:
            if not _event_matches(child, tools, source, kinds):
                continue
            stamp = (targets.parse_timestamp(str(child.get("timestamp") or "")) or epoch) + offset
            entries.append((stamp, 1, sub.label, child))
    entries.sort(key=lambda entry: (entry[0], entry[1]))
    for stamp, _, label, event in entries:
        prefix = f"[{label}] " if label else ""
        kind = ui.escape(prefix + (event.get("kind") or "?"))
        line = f"[dim]{stamp.strftime('%H:%M:%S')}[/]  {kind:<30}"
        summary = ui.escape(targets.event_summary(event))
        ui.console.print(f"{line} {summary}", markup=True, soft_wrap=True)
    if any(label for _, _, label, _ in entries):
        ui.note("sub-agent lines are ordered approximately; see `oh conv logs <conv>/<sub>`")
    if unanchored:
        plural = "" if unanchored == 1 else "s"
        ui.note(
            f"{unanchored} sub-agent timeline{plural} had no parent step to anchor to and "
            "was left out; read one with `oh conv logs <conv>/<sub>`"
        )


def _log_subagent(
    target: targets.Target,
    conversation_id: str,
    selector: str,
    *,
    start: bool,
    limit: int | None,
    kinds: set[str],
    tools: set[str],
    source: str | None,
    raw: bool,
    expand: int,
    preview_lines: int,
    from_start: bool,
    as_json: bool,
) -> subagents.SubAgent | None:
    """One sub-agent's own timeline, rendered like any other conversation.

    Returns the sub-agent it read, so the caller can print that sub-agent's own
    usage under the view without reading anything again.
    """
    full_id = len(selector) >= subagents.FULL_ID_LENGTH and all(
        char in "0123456789abcdef" for char in selector.lower()
    )
    with _sandbox_for(target, conversation_id, start) as sandbox:
        directory = subagents.conversation_dir(sandbox, conversation_id)
        subs = (
            subagents.one(sandbox, directory, selector)
            if full_id
            else subagents.of(sandbox, directory)
        )
    actions = subagents.delegations(target, conversation_id)
    if full_id:
        sub = subs[0]
        subagents.name_subagents([sub], actions, fallback=False)
    else:
        # Label first: a name selector has nothing to match before this.
        subagents.name_subagents(subs, actions)
        sub = subagents.select(selector, subs)

    matched = [event for event in sub.events if _event_matches(event, tools, source, kinds)]
    if limit is None:
        ordered = matched
    else:
        ordered = matched[:limit] if from_start else matched[-limit:]
    if as_json:
        click.echo(jsonlib.dumps(ordered, indent=2))
        return None
    if not raw:
        ui.console.print(
            f"[dim]{ui.escape(sub.label)} sub-agent of {ui.escape(conversation_id[:8])}"
            f"  ·  {sub.count} events  ·  {sub.first[11:19]}–{sub.last[11:19]}[/]"
        )
    if raw:
        _print_events(ordered, as_json=as_json, skip_deltas=not kinds)
    else:
        render.render(ordered, ui.console, expand=expand > 0, preview_lines=preview_lines)
    if not ordered:
        _explain_empty(
            ordered,
            kinds=kinds,
            source=source,
            tools=tools,
            seen_tools={
                str(event.get("tool_name")) for event in sub.events if event.get("tool_name")
            },
            truncated=False,
            scanned=sub.count,
        )
    return sub


@conv.command("subagents")
@click.argument("conversation", required=True)
@click.option("--host", "host_arg", help="Host name or URL.")
@click.option(
    "--start",
    is_flag=True,
    help="Start a stopped sandbox first (cloud; blocking). A no-op where there is none.",
)
@click.pass_context
@handles_errors
def conv_subagents(
    ctx: click.Context,
    conversation: str,
    host_arg: str | None,
    start: bool,
) -> None:
    """List the sub-agents a conversation delegated to.

    A `task` sub-agent runs in its own private context, so its steps never appear
    in the parent's event stream. They are read from the conversation's own
    `subagents/` archive on the agent server — nothing is written to disk — and
    `--json` therefore carries raw tool output: treat a saved copy like the
    conversation itself.
    """
    as_json = ctx.obj["json"]
    resolved = load_resolved(host_arg)
    with targets.target_for(resolved.host) as target:
        conversation_id = target.resolve_id(conversation)
        subs, _pairs = _subagent_pairs(target, conversation_id, start=start)

    if as_json:
        click.echo(
            jsonlib.dumps(
                [
                    {
                        "address": sub.address(conversation_id),
                        "conversation_id": sub.id,
                        "subagent": sub.name,
                        "events": sub.count,
                        "started_at": sub.first,
                        "ended_at": sub.last,
                        "raw_bytes": sub.raw_bytes,
                        # Total tokens from the sub-agent's own saved state, and null
                        # when it has none: the text view prints `-` for the same
                        # case, because 0 would read as "spent nothing".
                        "tokens": sub.usage.tokens.total if sub.usage is not None else None,
                    }
                    for sub in subs
                ],
                indent=2,
            )
        )
        return
    if not subs:
        ui.warn("no sub-agents in this conversation")
        return
    # Tokens are what make two sub-agents comparable; the clock range is the first
    # thing to go on a narrow terminal, which is the convention `conv list` uses.
    show_tokens = any(sub.usage is not None for sub in subs)
    wide = ui.console.width >= 92
    # The label is the only free-form field on the row, so it is what gives way
    # when the terminal is narrow: rich wraps a Text, it never cuts one, so a long
    # agent name would push the row past the edge instead of being clipped.
    address_len = len(subs[0].address(conversation_id))
    fixed = 2 + 2 + address_len + 13 + (14 if show_tokens else 0) + (19 if wide else 0)
    label_width = max(8, min(15, ui.console.width - fixed - 2))
    spent = Tokens()
    counted = 0
    for index, sub in enumerate(subs, 1):
        header = Text()
        header.append(f"{index:>2}", style="dim")
        header.append(f"  {sub.address(conversation_id)}", style=f"bold {ui.ID_STYLE}")
        header.append(f"  {truncate(sub.label, label_width):<{label_width}}", style="")
        header.append(f"  {sub.count:>4} events", style="dim")
        if show_tokens:
            if sub.usage is None:
                header.append(f"  {'-':>8} tok", style="dim")
            else:
                spent = spent + sub.usage.tokens
                counted += 1
                header.append(f"  {abbr(sub.usage.tokens.total):>8} tok", style="")
        if wide:
            header.append(f"  {sub.first[11:19]}–{sub.last[11:19]}", style=ui.META_STYLE)
        ui.console.print(header)
    if show_tokens:
        plural = "s" if counted > 1 else ""
        detail = f"{abbr(spent.total)} tokens in {counted} sub-agent{plural}"
        missing = len(subs) - counted
        if missing:
            # The archive has no readable state for these: say so rather than let a
            # row of dashes read as "spent nothing".
            detail += f" · {missing} with no recorded usage"
        ui.hint(detail)
    ui.hint(f"oh conv logs {conversation_id[:8]}/<id> to read one")


def _by_was_given(ctx: click.Context) -> bool:
    """Whether `--by` was typed, rather than defaulted.

    `--by` has a default (`bucket`), so `group_by` is always set; the payload only
    grows a `by`/`groups` pair when the caller asked for a breakdown, which keeps
    the default `--json` shape exactly as it was.
    """
    source = ctx.get_parameter_source("group_by")
    return source is click.core.ParameterSource.COMMANDLINE


def _usage_breakdown(usage: Usage, by: str) -> list[tuple[str, str, Tokens, dict[str, float]]]:
    """The rows `--by` asks for: (key, annotation, tokens, money by currency).

    Built from `oh.usage.split`, so a row's money is the sum of its buckets' own
    ledgers — the same arithmetic `oh usage` uses, and the same figure for the
    same conversation. A row that spent nothing is dropped rather than printed at
    zero, which is the rule `oh usage` follows for its groups too.
    """
    rows: list[tuple[str, str, Tokens, dict[str, float]]] = []
    for key, (tokens, money) in split(usage, by).items():
        if not tokens.total:
            continue
        note = bucket_kind(key) if by == "bucket" else ""
        rows.append((key, "" if note == key else note, tokens, money))
    return rows


def _print_days(series, top: int | None, record_total: int) -> list[str]:
    """The day table: one row per local day, plus the pre-history baseline.

    Shares are of the snapshots' own total, so the days and the baseline row add
    up to 100% — how a reader checks the series against itself. That total is not
    always the record's: a running conversation's record can lag its last
    snapshot, and a bucket that never reached a snapshot is missing from both, so
    when they differ the gap is stated instead of hidden. A day with no activity
    has no row: the calendar is never zero-filled. Returns the notes the caller
    prints under the table.
    """
    rows = [(day.date, day.ledger, day.cost_by_currency) for day in series.days]
    if series.baseline.spent or series.baseline_cost:
        rows.append(("before first snapshot", series.baseline_ledger, series.baseline_cost))
    total_rows = len(rows)
    if top is not None:
        rows = rows[:top]
    whole = series.total or 1
    label_width = max(len(label) for label, _, _ in rows)
    head = Text()
    head.append("  by day".ljust(label_width + 2), style="dim")
    head.append(f"{'tokens':>9}   {'share':>5}   {'cost':>14}", style="dim")
    ui.console.print(head)
    for label, tokens, money in rows:
        line = Text()
        line.append(f"  {label:<{label_width}}")
        line.append(f"{abbr(tokens.total):>9}")
        line.append(f"   {tokens.total / whole * 100:>4.1f}%", style="dim")
        line.append(f"   {(money_text(money) or '-'):>14}")
        ui.console.print(line)
    notes = []
    if top is not None and total_rows > len(rows):
        notes.append(f"showing {len(rows)} of {total_rows} rows — raise --top")
    if any(day.dated for day in series.days):
        notes.append(
            "the whole conversation is placed on its updated_at day: the events carry "
            "no stats snapshots to split it by"
        )
    if series.total != record_total:
        gap = record_total - series.total
        notes.append(
            f"the snapshots cover {abbr(series.total)} tok; the record reports "
            f"{abbr(record_total)} ({abbr(abs(gap))} {'more' if gap > 0 else 'less'})"
        )
    return notes


def _budget(usage: Usage) -> tuple[str | None, str | None, float | None]:
    """`(cost-line suffix, phrase for the meter, ratio of the cap spent)`.

    One calculation feeds both lines, so the two can never print different
    percentages; the percentage rules themselves live in `usage.budget_phrase`,
    which `oh budget` reads too. A `None` ratio means the spend is not a number
    this record can give — an unpriced run, or one that mixes currencies with no
    single total — and nothing downstream may turn that into `0%`.
    """
    if not usage.max_budget:
        return None, None, None
    cap = f"${usage.max_budget:.4f}"
    spent = usage.cost
    if spent is None:
        return (
            f"budget {cap} (spend unknown)",
            f"spend unknown (cap of {cap})",
            None,
        )
    result = budget_phrase(spent, usage.max_budget)
    if result is None:  # spent is a number and the cap is set, so this cannot happen
        raise AssertionError("budget_phrase returned nothing for a numeric spend and a cap")
    phrase, ratio = result
    return f"budget {cap} ({phrase})", phrase, ratio


def _context_line(usage: Usage) -> str | None:
    """The run's last turn beside the model's window — never one called a peak.

    `context_window` on the wire is `effective_max_input_tokens`: the model's
    capacity, identical for every conversation on that model. Calling it a peak
    printed a 1.05M "peak" for a run that spent 26K.
    """
    turn = abbr(usage.per_turn_token)
    if not usage.context_window:
        return f"{turn} last turn" if usage.per_turn_token else None
    window = abbr(usage.context_window)
    if not usage.per_turn_token:
        return f"{window} window"
    full = usage.per_turn_token / usage.context_window * 100
    return f"{turn} last turn, {full:.0f}% of a {window} window"


@conv.command("usage")
@click.argument("conversation", required=True)
@click.option("--host", "host_arg", help="Host name or URL.")
@click.option(
    "--by",
    "group_by",
    type=click.Choice(["bucket", "model", "kind", "day"]),
    default="bucket",
    show_default=True,
    help="Split the tokens by usage bucket, model, kind of LLM, or local calendar day.",
)
@click.option(
    "--sort",
    "sort_by",
    type=click.Choice(["tokens", "cache", "cost"]),
    default="tokens",
    show_default=True,
    help="Order the rows by size, cache reads, or money (cost needs a priced run).",
)
@click.option("--top", type=click.IntRange(min=1), help="Show only the first N rows.")
@click.option(
    "--meter",
    is_flag=True,
    help="Draw the spend against the conversation's own budget, when it has one.",
)
@click.pass_context
@handles_errors
def conv_usage(
    ctx: click.Context,
    conversation: str,
    host_arg: str | None,
    group_by: str,
    sort_by: str,
    top: int | None,
    meter: bool,
) -> None:
    """What one conversation consumed: tokens, cache, context, and money if priced.

    `--by bucket` shows where the tokens went — the agent itself, the condenser,
    each delegated `task:<id>` sub-agent — which is the only usage signal a free
    model still moves. Cloud reports a single total and says so rather than
    showing an empty table. For every conversation on the host, `oh usage`.
    """
    as_json = ctx.obj["json"]
    resolved = load_resolved(host_arg)
    series = None
    with targets.target_for(resolved.host) as target:
        item = target.resolve_conversation(conversation)
        if group_by == "day" and item.usage:
            # `stats_events` is called without a budget here, so the walk always
            # reaches the end: this view has no truncation to report.
            events, _read, _cut = target.stats_events(item.id)
            series = day_series(events)
            if not series.days:
                # Nothing to difference (no snapshot, or only one): the whole
                # conversation lands on the day it was last active, marked as an
                # attribution rather than a split.
                series = dated_series(item.usage, item.updated_at or item.created_at)
    usage = item.usage

    if as_json:
        payload: dict = {
            "conversation_id": item.id,
            "status": item.status,
            "usage": usage.as_dict() if usage else None,
        }
        if usage and usage.buckets:
            payload["models"] = {
                model_label(name): sum(
                    tokens.total
                    for key, tokens in usage.buckets.items()
                    if model_label(usage.bucket_models.get(key) or "") == name
                )
                for name in sorted({model_label(model) for model in usage.bucket_models.values()})
            }
        if series is not None:
            payload["by"] = "day"
            payload["days"] = [
                {
                    "date": day.date,
                    "dated": day.dated,
                    "tokens": {**tokens_json(day.tokens), "total": day.total},
                    "cache_hit_rate": day.cache_hit_rate,
                    **cost_json(day.cost_by_currency),
                }
                for day in series.days
            ]
            # The first snapshot's cumulative: spend from before the retained
            # history, so the days plus this add up to the record's total.
            payload["baseline"] = (
                {
                    "tokens": {
                        **tokens_json(series.baseline),
                        "total": series.baseline_ledger.total,
                    },
                    "cache_hit_rate": hit_rate(series.baseline_ledger),
                    **cost_json(series.baseline_cost),
                }
                if series.baseline.spent or series.baseline_cost
                else None
            )
        elif _by_was_given(ctx):
            # The same rows the human view prints, in the shape `oh usage --json`
            # uses for its groups (`conversations` is window-scoped, so it has no
            # meaning here). Only when `--by` was typed: it has a default, and
            # growing every payload would change the shape for callers that never
            # asked for a breakdown. `models` above stays as it was — turning its
            # values from a count into an object would break scripts.
            payload["by"] = group_by
            payload["groups"] = (
                [
                    {
                        "key": key,
                        "label": key,
                        "tokens": tokens_json(tokens),
                        "cache_hit_rate": hit_rate(tokens),
                        **cost_json(money),
                    }
                    for key, _note, tokens, money in _usage_breakdown(usage, group_by)
                ]
                if usage
                else []
            )
        click.echo(jsonlib.dumps(payload, indent=2))
        return

    if not usage:
        ui.warn("no usage recorded for this conversation")
        return

    if sort_by == "cost" and not usage.priced:
        raise UsageError("--sort cost needs a priced conversation; try --sort tokens")

    title = ui.escape(item.title or "(untitled)")
    ui.console.print(f"[{ui.ID_STYLE}]{item.id}[/]  [bold]{title}[/]")
    status = item.display_status() or "-"
    subtitle = Text(f"{status}", style=ui.status_style(status))
    if item.model:
        subtitle.append(f" · {ui.escape(item.model)}", style=ui.META_STYLE)
    ui.console.print(subtitle)

    tokens = usage.tokens
    rate = usage.cache_hit_rate
    lines = [
        ("tokens", f"{abbr(tokens.input_tokens)} in · {abbr(tokens.completion)} out"),
        (
            "cache",
            f"{abbr(tokens.cache_read)} read · {abbr(tokens.cache_write)} write"
            + (f" · {rate * 100:.0f}% hit" if rate is not None else ""),
        ),
    ]
    context = _context_line(usage)
    if context is not None:
        lines.append(("context", context))
    money = usage.money()
    note, phrase, ratio = _budget(usage)
    if money is None:
        cost = "unpriced (free model, or no published price)"
    else:
        cost = money
    if note is not None:
        cost += f"        {note}"
    lines.append(("cost", cost))

    ui.console.print()
    for label, value in lines:
        line = Text()
        line.append(f"  {label:<9}", style="dim")
        line.append(value, style="")
        ui.console.print(line)

    if meter and note is None:
        ui.warn("--meter needs a budget on this conversation; none is recorded")
    elif meter:
        ui.console.print()
        bar = Text("  budget   ", style="dim")
        if ratio is None:
            # No fraction to draw, and a bar of empty blocks would read as 0% used.
            # The cap is the only fact here, so it is the only thing printed.
            bar.append(phrase or "", style="")
            ui.console.print(bar)
        else:
            spent = usage.cost or 0.0
            filled = int(round(min(1.0, ratio) * 18))
            bar.append("▇" * filled)
            bar.append("░" * (18 - filled), style="dim")
            # The same phrase the cost line carries, so the two cannot disagree.
            bar.append(f"  ${spent:.4f} / ${usage.max_budget:.4f}   {phrase}")
            ui.console.print(bar)

    if group_by == "day":
        ui.console.print()
        if series is None or (not series.days and not series.baseline.spent):
            ui.console.print(
                "[dim]  by day unavailable (no usage snapshots and no date to place it on)[/]"
            )
            return
        ui.notes(_print_days(series, top, usage.tokens.total))
        if usage.money() is not None:
            ui.console.print()
            ui.hint(MONEY_DISCLAIMER)
        return

    rows = _usage_breakdown(usage, group_by)
    ui.console.print()
    if not rows:
        unavailable = breakdown_unavailable(resolved.host.kind)
        ui.console.print(f"[dim]  by {group_by} unavailable ({unavailable})[/]")
        return
    if sort_by == "cache":
        rows.sort(key=lambda row: row[2].cache_read, reverse=True)
    elif sort_by == "cost":
        rows.sort(key=lambda row: amount_of(row[3]) or 0.0, reverse=True)
    else:
        rows.sort(key=lambda row: row[2].total, reverse=True)
    total_rows = len(rows)
    if top is not None:
        rows = rows[:top]
    # The key is what gets shortened; the parenthetical is the part that explains
    # the row, so a long `profile:<name>` must not cost it.
    label_width = min(
        40, max(len(key) + len(f" ({note})" if note else "") for key, note, _, _ in rows)
    )
    head = Text()
    head.append(f"  by {group_by}".ljust(label_width + 2), style="dim")
    head.append(f"{'tokens':>9}   {'share':>5}   {'cost':>14}", style="dim")
    ui.console.print(head)
    for key, note, row_tokens, row_money in rows:
        share = row_tokens.total / tokens.total if tokens.total else 0.0
        tail = f" ({note})" if note else ""
        key_width = max(8, label_width - len(tail))
        label = f"{truncate(key, key_width):<{key_width}}{tail}"
        line = Text()
        line.append(f"  {label:<{label_width}}")
        line.append(f"{abbr(row_tokens.total):>9}")
        line.append(f"   {share * 100:>4.1f}%", style="dim")
        line.append(f"   {(money_text(row_money) or '-'):>14}")
        ui.console.print(line)
    if top is not None and total_rows > len(rows):
        ui.notes([f"showing {len(rows)} of {total_rows} rows — raise --top"])
    if usage.money() is not None:
        ui.console.print()
        ui.hint(MONEY_DISCLAIMER)


@conv.command("logs")
@click.argument("conversation", required=True)
@click.option("--host", "host_arg", help="Host name or URL.")
@click.option(
    "--limit",
    default="50",
    show_default=True,
    metavar="N|all",
    help="Matching events to show: N, or `all` for no cap (it reads the whole stream).",
)
@click.option(
    "--scan",
    default=0,
    show_default=True,
    type=click.IntRange(min=0),
    help="Events to examine before stopping (0 = 10x --limit; never below --limit).",
)
@click.option(
    "--kind",
    "kind_filters",
    multiple=True,
    help="Only events of this kind: ActionEvent, ObservationEvent… (repeatable).",
)
@click.option(
    "--tool",
    "tool_filters",
    multiple=True,
    help="Only steps from this tool: terminal, file_editor… (repeatable).",
)
@click.option(
    "--source",
    "source_filter",
    help="Only events from this source: user, agent, environment.",
)
@click.option("--raw", is_flag=True, help="One line per event, timestamps and all.")
@click.option(
    "-x",
    "--expand",
    count=True,
    help="Expand each step and show its output (-xx for all of it).",
)
@click.option("--from-start", is_flag=True, help="Start at the oldest events instead of the tail.")
@click.option(
    "-f",
    "--follow",
    is_flag=True,
    help="Keep printing new events in the same view (full output unless -x).",
)
@click.option(
    "--sub-agents",
    "sub_agents",
    is_flag=False,
    flag_value="blocks",
    default=None,
    type=click.Choice(["blocks", "merge"]),
    help=(
        "Fold each task sub-agent into the view: one collapsed line per delegation, "
        "or 'merge' to interleave their steps. Read from the conversation's "
        "subagents/ archive, in memory; the output (and --json) carries raw tool "
        "output, so treat a saved copy like the conversation itself."
    ),
)
@click.option(
    "--start",
    is_flag=True,
    help="Start a stopped sandbox first (cloud; blocking). A no-op where there is none.",
)
@click.pass_context
@handles_errors
def conv_logs(
    ctx: click.Context,
    conversation: str,
    host_arg: str | None,
    limit: int,
    scan: int,
    kind_filters: tuple[str, ...],
    tool_filters: tuple[str, ...],
    source_filter: str | None,
    raw: bool,
    expand: int,
    from_start: bool,
    follow: bool,
    sub_agents: str | None,
    start: bool,
) -> None:
    """Show a conversation: messages as chat, tool steps collapsed.

    Filters compose with the view: `--kind` and `--source` are pushed down where
    the plane supports them, `--tool` matches client-side because the events API
    cannot filter by tool. `-x` opens each step with a preview of its output,
    `-xx` with all of it; `--json` prints the events themselves. `-f` keeps the
    view and prints new steps as they arrive, at `-xx` unless `-x` says
    otherwise.

    The window is the newest `--limit` matches. `--limit all` reads the whole
    stream (one request per 100 events, so it costs what the conversation is
    long), and `--scan` — events examined — is never smaller than `--limit`.

    `CONVERSATION/<sub-agent>` reads one sub-agent's own timeline instead — the
    ids come from `oh conv subagents`.
    """
    as_json = ctx.obj["json"]
    tools = _name_set(tool_filters)
    kinds = _name_set(kind_filters)
    limit = _limit_value(limit)
    if limit is None and scan:
        # `all` is a promise of the whole stream; a scan cap is the one thing that
        # could quietly break it, so refuse the pair rather than pick a winner.
        raise UsageError("--limit all reads the whole stream; drop --scan, which caps the walk")
    budget = _scan_budget(limit, scan)
    conversation_part, selector = subagents.split_address(conversation)
    if selector and follow:
        raise UsageError("a sub-agent timeline has no live stream; drop -f")
    if selector and sub_agents:
        raise UsageError("--sub-agents folds sub-agents into a parent view; drop it to read one")
    if follow and sub_agents:
        raise UsageError("-f watches live events; sub-agents are read as a snapshot")
    if raw and sub_agents == "merge":
        raise UsageError(
            "--raw already prints one line per event; drop it to interleave the "
            "sub-agent steps, or drop =merge to keep the raw list"
        )
    if follow and not expand:
        # Following is for watching work happen; a 6-line preview hides it.
        expand = 2
    preview_lines = 0 if expand > 1 else 6

    order = "TIMESTAMP" if from_start else "TIMESTAMP_DESC"
    resolved = load_resolved(host_arg)
    wants_footer = _wants_footer(as_json=as_json, follow=follow)
    with targets.target_for(resolved.host) as target:
        if selector:
            conversation_id = target.resolve_id(conversation_part)
            sub = _log_subagent(
                target,
                conversation_id,
                selector,
                start=start,
                limit=limit,
                kinds=kinds,
                tools=tools,
                source=source_filter,
                raw=raw,
                expand=expand,
                preview_lines=preview_lines,
                from_start=from_start,
                as_json=as_json,
            )
            # The archive already carried this sub-agent's own state, so its
            # footer costs nothing either.
            if wants_footer and sub is not None:
                _print_footer(_usage_footer(sub.usage))
            return
        if wants_footer:
            # The footer must never cost the view. Read the record for it, but a
            # record read that fails (403, 404, 429, 5xx) drops the footer and lets
            # the log print: `conv logs` only ever needed events, so it must not
            # start failing on a read it added for a one-line summary.
            try:
                found = target.resolve_conversation(conversation_part)
            except InvalidArgument:
                raise  # a bad or ambiguous id is the user's, not the footer's
            except TargetError as exc:
                # Hold the reason; it is printed where the footer would have gone,
                # after the events, so it cannot read as "the run failed".
                missing = f"no usage footer: the conversation record could not be read ({exc})"
                conversation_id = target.resolve_id(conversation_part)
                footer = None
            else:
                missing = None
                conversation_id = found.id
                footer = _usage_footer(found.usage)
        else:
            conversation_id = target.resolve_id(conversation_part)
            footer = None
            missing = None
        pairs: list[tuple[dict, subagents.SubAgent]] = []
        if sub_agents:
            _subs, pairs = _subagent_pairs(target, conversation_id, start=start)
            if not pairs:
                ui.warn("no sub-agents in this conversation")
        matches, scanned, truncated, seen_tools, delegations, complete = _collect_events(
            target,
            conversation_id,
            limit=limit,
            scan=budget,
            kinds=kinds,
            source=source_filter,
            tools=tools,
            sort_order=order,
        )

    ordered = matches if from_start else list(reversed(matches))

    if pairs and (as_json or raw):
        injected = _with_sources(ordered, pairs, tools=tools, source=source_filter, kinds=kinds)
        if as_json:
            click.echo(jsonlib.dumps(injected, indent=2))
        else:
            _print_events(injected, as_json=False, skip_deltas=not kinds)
            _print_footer(footer, missing=missing)
        return
    if as_json:
        click.echo(jsonlib.dumps(matches, indent=2))
        return

    if pairs and sub_agents == "merge":
        _print_merged(ordered, pairs, tools=tools, source=source_filter, kinds=kinds)
        _print_footer(footer, missing=missing)
        return

    if raw:
        _print_events(ordered, as_json=as_json, skip_deltas=not kinds)
    else:
        render.render(
            ordered,
            ui.console,
            expand=expand > 0,
            preview_lines=preview_lines,
            blocks=(
                _blocks(pairs, conversation_id, tools=tools, source=source_filter, kinds=kinds)
                if pairs
                else None
            ),
        )

    if not as_json:
        _explain_empty(
            matches,
            kinds=kinds,
            source=source_filter,
            tools=tools,
            seen_tools=seen_tools,
            truncated=truncated,
            scanned=scanned,
        )
        if delegations and not sub_agents:
            # A cut window (--limit/--scan) only saw part of the stream, so the count
            # is a lower bound and says so.
            count = f"{delegations}{'' if complete else '+'}"
            ui.hint(f"{count} sub-agent delegation(s) — oh conv subagents {conversation_id[:8]}")
        # Last, so it reads as a footer: the numbers the whole view added up to.
        _print_footer(footer, missing=missing)

    if not follow:
        return
    seen = {event.get("id") for event in matches}
    # A poll returns the newest page, which with a small --limit still holds
    # older events never displayed; only what follows the newest shown is news.
    newest = max((event.get("timestamp") or "" for event in matches), default="")
    push_kind = next(iter(kinds)) if len(kinds) == 1 else None
    stream = None if raw or as_json else render.StreamRenderer(ui.console, preview_lines)
    with targets.target_for(resolved.host) as follower:
        try:
            while True:
                time.sleep(2)
                batch, _next = follower.events_page(
                    conversation_id,
                    limit=100,
                    kind=push_kind,
                    source=source_filter,
                    sort_order=order,
                )
                fresh = [
                    event
                    for event in (batch if from_start else reversed(batch))
                    if event.get("id") not in seen
                    and (event.get("timestamp") or "") >= newest
                    and _event_matches(event, tools, source_filter, kinds)
                ]
                seen.update(event.get("id") for event in fresh)
                if stream is not None:
                    stream.feed(fresh)
                else:
                    _print_events(fresh, as_json=as_json, skip_deltas=not kinds)
        except KeyboardInterrupt:
            pass

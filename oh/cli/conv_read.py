"""Command line interface for `oh`."""

from __future__ import annotations

import json as jsonlib
import time
from datetime import datetime, timezone

import click
from rich.text import Text

from .. import render, subagents, targets, ui
from .common import (
    UsageError,
    check_plane_filters,
    conversation_filters,
    conversation_json,
    handles_errors,
    load_resolved,
    short_time,
    short_workspace,
    truncate,
)
from .conv import _archived_label, _archived_partition, _snippet, conv
from .workspace import _sandbox_for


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
@click.option("--since", help="Only conversations updated since this time (7d, 12h, ISO date).")
@click.option("--until", help="Only conversations updated before this time.")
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
    help="Print ids only, one per line, for shell loops (no jq needed).",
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
    # All three tree flags need sub-conversations in the result set: the cloud
    # app server omits them by default, and `--roots`/`--parent` would then
    # filter a set that can never contain a child.
    wants_children = bool(tree or roots or parent_filter)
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
        archived=_archived_partition(archived, active),
        children=False if roots else None,
        with_children=True if wants_children else None,
    )
    resolved = load_resolved(host_arg)
    with targets.target_for(resolved.host) as target:
        check_plane_filters(target, repo=repo_filter, workspace=workspace_filter)
        if parent_filter:
            filters.parent_id = target.resolve_id(parent_filter)
        items = target.find(filters, limit=limit)
        total = target.count(filters)
        has_repos = target.HAS_REPOS
        kind = target.host.kind
        if filters.active_fields() - target.SERVER_FILTERS:
            # The plane counts before the client-side filters run, so the number
            # would overstate what this command can actually reach.
            total = None
        if filters.with_children and not target.COUNTS_SUB_CONVERSATIONS:
            # `/count` cannot see sub-conversations on this plane, so its number
            # covers a smaller set than the search does.
            total = None

    truncated = total is not None and total > limit
    # One row per line either way; `--tree` only decides whether children are
    # indented under their parent or listed flat in the same order.
    tree_rows = (
        targets.nest_conversations(items)
        if tree
        else [targets.TreeRow(item, "", 0) for item in items]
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
        title = truncate(item.title or "(untitled)", max(8, title_budget - len(suffix)))
        if archived and not show_status:
            title += " (archived)"
        if suffix:
            title_cell: ui.Cell = Text(title, style="dim" if archived else "")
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
    # A parent's count is what this window holds, not what the conversation has:
    # `--limit` (or a filter) can keep some of its children out of the result.
    # The local plane reports every child id on the row, so the shortfall can be
    # stated exactly; a cloud search row always carries an empty
    # `sub_conversation_ids`, so there the window hints above are all we know.
    rendered = {row.conversation.id: row.child_count for row in tree_rows}
    outside = sum(max(0, len(item.child_ids) - rendered.get(item.id, 0)) for item in items)
    hinted = truncated or (total is None and len(items) >= limit)
    if truncated:
        ui.console.print()
        ui.hint(f"showing {len(items)} of {total} total — raise --limit to {total} to reach them")
    elif total is None and len(items) >= limit:
        ui.console.print()
        ui.hint(f"showing {len(items)} — more may match; raise --limit to scan further")
    if outside:
        if not hinted:
            ui.console.print()
        ui.hint(
            f"{outside} sub-conversation{'s' if outside > 1 else ''} of these parents "
            f"{'are' if outside > 1 else 'is'} outside this window"
        )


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
    "--since", help="Only search conversations updated since this time (7d, 12h, ISO date)."
)
@click.option("--until", help="Only search conversations updated before this time.")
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
        archived=_archived_partition(archived, active),
        # A search has to reach every conversation the plane can name, and the
        # cloud app server leaves sub-conversations out of a search by default.
        with_children=True,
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
        if filters.with_children and not target.COUNTS_SUB_CONVERSATIONS:
            # `/count` cannot see sub-conversations here, so the number would
            # cover a smaller set than the scan just walked.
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
    # there is still a partial search: the cloud cannot count sub-conversations,
    # so `total` is None exactly where children are in scope.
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


def _collect_events(
    target: targets.Target,
    conversation_id: str,
    *,
    limit: int,
    scan: int,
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
    """
    # The events API takes one kind; a list has to be filtered client-side.
    push_kind = next(iter(kinds)) if len(kinds) == 1 else None
    budget = scan or limit * 10
    matches: list[dict] = []
    seen_tools: set[str] = set()
    delegations = 0
    scanned = 0
    page_id = None
    exhausted = False
    while len(matches) < limit:
        remaining = budget - scanned
        if remaining <= 0:
            break
        batch, page_id = target.events_page(
            conversation_id,
            limit=min(100, remaining),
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
                if len(matches) >= limit:
                    break
        if not page_id:
            exhausted = True
            break
    return (
        matches,
        scanned,
        not exhausted and len(matches) < limit,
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
    limit: int,
    kinds: set[str],
    tools: set[str],
    source: str | None,
    raw: bool,
    expand: int,
    preview_lines: int,
    from_start: bool,
    as_json: bool,
) -> None:
    """One sub-agent's own timeline, rendered like any other conversation."""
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
    ordered = matched[:limit] if from_start else matched[-limit:]
    if as_json:
        click.echo(jsonlib.dumps(ordered, indent=2))
        return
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
    for index, sub in enumerate(subs, 1):
        header = Text()
        header.append(f"{index:>2}", style="dim")
        header.append(f"  {sub.address(conversation_id)}", style=f"bold {ui.ID_STYLE}")
        header.append(f"  {sub.label:<15}", style="")
        header.append(f"  {sub.count:>4} events", style="dim")
        header.append(f"  {sub.first[11:19]}–{sub.last[11:19]}", style=ui.META_STYLE)
        ui.console.print(header)
    ui.hint(f"oh conv logs {conversation_id[:8]}/<id> to read one")


@conv.command("logs")
@click.argument("conversation", required=True)
@click.option("--host", "host_arg", help="Host name or URL.")
@click.option(
    "--limit",
    default=50,
    show_default=True,
    type=click.IntRange(min=1),
    help="Matching events to show.",
)
@click.option(
    "--scan",
    default=0,
    show_default=True,
    type=click.IntRange(min=0),
    help="Events to examine before stopping (0 = 10x --limit).",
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

    `CONVERSATION/<sub-agent>` reads one sub-agent's own timeline instead — the
    ids come from `oh conv subagents`.
    """
    as_json = ctx.obj["json"]
    tools = _name_set(tool_filters)
    kinds = _name_set(kind_filters)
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
    with targets.target_for(resolved.host) as target:
        conversation_id = target.resolve_id(conversation_part)
        if selector:
            _log_subagent(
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
            return
        pairs: list[tuple[dict, subagents.SubAgent]] = []
        if sub_agents:
            _subs, pairs = _subagent_pairs(target, conversation_id, start=start)
            if not pairs:
                ui.warn("no sub-agents in this conversation")
        matches, scanned, truncated, seen_tools, delegations, complete = _collect_events(
            target,
            conversation_id,
            limit=limit,
            scan=scan,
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
        return
    if as_json:
        click.echo(jsonlib.dumps(matches, indent=2))
        return

    if pairs and sub_agents == "merge":
        _print_merged(ordered, pairs, tools=tools, source=source_filter, kinds=kinds)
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

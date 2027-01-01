"""`oh usage`: what a window of conversations consumed, on either plane.

Every number comes from the records `conv list` already fetches, so the command
costs one page walk and no per-conversation request. The rules it inherits from
`oh/usage.py` are the point of it: tokens are the resolved input total (a cached
read is not counted twice), money is printed only when a record reports it, and a
cut-short window says so instead of passing for a total.
"""

from __future__ import annotations

import json as jsonlib
from dataclasses import dataclass, field

import click

from .. import targets, ui
from ..days import dated_series, day_series
from ..usage import (
    MONEY_DISCLAIMER,
    Total,
    abbr,
    attributable,
    breakdown_unavailable,
    cost_json,
    tokens_json,
)
from .common import (
    UsageError,
    archived_partition,
    conversation_filters,
    handles_errors,
    kind_label,
    load_resolved,
    main,
    short_time,
    truncate,
)

#: How many kinds the summary lists before it stops counting them.
_KINDS_SHOWN = 4

#: The window `oh usage` uses when no `--since`/`--until` is given: the Agent
#: Canvas and Enterprise budget views open on seven days, and it bounds the event
#: scan `--by day` introduces.
DEFAULT_SINCE = "7d"


def _scope_line(
    target: targets.Target,
    total: Total,
    archived: bool | None,
    window: str,
    include_deleted: bool = False,
) -> str:
    """`local · 15 conversations · last 7d`, naming the partition only when a flag asked."""
    count = total.conversations + total.without_usage
    if archived is True:
        noun = "archived conversation" if count == 1 else "archived conversations"
    elif archived is False:
        noun = "active conversation" if count == 1 else "active conversations"
    else:
        noun = "conversation" if count == 1 else "conversations"
    # Say so in the line that carries the count: a total that silently includes
    # conversations the user deleted is a different number from the one `conv list`
    # shows, and the difference has to be visible where the number is.
    suffix = " (including deleted)" if include_deleted else ""
    return f"{kind_label(target.host.kind)} · {count} {noun}{suffix} · {window}"


def _window_label(filters: targets.Filters, *, defaulted: bool) -> str:
    """The effective window in words, so a default cannot pass for everything.

    `last 7d` when the default supplied it, `since <when>` when the reader asked,
    and `all time` when they asked for no lower bound.
    """
    if filters.since is None:
        return "all time"
    if defaulted:
        return f"last {DEFAULT_SINCE}"
    return f"since {short_time(filters.since.isoformat())}"


def _cost_line(total: Total) -> str:
    """`$0.1243 USD (7 of 15 priced; 8 report no price)`, or why there is no money.

    Never a currency symbol for an unpriced window: a free model and an
    unpublished price look the same on the record, so the only honest figure is
    the count of records that did report one.
    """
    counted = total.conversations
    if not counted:
        return "nothing to price"
    money = total.money()
    if money is not None:
        return f"{money} ({total.priced} of {counted} priced; {total.unpriced} report no price)"
    if total.priced:
        # Mixed currencies: there is no single amount to print even though some
        # records are priced, so say which part is which.
        return f"mixed currencies ({total.priced} of {counted} priced)"
    return f"unpriced — no price reported for any of the {counted}"


def _kinds_line(groups: dict[str, Total]) -> str | None:
    """`agent 199.1M · condenser 292K`, the four biggest kinds that spent anything."""
    spent = [(key, group.tokens.total) for key, group in groups.items() if group.tokens.total]
    if not spent:
        return None
    parts = [f"{key} {abbr(size)}" for key, size in spent[:_KINDS_SHOWN]]
    if len(spent) > _KINDS_SHOWN:
        parts.append(f"+{len(spent) - _KINDS_SHOWN} more")
    return " · ".join(parts)


def _summary_lines(
    target: targets.Target,
    total: Total,
    kinds: dict[str, Total],
    archived: bool | None,
    window: str,
    include_deleted: bool = False,
) -> list[str]:
    tokens = total.tokens
    cache = total.cache_hit_rate
    lines = [
        _scope_line(target, total, archived, window, include_deleted),
        f"  {'tokens':<9}  {abbr(tokens.input_tokens)} in · {abbr(tokens.completion)} out"
        + (f" · {cache * 100:.0f}% cache hit" if cache is not None else ""),
        f"  {'cost':<9}  {_cost_line(total)}",
    ]
    if total.unpriced_tokens:
        lines.append(
            f"  {'unpriced':<9}  {abbr(total.unpriced_tokens)} tok across "
            f"{total.unpriced} conversation{'' if total.unpriced == 1 else 's'}"
        )
    kinds_line = _kinds_line(kinds)
    if kinds_line is not None:
        lines.append(f"  {'kinds':<9}  {kinds_line}")
    lines.append("  hint: --by model, --by kind, --by conversation to see where it went")
    return lines


@dataclass
class Folded:
    """A grouped window: rows and the human label each key prints as."""

    groups: dict[str, Total] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)


def _fold(records: list[targets.Conversation], by: str) -> Folded:
    """Fold the window into one `Total` per row, biggest first.

    Each row's money is the sum of its members' own ledgers: a bucket carries its
    session's `accumulated_cost`, so a model's or a kind's spend is the sum of the
    buckets behind it (`attributable`). Model rows are keyed by the `model_name`
    the record carries, verbatim — including the SDK placeholder `default`, which
    is missing data rather than a model, and is shown as recorded.
    """
    folded = Folded()
    for item in records:
        usage = item.usage
        if by == "conversation":
            parts = {item.id: (usage.tokens, dict(usage.cost_by_currency))} if usage else {}
            if usage:
                folded.labels[item.id] = item.title or item.id
        else:
            parts = attributable(usage, by, item.model)
        for key, (tokens, money) in parts.items():
            folded.groups[key] = folded.groups.get(key, Total()).part(tokens, money)
    spent = {key: group for key, group in folded.groups.items() if group.tokens.total}
    folded.groups = dict(sorted(spent.items(), key=lambda row: row[1].tokens.total, reverse=True))
    return folded


def _cost_cell(group: Total) -> ui.Cell:
    """A row's money, or `-` when none of its buckets reported a price.

    Never a zero: a free model and an unpublished price look the same on the
    record, so a row that reported nothing says nothing.
    """
    return ui.cell(group.money() or "-", "")


def _table(
    by: str,
    folded: Folded,
    records: list[targets.Conversation],
    wide: bool,
) -> None:
    width = ui.console.width
    groups = folded.groups
    if by == "conversation":
        by_id = {item.id: item for item in records}
        cols = [ui.Col("ID", width=8), ui.Col("TITLE")]
        if wide or width >= 92:
            cols.append(ui.Col("MODEL", width=24))
        cols += [
            ui.Col("TOKENS", width=8, justify="right"),
            ui.Col("COST", width=14, justify="right"),
        ]
        if wide:
            cols.append(ui.Col("UPDATED", width=16))
        budget = ui.budget(cols)
        rows = []
        for key, group in groups.items():
            item = by_id.get(key)
            title = truncate(item.title if item else key, max(8, budget))
            model = truncate((item.model if item else None) or "-", 24)
            values: dict[str, ui.Cell] = {
                "ID": (key[:8], ui.ID_STYLE),
                "TITLE": title,
                "MODEL": ui.cell(model, ui.ID_STYLE),
                "TOKENS": (abbr(group.tokens.total), ""),
                "COST": _cost_cell(group),
                "UPDATED": (short_time(item.updated_at) if item else "-", ui.META_STYLE),
            }
            rows.append([values[col.header] for col in cols])
        ui.table(cols, rows)
        return

    head = "MODEL" if by == "model" else "KIND"
    cols = [
        ui.Col(head),
        ui.Col("CONV", width=5, justify="right"),
        ui.Col("TOKENS", width=9, justify="right"),
    ]
    if wide or width >= 100:
        cols.append(ui.Col("CACHE", width=6, justify="right"))
    cols.append(ui.Col("COST", width=14, justify="right"))
    if wide:
        cols.append(ui.Col("SHARE", width=6, justify="right"))
    name_width = ui.budget(cols)
    total_tokens = sum(group.tokens.total for group in groups.values()) or 1
    rows = []
    for key, group in groups.items():
        cache = group.cache_hit_rate
        values = {
            head: truncate(folded.labels.get(key, key) or "-", name_width),
            "CONV": (str(group.conversations), ui.META_STYLE),
            "TOKENS": (abbr(group.tokens.total), ""),
            "CACHE": (f"{cache * 100:.0f}%" if cache is not None else "-", ui.META_STYLE),
            "COST": _cost_cell(group),
            "SHARE": (f"{group.tokens.total / total_tokens * 100:.0f}%", ui.META_STYLE),
        }
        rows.append([values[col.header] for col in cols])
    ui.table(cols, rows)


@dataclass
class DayFold:
    """A window folded by local day, plus what could not be put on a day."""

    groups: dict[str, Total] = field(default_factory=dict)
    #: Spend from before each conversation's retained history.
    baseline: Total = field(default_factory=Total)
    #: Conversations the event budget never reached.
    not_split: Total = field(default_factory=Total)
    #: Day rows outside `--since`/`--until`, kept out of the table and said aloud.
    #: `conversations` on this one counts rows, not conversations.
    outside: Total = field(default_factory=Total)
    outside_days: int = 0
    reasons: list[str] = field(default_factory=list)
    #: Days holding at least one whole-conversation (dated) attribution.
    dated_days: set[str] = field(default_factory=set)
    #: How many conversations were dated rather than split.
    dated: int = 0
    scanned: int = 0
    total_events: int = 0
    truncated: bool = False


def _fold_days(
    target: targets.Target,
    records: list[targets.Conversation],
    budget: int,
    *,
    since: str | None = None,
    until: str | None = None,
) -> DayFold:
    """Fold the window into one row per local day, walking each conversation's snapshots.

    Every conversation is walked, whatever its record looks like: the cloud plane's
    records carry one flat total, but its *events* still hold the per-bucket
    snapshots, so a cloud conversation usually splits like a local one. When a
    conversation has nothing to difference — no snapshots, or only one — its whole
    total is dated by `updated_at` and marked, rather than left out. Only a
    conversation the event budget never reached is `not_split`.

    `--by day` is the one view where the window is read as a *date* filter, so day
    rows outside `[since, until]` (local dates) are held in `outside` rather than
    printed: the window selects the conversations, and a conversation can carry
    days from before it. The baseline row is not a date and is never clipped.
    """
    folded = DayFold()
    remaining = budget
    for item in records:
        usage = item.usage
        if usage is None:
            continue
        # Count before deciding, so the "N of M" covers every conversation in the
        # window, not only the ones the budget reached.
        folded.total_events += target.count_events(item.id, kind="ConversationStateUpdateEvent")
        if remaining <= 0:
            folded.not_split = folded.not_split.record(usage)
            if "budget" not in folded.reasons:
                folded.reasons.append("budget")
            continue
        events, read, cut = target.stats_events(item.id, max_events=remaining)
        remaining -= read
        folded.scanned += read
        folded.truncated = folded.truncated or cut
        series = day_series(events)
        if not series.days:
            series = dated_series(usage, item.updated_at or item.created_at)
            if series.days:
                folded.dated += 1
                folded.dated_days.add(series.days[0].date)
        if not series.days:
            folded.not_split = folded.not_split.record(usage)
            if "no_date" not in folded.reasons:
                folded.reasons.append("no_date")
            continue
        for day in series.days:
            if (since and day.date < since) or (until and day.date > until):
                folded.outside = folded.outside.part(day.ledger, day.cost_by_currency)
                folded.outside_days += 1
                continue
            folded.groups[day.date] = folded.groups.get(day.date, Total()).part(
                day.ledger, day.cost_by_currency
            )
        if series.baseline.spent or series.baseline_cost:
            folded.baseline = folded.baseline.part(series.baseline_ledger, series.baseline_cost)
    folded.groups = dict(sorted(folded.groups.items(), reverse=True))
    return folded


def _table_days(folded: DayFold) -> None:
    """Day, conversations, tokens, share, cost — plus the pre-history baseline."""
    rows = [(date, group) for date, group in folded.groups.items()]
    if folded.baseline.tokens.spent or folded.baseline.cost_by_currency:
        rows.append(("before first snapshot", folded.baseline))
    if not rows:
        ui.console.print("[dim]  no conversation in this window could be split into days[/]")
        return
    whole = sum(group.tokens.total for _label, group in rows) or 1
    label_width = max(len(label) for label, _ in rows)
    cols = [
        ui.Col("DAY", width=label_width),
        ui.Col("CONV", width=5, justify="right"),
        ui.Col("TOKENS", width=9, justify="right"),
        ui.Col("SHARE", width=6, justify="right"),
        ui.Col("COST", width=14, justify="right"),
    ]
    rendered = []
    for label, group in rows:
        shown = f"{label}*" if label in folded.dated_days else label
        rendered.append(
            [
                shown,
                (str(group.conversations), ui.META_STYLE),
                (abbr(group.tokens.total), ""),
                (f"{group.tokens.total / whole * 100:.1f}%", ui.META_STYLE),
                ui.cell(group.money() or "-", ""),
            ]
        )
    ui.table(cols, rendered)


def _day_notes(folded: DayFold, window_total: int) -> list[str]:
    """What the table could not cover, in the truncation convention's terms."""
    notes = []
    if folded.truncated:
        notes.append(
            f"showing {folded.scanned} of {folded.total_events} state events — "
            "raise --scan-events for older days; their spend is in the baseline row"
        )
    if folded.dated:
        notes.append(
            f"* {folded.dated} conversation{'' if folded.dated == 1 else 's'} placed whole on "
            "their updated_at day — nothing to difference in the snapshots"
        )
    if folded.not_split.conversations:
        why = " and ".join(
            {"no_date": "no usable date"}.get(reason, "over the event budget")
            for reason in folded.reasons
        )
        money = folded.not_split.money() or "unpriced"
        notes.append(
            f"{folded.not_split.conversations} conversation"
            f"{'' if folded.not_split.conversations == 1 else 's'} not read at all "
            f"({why}): {abbr(folded.not_split.tokens.total)} tok · {money}"
        )
    covered = sum(group.tokens.total for group in folded.groups.values())
    covered += folded.outside.tokens.total + folded.baseline.tokens.total
    if folded.outside_days:
        money = folded.outside.money() or "unpriced"
        notes.append(
            f"{folded.outside_days} day row"
            f"{'' if folded.outside_days == 1 else 's'} outside the window "
            f"({abbr(folded.outside.tokens.total)} tok · {money}) — not shown"
        )
    # `not_split` is deliberately left out of `covered`: those conversations were
    # never read, so no day row can cover them, and the note above already says
    # what they hold. Counting them here claimed 508.41M covered against 7.96M of
    # rows, then blamed the gap on the snapshots.
    reference = window_total - folded.not_split.tokens.total
    if window_total and covered != reference:
        reference_label = (
            f"the {abbr(reference)} the read conversations report"
            if folded.not_split.conversations
            else f"the window's {abbr(reference)}"
        )
        notes.append(
            f"the day rows cover {abbr(covered)} of {reference_label} — "
            "a record can be ahead of, or behind, its snapshots"
        )
    return notes


def _window_notes(shown: int, total: int | None, limit: int) -> list[str]:
    """The same two branches `conv list` prints when the window is cut short."""
    if total is not None and total > shown:
        return [f"showing {shown} of {total} total — raise --limit to {total} to reach them"]
    if total is None and shown >= limit:
        return [f"showing {shown} — more may match; raise --limit to scan further"]
    return []


@main.command("usage")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.option(
    "--since",
    help="Only conversations active since this time (12h, 7d, 2m, mtd, ytd, ISO date; "
    "`all` for no lower bound). Defaults to 7d, like the budget views. Days are local "
    "wall-clock, so `mtd` starts at local midnight.",
)
@click.option(
    "--until",
    help="Only conversations active before this time (12h, 7d, 2m, ISO date; "
    "mtd/ytd/all belong to --since). Days are local wall-clock.",
)
@click.option(
    "--by",
    "group_by",
    type=click.Choice(["model", "kind", "conversation", "day"]),
    help="Show rows per model, per kind of LLM, per conversation, or per local calendar day.",
)
@click.option(
    "--limit",
    default=100,
    show_default=True,
    type=click.IntRange(min=1),
    help="Conversations to scan (one page is 100; raise it to reach older ones).",
)
@click.option(
    "--scan-events",
    default=5000,
    show_default=True,
    type=click.IntRange(min=100),
    help="State events to read for --by day, 100 per request. The read stops at this "
    "budget, newest first, so days older than it land in the baseline row.",
)
@click.option("--archived", is_flag=True, help="Only archived conversations.")
@click.option("--active", is_flag=True, help="Only active (non-archived) conversations.")
@click.option(
    "--include-deleted",
    is_flag=True,
    help="Cloud only: also count the conversations you deleted. Read from the "
    "organization conversation list, which needs an org admin or owner role, and "
    "carries totals only (no per-kind breakdown).",
)
@click.option("--wide", is_flag=True, help="Show every column regardless of terminal width.")
@click.pass_context
@handles_errors
def usage(
    ctx: click.Context,
    host_arg: str | None,
    since: str | None,
    until: str | None,
    group_by: str | None,
    limit: int,
    scan_events: int,
    archived: bool,
    active: bool,
    include_deleted: bool,
    wide: bool,
) -> None:
    """Spend and tokens across this host's conversations.

    The window defaults to the last seven days, the span the Agent Canvas and
    Enterprise budget views open on and a bound on the event scan `--by day`
    needs; `--since all` scans the whole host instead. The totals cover every
    conversation the window reaches — archived ones included unless a flag says
    otherwise — and every figure is what the record itself reports: no price is
    invented, and a cached read is not counted twice. A `--by model` row's money
    is the sum of that model's own buckets, so it is exact. A row named `default`
    is the SDK's placeholder for a session that never recorded a model — missing
    data, not a model called that and not a mix. For one conversation,
    `oh conv usage <id>`.

    `--include-deleted` (cloud) reads the organization conversation list instead,
    the one route that still returns a conversation after its deletion: the app
    server keeps the row and filters it out of everything else. Those rows carry
    totals, not per-session buckets, so `--by kind` collapses to one row, and the
    list has no archived partition, so `--archived`/`--active` cannot be combined
    with it.
    """
    as_json = ctx.obj["json"]
    partition = archived_partition(archived, active)
    if include_deleted and partition is not None:
        # The organization list has no archived partition and reports no sandbox
        # state for a deleted row, so either flag would silently do nothing — and
        # `--active` would keep every deleted row while reading as a filter.
        raise UsageError(
            "--include-deleted reads the organization's list, which has no archived "
            "partition: drop --archived/--active"
        )
    # Sub-conversations are their own spend, so a total includes them: on cloud
    # the search hides them unless asked, while `/count` counts them (measured:
    # 8 counted, 7 returned by default), and a total that silently dropped one
    # would be wrong by that conversation's usage.
    # A default window, because the event scan behind `--by day` scales with
    # history and because the Agent Canvas and Enterprise budget views open on
    # seven days. `--since all` asks for the old unbounded behaviour, and an
    # explicit `--until` alone keeps it too: a reader who names an end has said
    # what they want.
    defaulted = since is None and until is None
    filters = conversation_filters(
        since=DEFAULT_SINCE if defaulted else since,
        until=until,
        archived=partition,
        with_children=True,
    )
    if filters.since and filters.until and filters.until <= filters.since:
        raise UsageError("--until must be after --since")
    resolved = load_resolved(host_arg)
    with targets.target_for(resolved.host) as target:
        if include_deleted and not target.HAS_DELETED:
            raise UsageError(
                "--include-deleted is a cloud flag: a local agent server has no list of "
                "deleted conversations"
            )
        if include_deleted:
            records, org_rows = target.find_with_deleted(filters, limit=limit)
            # The organization list reports the size of the whole list — all time,
            # sub-conversations included — and takes no date filter. The only count
            # of the same population is `/count` with no window and no partition;
            # comparing it with a windowed count would compare two different lists
            # and could warn when nothing is wrong.
            #
            # The two sides are still not the same scope: `/count` carries no user
            # or organization predicate (its select is the version and
            # `deleted_at IS NULL`, nothing more), while the organization list is
            # org-scoped. A deployment serving several organizations from one app
            # server could therefore count more rows than the org list holds and
            # print a spurious "some may be missing". That is why this is a warning
            # and not a number: the failure direction is a sentence, and it cannot
            # be verified without such a host.
            whole = target.count(conversation_filters())
            total = None
        else:
            records = target.find(filters, limit=limit)
            org_rows = None
            whole = None
            total = target.count(filters)
        if filters.active_fields() - target.SERVER_FILTERS:
            # The plane counted before the client-side filters ran, so the number
            # would overstate what this window can reach.
            total = None
        short = include_deleted and org_rows is not None and whole is not None and org_rows < whole
        window = Total()
        for item in records:
            window = window.record(item.usage)
        days_fold = (
            _fold_days(
                target,
                records,
                scan_events,
                since=filters.since.astimezone().date().isoformat() if filters.since else None,
                until=filters.until.astimezone().date().isoformat() if filters.until else None,
            )
            if group_by == "day"
            else None
        )
        folded = _fold(records, group_by) if group_by and group_by != "day" else Folded()
        kinds = _fold(records, "kind").groups if not group_by else {}
        truncated = total is not None and total > len(records)

    if as_json:
        payload: dict = {
            "kind": resolved.host.kind,
            "host": resolved.host.name,
            "window": {
                "since": filters.since.isoformat() if filters.since else None,
                "until": filters.until.isoformat() if filters.until else None,
                # True when the default supplied `since`, so a script can tell a
                # defaulted window from an asked-for one.
                "default": defaulted,
            },
            "limit": limit,
            "scanned": len(records),
            "total": total,
            "truncated": truncated,
            "usage": window.as_dict() if window.conversations else None,
            "unpriced": {
                "conversations": window.unpriced,
                "tokens": window.unpriced_tokens,
            },
            "without_usage": window.without_usage,
            "include_deleted": include_deleted,
            # The source's own row count against this host's whole-list count (no
            # window, sub-conversations included): `short` is true when the
            # organization list reported fewer, which would mean it is not the
            # superset this flag assumes.
            "deleted_source": (
                None if org_rows is None else {"rows": org_rows, "count": whole, "short": short}
            ),
        }
        if days_fold is not None:
            payload["by"] = "day"
            payload["groups"] = [
                {
                    "key": date,
                    "label": date,
                    # True when this day holds a whole-conversation attribution
                    # rather than measured deltas.
                    "dated": date in days_fold.dated_days,
                    "conversations": group.conversations,
                    "tokens": tokens_json(group.tokens),
                    "cache_hit_rate": group.cache_hit_rate,
                    **cost_json(group.cost_by_currency),
                }
                for date, group in days_fold.groups.items()
            ]
            payload["baseline"] = (
                {
                    "tokens": tokens_json(days_fold.baseline.tokens),
                    "cache_hit_rate": days_fold.baseline.cache_hit_rate,
                    **cost_json(days_fold.baseline.cost_by_currency),
                }
                if days_fold.baseline.tokens.spent or days_fold.baseline.cost_by_currency
                else None
            )
            if days_fold.outside_days:
                # The rows the table clips, in the same shape as a group, so a
                # script can see the spend the window excluded instead of losing it.
                payload["outside_window"] = {
                    "days": days_fold.outside_days,
                    "tokens": tokens_json(days_fold.outside.tokens),
                    **cost_json(days_fold.outside.cost_by_currency),
                }
            if days_fold.not_split.conversations:
                payload["not_split"] = {
                    "conversations": days_fold.not_split.conversations,
                    "reasons": list(days_fold.reasons),
                    "tokens": tokens_json(days_fold.not_split.tokens),
                    **cost_json(days_fold.not_split.cost_by_currency),
                }
            payload["events"] = {
                "scanned": days_fold.scanned,
                "total": days_fold.total_events,
            }
            payload["dated"] = {"conversations": days_fold.dated}
        elif group_by:
            payload["by"] = group_by
            payload["groups"] = [
                {
                    "key": key,
                    "label": folded.labels.get(key, key) or "-",
                    "conversations": group.conversations,
                    "tokens": tokens_json(group.tokens),
                    "cache_hit_rate": group.cache_hit_rate,
                    # This row's own money: the sum of its buckets' ledgers, so it
                    # is exact. `null` means none of them reported a price.
                    **cost_json(group.cost_by_currency),
                }
                for key, group in folded.groups.items()
            ]
        click.echo(jsonlib.dumps(payload, indent=2))
        return

    if not window.conversations and not window.without_usage:
        ui.warn("no conversations in this window")
        return
    notes: list[str] = []
    if group_by and (include_deleted or group_by == "day"):
        # A grouped view prints no summary line, so the scope is named once above
        # the table: a total that includes deleted conversations is a different
        # number, and the flag has to be visible where the numbers are. `--by day`
        # names it always: it is the one grouped view where the window is a date
        # filter on the rows, so "last 7d" has to be stated above the days.
        ui.console.print(
            _scope_line(
                target,
                window,
                partition,
                _window_label(filters, defaulted=defaulted),
                include_deleted,
            )
        )
    if not group_by:
        for line in _summary_lines(
            target,
            window,
            kinds,
            partition,
            _window_label(filters, defaulted=defaulted),
            include_deleted,
        ):
            ui.console.print(line)
        if window.without_usage:
            ui.hint(
                f"{window.without_usage} conversation"
                f"{'' if window.without_usage == 1 else 's'} carried no usage at all"
            )
    elif group_by == "day":
        _table_days(days_fold)
        notes += _day_notes(days_fold, window.tokens.total)
    else:
        _table(group_by, folded, records, wide)
        if group_by == "kind" and not any(item.usage and item.usage.buckets for item in records):
            notes.append(breakdown_unavailable(resolved.host.kind))
    if short:
        noun = "conversation" if org_rows == 1 else "conversations"
        notes.append(
            f"the organization list reported {org_rows} {noun} but this host counts "
            f"{whole}; some may be missing from --include-deleted"
        )
    notes += _window_notes(len(records), total, limit)
    if defaulted:
        notes.append(
            f"the window defaults to {DEFAULT_SINCE}; --since all scans the whole host (slower)"
        )
    ui.notes(notes)
    if _shows_money(window, folded):
        ui.console.print()
        ui.hint(MONEY_DISCLAIMER)


def _shows_money(window: Total, folded: Folded) -> bool:
    """Whether any amount reached the screen, so the money caveat has a subject.

    A wholly unpriced window or record prints no figure at all, and a disclaimer
    under nothing is noise. The window's own money covers the summary; a grouped
    view prints its rows, so each row's money counts too.
    """
    if window.priced:
        return True
    return any(group.money() is not None for group in folded.groups.values())

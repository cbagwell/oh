"""`oh budget`: what was spent against a budget, and what is left.

Two shapes, because the planes keep different ledgers. An Enterprise deployment
sets a monthly cap and reports the cycle's spend (`budgets/me`, and the
organization's policy from `budgets`); the hosted service sells credits and
reports a lifetime spend against them (`members/financial`, `billing/credits`).
Both come from the LLM proxy's ledger rather than from conversation records, so
neither loses a conversation the user deleted — and neither can be windowed by
conversation or by day, which is why this command has no conversation list.
"""

from __future__ import annotations

import json as jsonlib
from typing import NamedTuple

import click

from .. import targets, ui
from ..budget import CURRENCY, Budget, Credits, Member, Report, left, money
from ..errors import AuthRejected, TargetError
from ..usage import budget_phrase
from .common import (
    UsageError,
    handles_errors,
    kind_label,
    load_resolved,
    main,
    short_time,
    truncate,
)

#: Label column of the credits block: `credits` fits in the same width as the
#: budget block's labels, so the two shapes line up.
_CREDITS_LABEL = 10
#: How wide a member label may grow before it is cut.
_LABEL_MAX = 40
#: `/members/financial` declares `limit: Query(gt=0, le=100)`, so a larger page is
#: refused by the server, not clamped. Only `/budgets` takes `users_per_page` 1000.
_MEMBER_PAGE_MAX = 100
#: How many member pages the team total will walk before it is reported unknown.
_MEMBER_PAGES_MAX = 10


def _attempt(call):
    """`(payload, reason)`: a route's answer, or why it could not be read.

    Every budget route has its own gate — an admin role for the organization's
    policy, a billing flag for credits — and each answers **403** with a sentence
    saying which. A 403 is reported as a note rather than as a failed command,
    because the caller's own budget is usually still readable.

    A rejected credential is not a gate and not a note: a 401 means the key is
    dead, and a table of dashes under it would let a script mistake that for a
    budget. It propagates, so `handles_errors` maps it to exit 4.
    """
    try:
        return call(), None
    except AuthRejected as exc:
        if exc.status_code != 403:
            raise
        return None, str(exc)
    except TargetError as exc:
        return None, str(exc)


def _identity(target: targets.Target) -> tuple[str, str | None]:
    """`(user id, email)` from `/users/me`, the two keys a member row is matched on."""
    payload = target.me()
    return str(payload.get("id") or ""), payload.get("email")


def _find_member(rows: list[dict], user_id: str, email: str | None) -> dict | None:
    """The caller's own row in the member rows read, matched by id, then by email.

    The financial route filters by email itself, so the page usually holds one
    row; matching on the id keeps a partial-email match from picking a colleague.
    """
    for item in rows:
        if user_id and str(item.get("user_id") or "") == user_id:
            return item
    if email:
        for item in rows:
            if str(item.get("email") or "").lower() == email.lower():
                return item
    return None


class _MemberList(NamedTuple):
    """What one read of the member financial route produced."""

    #: Page one's rows, at the size the caller asked for — the `--users` table.
    first: list[dict]
    #: Every row read, page one included — the caller's own row and the team sum.
    rows: list[dict]
    status: str | None
    #: Whether page one reported another page, so the table is not the whole list.
    more: bool
    #: Whether the read reached the end of the list inside `_MEMBER_PAGES_MAX`.
    complete: bool


def _read_member_list(target: targets.Target, *, page_size: int, with_team: bool) -> _MemberList:
    """One read of the member financial route: page one, plus the rest when wanted.

    Page one is fetched once and serves both callers — the `--users` table reads
    it, and the caller's own row is matched in it — so a run never asks for the
    same page twice. The pages beyond it are walked only when the team total is
    wanted, because that total is the sum of every row and it is `--json` alone
    that prints it: without it, the walk would be a request per 100 members for a
    figure nothing displays.

    `complete` is False when the list runs past `_MEMBER_PAGES_MAX`. That is not a
    failed read: page one is a real page, so the caller's own row survives it and
    only the team total is reported unknown rather than summed from a prefix.
    """
    first_page = target.member_financials(limit=page_size)
    items = first_page.get("items")
    if not isinstance(items, list):
        raise TargetError("the member financial route returned no member list")
    first = [item for item in items if isinstance(item, dict)]
    status = first_page.get("spend_status") or None
    page_id = first_page.get("next_page_id")
    rows = list(first)
    complete = not page_id
    pages_read = 1
    while with_team and page_id:
        if pages_read >= _MEMBER_PAGES_MAX:
            break
        page = target.member_financials(limit=_MEMBER_PAGE_MAX, page_id=page_id)
        items = page.get("items")
        if not isinstance(items, list):
            raise TargetError("the member financial route returned no member list")
        rows.extend(item for item in items if isinstance(item, dict))
        status = page.get("spend_status") or status
        page_id = page.get("next_page_id")
        pages_read += 1
        complete = not page_id
    return _MemberList(
        first=first,
        rows=rows,
        status=status,
        more=bool(first_page.get("next_page_id")),
        complete=complete,
    )


def _team_spend(rows: list[dict]) -> float | None:
    """The member rows added up, or None when no row reported a figure.

    A row's `lifetime_spend` is null when the proxy had no entry for that member,
    which is not a zero: summing only the rows that reported one keeps the total
    honest for the members it covers.
    """
    spent = [
        value
        for item in rows
        for value in [item.get("lifetime_spend")]
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    ]
    return sum(spent) if spent else None


def _read_credits(
    target: targets.Target,
    report: Report,
    *,
    users: bool,
    limit: int,
    with_team: bool,
) -> Report:
    """The hosted view: the credits left, and the spend figures for `--json`.

    The figures come from different routes with different gates: the balance from
    `/billing/credits` (any authenticated key, when billing is configured), the
    spend from the member financial list (an admin or owner role). So a key that
    may read only one of them still gets an honest block, with the other figure
    unknown and the reason in the notes.
    """
    user_id, email = _identity(target)
    credits, credits_reason = _attempt(target.credits)
    page_size = min(limit, _MEMBER_PAGE_MAX) if users else _MEMBER_PAGE_MAX
    listing, reason = _attempt(
        lambda: _read_member_list(target, page_size=page_size, with_team=with_team)
    )
    row = _find_member(listing.rows, user_id, email) if listing is not None else None
    status = listing.status if listing is not None else None
    team = _team_spend(listing.rows) if listing is not None and listing.complete else None
    report.credits = (
        Credits.from_financial(row, credits, status=status, team_lifetime_spend=team)
        if row is not None
        else Credits(credits=credits, spend_status=status, team_lifetime_spend=team)
    )
    if listing is None:
        report.notes.append(f"the spend figures are not readable with this key: {reason}")
    elif row is None:
        report.notes.append(
            "this key's own row is not in the member financial list, so there is no "
            "spend to report for it"
        )
    elif with_team and not listing.complete:
        report.notes.append(
            f"the member list has more than {_MEMBER_PAGES_MAX} pages of "
            f"{_MEMBER_PAGE_MAX}, so the team total cannot be read in full"
        )
    if credits is None:
        if row is not None and report.credits.credits is not None:
            report.notes.append(
                "the credits route is not readable here, so the balance is the member "
                f"row's remaining budget ({credits_reason})"
            )
        else:
            report.notes.append(
                f"the credits balance is not readable with this key: {credits_reason}"
            )
    if users and listing is not None:
        if page_size != limit:
            report.notes.append(
                f"the hosted member route returns at most {_MEMBER_PAGE_MAX} rows per page, "
                f"so --limit {limit} was read as {page_size}"
            )
        report.members = [Member.from_financial(item) for item in listing.first]
        if listing.more:
            report.notes.append(
                f"showing {len(report.members)} members and there are more — "
                "raise --limit to reach them"
            )
    return report


def _read_org(target: targets.Target, report: Report, *, users: bool, limit: int) -> None:
    """The organization's policy and member rows; the caller's block is already read."""
    payload, reason = _attempt(
        lambda: target.org_budget(users_page=1, users_per_page=limit if users else 1)
    )
    if payload is None:
        report.notes.append(
            f"the organization's policy is not readable with this key ({reason}), so the "
            "reset day, unmapped spend and reconciliation are not shown"
        )
        # `budgets/me` already carries the org's two figures, so the org line can
        # still be printed — just without the policy behind it.
        me = report.me
        if me is not None and (me.org_spent is not None or me.org_limit is not None):
            report.org = Budget(
                spent=me.org_spent,
                limit=me.org_limit,
                left=left(me.org_limit, me.org_spent),
            )
        return
    report.org = Budget.from_org(payload)
    if users:
        report.members = [
            Member.from_org_user(item)
            for item in payload.get("users") or []
            if isinstance(item, dict)
        ]
        total = payload.get("users_total")
        report.members_total = total if isinstance(total, int) else None


def _read(target: targets.Target, *, users: bool, limit: int, with_team: bool = False) -> Report:
    """Which shape the host answers with, and everything that shape needs.

    `budgets/me` decides it: `enabled: true` means an organization with a monthly
    cap, so the cycle view is the right one. Anything else — a personal
    workspace, an organization that never configured budgets, or a host without
    the route — falls back to the credits view, which is what such a host sells.

    `with_team` is the caller asking for the hosted team total, which only
    `--json` prints: it is the one figure that costs a walk of the member list.
    """
    report = Report()
    payload, reason = _attempt(target.my_budget)
    if payload is not None and payload.get("enabled"):
        report.view = "budget"
        report.me = Budget.from_me(payload)
        _read_org(target, report, users=users, limit=limit)
        return report
    report.view = "credits"
    if reason is not None:
        report.notes.append(
            "this host has no monthly budget for this key — the route is missing, or the "
            f"deployment has the LLM-proxy integration turned off (a 403 here is the "
            f"deployment's flag, not your credential): {reason}"
        )
    else:
        report.notes.append(
            "this organization has no monthly budget, so there is no cycle or cap to show"
        )
    return _read_credits(target, report, users=users, limit=limit, with_team=with_team)


def _amount(value: float | None, places: int = 2) -> str:
    """`$11.2565 USD`, or a bare `-` — a missing figure is not a currency of zero."""
    return f"{money(value, places=places)} {CURRENCY}" if value is not None else "-"


def _credits_lines(credits: Credits) -> list[str]:
    """The one fact the hosted view prints: the prepaid balance left.

    The spend figures stay out of the table on purpose — a member's lifetime
    spend, and the team's total more so, is more than the console shows every
    member. Both are in `--json`, where the API exposes them anyway.
    """
    balance_note = (
        "prepaid balance remaining"
        if credits.credits is not None
        else "unknown — the note below says why"
    )
    return [
        f"  {'credits':<{_CREDITS_LABEL}}  {_amount(credits.credits)}  {balance_note}",
    ]


def _credits_status_note(credits: Credits | None) -> str | None:
    """Say when the proxy read behind the JSON spend figures is not a live one."""
    if credits is None or credits.spend_status in (None, "live"):
        return None
    if credits.spend_status == "unavailable":
        return "the LLM proxy's spend read failed, so the JSON spend figures are unknown"
    return (
        f"the LLM proxy's spend read is {credits.spend_status}, so the JSON spend "
        "figures can lag what you have spent"
    )


def _budget_line(label: str, budget: Budget) -> str:
    """`me         spent $3.50 · limit $20.00 · left $16.50 · 17.5% of budget`."""
    parts: list[str] = []
    if budget.spent is None:
        parts.append("spend unknown")
    else:
        parts.append(f"spent {money(budget.spent)}")
    if budget.is_disabled:
        parts.append("no limit (disabled)")
    elif budget.limit is None:
        parts.append("no limit set")
    else:
        parts.append(f"limit {money(budget.limit)}")
        if budget.left is not None:
            if budget.left < 0:
                parts.append(f"over by {money(-budget.left)}")
            else:
                parts.append(f"left {money(budget.left)}")
        phrase = budget_phrase(budget.spent, budget.limit)
        if phrase is not None:
            parts.append(phrase[0])
    return f"  {label:<10} " + " · ".join(parts)


def _available_line(amount: float) -> str:
    """`available  $56.80  what you can still spend: the gateway enforces both caps`.

    A figure that is neither your remaining nor the organization's needs saying
    out loud, or it reads as a bug: the proxy stops a turn at whichever cap is
    closer, so when the organization's is the tighter one the spend stops before
    your own limit does.
    """
    return (
        f"  {'available':<10} {money(amount)}  "
        "what you can still spend: the gateway enforces both caps"
    )


def _cycle_line(budget: Budget, org: Budget | None) -> str | None:
    """`cycle 2027-01-01 00:00 → 2027-02-01 00:00, resets on day 1`.

    The window is the same for both blocks; the reset day only travels on the
    organization's policy, so it is read from there when the caller's own block
    (which has no such field) is the one carrying the window.
    """
    start = short_time(budget.cycle_start_at)
    end = short_time(budget.cycle_end_at)
    if start == "-" or end == "-":
        return None
    line = f"cycle {start} → {end}"
    reset_day = budget.reset_day
    if reset_day is None and org is not None:
        reset_day = org.reset_day
    if reset_day is not None:
        line += f", resets on day {reset_day}"
    return line


def _stale_note(budget: Budget) -> str | None:
    """Say when the spend is not a live read, and when it was last observed."""
    if budget.spend_status in (None, "live"):
        return None
    observed = short_time(budget.spend_observed_at)
    if budget.spend_status == "unavailable":
        return "the spend could not be read from the LLM proxy, so the figures are unknown"
    if observed != "-":
        return (
            f"the spend is {budget.spend_status} — the LLM proxy last reported it at "
            f"{observed}, so it can lag what you have spent"
        )
    return f"the spend is {budget.spend_status}, so it can lag what you have spent"


def _caveats(report: Report) -> list[str]:
    """What the numbers leave out: an override, a disabled budget, an unmapped spend."""
    notes: list[str] = []
    me, org = report.me, report.org
    if me is not None:
        if me.is_disabled:
            notes.append("your budget is disabled, so no limit applies to you")
        elif me.is_override:
            default = org.default_user_monthly_limit if org is not None else None
            set_at = short_time(me.limit_updated_at)
            note = "your limit is a per-user override"
            if set_at != "-":
                note += f" (set {set_at})"
            if default is not None:
                note += f", not the organization default of {money(default)}"
            notes.append(note)
    if org is not None:
        if org.unmapped_spend:
            members = org.unmapped_member_count
            counted = f" across {members} member{'' if members == 1 else 's'}" if members else ""
            notes.append(
                f"{money(org.unmapped_spend)} of the organization's spend is not mapped to a "
                f"member{counted}, so the per-user rows add up to less than the org total"
            )
        if org.budget_policy_matches is False:
            # No figures here: the gateway's side of this comparison is its
            # lifetime cap, which climbs every cycle and would read as a limit.
            notes.append("the cap the console holds and the cap the LLM proxy enforces disagree")
        if org.reconciliation_state in ("degraded", "failed", "pending"):
            notes.append(f"budget reconciliation is {org.reconciliation_state}")
        # `budgets` and `budgets/me` are separate reads of the same proxy, so they
        # can disagree about how fresh the spend is. Two notes, one per block,
        # would say the same thing twice; name the disagreement instead.
        mine = me.spend_status if me is not None else None
        if mine is not None and org.spend_status not in (None, mine):
            notes.append(
                "the organization's figures come from its own read of the proxy, which is "
                f"{org.spend_status} where yours is {mine}"
            )
    return notes


def _member_rows(members: list[Member]) -> None:
    """`USER  SPENT  LIMIT  LEFT  NOTE` for a cycle cap, `USER  BALANCE` for credits.

    A lifetime row (the hosted credits plane) has no LIMIT column: its allocation
    is the spend plus the balance, so a third figure would only restate the two. It
    has no SPENT column either — a member's lifetime total is `--json` only, the
    same rule as the credits block, and no surface in the product shows anyone that
    figure — so the row carries the balance alone.
    """
    if not members:
        ui.console.print("[dim]  no member rows reported[/]")
        return
    cycle = any(member.basis != "lifetime" for member in members)
    if cycle:
        cols = [
            ui.Col("USER"),
            ui.Col("SPENT", width=9, justify="right"),
            ui.Col("LIMIT", width=9, justify="right"),
            ui.Col("LEFT", width=9, justify="right"),
            ui.Col("NOTE", width=10),
        ]
    else:
        cols = [ui.Col("USER"), ui.Col("BALANCE", width=9, justify="right")]
    # USER is the only flexible column, so it takes what the figures leave: a
    # narrow terminal has to cut an address, never a digit of the money beside it,
    # because the ellipsis of a cut figure lands exactly where the aligned digits
    # belong. `ui.budget` also pays the padding, which is what keeps rich from
    # shrinking — and so ellipsising — a fixed-width column.
    label_width = min(max(len(member.label) for member in members), _LABEL_MAX, ui.budget(cols))
    cols[0] = ui.Col("USER", width=label_width)
    rows = []
    for member in members:
        label = truncate(member.label, label_width)
        if not cycle:
            rows.append([label, money(member.left)])
            continue
        cap = member.effective_limit if member.effective_limit is not None else member.limit
        rows.append(
            [
                label,
                money(member.spent),
                money(cap),
                money(member.left),
                ui.cell("override" if member.override else ""),
            ]
        )
    ui.table(cols, rows)


def _json(report: Report, target: targets.Target, *, users: bool) -> None:
    click.echo(
        jsonlib.dumps(
            report.json(
                host=target.host.name,
                kind=target.host.kind,
                with_members=users,
            ),
            indent=2,
        )
    )


@main.command("budget")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.option(
    "--users",
    is_flag=True,
    help="List the per-user rows as well as your own budget.",
)
@click.option(
    "--limit",
    default=100,
    show_default=True,
    type=click.IntRange(min=1, max=1000),
    help="Per-user rows to show with --users (1000 on the org route, 100 on the hosted one).",
)
@click.pass_context
@handles_errors
def budget(ctx: click.Context, host_arg: str | None, users: bool, limit: int) -> None:
    """What you spent against your budget, and what is left.

    Two shapes, because the planes keep different ledgers. An Enterprise
    deployment sets a monthly cap, so the block is `spent`, `limit`, `left` and
    the cycle it resets in, with the organization's policy and member rows from
    the budget routes. The hosted service sells credits, so the block is the
    `credits` left to spend, and nothing else: your lifetime spend and the team's
    total are more than every member should see, so they are `--json` only.

    Both come from the LLM proxy's ledger, not from conversation records, which is
    why there is no conversation list here: `oh usage --by conversation --since
    mtd` answers "where did it go" with a window, and includes the deleted rows
    under --include-deleted, which a last-six-by-`updated_at` list cannot.

    The `available` line is the tighter of your remaining budget and the
    organization's: the proxy enforces both caps, so when the organization's is
    the smaller one your spend stops before your own limit does.

    `--users` adds the per-user rows. A key without an admin or owner role still
    gets its own budget; what it cannot read is reported as unreadable rather
    than guessed. On the hosted plane a member row shows the credits that member
    has left, never their lifetime spend, which is `--json` only for the same
    reason as your own.
    """
    as_json = ctx.obj["json"]
    resolved = load_resolved(host_arg)
    with targets.target_for(resolved.host) as target:
        if not target.HAS_BUDGETS:
            raise UsageError(
                "budgets are a cloud concept: the agent server has no budget route, so "
                "there is no spend ledger to report"
            )
        report = _read(target, users=users, limit=limit, with_team=as_json)
        if as_json:
            _json(report, target, users=users)
            return
        scope = [kind_label(resolved.host.kind)]
        if report.view == "credits":
            scope.append("LLM proxy")
            ui.console.print(" · ".join(scope))
            if report.credits is not None:
                for line in _credits_lines(report.credits):
                    ui.console.print(line)
        else:
            scope.append("budget")
            cycle = _cycle_line(report.me, report.org) if report.me else None
            if cycle:
                scope.append(cycle)
            ui.console.print(" · ".join(scope))
            if report.me is not None:
                ui.console.print(_budget_line("me", report.me))
            if report.org is not None:
                ui.console.print(_budget_line("org", report.org))
            if report.available is not None:
                ui.console.print(_available_line(report.available))
        notes = list(report.notes)
        if report.me is not None:
            notes.append(_stale_note(report.me))
        else:
            notes.append(_credits_status_note(report.credits))
        if users:
            ui.console.print()
            _member_rows(report.members)
            if report.members_total is not None and report.members_total > len(report.members):
                notes.append(
                    f"showing {len(report.members)} of {report.members_total} members — "
                    "raise --limit to reach them"
                )
        if report.view == "budget":
            notes += _caveats(report)
        ui.notes(notes)

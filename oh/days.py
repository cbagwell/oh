"""Per-day usage, derived from the cumulative `stats` snapshots.

The SDK keeps no per-call cost or token usage on the wire — `MetricsSnapshot`
drops the per-call `costs[]`/`token_usages[]` lists, and no event carries them —
so a day series can only come from the cumulative snapshots a conversation
writes as it runs. Differencing consecutive snapshots and attributing the
difference to the later snapshot's day is the one honest reading: totals are
exact, and a day gets the spend that happened on it, because the snapshots are
historical events rather than something recomputed at read time.

Two facts follow, and callers must surface both:

- the first retained snapshot's cumulative is a baseline, not a day's spend;
- a call that starts before midnight and finishes after lands on the day it
  finished, which is the finest attribution the snapshots allow.

Nothing here amortises: splitting a delta across days by elapsed time would be
invented arithmetic on data that already says when it happened.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .usage import Tokens, Usage, merged_money, money_text, snapshot_totals

STATS_KEY = "stats"


def _delta(after: Tokens, before: Tokens) -> Tokens:
    """A cumulative counter's growth, never negative.

    A reset (a fork, a condenser rewrite) can make the counter go backwards; the
    honest reading is "nothing new", not a negative day.
    """
    return Tokens(
        prompt=max(0, after.prompt - before.prompt),
        completion=max(0, after.completion - before.completion),
        cache_read=max(0, after.cache_read - before.cache_read),
        cache_write=max(0, after.cache_write - before.cache_write),
        reasoning=max(0, after.reasoning - before.reasoning),
    )


def _delta_money(after: dict[str, float], before: dict[str, float]) -> dict[str, float]:
    money: dict[str, float] = {}
    for currency in set(after) | set(before):
        growth = after.get(currency, 0.0) - before.get(currency, 0.0)
        if growth > 0:
            money[currency] = growth
    return money


def _resolved_input(tokens: Tokens, *, acp: bool) -> int:
    """What the model actually read, for a record of this shape.

    `Tokens.input_tokens` decides this per record by comparing the cached buckets
    to the prompt counter, which is right for a cumulative snapshot and wrong for
    a single turn: a cached turn can read 100K from cache on 5K of fresh prompt,
    and the per-record heuristic would then read the turn as ACP-shaped and count
    both. So the shape is decided once, from the conversation's final cumulative
    snapshot, and each day's delta is resolved the same way — which keeps the days
    adding up to the record exactly.
    """
    if acp:
        return tokens.prompt + tokens.cache_read + tokens.cache_write
    return tokens.prompt


@dataclass(frozen=True)
class Day:
    """One local calendar day's share of a conversation's spend."""

    date: str
    #: The raw counter deltas, so the cache figures stay readable.
    tokens: Tokens
    #: The resolved input delta for this day — what the model actually read.
    input_tokens: int
    cost_by_currency: dict[str, float]
    #: Snapshots whose delta landed on this day.
    snapshots: int = 0
    #: True when this row is a whole conversation placed on one date because its
    #: events carried no usable `stats` snapshot — not a measured split.
    dated: bool = False

    @property
    def total(self) -> int:
        """Input plus output: the figure that adds up across the series."""
        return self.input_tokens + self.tokens.completion

    @property
    def ledger(self) -> Tokens:
        """This day as a `Tokens` whose `total` is the resolved figure.

        The raw counters stay on `tokens` for the cache figures; this shape is for
        anything that adds days together, where `Tokens.total`'s per-record
        heuristic would misread a single cached turn.
        """
        return Tokens(prompt=self.input_tokens, completion=self.tokens.completion)

    @property
    def cache_hit_rate(self) -> float | None:
        if self.input_tokens <= 0:
            return None
        return self.tokens.cache_read / self.input_tokens

    def money(self) -> str | None:
        return money_text(self.cost_by_currency)


@dataclass(frozen=True)
class DaySeries:
    """A conversation's days, plus what cannot be put on one.

    `baseline` is the earliest retained snapshot's cumulative: spend from before
    the snapshot history, which no day can claim. `days` holds only days with
    activity — a calendar is never zero-filled.
    """

    days: list[Day] = field(default_factory=list)
    baseline: Tokens = field(default_factory=Tokens)
    baseline_input: int = 0
    baseline_cost: dict[str, float] = field(default_factory=dict)
    snapshots: int = 0
    #: True when the walk stopped at its event budget, so `baseline` also holds
    #: the spend of the older snapshots that were not read.
    truncated: bool = False

    @property
    def input_tokens(self) -> int:
        total = self.baseline_input
        for day in self.days:
            total += day.input_tokens
        return total

    @property
    def completion(self) -> int:
        total = self.baseline.completion
        for day in self.days:
            total += day.tokens.completion
        return total

    @property
    def total(self) -> int:
        return self.input_tokens + self.completion

    @property
    def baseline_ledger(self) -> Tokens:
        """The baseline as a `Tokens` whose `total` is the resolved figure."""
        return Tokens(prompt=self.baseline_input, completion=self.baseline.completion)

    @property
    def cost_by_currency(self) -> dict[str, float]:
        money = dict(self.baseline_cost)
        for day in self.days:
            money = merged_money(money, day.cost_by_currency)
        return money

    def money(self) -> str | None:
        return money_text(self.cost_by_currency)


def day_series(events: list[dict]) -> DaySeries:
    """Build the series from a conversation's `stats` events, in any order.

    Each event is parsed to its timestamp and cumulative totals, sorted oldest
    first, and differenced. The first snapshot becomes the baseline; every later
    one contributes the growth since the previous snapshot to its own local day.
    """
    samples: list[tuple[datetime, Tokens, dict[str, float]]] = []
    for event in events:
        if not isinstance(event, dict) or event.get("key") != STATS_KEY:
            continue
        stamp = event.get("timestamp")
        if not isinstance(stamp, str):
            continue
        try:
            when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            continue
        tokens, money = snapshot_totals(event.get("value"))
        samples.append((when, tokens, money))
    samples.sort(key=lambda sample: sample[0])

    series = DaySeries(snapshots=len(samples))
    if not samples:
        return series
    # The conversation's shape, decided from its final cumulative snapshot.
    last = samples[-1][1]
    acp = last.cache_read > last.prompt or last.cache_write > last.prompt
    first_at, first_tokens, first_money = samples[0]
    series = DaySeries(
        baseline=first_tokens,
        baseline_input=_resolved_input(first_tokens, acp=acp),
        baseline_cost=dict(first_money),
        snapshots=len(samples),
    )
    by_day: dict[str, Day] = {}
    previous = (first_at, first_tokens, first_money)
    for when, tokens, money in samples[1:]:
        date = when.astimezone().date().isoformat()
        delta = _delta(tokens, previous[1])
        delta_input = max(
            0, _resolved_input(tokens, acp=acp) - _resolved_input(previous[1], acp=acp)
        )
        delta_money = _delta_money(money, previous[2])
        previous = (when, tokens, money)
        if not delta.spent and not delta_money:
            continue
        found = by_day.get(date)
        if found is None:
            by_day[date] = Day(
                date=date,
                tokens=delta,
                input_tokens=delta_input,
                cost_by_currency=delta_money,
                snapshots=1,
            )
        else:
            by_day[date] = Day(
                date=date,
                tokens=found.tokens + delta,
                input_tokens=found.input_tokens + delta_input,
                cost_by_currency=merged_money(found.cost_by_currency, delta_money),
                snapshots=found.snapshots + 1,
            )
    series = DaySeries(
        days=[by_day[date] for date in sorted(by_day, reverse=True)],
        baseline=series.baseline,
        baseline_input=series.baseline_input,
        baseline_cost=series.baseline_cost,
        snapshots=series.snapshots,
        truncated=series.truncated,
    )
    return series


def local_date(stamp: object) -> str | None:
    """An event or record timestamp as the machine's calendar date, or None."""
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when.astimezone().date().isoformat()


def dated_series(usage: Usage | None, stamp: object) -> DaySeries:
    """One day row holding a whole conversation, for a record with no snapshots.

    The date is the record's `updated_at` — its last activity, which is the
    closest thing a record has to "when this was spent". `created_at` would
    misdate a conversation that ran for days, and a record with neither gets no
    row at all rather than an invented one.

    The row is marked `dated`, so a reader can tell a whole-conversation
    attribution from a measured split. Its tokens are the record's own, which is
    the same figure `conv usage` prints above the table.
    """
    if usage is None:
        return DaySeries()
    date = local_date(stamp)
    if date is None:
        return DaySeries()
    return DaySeries(
        days=[
            Day(
                date=date,
                tokens=usage.tokens,
                input_tokens=usage.tokens.input_tokens,
                cost_by_currency=dict(usage.cost_by_currency),
                dated=True,
            )
        ]
    )

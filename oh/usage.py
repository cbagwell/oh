"""What a conversation consumed, read from a record already in hand.

Nothing here fetches. Both planes put usage on the conversation record that `oh`
downloads with every list and show, so the numbers cost no request of their own:

- cloud: `metrics`, one `MetricsSnapshot`;
- agent server: `stats.usage_to_metrics`, a snapshot per LLM bucket. Summing that
  map is the only way to see where the tokens went: the agent itself, the
  condenser, title generation, and each `task:<id>` sub-agent.

Money is a fact only when it is priced. A free model and an unpublished price
both report a cost of 0 with tokens spent, and the record cannot tell them
apart, so `cost` stays None and the text surfaces say `unpriced` rather than
`$0.00`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace

USD = "USD"
#: The two bucket-key shapes the SDK writes, and the only names this module knows:
#: a delegated sub-agent is `task:<Task.id>`
#: (`openhands-tools/openhands/tools/task/manager.py:544`) and a switched-in LLM
#: profile is `profile:<name>`
#: (`openhands-sdk/openhands/sdk/conversation/impl/local_conversation.py:2371`).
#: Everything else is an install's own `usage_id` (`llm.py:684-690`, whose field
#: default is just `"default"`) and is shown verbatim.
SUBAGENT_PREFIX = "task:"
PROFILE_PREFIX = "profile:"

#: `MetricsSnapshot.model_name`'s field default (`metrics.py:93`). A session that
#: never set a model keeps it, and a delegated `task:` bucket keeps it too, so a
#: row can end up printing it. Used only to explain that row: nothing groups or
#: attributes on this value — the grouping key is whatever string the record
#: carries, so an install that names its model `default` is unaffected.
PLACEHOLDER_MODEL = "default"

#: What to say when money is on screen. A record does not say whether a figure was
#: billed by the provider or estimated from model pricing: the SDK keeps that basis
#: per call (`costs[].source`, `telemetry.py:569-613`) and `MetricsSnapshot` drops
#: the list (`metrics.py:90-97`), so neither plane exposes it. The sentence is
#: therefore scoped to the amounts that were not reported, rather than claiming
#: every figure is an estimate — a provider-reported charge passes through as-is.
MONEY_DISCLAIMER = (
    "amounts the provider did not report are estimated from model pricing — "
    "may differ from what your provider bills"
)


def abbr(value: int | float) -> str:
    """1234 -> `1.2K`, 1200000 -> `1.2M`: the SDK visualizer's own scale.

    A value that rounds up to the next unit takes it (`999,999` is `1M`, not
    `1,000K`) so the printed number never reads as a larger magnitude than it is.
    """
    number = int(value or 0)
    units = ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K"))
    for index, (size, suffix) in enumerate(units):
        if number < size:
            continue
        scaled = number / size
        if round(scaled, 2) >= 1000 and index > 0:
            size, suffix = units[index - 1]
            scaled = number / size
        text = f"{scaled:.2f}".rstrip("0").rstrip(".")
        return f"{text}{suffix}"
    return str(number)


@dataclass(frozen=True)
class Tokens:
    """One ledger's token counters, all cumulative over the conversation."""

    prompt: int = 0
    completion: int = 0
    cache_read: int = 0
    cache_write: int = 0
    reasoning: int = 0
    #: The input figure a caller resolved for this ledger, when the per-record
    #: heuristic would misread it: a single cached day, or the sum of several
    #: records of different shapes. `None` means "let `input_tokens` decide".
    resolved_input: int | None = None

    def __add__(self, other: Tokens) -> Tokens:
        return Tokens(
            prompt=self.prompt + other.prompt,
            completion=self.completion + other.completion,
            cache_read=self.cache_read + other.cache_read,
            cache_write=self.cache_write + other.cache_write,
            reasoning=self.reasoning + other.reasoning,
            # Two unresolved ledgers stay unresolved, so a sum of cumulative
            # snapshots is still read by the heuristic. As soon as either side
            # carries a resolved figure, both are resolved — otherwise the
            # resolved half would be re-guessed from the summed counters.
            resolved_input=(
                None
                if self.resolved_input is None and other.resolved_input is None
                else self.input_tokens + other.input_tokens
            ),
        )

    @property
    def input_tokens(self) -> int:
        """All the input the model saw: fresh, cached reads and cache writes.

        The planes disagree about where a cached token lives. LiteLLM counts a
        cached read inside `prompt_tokens` and reports no write delta outside it,
        so `prompt` is already the whole input. An ACP agent books three separate
        buckets — `input_tokens`, `cached_read_tokens`, `cached_write_tokens`
        (`acp_agent.py`) — and prices a write as input
        (`cache_creation_input_token_cost`), so both cached buckets have to be
        added: a priming turn of 200 fresh tokens that writes an 8k prefix and
        answers in 100 consumed 8,300, not 300, and a turn that only wrote cache
        is still billed usage.

        The guard is `cache_read > prompt or cache_write > prompt` — the same
        test `cache_hit_rate` has always used. It is a heuristic on a record that
        carries no agent kind: an ACP turn whose cached buckets are both smaller
        than its fresh input reads as LiteLLM-shaped and is under-reported. A
        caller that knows better — one record's own figure, or a day's resolved
        delta — passes `resolved_input` and this property uses it.
        """
        if self.resolved_input is not None:
            return self.resolved_input
        if self.cache_read > self.prompt or self.cache_write > self.prompt:
            return self.prompt + self.cache_read + self.cache_write
        return self.prompt

    @property
    def total(self) -> int:
        """Everything the model read plus everything it wrote."""
        return self.input_tokens + self.completion

    @property
    def spent(self) -> bool:
        return self.total > 0


def tokens_json(tokens: Tokens) -> dict:
    """The token counters `--json` prints, with the resolved total last."""
    return {
        "prompt": tokens.prompt,
        "completion": tokens.completion,
        "cache_read": tokens.cache_read,
        "cache_write": tokens.cache_write,
        # Present for shape stability: the agent server reports it, and cloud
        # always reports 0 because its snapshot rebuild drops it.
        "reasoning": tokens.reasoning,
        # Appended, not derived by the caller: a consumer that summed
        # prompt+completion would reproduce the cached-input bug this module
        # fixed, so the resolved figure travels with the parts.
        "total": tokens.total,
    }


def cost_json(cost_by_currency: dict[str, float]) -> dict:
    """The money members of a `--json` payload: one amount, or null when unpriced.

    A single currency prints `{"cost": {"amount", "currency"}}`; two or more print
    `"cost": null` plus the per-currency map, because there is no single amount to
    state. A zero amount is unpriced, never `$0.00`.
    """
    data: dict = {"cost": None}
    if len(cost_by_currency) == 1:
        currency, amount = next(iter(cost_by_currency.items()))
        if amount > 0:
            data["cost"] = {"amount": round(amount, 6), "currency": currency}
    if len(cost_by_currency) > 1:
        data["cost_by_currency"] = dict(sorted(cost_by_currency.items()))
    return data


def budget_phrase(spent: float | None, limit: float | None) -> tuple[str, float] | None:
    """`("17.5% of budget", 0.175)`, `("100.4% of budget, over cap", 1.004)`, or None.

    One rule set feeds both the cost line and the meter `conv show` prints, and
    `oh budget` prints the same phrase for the same two figures. Three rules:

    - None when either figure is missing: a fabricated `0%` is the number this
      module exists to keep off the screen.
    - the phrase says `of budget`, never `over budget`: `150% over budget` reads
      as 2.5x the cap when the spend is 1.5x of it.
    - going over is *said*, not left to the rounding: 5.02 against 5.00 is 100.4%,
      which rounds to a bare `100%` and would understate it, so the boundary gets
      a decimal and the phrase gains `over cap`.
    """
    if spent is None or not limit:
        return None
    ratio = spent / limit
    percent = ratio * 100
    at_boundary = round(percent) == 100 and abs(percent - 100) > 1e-9
    figure = f"{percent:.1f}%" if at_boundary else f"{percent:.0f}%"
    return f"{figure} of budget" + (", over cap" if ratio > 1 else ""), ratio


def money_text(cost_by_currency: dict[str, float]) -> str | None:
    """`$1.8342 USD`, `<$0.0001 USD`, `USD 1.0000 + EUR 2.0000`, or None.

    Never `$0.00`: an unpriced model and a free one are indistinguishable, so
    saying nothing is the only honest option. A price too small to render at four
    decimals prints as a bound instead of rounding to the zero this avoids —
    applied per currency, so a mixed record with one sub-cent component cannot
    smuggle a `0.0000` back in — and a record that mixes currencies lists each
    amount rather than summing unlike units.
    """

    def amount_text(amount: float, symbol: bool) -> str:
        prefix = "$" if symbol else ""
        if round(amount, 4) == 0:
            return f"<{prefix}0.0001"
        return f"{prefix}{amount:.4f}"

    if len(cost_by_currency) > 1:
        # The code leads here, so the currency symbol would only repeat it.
        return " + ".join(
            f"{code} {amount_text(amount, symbol=False)}"
            for code, amount in sorted(cost_by_currency.items())
        )
    if len(cost_by_currency) != 1:
        return None
    currency, amount = next(iter(cost_by_currency.items()))
    if amount <= 0:
        return None
    return f"{amount_text(amount, symbol=currency == USD)} {currency}"


def currency_of(cost_by_currency: dict[str, float]) -> str | None:
    """The one currency of the money, or None when it mixes several."""
    if len(cost_by_currency) == 1:
        return next(iter(cost_by_currency))
    return None


def amount_of(cost_by_currency: dict[str, float]) -> float | None:
    """The amount, or None when unpriced or mixing currencies."""
    currency = currency_of(cost_by_currency)
    if currency is None:
        return None
    amount = cost_by_currency[currency]
    return amount if amount > 0 else None


def hit_rate(tokens: Tokens) -> float | None:
    """`cache_read / input_tokens`, or None with no input to measure."""
    denominator = tokens.input_tokens
    if denominator <= 0:
        return None
    return tokens.cache_read / denominator


def bucket_kind(name: str) -> str:
    """A human label for a bucket key, from the shapes the SDK writes.

    `task:<id>` is a delegated sub-agent and `profile:<name>` a switched-in LLM
    profile. Any other key — `default`, `condenser`, `my-agent`, whatever an
    install names its LLM — returns "" and is shown verbatim by the caller: the
    usage id is configurable, so a bare key cannot be interpreted safely.
    """
    if name.startswith(SUBAGENT_PREFIX):
        return "sub-agent"
    if name.startswith(PROFILE_PREFIX):
        return "switched-in profile"
    return ""


def model_label(model: str) -> str:
    """A snapshot's `model_name`, exactly as recorded.

    The SDK leaves the field at `"default"` when a session never set one
    (`metrics.py:93`), which is missing data rather than a model, and a
    delegated `task:` bucket keeps that placeholder instead of the model it ran
    on. Renaming it here would invent a category the record does not have, so
    callers print the recorded string and explain the placeholder once.
    """
    return model


def attributable(
    usage: Usage | None,
    by: str,
    model: str | None = None,
) -> dict[str, tuple[Tokens, dict[str, float]]]:
    """One conversation's rows, money included: each bucket's own spend.

    A bucket's `accumulated_cost` is that session's own ledger — `Metrics.add_cost`
    increments only its own total (and mirrors into a rollup when one is attached),
    and `Telemetry` calls it only when the response carried a price, so a session
    whose provider reported none simply stays at 0. Summing the buckets of a model
    is therefore the exact figure, not a guess: `ffb941ec` books 0.0268 on its
    `default` session and 0 on its later `profile:` session, and the two add up to
    the conversation's total.
    """
    parts = split(usage, by, model)
    return {key: value for key, value in parts.items() if value[0].total or value[1]}


def breakdown_unavailable(host_kind: str) -> str:
    """Why there is no per-bucket split, in the plane's own terms."""
    if host_kind == "cloud":
        return "this plane reports one total, not a breakdown"
    return "this record carries no per-bucket usage"


def merged_money(into: dict[str, float], other: dict[str, float]) -> dict[str, float]:
    """A copy of `into` with `other` added per currency; unlike units never mix."""
    total = dict(into)
    _add_currencies(total, other)
    return total


@dataclass(frozen=True)
class Usage:
    """A conversation's totals, plus the per-bucket split when the record has one."""

    tokens: Tokens = field(default_factory=Tokens)
    context_window: int = 0
    per_turn_token: int = 0
    cost_by_currency: dict[str, float] = field(default_factory=dict)
    #: Per-LLM-bucket token totals, keyed by usage id. Empty on cloud, which
    #: flattens the map away, and on any record without `stats`.
    buckets: dict[str, Tokens] = field(default_factory=dict)
    #: The model each bucket ran on, keyed like `buckets`. A bucket's model is what
    #: makes `conv usage --by model` possible; a session that never set one leaves
    #: the SDK field at its `"default"` placeholder (`metrics.py:93`).
    bucket_models: dict[str, str] = field(default_factory=dict)
    #: Each bucket's money, summed across currencies — for *ordering* only, since
    #: unlike units cannot be added. The readable figures come from `buckets`.
    bucket_costs: dict[str, float] = field(default_factory=dict)
    #: Each bucket's money split by currency, keyed like `buckets`. `bucket_costs`
    #: collapses these to one number for ordering; this keeps the units, which is
    #: what a per-model or per-kind row needs to print money at all.
    bucket_currencies: dict[str, dict[str, float]] = field(default_factory=dict)
    #: The run's spend cap when the record carries one.
    max_budget: float | None = None

    @property
    def cache_hit_rate(self) -> float | None:
        """Share of the input that came from cache reads, or None with no input.

        A hit is a read. A cache *write* is input too — it is priced as input and
        counted in `total` — but it is not a hit, so it sits in the denominator
        and lowers this rate: a turn that wrote an 8k prefix shows a lower rate
        than one that read it back. LiteLLM, which folds reads into `prompt` and
        reports no separate write bucket, is unaffected.

        The denominator is `Tokens.input_tokens`, the same figure `total` adds, so
        the rate and the headline number can never describe different inputs.
        """
        return hit_rate(self.tokens)

    @property
    def currency(self) -> str | None:
        """The code `cost` is in; None when the record mixes several."""
        return currency_of(self.cost_by_currency)

    @property
    def cost(self) -> float | None:
        """The amount, or None when unpriced or mixing currencies."""
        return amount_of(self.cost_by_currency)

    @property
    def priced(self) -> bool:
        return self.cost is not None

    @property
    def subagents(self) -> Tokens:
        """Usage delegated to `task` sub-agents (already inside `tokens`)."""
        total = Tokens()
        for bucket, tokens in self.buckets.items():
            if bucket.startswith(SUBAGENT_PREFIX):
                total = total + tokens
        return total

    @property
    def subagent_share(self) -> float | None:
        """Fraction of the total spent in sub-agents, or None with nothing to divide."""
        if not self.tokens.total:
            return None
        return self.subagents.total / self.tokens.total

    def as_dict(self) -> dict:
        """The `usage` object `--json` prints. Money last, and null when unpriced."""
        data: dict = {
            "tokens": tokens_json(self.tokens),
            "cache_hit_rate": self.cache_hit_rate,
            "context_window": self.context_window,
            "per_turn_token": self.per_turn_token,
        }
        if len(self.buckets) > 1:
            data["buckets"] = {name: tokens.total for name, tokens in self.buckets.items()}
        if self.subagents.spent:
            data["subagents"] = {"tokens": self.subagents.total}
        data.update(cost_json(self.cost_by_currency))
        return data

    def size(self) -> str:
        """`2.51M tok`, or `0 tok` when the record says nothing was spent."""
        return f"{abbr(self.tokens.total)} tok"

    def split(self) -> str:
        """`2.41M in / 96.2K out`, plus the cache rate when there is one.

        The two figures add up to `size()`: "in" is `Tokens.input_tokens`, so a
        cache-heavy ACP turn reads `100K in / 0 out` rather than the `0 in` its
        fresh-prompt counter alone would give.

        Reasoning tokens stay out of the text: the agent server reports them,
        cloud always reports 0 because its snapshot rebuild drops the field, so a
        printed `reasoning 0` would read as a measurement it is not. `--json`
        carries the value either way.
        """
        parts = [f"{abbr(self.tokens.input_tokens)} in / {abbr(self.tokens.completion)} out"]
        rate = self.cache_hit_rate
        if rate is not None:
            parts.append(f"cache {rate * 100:.0f}%")
        return " · ".join(parts)

    def money(self) -> str | None:
        """`$1.8342 USD`, or None when there is no price to show.

        The rules live in `money_text`, so a window total and a single record
        cannot print money differently.
        """
        return money_text(self.cost_by_currency)

    def summary(self) -> str:
        """One line for `conv show`: size, split, and the price when there is one."""
        parts = [self.size(), self.split()]
        money = self.money()
        if money is not None:
            parts.append(money)
        return " · ".join(parts)

    def delegated(self) -> str | None:
        """`112K tok (4.7%)` — what sub-agents took out of the total, if any.

        Its own line rather than part of `summary`: the share is worth a row, and
        tacking it on made the row wrap on an 80-column terminal.
        """
        share = self.subagent_share
        if share is None or not self.subagents.spent:
            return None
        return f"{abbr(self.subagents.total)} tok ({share * 100:.1f}%)"

    def __bool__(self) -> bool:
        """A record with no tokens and no price carries no usage worth printing."""
        return self.tokens.spent or self.priced


def _count(value: object) -> int:
    """A counter from a record, or 0 when the record holds something unreadable.

    A record is server data, and an older writer, a hand-edited file or a
    re-typed field can put `"2.5"` or a nested object where a count belongs.
    Reading usage must never be the reason a command tracebacks.
    """
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _amount(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def snapshot_totals(value: object) -> tuple[Tokens, dict[str, float]]:
    """The cumulative tokens and money in one `stats` event's `value`.

    The value is the stats object, sometimes wrapped in `{"stats": ...}`; the
    buckets inside are the same `MetricsSnapshot`s the conversation record
    carries, so a record and its snapshots agree on what a bucket is. Used by
    `oh/days.py`, which differences a conversation's snapshots into days.
    """
    if not isinstance(value, dict):
        return Tokens(), {}
    stats = value.get("stats") if isinstance(value.get("stats"), dict) else value
    snapshots = (stats or {}).get("usage_to_metrics")
    if not isinstance(snapshots, dict):
        return Tokens(), {}
    tokens = Tokens()
    money: dict[str, float] = {}
    for snapshot in snapshots.values():
        if not isinstance(snapshot, dict):
            continue
        tokens = tokens + _tokens_of(snapshot)
        _add_currencies(money, _currency_of(snapshot))
    return tokens, money


def _tokens_of(snapshot: dict) -> Tokens:
    usage = snapshot.get("accumulated_token_usage") or {}
    if not isinstance(usage, dict):
        return Tokens()
    return Tokens(
        prompt=_count(usage.get("prompt_tokens")),
        completion=_count(usage.get("completion_tokens")),
        cache_read=_count(usage.get("cache_read_tokens")),
        cache_write=_count(usage.get("cache_write_tokens")),
        reasoning=_count(usage.get("reasoning_tokens")),
    )


def _gauge(snapshot: dict, name: str) -> int:
    usage = snapshot.get("accumulated_token_usage") or {}
    if not isinstance(usage, dict):
        return 0
    return _count(usage.get(name))


def _currency_of(snapshot: dict) -> dict[str, float]:
    """The cost split, with the pre-currency format read as USD.

    Mirrors `MetricsSnapshot._saved_before_currencies`: a record written before
    the split existed has a cost and no map, and that cost was dollars.
    """
    split = snapshot.get("cost_by_currency")
    if isinstance(split, dict) and split:
        amounts = {
            str(code): _amount(amount) for code, amount in split.items() if _amount(amount) > 0
        }
        if amounts:
            return amounts
    cost = _amount(snapshot.get("accumulated_cost"))
    return {USD: cost} if cost > 0 else {}


def _add_currencies(into: dict[str, float], other: dict[str, float]) -> None:
    for code, amount in other.items():
        total = into.get(code, 0.0) + amount
        if total > 0:
            into[code] = total
        else:
            into.pop(code, None)


def usage_of(raw: dict | None) -> Usage | None:
    """Read usage off a conversation record, or None when it carries none.

    Prefers `stats` (the agent server's per-bucket map, which is what makes the
    sub-agent share possible) and falls back to `metrics` (cloud's single
    flattened snapshot). A record from an older conversation, or a cloud row the
    webhook has not synced yet, has neither — and a record whose metric fields
    are all null carries no usage either, so an empty read is None rather than a
    zeroed object that a surface would print as "0 tok".
    """
    if not isinstance(raw, dict):
        return None

    stats = raw.get("stats")
    snapshots = stats.get("usage_to_metrics") if isinstance(stats, dict) else None
    if isinstance(snapshots, dict) and snapshots:
        tokens = Tokens()
        buckets: dict[str, Tokens] = {}
        models: dict[str, str] = {}
        bucket_costs: dict[str, float] = {}
        bucket_money: dict[str, dict[str, float]] = {}
        currencies: dict[str, float] = {}
        context_window = 0
        per_turn = 0
        max_budget: float | None = None
        for name, snapshot in snapshots.items():
            if not isinstance(snapshot, dict):
                continue
            bucket = _tokens_of(snapshot)
            tokens = tokens + bucket
            buckets[str(name)] = bucket
            models[str(name)] = str(snapshot.get("model_name") or "").strip() or "unknown"
            bucket_currencies = _currency_of(snapshot)
            # Ordering only: adding unlike units is meaningless, which is why the
            # readable money stays in `cost_by_currency`.
            bucket_costs[str(name)] = sum(bucket_currencies.values())
            bucket_money[str(name)] = bucket_currencies
            _add_currencies(currencies, bucket_currencies)
            # The gauge is the model's capacity, not this run's usage, so the
            # deepest one is the right pick across buckets.
            context_window = max(context_window, _gauge(snapshot, "context_window"))
            if max_budget is None:
                max_budget = _amount(snapshot.get("max_budget_per_task")) or None
        # The last turn belongs to the conversation's own LLM, not to whichever
        # bucket ran hottest: a sub-agent that outweighed the parent would
        # otherwise donate its turn. The buckets to consider are chosen by shape,
        # never by name — a delegated `task:` or switched-in `profile:` session is
        # excluded, and whatever else the install called its LLM is a candidate.
        # Three steps, in this order:
        #   1. the first such bucket that records a turn;
        #   2. the first such bucket present, so a record with no turn drops the
        #      clause instead of borrowing a sub-agent's;
        #   3. the largest bucket, only when every bucket is a shaped session.
        if buckets:
            own = [name for name in buckets if not bucket_kind(name)]
            primary = next(
                (name for name in own if _gauge(snapshots[name], "per_turn_token") > 0),
                None,
            )
            if primary is None and own:
                primary = own[0]
            if primary is None:
                primary = max(buckets, key=lambda name: buckets[name].total)
            per_turn = _gauge(snapshots[primary], "per_turn_token")
        found = Usage(
            tokens=tokens,
            context_window=context_window,
            per_turn_token=per_turn,
            cost_by_currency=currencies,
            buckets=buckets,
            bucket_models=models,
            bucket_costs=bucket_costs,
            bucket_currencies=bucket_money,
            max_budget=max_budget,
        )
        return found if found else None

    metrics = raw.get("metrics")
    if isinstance(metrics, dict) and metrics:
        found = Usage(
            tokens=_tokens_of(metrics),
            context_window=_gauge(metrics, "context_window"),
            per_turn_token=_gauge(metrics, "per_turn_token"),
            cost_by_currency=_currency_of(metrics),
            max_budget=_amount(metrics.get("max_budget_per_task")) or None,
        )
        return found if found else None
    return None


@dataclass(frozen=True)
class Total:
    """What a window of conversations consumed, and what it could not price.

    Built from `Usage` objects already in hand (`record`) or from one bucket of
    one (`part`), so a window, a model row and a conversation row are the same
    arithmetic. `priced`/`unpriced`/`unpriced_tokens`/`without_usage` are only
    filled for a window: they answer "how much of this total has a price", which
    is a question about a set of conversations, not about a group inside one.
    """

    tokens: Tokens = field(default_factory=Tokens)
    cost_by_currency: dict[str, float] = field(default_factory=dict)
    #: Conversations folded in so far.
    conversations: int = 0
    priced: int = 0
    unpriced: int = 0
    unpriced_tokens: int = 0
    #: Conversations in the window whose record carried no usage at all.
    without_usage: int = 0

    def record(self, usage: Usage | None) -> Total:
        """Add one conversation's usage; `None` is a record with no metrics.

        Each record's input is resolved on its own before the sum: the shape
        heuristic is defined per ledger, so letting it decide on the aggregate
        would read a window that mixes an ACP record with a LiteLLM one entirely
        as the larger shape and drop the other's cached input. Resolving per
        record also keeps this total equal to the sum of the `--by conversation`
        rows, which are one-member `Total`s.
        """
        if usage is None:
            return replace(self, without_usage=self.without_usage + 1)
        found = replace(
            self,
            tokens=self.tokens + replace(usage.tokens, resolved_input=usage.tokens.input_tokens),
            cost_by_currency=merged_money(self.cost_by_currency, usage.cost_by_currency),
            conversations=self.conversations + 1,
        )
        if usage.priced:
            return replace(found, priced=found.priced + 1)
        return replace(
            found,
            unpriced=found.unpriced + 1,
            unpriced_tokens=found.unpriced_tokens + usage.tokens.total,
        )

    def part(self, tokens: Tokens, cost_by_currency: dict[str, float]) -> Total:
        """Add one member of a group: a bucket, or a whole conversation.

        The money is that member's own: a bucket carries its session's ledger, so
        summing the buckets behind a model or a kind is an exact figure.
        """
        return replace(
            self,
            tokens=self.tokens + tokens,
            cost_by_currency=merged_money(self.cost_by_currency, cost_by_currency),
            conversations=self.conversations + 1,
        )

    @property
    def cache_hit_rate(self) -> float | None:
        return hit_rate(self.tokens)

    @property
    def currency(self) -> str | None:
        return currency_of(self.cost_by_currency)

    @property
    def cost(self) -> float | None:
        return amount_of(self.cost_by_currency)

    def money(self) -> str | None:
        return money_text(self.cost_by_currency)

    def as_dict(self) -> dict:
        """The `usage` member of `oh usage --json`: tokens, hit rate, money."""
        data: dict = {
            "tokens": tokens_json(self.tokens),
            "cache_hit_rate": self.cache_hit_rate,
        }
        data.update(cost_json(self.cost_by_currency))
        return data


def split(
    usage: Usage | None,
    by: str,
    model: str | None = None,
) -> dict[str, tuple[Tokens, dict[str, float]]]:
    """One conversation's usage cut into the rows `by` asks for.

    `by="bucket"` keeps one row per usage id, which is what `conv usage --by
    bucket` shows. `by="model"` and `by="kind"` use the per-bucket snapshots when
    the record has them; when it does not (cloud flattens the map away, and an
    older record has no stats) the whole record lands in a single row, labelled
    with the conversation's own model or `all`, so a caller never has to
    special-case a plane that reports one total. `all` rather than a kind name:
    the record holds one figure and no buckets, so no kind can be claimed for it.
    """
    if not usage:
        return {}
    if by == "bucket":
        return {
            name: (tokens, dict(usage.bucket_currencies.get(name) or {}))
            for name, tokens in usage.buckets.items()
        }
    if by == "model":
        if usage.buckets:
            return _bucket_rows(
                usage, lambda name: model_label(usage.bucket_models.get(name) or "")
            )
        return {model_label(model or ""): (usage.tokens, dict(usage.cost_by_currency))}
    if by == "kind":
        if usage.buckets:
            return _bucket_rows(usage, lambda name: bucket_kind(name) or name)
        return {"all": (usage.tokens, dict(usage.cost_by_currency))}
    raise ValueError(f"unknown grouping {by!r}")


def _bucket_rows(
    usage: Usage, key_of: Callable[[str], str]
) -> dict[str, tuple[Tokens, dict[str, float]]]:
    rows: dict[str, tuple[Tokens, dict[str, float]]] = {}
    for name, tokens in usage.buckets.items():
        key = key_of(name)
        have_tokens, have_money = rows.get(key, (Tokens(), {}))
        rows[key] = (
            have_tokens + tokens,
            merged_money(have_money, usage.bucket_currencies.get(name) or {}),
        )
    return rows

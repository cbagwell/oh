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

from dataclasses import dataclass, field

USD = "USD"
#: A `task` sub-agent's bucket is keyed `task:<Task.id>`, so the prefix is what
#: separates delegated usage from the agent's own.
SUBAGENT_PREFIX = "task:"

#: The bucket ids that mean "the conversation's own LLM": the SDK's default usage
#: id, and the id the agent server gives the agent. A gauge like the last turn is
#: read from here first, because a delegated `task:` bucket's turn is not the
#: parent's however large that bucket is.
AGENT_BUCKETS = ("default", "agent")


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

    def __add__(self, other: Tokens) -> Tokens:
        return Tokens(
            prompt=self.prompt + other.prompt,
            completion=self.completion + other.completion,
            cache_read=self.cache_read + other.cache_read,
            cache_write=self.cache_write + other.cache_write,
            reasoning=self.reasoning + other.reasoning,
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
        than its fresh input reads as LiteLLM-shaped and is under-reported.
        """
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
    #: makes `conv usage --by model` possible; the SDK's own rollup gives up and
    #: says "default" when they differ.
    bucket_models: dict[str, str] = field(default_factory=dict)
    #: Each bucket's money, summed across currencies — for *ordering* only, since
    #: unlike units cannot be added. The readable figures come from `buckets`.
    bucket_costs: dict[str, float] = field(default_factory=dict)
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
        denominator = self.tokens.input_tokens
        if denominator <= 0:
            return None
        return self.tokens.cache_read / denominator

    @property
    def currency(self) -> str | None:
        """The code `cost` is in; None when the record mixes several."""
        if len(self.cost_by_currency) == 1:
            return next(iter(self.cost_by_currency))
        return None

    @property
    def cost(self) -> float | None:
        """The amount, or None when unpriced or mixing currencies."""
        currency = self.currency
        if currency is None:
            return None
        amount = self.cost_by_currency[currency]
        return amount if amount > 0 else None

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
            "tokens": {
                "prompt": self.tokens.prompt,
                "completion": self.tokens.completion,
                "cache_read": self.tokens.cache_read,
                "cache_write": self.tokens.cache_write,
                # Present for shape stability: the agent server reports it, and
                # cloud always reports 0 because its snapshot rebuild drops it.
                "reasoning": self.tokens.reasoning,
                # Appended, not derived by the caller: a consumer that summed
                # prompt+completion would reproduce the cached-input bug this
                # module just fixed, so the resolved figure travels with the parts.
                "total": self.tokens.total,
            },
            "cache_hit_rate": self.cache_hit_rate,
            "context_window": self.context_window,
            "per_turn_token": self.per_turn_token,
        }
        if len(self.buckets) > 1:
            data["buckets"] = {name: tokens.total for name, tokens in self.buckets.items()}
        if self.subagents.spent:
            data["subagents"] = {"tokens": self.subagents.total}
        data["cost"] = (
            {"amount": round(self.cost, 6), "currency": self.currency} if self.priced else None
        )
        if len(self.cost_by_currency) > 1:
            data["cost_by_currency"] = dict(sorted(self.cost_by_currency.items()))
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

        Never `$0.00`: an unpriced model and a free one are indistinguishable, so
        saying nothing is the only honest option. A price too small to render at
        four decimals prints as a bound (`<$0.0001`) instead of rounding to the
        zero this avoids — applied per currency, so a mixed record with one
        sub-cent component cannot smuggle a `0.0000` back in — and a record that
        mixes currencies lists each amount rather than summing unlike units.
        """

        def amount_text(amount: float, symbol: bool) -> str:
            prefix = "$" if symbol else ""
            if round(amount, 4) == 0:
                return f"<{prefix}0.0001"
            return f"{prefix}{amount:.4f}"

        if len(self.cost_by_currency) > 1:
            # The code leads here, so the currency symbol would only repeat it.
            return " + ".join(
                f"{code} {amount_text(amount, symbol=False)}"
                for code, amount in sorted(self.cost_by_currency.items())
            )
        amount = self.cost
        if amount is None:
            return None
        currency = self.currency or USD
        return f"{amount_text(amount, symbol=currency == USD)} {currency}"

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
            _add_currencies(currencies, bucket_currencies)
            # The gauge is the model's capacity, not this run's usage, so the
            # deepest one is the right pick across buckets.
            context_window = max(context_window, _gauge(snapshot, "context_window"))
            if max_budget is None:
                max_budget = _amount(snapshot.get("max_budget_per_task")) or None
        # The last turn is the agent's own LLM's, not whichever bucket ran hottest:
        # a sub-agent that outweighed the parent would otherwise donate its turn.
        # Three steps, in this order:
        #   1. the first agent bucket that actually records a turn (`default`
        #      before `agent`: both name the conversation's own LLM — the SDK's
        #      usage id and the agent server's — so either is right and the fixed
        #      order keeps the choice stable);
        #   2. the first agent bucket present, so a record with no turn drops the
        #      clause instead of borrowing a sub-agent's;
        #   3. the largest bucket, only when the record has no agent bucket at all.
        if buckets:
            agent_present = [name for name in AGENT_BUCKETS if name in buckets]
            primary = next(
                (name for name in agent_present if _gauge(snapshots[name], "per_turn_token") > 0),
                None,
            )
            if primary is None and agent_present:
                primary = agent_present[0]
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

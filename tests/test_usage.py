"""Usage read off a conversation record: the numbers, and where they come from.

Nothing here needs a host. Every case is a `raw` payload `oh` has already
downloaded — which is the point of the module: rendering usage must never add a
request, so these tests build records by hand rather than stubbing HTTP.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from oh import targets as targets_mod
from oh import ui, usage
from oh.cli import conv_read as conv_read_mod
from oh.cli import main
from oh.cli.common import conversation_json
from oh.models import Conversation

CID = "c" * 32


def _tokens(prompt=0, completion=0, cache_read=0, cache_write=0, reasoning=0, **extra):
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "reasoning_tokens": reasoning,
    }
    usage.update(extra)
    return usage


def _cloud(cost=0.0, split=None, **tokens) -> dict:
    """A cloud app-conversation record's `metrics`."""
    metrics = {"accumulated_token_usage": _tokens(**tokens)}
    if cost:
        metrics["accumulated_cost"] = cost
    if split is not None:
        metrics["cost_by_currency"] = split
    return {"id": CID, "llm_model": "claude-sonnet-4-5", "metrics": metrics}


def _local(*buckets: tuple[str, dict]) -> dict:
    """An agent-server record's `stats.usage_to_metrics`."""
    return {
        "id": CID,
        "stats": {"usage_to_metrics": {name: snapshot for name, snapshot in buckets}},
    }


# -- rendering a record adds no request ------------------------------------


class _Refuses:
    """A target whose every network method fails: rendering must not reach one."""

    HAS_SANDBOXES = True
    HAS_REPOS = True

    def __init__(self, record: dict, kind: str = "cloud"):
        self.host = SimpleNamespace(name="fake", kind=kind)
        self.record = record
        self.calls: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def resolve_id(self, value):
        self.calls.append("resolve_id")
        return self.record["id"]

    def get(self, conversation_id):
        self.calls.append("get")
        return Conversation(
            id=CID,
            title="Refactor",
            model="claude-sonnet-4-5",
            status=self.record.get("execution_status"),
            raw=self.record,
        )

    def find(self, *args, **kwargs):
        raise AssertionError("usage rendering must not search")

    def count(self, *args, **kwargs):
        raise AssertionError("usage rendering must not count")

    def events_page(self, *args, **kwargs):
        raise AssertionError("usage rendering must not read events")


def _console(width: int, *, terminal: bool = False):
    """A console of a fixed width; `terminal` decides whether it looks like a tty."""
    from rich.console import Console

    return Console(width=width, force_terminal=terminal, no_color=True)


def _wire(monkeypatch, record: dict, kind: str = "cloud") -> _Refuses:
    target = _Refuses(record, kind)
    monkeypatch.setattr(
        conv_read_mod,
        "load_resolved",
        lambda host_arg: SimpleNamespace(host=object(), source="test"),
    )
    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: target)
    return target


# -- reading the record ----------------------------------------------------


def test_cloud_metrics_give_tokens_cache_and_price():
    record = _cloud(
        cost=1.8342,
        split={"USD": 1.8342},
        prompt=2_410_322,
        completion=96_211,
        cache_read=1_870_441,
        context_window=198_400,
        per_turn_token=26_711,
    )

    found = usage.usage_of(record)

    assert found is not None
    assert found.tokens.prompt == 2_410_322
    assert found.tokens.completion == 96_211
    assert found.tokens.total == 2_506_533
    assert found.context_window == 198_400
    assert found.per_turn_token == 26_711
    assert found.priced
    assert found.cost == pytest.approx(1.8342)
    assert found.money() == "$1.8342 USD"
    assert found.cache_hit_rate == pytest.approx(1_870_441 / 2_410_322)


def test_a_free_model_has_no_price_rather_than_a_zero_price():
    """The record cannot tell "free" from "unpriced", so neither may `oh`."""
    record = _cloud(cost=0.0, split={}, prompt=2_410_322, completion=96_211)

    found = usage.usage_of(record)

    assert found is not None
    assert not found.priced
    assert found.cost is None
    assert found.money() is None
    assert found.currency is None
    assert found.as_dict()["cost"] is None
    assert "0.0" not in found.summary()
    assert "$" not in found.summary()


def test_a_record_written_before_the_currency_split_reads_as_dollars():
    """Mirrors `MetricsSnapshot._saved_before_currencies`."""
    record = {"metrics": {"accumulated_cost": 1.5, "accumulated_token_usage": _tokens(10, 1)}}

    found = usage.usage_of(record)

    assert found is not None
    assert found.currency == usage.USD
    assert found.cost == pytest.approx(1.5)


def test_two_currencies_have_no_single_total_but_still_show_the_money():
    record = _cloud(cost=3.0, split={"USD": 1.0, "EUR": 2.0}, prompt=10, completion=1)

    found = usage.usage_of(record)

    assert found is not None
    # No single amount: summing unlike units is what the record cannot do.
    assert found.currency is None
    assert found.cost is None
    data = found.as_dict()
    assert data["cost"] is None
    assert data["cost_by_currency"] == {"EUR": 2.0, "USD": 1.0}
    # But the text must not read as unpriced: it lists what was spent.
    assert found.money() == "EUR 2.0000 + USD 1.0000"
    assert "EUR 2.0000" in found.summary()


def test_local_stats_sum_every_bucket_and_expose_the_delegated_share():
    record = _local(
        ("default", {"accumulated_token_usage": _tokens(1_000_000, 40_000)}),
        ("task:task_00000001", {"accumulated_token_usage": _tokens(100_000, 12_000)}),
        ("condenser", {"accumulated_token_usage": _tokens(29_000, 0)}),
    )

    found = usage.usage_of(record)

    assert found is not None
    assert found.tokens.total == 1_181_000
    assert found.subagents.total == 112_000
    assert found.subagent_share == pytest.approx(112_000 / 1_181_000)
    assert found.as_dict()["buckets"] == {
        "default": 1_040_000,
        "task:task_00000001": 112_000,
        "condenser": 29_000,
    }
    assert found.as_dict()["subagents"] == {"tokens": 112_000}
    assert found.delegated() == "112K tok (9.5%)"


def test_stats_win_over_metrics_on_a_record_that_carries_both():
    record = _cloud(cost=9.0, split={"USD": 9.0}, prompt=9, completion=9)
    record["stats"] = {"usage_to_metrics": {"default": {"accumulated_token_usage": _tokens(1, 1)}}}

    found = usage.usage_of(record)

    assert found is not None
    assert found.tokens.total == 2
    assert found.cost is None


def test_one_bucket_does_not_claim_a_split():
    record = _local(("default", {"accumulated_token_usage": _tokens(10, 1)}))

    found = usage.usage_of(record)

    assert found is not None
    assert "buckets" not in found.as_dict()
    assert "subagents" not in found.as_dict()


@pytest.mark.parametrize(
    "record",
    [{}, None, {"metrics": None}, {"stats": {"usage_to_metrics": {}}}, {"stats": None}],
)
def test_a_record_without_usage_is_none_not_zero(record):
    assert usage.usage_of(record) is None
    assert Conversation(id=CID, raw=record or {}).usage is None


def test_cache_hit_rate_takes_cache_reads_outside_prompt_when_acp_reports_them():
    """ACP reports cached reads separately, so they may exceed the prompt count."""
    record = _cloud(prompt=100, completion=1, cache_read=300)

    found = usage.usage_of(record)

    assert found is not None
    assert found.cache_hit_rate == pytest.approx(300 / 400)


def _acp(prompt=0, completion=0, cache_read=0, cache_write=0, cost=0.0) -> dict:
    """A record shaped like an ACP agent's: cached buckets outside `prompt_tokens`.

    `acp_agent.py` books `prompt_tokens=input_tokens` (fresh input only),
    `cache_read_tokens` and `cache_write_tokens` from distinct ACP usage fields,
    and prices a write as input, so a turn that only primed cache is billed usage.
    """
    return _cloud(
        cost=cost,
        split={"USD": cost} if cost else None,
        prompt=prompt,
        completion=completion,
        cache_read=cache_read,
        cache_write=cache_write,
    )


def test_an_acp_cache_only_turn_is_not_zero_tokens():
    """B1: a billed turn that read 100k cached tokens consumed 100k, not nothing."""
    found = usage.usage_of(_acp(cache_read=100_000, cost=0.42))

    assert found is not None
    assert found.tokens.input_tokens == 100_000
    assert found.tokens.total == 100_000
    assert found.size() == "100K tok"
    assert found.tokens.spent


def test_an_acp_cache_write_only_turn_is_not_zero_tokens():
    """B1: a write is priced as input, so a priming turn consumed those tokens."""
    found = usage.usage_of(_acp(cache_write=10_000, cost=0.10))

    assert found is not None
    assert found.tokens.input_tokens == 10_000
    assert found.tokens.total == 10_000
    assert found.size() == "10K tok"
    assert found.tokens.spent


def test_a_cache_priming_turn_counts_the_written_prefix():
    """B1: 200 fresh + an 8k written prefix + 100 out is 8,300, not 300."""
    found = usage.usage_of(_acp(prompt=200, completion=100, cache_write=8_000))

    assert found is not None
    assert found.tokens.input_tokens == 8_200
    assert found.tokens.total == 8_300
    assert found.split().startswith("8.2K in / 100 out")


def test_writes_and_reads_are_both_counted_on_one_turn():
    found = usage.usage_of(_acp(prompt=200, cache_read=50_000, cache_write=8_000))

    assert found is not None
    assert found.tokens.input_tokens == 58_200


def test_an_acp_conversation_counts_all_of_its_input():
    """B1: fresh input and cached reads are both input; neither may be dropped."""
    found = usage.usage_of(_acp(prompt=2_000, completion=500, cache_read=1_000_000))

    assert found is not None
    assert found.tokens.input_tokens == 1_002_000
    assert found.tokens.total == 1_002_500
    assert found.size() == "1M tok"


@pytest.mark.parametrize(
    "record",
    [
        _acp(cache_read=100_000),
        _acp(cache_write=10_000),
        _acp(prompt=200, completion=100, cache_write=8_000),
        _acp(prompt=200, cache_read=50_000, cache_write=8_000),
        _acp(prompt=2_000, completion=500, cache_read=1_000_000),
        _cloud(prompt=1_000_000, completion=40_000, cache_read=900_000),
        _cloud(prompt=1_000, completion=10, cache_read=100),
        _cloud(prompt=500, completion=50, cache_read=500),
    ],
)
def test_total_and_cache_rate_describe_the_same_input(record):
    """B1: the two compensations are one property, so they cannot drift apart."""
    found = usage.usage_of(record)

    assert found is not None
    tokens = found.tokens
    assert tokens.total == tokens.input_tokens + tokens.completion
    assert found.cache_hit_rate == pytest.approx(tokens.cache_read / tokens.input_tokens)


def test_a_litellm_record_keeps_its_total_and_rate():
    """The fix must not move the shape that already worked."""
    found = usage.usage_of(_cloud(prompt=1_000_000, completion=40_000, cache_read=900_000))

    assert found is not None
    assert found.tokens.total == 1_040_000  # prompt + completion, unchanged
    assert found.cache_hit_rate == pytest.approx(0.9)


def test_a_litellm_write_bucket_stays_inside_prompt():
    """LiteLLM folds cached tokens into prompt; a small write bucket adds nothing."""
    found = usage.usage_of(
        _cloud(prompt=1_000_000, completion=40_000, cache_read=900_000, cache_write=100_000)
    )

    assert found is not None
    assert found.tokens.input_tokens == 1_000_000
    assert found.tokens.total == 1_040_000


def test_the_guard_keeps_the_litellm_reading_when_reads_equal_the_prompt():
    """The boundary is `>`, not `>=`: equal means "already inside prompt"."""
    found = usage.usage_of(_cloud(prompt=500, completion=50, cache_read=500))

    assert found is not None
    assert found.tokens.input_tokens == 500
    assert found.tokens.total == 550
    assert found.cache_hit_rate == pytest.approx(1.0)


def test_a_cache_write_is_not_a_hit():
    """The rate counts reads; writes sit in the denominator and lower it."""
    written = usage.usage_of(_acp(cache_write=10_000))
    written_then_read = usage.usage_of(_acp(prompt=200, cache_read=50_000, cache_write=8_000))

    assert written is not None and written_then_read is not None
    assert written.cache_hit_rate == pytest.approx(0.0)
    # 50k reads against 58.2k input: writes are input, so they dilute the rate.
    assert written_then_read.cache_hit_rate == pytest.approx(50_000 / 58_200)


def test_the_printed_split_adds_up_to_the_printed_total():
    """Whatever `in` means, the figures a reader sees must reconcile."""
    for record in (
        _acp(cache_read=100_000),
        _acp(cache_write=10_000),
        _acp(prompt=200, completion=100, cache_write=8_000),
        _acp(prompt=2_000, completion=500, cache_read=1_000_000),
        _cloud(prompt=1_000_000, completion=40_000, cache_read=900_000),
    ):
        found = usage.usage_of(record)
        assert found is not None
        tokens = found.tokens
        rate = found.cache_hit_rate
        expected = f"{usage.abbr(tokens.input_tokens)} in / {usage.abbr(tokens.completion)} out"
        if rate is not None:
            expected += f" · cache {rate * 100:.0f}%"
        assert found.split() == expected
        assert f"{usage.abbr(tokens.total)} tok" == found.size()


def test_json_carries_the_resolved_total():
    """A consumer must not have to re-derive the ACP rule to sort by size."""
    found = usage.usage_of(_acp(prompt=2_000, completion=500, cache_read=1_000_000))

    assert found is not None
    tokens = found.as_dict()["tokens"]
    assert tokens["total"] == 1_002_500
    # input + completion, never the raw prompt counter alone
    assert tokens["total"] == tokens["prompt"] + tokens["cache_read"] + tokens["completion"]


def test_cache_hit_rate_is_none_without_input():
    found = usage.usage_of(_cloud(prompt=0, completion=0, cache_read=0))

    assert found is None or found.cache_hit_rate is None


def test_a_record_that_spent_nothing_reports_no_usage_at_all():
    """Zero tokens and no price is not "0 tok": it is a record with nothing to say."""
    assert usage.usage_of(_cloud(cost=0.0, split={})) is None


def test_tokens_without_a_price_are_still_usage():
    found = usage.usage_of(_cloud(cost=0.0, split={}, prompt=10, completion=1))

    assert found is not None
    assert found


def test_abbr_keeps_two_significant_decimals():
    assert usage.abbr(0) == "0"
    assert usage.abbr(999) == "999"
    assert usage.abbr(1_000) == "1K"
    assert usage.abbr(2_506_533) == "2.51M"
    assert usage.abbr(3_000_000_000) == "3B"


# -- the JSON shape --------------------------------------------------------


def test_conversation_json_appends_usage_last_and_only_when_present():
    record = _cloud(cost=1.8342, split={"USD": 1.8342}, prompt=10, completion=1)
    item = Conversation(id=CID, title="c", raw=record)

    data = conversation_json(item, "cloud")

    assert list(data)[-1] == "usage"
    assert data["usage"]["cost"] == {"amount": 1.8342, "currency": "USD"}
    assert list(data)[:-1] == ["kind", *Conversation(id=CID, title="c").as_dict()]


def test_conv_show_gives_delegated_usage_its_own_row(monkeypatch):
    """The share is worth a row of its own; tacked on, the line wrapped at 80."""
    record = _local(
        ("default", {"accumulated_token_usage": _tokens(1_000_000, 40_000)}),
        ("task:task_00000001", {"accumulated_token_usage": _tokens(100_000, 12_000)}),
    )
    _wire(monkeypatch, record)

    result = CliRunner().invoke(main, ["conv", "show", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "- usage: 1.15M tok" in result.output
    assert "- sub-agents: 112K tok (9.7%)" in result.output


def test_conv_show_has_no_delegated_row_without_subagent_buckets(monkeypatch):
    _wire(monkeypatch, _cloud(cost=1.0, split={"USD": 1.0}, prompt=10, completion=1))

    result = CliRunner().invoke(main, ["conv", "show", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "sub-agents" not in result.output


def _two_buckets(status: str | None = None) -> dict:
    record = _local(
        ("default", {"accumulated_token_usage": _tokens(1_000_000, 40_000)}),
        ("task:task_00000001", {"accumulated_token_usage": _tokens(100_000, 12_000)}),
    )
    if status:
        record["execution_status"] = status
    return record


@pytest.mark.parametrize("status", ["running", "waiting_for_confirmation", "paused"])
def test_conv_show_says_the_delegated_figure_may_still_be_growing(monkeypatch, status):
    """S3: the parent bucket lands at task end, so a live one is a floor."""
    _wire(monkeypatch, _two_buckets(status))

    result = CliRunner().invoke(main, ["conv", "show", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "- sub-agents: 112K tok (9.7%) · a delegation may still be running" in result.output


@pytest.mark.parametrize("status", [None, "finished", "error", "stuck", "idle"])
def test_conv_show_does_not_hedge_a_settled_delegated_figure(monkeypatch, status):
    """S3: once settled, the parent figure and the per-row sum are the same instant."""
    _wire(monkeypatch, _two_buckets(status))

    result = CliRunner().invoke(main, ["conv", "show", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "- sub-agents: 112K tok (9.7%)" in result.output
    assert "may still be running" not in result.output


def test_conv_show_has_no_subagent_row_for_a_running_conversation_that_never_delegated(
    monkeypatch,
):
    """R2 negative: a running parent with no delegation evidence gets no row.

    Nothing on the record says a delegation is running (a `task` sub-agent is not
    a catalog child, and its bucket exists only once the task ends), so inventing
    a "pending" line would put a claim in front of every running conversation.
    """
    record = _cloud(prompt=2_410_322, completion=96_211)
    record["execution_status"] = "running"
    _wire(monkeypatch, record)

    result = CliRunner().invoke(main, ["conv", "show", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "- usage: 2.51M tok" in result.output
    assert "sub-agents" not in result.output


@pytest.mark.xfail(
    strict=True,
    reason=(
        "the record cannot tell a running delegation from no delegation: task "
        "sub-agents are not catalog children and their task:<id> bucket is written "
        "in the task's finally. A truthful pending row needs an events read, which "
        "the zero-request rule forbids. Remove this marker if a signal is ever added."
    ),
)
def test_conv_show_shows_a_pending_delegation_while_the_first_task_runs(monkeypatch):
    """The known hole: running, nothing settled, so there is no figure to report."""
    record = _local(("default", {"accumulated_token_usage": _tokens(1_000_000, 40_000)}))
    record["execution_status"] = "running"
    _wire(monkeypatch, record)

    result = CliRunner().invoke(main, ["conv", "show", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "sub-agents" in result.output


class _ListTarget(_Refuses):
    """Just enough target for `conv list`: one search and one count, nothing else."""

    SERVER_FILTERS = frozenset()
    COUNTS_SUB_CONVERSATIONS = True

    def find(self, filters=None, limit=None):
        self.calls.append("find")
        return [
            Conversation(
                id=CID,
                title="paid",
                updated_at="2026-12-24T09:12:00Z",
                raw=_cloud(cost=1.5, split={"USD": 1.5}, prompt=2_410_322, completion=96_211),
            ),
            Conversation(
                id="d" * 32,
                title="free",
                updated_at="2026-12-24T08:00:00Z",
                raw=_cloud(prompt=50, completion=5),
            ),
            Conversation(id="e" * 32, title="old", updated_at="2026-12-23T08:00:00Z", raw={}),
        ]

    def count(self, filters=None):
        self.calls.append("count")
        return 3


def _wire_list(monkeypatch) -> _ListTarget:
    target = _ListTarget({})
    monkeypatch.setattr(
        conv_read_mod,
        "load_resolved",
        lambda host_arg: SimpleNamespace(host=object(), source="test"),
    )
    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: target)
    return target


def test_conv_list_json_carries_usage_for_the_whole_window(monkeypatch):
    """One `conv list` is a whole report: every row already has its own usage."""
    target = _wire_list(monkeypatch)

    result = CliRunner().invoke(main, ["--json", "conv", "list"])

    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)["conversations"]
    assert [bool(row.get("usage")) for row in rows] == [True, True, False]
    assert rows[0]["usage"]["cost"] == {"amount": 1.5, "currency": "USD"}
    assert rows[1]["usage"]["cost"] is None
    # The window is one search plus one count, exactly as before.
    assert target.calls == ["find", "count"]


def test_conv_list_shows_tokens_at_a_hundred_columns(monkeypatch):
    """The column is gated at 100: wide enough to be worth the title it costs."""
    _wire_list(monkeypatch)
    monkeypatch.setattr(ui, "console", _console(width=100))

    result = CliRunner().invoke(main, ["conv", "list"])

    assert result.exit_code == 0, result.output
    header = next(line for line in result.output.splitlines() if "TITLE" in line)
    assert "TOKENS" in header
    assert "2.51M" in result.output
    # A record with no metrics shows a dash, never `0`.
    assert " 0 " not in result.output.split("TOKENS")[1]


def test_conv_list_right_aligns_its_tokens_column(monkeypatch, right_aligned):
    """The number ends under its header; the title keeps its left edge."""
    _wire_list(monkeypatch)
    monkeypatch.setattr(ui, "console", _console(width=100))

    result = CliRunner().invoke(main, ["conv", "list"])

    assert result.exit_code == 0, result.output
    right_aligned(result.output, ("TOKENS",))


@pytest.mark.parametrize("width", [80, 92, 99])
def test_conv_list_has_no_tokens_column_below_a_hundred(monkeypatch, width):
    """Below the gate the table is exactly what it was before the column existed."""
    _wire_list(monkeypatch)
    monkeypatch.setattr(ui, "console", _console(width=width))

    result = CliRunner().invoke(main, ["conv", "list"])

    assert result.exit_code == 0, result.output
    header = next(line for line in result.output.splitlines() if "TITLE" in line)
    assert "TOKENS" not in header
    # The older gates are untouched: UPDATED still arrives at 92, not before.
    assert ("UPDATED" in header) is (width >= 92)


def test_conv_list_adds_tokens_last_when_wide(monkeypatch):
    """`--wide` keeps the existing order and appends tokens before tags."""
    _wire_list(monkeypatch)

    result = CliRunner().invoke(main, ["conv", "list", "--wide"])

    assert result.exit_code == 0, result.output
    header = next(line for line in result.output.splitlines() if "TITLE" in line)
    heads = header.split()
    assert heads.index("TOKENS") > heads.index("STATUS")
    assert heads.index("TOKENS") < heads.index("TAGS")


def test_conv_list_tokens_column_costs_no_request(monkeypatch):
    """Same two calls as before: the number rides on the row."""
    target = _wire_list(monkeypatch)
    monkeypatch.setattr(ui, "console", _console(width=100))

    result = CliRunner().invoke(main, ["conv", "list"])

    assert result.exit_code == 0, result.output
    assert target.calls == ["find", "count"]


# -- the usage footer under conv logs ---------------------------------------


def _log_event(index: int) -> dict:
    return {
        "kind": "MessageEvent",
        "id": f"e{index}",
        "source": "agent",
        "timestamp": f"2026-12-24T09:1{index}:00",
        "llm_message": {
            "role": "assistant",
            "content": [{"type": "text", "text": f"step {index}"}],
        },
    }


class _LogTarget:
    """A target for `conv logs`: events plus the record, and every call recorded."""

    HAS_SANDBOXES = True
    HAS_REPOS = True
    SERVER_FILTERS = frozenset()
    COUNTS_SUB_CONVERSATIONS = True

    def __init__(self, record: dict, *, record_unreadable: bool = False, stats=None):
        self.host = SimpleNamespace(name="fake", kind="local")
        self.record = record
        self.record_unreadable = record_unreadable
        self.stats = stats or []
        self.calls: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def resolve_id(self, value):
        self.calls.append("resolve_id")
        return self.record["id"]

    def resolve_conversation(self, value):
        # Mirrors the real contract: a prefix arrives with the scan, a full id is
        # read. `oh` must not pay for the record when the footer will not print.
        self.calls.append("resolve_conversation")
        if self.record_unreadable:
            raise targets_mod.TargetError("403 from the app server")
        if len(value) >= 32:
            return self.get(value)
        return self._item()

    def _item(self) -> Conversation:
        return Conversation(
            id=self.record["id"],
            title="Refactor",
            status=self.record.get("execution_status"),
            updated_at=self.record.get("updated_at"),
            created_at=self.record.get("created_at"),
            raw=self.record,
        )

    def get(self, conversation_id):
        self.calls.append("get")
        return self._item()

    def events_page(self, *args, **kwargs):
        self.calls.append("events_page")
        return [_log_event(1)], None

    def stats_events(self, conversation_id, max_events=None):
        self.calls.append("stats_events")
        return list(self.stats), len(self.stats), False

    def find(self, *args, **kwargs):
        raise AssertionError("conv logs must not search")

    def count(self, *args, **kwargs):
        raise AssertionError("conv logs must not count")


def _wire_logs(monkeypatch, *, terminal: bool, record_unreadable: bool = False) -> _LogTarget:
    target = _LogTarget(
        _cloud(
            cost=1.8342,
            split={"USD": 1.8342},
            prompt=2_410_322,
            completion=96_211,
            cache_read=1_870_441,
        ),
        record_unreadable=record_unreadable,
    )
    monkeypatch.setattr(
        conv_read_mod,
        "load_resolved",
        lambda host_arg: SimpleNamespace(host=object(), source="test"),
    )
    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: target)
    monkeypatch.setattr(ui, "console", _console(width=90, terminal=terminal))
    return target


def test_conv_logs_prints_the_usage_footer_on_a_terminal(monkeypatch):
    target = _wire_logs(monkeypatch, terminal=True)

    result = CliRunner().invoke(main, ["conv", "logs", CID[:8]])

    assert result.exit_code == 0, result.output
    # The same summary `conv show`'s usage row renders, delimited so it reads as
    # a footer. The renderer draws rules of its own, so match the content.
    assert "2.51M tok · 2.41M in / 96.21K out · cache 78% · $1.8342 USD" in result.output
    # A short id arrives with the prefix scan, so the footer costs no read.
    assert "get" not in target.calls


def test_conv_logs_pays_one_read_for_a_full_id_footer(monkeypatch):
    """The record is the only place usage lives, so a full id is read once."""
    target = _wire_logs(monkeypatch, terminal=True)

    result = CliRunner().invoke(main, ["conv", "logs", CID])

    assert result.exit_code == 0, result.output
    assert "── 2.51M tok" in result.output
    assert target.calls.count("get") == 1


def test_conv_logs_writes_no_footer_when_stdout_is_a_pipe(monkeypatch):
    """`oh conv logs … > file` stays byte-identical, and costs nothing extra."""
    target = _wire_logs(monkeypatch, terminal=False)

    result = CliRunner().invoke(main, ["conv", "logs", CID[:8]])

    assert result.exit_code == 0, result.output
    assert " tok · " not in result.output
    assert "$" not in result.output
    # Not even the record is read when no human will see the line.
    assert "resolve_conversation" not in target.calls
    assert "get" not in target.calls
    assert target.calls == ["resolve_id", "events_page"]


def test_conv_logs_json_has_no_footer(monkeypatch):
    target = _wire_logs(monkeypatch, terminal=True)

    result = CliRunner().invoke(main, ["--json", "conv", "logs", CID[:8]])

    assert result.exit_code == 0, result.output
    events = json.loads(result.output)
    assert events == [_log_event(1)]
    assert "resolve_conversation" not in target.calls
    assert "get" not in target.calls


@pytest.mark.parametrize(
    "as_json,follow,terminal,expected",
    [
        (False, False, True, True),
        (False, False, False, False),
        (True, False, True, False),
        (False, True, True, False),
        (True, True, True, False),
        (True, True, False, False),
    ],
)
def test_the_footer_only_prints_for_a_human_watching_a_finished_view(
    as_json, follow, terminal, expected
):
    """One rule, six cases: json, follow and a pipe each switch it off."""
    console = _console(width=90, terminal=terminal)

    assert conv_read_mod._wants_footer(as_json=as_json, follow=follow, console=console) is expected


def test_conv_logs_footer_matches_the_conv_show_row(monkeypatch):
    """The footer and the `usage:` row must never disagree."""
    record = _cloud(cost=0.0, split={}, prompt=2_410_322, completion=96_211)
    target = _LogTarget(record)
    monkeypatch.setattr(
        conv_read_mod,
        "load_resolved",
        lambda host_arg: SimpleNamespace(host=object(), source="test"),
    )
    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: target)
    monkeypatch.setattr(ui, "console", _console(width=90, terminal=True))

    result = CliRunner().invoke(main, ["conv", "logs", CID[:8]])

    assert result.exit_code == 0, result.output
    expected = usage.usage_of(record).summary()
    assert f"── {expected} ──" in result.output
    # Unpriced, so no money anywhere: the same rule `conv show` follows.
    assert "$" not in result.output


def test_conv_logs_prints_no_footer_when_the_record_has_no_usage(monkeypatch):
    target = _LogTarget({"id": CID, "title": "old"})
    monkeypatch.setattr(
        conv_read_mod,
        "load_resolved",
        lambda host_arg: SimpleNamespace(host=object(), source="test"),
    )
    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: target)
    monkeypatch.setattr(ui, "console", _console(width=90, terminal=True))

    result = CliRunner().invoke(main, ["conv", "logs", CID[:8]])

    assert result.exit_code == 0, result.output
    assert " tok · " not in result.output


@pytest.mark.parametrize("full_id", [False, True])
@pytest.mark.parametrize("terminal", [True, False])
def test_a_failing_record_read_never_costs_the_log_view(monkeypatch, full_id, terminal):
    """The footer may be lost, the view may not: `93a86de` printed it here.

    A 403/404/429/5xx on the record is a failure `conv logs` was immune to before
    it grew a footer, because it only needs events. With a tty and a full id the
    read happens before the events, so absorbing it is the only thing standing
    between one extra read and losing the whole log.
    """
    target = _wire_logs(monkeypatch, terminal=terminal, record_unreadable=True)

    result = CliRunner().invoke(main, ["conv", "logs", CID if full_id else CID[:8]])

    assert result.exit_code == 0, result.output
    assert "Traceback" not in result.output
    assert "step 1" in result.output  # the events printed, as they did at 93a86de
    assert " tok · " not in result.output  # and the footer simply did not
    if terminal and "resolve_conversation" in target.calls:
        # Said on stderr in one line, so the view on stdout is untouched.
        assert "no usage footer" in result.stderr
    else:
        assert result.stderr == ""


@pytest.mark.parametrize("full_id", [False, True])
def test_the_missing_footer_is_reported_after_the_view(monkeypatch, full_id):
    """The reason is a footer, not a preamble: it must come after the events."""
    order: list[str] = []
    _wire_logs(monkeypatch, terminal=True, record_unreadable=True)
    monkeypatch.setattr(conv_read_mod.render, "render", lambda *a, **k: order.append("view"))
    monkeypatch.setattr(ui, "warn", lambda message: order.append("warn"))

    result = CliRunner().invoke(main, ["conv", "logs", CID if full_id else CID[:8]])

    assert result.exit_code == 0, result.output
    # `ui.warn` is stubbed here, so this is the ordering proof, not the text one.
    assert order == ["view", "warn"], order


def test_a_bad_id_still_fails_loudly_with_the_footer_wanted(monkeypatch):
    """Absorbing a read failure must not swallow the user's own mistakes."""
    target = _wire_logs(monkeypatch, terminal=True)
    monkeypatch.setattr(
        target,
        "resolve_conversation",
        lambda value: (_ for _ in ()).throw(targets_mod.InvalidArgument("no such prefix")),
    )

    result = CliRunner().invoke(main, ["conv", "logs", CID[:8]])

    assert result.exit_code != 0
    assert "no such prefix" in result.output or "no such prefix" in result.stderr


# -- the conv usage verb -----------------------------------------------------


def _bucket(
    model: str, prompt: int, completion: int, cache_read: int = 0, cost: float = 0.0
) -> dict:
    """One LLM bucket's snapshot: tokens, its model, and money when priced."""
    snapshot = {
        "model_name": model,
        "accumulated_token_usage": _tokens(prompt, completion, cache_read=cache_read),
    }
    if cost:
        snapshot["accumulated_cost"] = cost
        snapshot["cost_by_currency"] = {"USD": cost}
    return snapshot


def _with_buckets() -> dict:
    """A local record with an agent, a delegated sub-agent and a condenser."""
    return _local(
        ("default", _bucket("claude-sonnet-4-5", 1_000_000, 40_000, 900_000, cost=1.5)),
        ("task:task_00000001", _bucket("default", 100_000, 12_000, 50_000, cost=0.3)),
        ("condenser", _bucket("claude-sonnet-4-5", 29_000, 0, 9_000, cost=0.05)),
    )


def _wire_usage(monkeypatch, record: dict, *, kind: str = "local", width: int = 90):
    target = _LogTarget(record)
    monkeypatch.setattr(
        conv_read_mod,
        "load_resolved",
        lambda host_arg: SimpleNamespace(host=SimpleNamespace(kind=kind), source="test"),
    )
    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: target)
    monkeypatch.setattr(ui, "console", _console(width=width))
    return target


def test_conv_usage_shows_totals_and_the_bucket_split(monkeypatch):
    _wire_usage(monkeypatch, _with_buckets())

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "1.13M in · 52K out" in result.output
    assert "959K read" in result.output
    assert "cost" in result.output and "$1.8500 USD" in result.output
    # The delegated bucket is labelled, the agent's own bucket is left alone.
    assert "task:task_00000001 (sub-agent)" in result.output
    assert "default" in result.output
    assert "condenser" in result.output
    # Sorted by size: the agent's own bucket leads.
    body = result.output.split("by bucket")[1]
    assert body.index("default") < body.index("sub-agent") < body.index("condenser")


def test_conv_usage_says_why_a_cloud_record_has_no_breakdown(monkeypatch):
    """Cloud flattens the buckets away: say so rather than show nothing."""
    _wire_usage(
        monkeypatch,
        _cloud(cost=0.0, split={}, prompt=1_000_000, completion=40_000),
        kind="cloud",
    )

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "by bucket unavailable (this plane reports one total, not a breakdown)" in result.output
    assert "unpriced" in result.output
    assert "$" not in result.output


def test_conv_usage_says_why_a_local_record_has_no_buckets(monkeypatch):
    _wire_usage(monkeypatch, _cloud(prompt=1_000, completion=10), kind="local")

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "by bucket unavailable (this record carries no per-bucket usage)" in result.output


def _sortable() -> dict:
    """Big-and-cheap versus small-and-cache-heavy, so each sort orders differently.

    `default`: 1M tokens, no cache, $0.01. `condenser`: 100K tokens, 90K cached,
    $2.00. Size puts default first, cache reads put condenser first, and money puts
    condenser first too — so a sort that quietly did nothing would fail.
    """
    return _local(
        ("default", _bucket("m", 1_000_000, 0, cache_read=0, cost=0.01)),
        ("condenser", _bucket("m", 100_000, 0, cache_read=90_000, cost=2.0)),
    )


def test_conv_usage_by_model_groups_the_buckets(monkeypatch):
    """Two buckets on `default` fold together; the named model keeps its own row."""
    _wire_usage(monkeypatch, _with_buckets())

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--by", "model"])

    assert result.exit_code == 0, result.output
    body = result.output.split("by model")[1]
    # claude-sonnet-4-5: agent 1.04M + condenser 29K; default: the sub-agent's 112K.
    assert "1.07M" in body and "112K" in body
    assert body.index("1.07M") < body.index("112K")


def test_conv_usage_by_kind_folds_the_subagents(monkeypatch):
    _wire_usage(monkeypatch, _with_buckets())

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--by", "kind"])

    assert result.exit_code == 0, result.output
    body = result.output.split("by kind")[1]
    assert "sub-agent" in body
    assert "task:task_00000001 (sub-agent)" not in body  # folded, not listed


def test_conv_usage_top_limits_the_rows_and_says_so(monkeypatch):
    _wire_usage(monkeypatch, _with_buckets())

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--top", "1"])

    assert result.exit_code == 0, result.output
    assert "showing 1 of 3 rows" in result.output
    assert "condenser" not in result.output.split("by bucket")[1]


def test_conv_usage_sort_tokens_puts_the_biggest_first(monkeypatch):
    _wire_usage(monkeypatch, _sortable())

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8]])

    assert result.exit_code == 0, result.output
    body = result.output.split("by bucket")[1]
    assert body.index("default") < body.index("condenser")


def test_conv_usage_sort_cache_reorders_by_cache_reads(monkeypatch):
    """Cache reads, not size: the small cache-heavy bucket leads."""
    _wire_usage(monkeypatch, _sortable())

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--sort", "cache"])

    assert result.exit_code == 0, result.output
    body = result.output.split("by bucket")[1]
    assert body.index("condenser") < body.index("default")


def test_conv_usage_sort_cost_reorders_by_money(monkeypatch):
    """Money, not size: the small expensive bucket leads."""
    _wire_usage(monkeypatch, _sortable())

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--sort", "cost"])

    assert result.exit_code == 0, result.output
    body = result.output.split("by bucket")[1]
    assert body.index("condenser") < body.index("default")


def test_conv_usage_refuses_sort_cost_when_nothing_is_priced(monkeypatch):
    """Money only orders when there is money: otherwise the sort would be a lie."""
    _wire_usage(monkeypatch, _local(("default", _bucket("free-model", 1_000, 10))))

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--sort", "cost"])

    assert result.exit_code != 0
    assert "--sort cost needs a priced conversation" in result.output


def test_conv_usage_says_when_the_record_has_no_metrics(monkeypatch):
    _wire_usage(monkeypatch, {"id": CID, "title": "old"})

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "no usage recorded" in result.stderr


def test_conv_usage_shows_mixed_currency_without_summing(monkeypatch):
    record = _cloud(cost=3.0, split={"USD": 1.0, "EUR": 2.0}, prompt=1_000, completion=10)
    _wire_usage(monkeypatch, record)

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "EUR 2.0000 + USD 1.0000" in result.output


def test_conv_usage_meter_needs_a_budget(monkeypatch):
    _wire_usage(monkeypatch, _cloud(cost=1.0, split={"USD": 1.0}, prompt=1_000, completion=10))

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--meter"])

    assert result.exit_code == 0, result.output
    assert "--meter needs a budget" in result.stderr


def test_conv_usage_meter_draws_the_cap_when_there_is_one(monkeypatch):
    record = _local(
        (
            "default",
            {
                "model_name": "m",
                "accumulated_cost": 1.25,
                "cost_by_currency": {"USD": 1.25},
                "max_budget_per_task": 5.0,
                "accumulated_token_usage": _tokens(1_000, 10),
            },
        )
    )
    _wire_usage(monkeypatch, record)

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--meter"])

    assert result.exit_code == 0, result.output
    assert "budget $5.0000 (25% of budget)" in result.output
    assert "▇" in result.output and "░" in result.output


def test_conv_usage_json_shape(monkeypatch):
    _wire_usage(monkeypatch, _with_buckets())

    result = CliRunner().invoke(main, ["--json", "conv", "usage", CID[:8]])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert list(payload) == ["conversation_id", "status", "usage", "models"]
    assert payload["conversation_id"] == CID
    # The same `usage` object every other surface emits.
    assert payload["usage"]["cost"] == {"amount": 1.85, "currency": "USD"}
    assert payload["usage"]["tokens"]["total"] == 1_181_000
    assert payload["models"] == {"claude-sonnet-4-5": 1_069_000, "default": 112_000}


def test_conv_usage_json_is_null_when_the_record_has_none(monkeypatch):
    _wire_usage(monkeypatch, {"id": CID})

    result = CliRunner().invoke(main, ["--json", "conv", "usage", CID[:8]])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload == {"conversation_id": CID, "status": None, "usage": None}


def test_conv_usage_costs_one_resolution_for_a_short_id(monkeypatch):
    """A prefix arrives with the scan; only a full id needs a record read."""
    target = _wire_usage(monkeypatch, _with_buckets())

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8]])

    assert result.exit_code == 0, result.output
    assert target.calls == ["resolve_conversation"]
    assert "get" not in target.calls


def test_conv_usage_reads_a_full_id_once(monkeypatch):
    target = _wire_usage(monkeypatch, _with_buckets())

    result = CliRunner().invoke(main, ["conv", "usage", CID])

    assert result.exit_code == 0, result.output
    assert target.calls == ["resolve_conversation", "get"]


@pytest.mark.parametrize("argv", [["--top", "1"], ["--by", "model"], ["--sort", "cache"]])
def test_conv_usage_fits_eighty_columns(monkeypatch, argv):
    _wire_usage(monkeypatch, _with_buckets(), width=80)

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], *argv])

    assert result.exit_code == 0, result.output
    for line in result.output.splitlines():
        assert len(line) <= 80, line


# -- the five review fixes ---------------------------------------------------


def _budgeted(cost=None, split=None, budget=5.0, **tokens) -> dict:
    """A cloud record with a spend cap on it."""
    record = _cloud(cost=cost, split=split, **tokens)
    record["metrics"]["max_budget_per_task"] = budget
    return record


def test_the_context_line_names_the_window_not_a_peak():
    """1a: `context_window` is the model's capacity, so it cannot be a peak.

    A run that spent 26K printed a `1.05M peak`, which is impossible — 1.05M is
    glm-5.2's window and every conversation on that model prints it.
    """
    record = _cloud(
        prompt=26_240,
        completion=210,
        context_window=1_048_576,
        per_turn_token=26_711,
    )
    target = _LogTarget(record)
    # Called directly: this is about the line's wording and figures.
    from oh.cli.conv_read import _context_line

    line = _context_line(target._item().usage)

    assert line == "26.71K last turn, 3% of a 1.05M window", line
    assert "peak" not in line


def test_the_context_line_shows_the_windows_own_figure(monkeypatch):
    """The window equals the record's `context_window`; the turn is the last turn."""
    record = _cloud(
        prompt=26_240,
        completion=210,
        context_window=1_048_576,
        per_turn_token=26_711,
    )
    _wire_usage(monkeypatch, record)

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "26.71K last turn, 3% of a 1.05M window" in result.output
    assert "peak" not in result.output


def test_a_budget_on_a_mixed_currency_record_does_not_invent_zero(monkeypatch):
    """2a: no single total means no percentage — never a fabricated `0% used`."""
    record = _budgeted(cost=3.0, split={"USD": 1.0, "EUR": 2.0}, prompt=1_000, completion=10)
    _wire_usage(monkeypatch, record)

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--meter"])

    assert result.exit_code == 0, result.output
    assert "budget $5.0000 (spend unknown)" in result.output
    assert "spend unknown (cap of $5.0000)" in result.output
    assert "0% used" not in result.output
    assert "% used" not in result.output
    # And the meter says the same thing instead of drawing an empty bar as 0%.
    assert "░" not in result.output
    assert "▇" not in result.output


@pytest.mark.parametrize(
    "spent,phrase,over",
    [
        (4.98, "99.6% of budget", False),
        (5.00, "100% of budget", False),
        (5.02, "100.4% of budget, over cap", True),
        (7.50, "150% of budget, over cap", True),
    ],
)
def test_a_budget_says_one_true_thing_on_both_lines(monkeypatch, spent, phrase, over):
    """3a: `150% over budget` read as 2.5x the cap, and `100% over budget` was false.

    The phrase says `of budget`, going over is stated rather than left to the
    rounding (100.4% would print a bare `100%`), and both lines carry it.
    """
    record = _budgeted(cost=spent, split={"USD": spent}, prompt=1_000, completion=10)
    _wire_usage(monkeypatch, record)

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--meter"])

    assert result.exit_code == 0, result.output
    # One calculation, two lines: the cost line and the meter carry the same phrase.
    assert result.output.count(phrase) == 2, result.output
    assert ("over cap" in result.output) is over
    assert "over budget" not in result.output


def test_a_long_bucket_key_keeps_its_annotation(monkeypatch):
    """4a: truncating the whole label removed the part that explains the row."""
    long_name = "profile:" + "a-rather-long-profile-name" * 2
    record = _local(
        ("default", _bucket("m", 1_000, 10)),
        (long_name, _bucket("m", 500, 5)),
    )
    _wire_usage(monkeypatch, record, width=80)

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "(switched-in profile)" in result.output
    assert long_name not in result.output  # the key is what gave way
    for line in result.output.splitlines():
        assert len(line) <= 80, line


def test_by_bucket_shows_an_installs_own_usage_id(monkeypatch):
    """A bare bucket key is whatever the install set as `usage_id`: print it."""
    _wire_usage(monkeypatch, _with_buckets())

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "default" in result.output
    # Nothing claims to know what a bare key means, so no parenthetical appears.
    assert "(agent)" not in result.output
    assert "condenser          (condenser)" not in result.output


def test_by_model_shows_the_recorded_name(monkeypatch):
    """5a: a bucket with no recorded model prints the placeholder as recorded."""
    _wire_usage(monkeypatch, _with_buckets())

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--by", "model"])

    assert result.exit_code == 0, result.output
    body = result.output.split("by model")[1]
    # The record says `default`, so that is what the row says: renaming it would
    # invent a model category the record does not have.
    assert "default" in body


def test_json_models_key_uses_the_recorded_name(monkeypatch):
    _wire_usage(monkeypatch, _with_buckets())

    result = CliRunner().invoke(main, ["--json", "conv", "usage", CID[:8]])

    payload = json.loads(result.output)
    assert payload["models"] == {"claude-sonnet-4-5": 1_069_000, "default": 112_000}


# -- pinning the last-turn rule ----------------------------------------------


def _turn_record(*pairs: tuple[str, int, int], context_window: int = 0) -> dict:
    """Buckets of (name, total tokens, last turn's tokens)."""
    return _local(
        *[
            (
                name,
                {
                    "model_name": "m",
                    "accumulated_token_usage": _tokens(
                        total, 0, per_turn_token=turn, context_window=context_window
                    ),
                },
            )
            for name, total, turn in pairs
        ]
    )


def test_the_last_turn_comes_from_the_agents_bucket_however_big_a_task_bucket_is():
    """2.1a: a delegated bucket that outweighs the parent must not donate its turn."""
    record = _turn_record(("default", 1_010, 111), ("task:task_00000001", 9_090, 222))

    found = usage.usage_of(record)

    assert found is not None
    assert found.per_turn_token == 111  # not 222, and not max()
    # The agent bucket is not the biggest one here: 9,090 > 1,010.
    assert found.buckets["task:task_00000001"].total > found.buckets["default"].total


def test_the_last_turn_falls_back_to_the_largest_bucket_without_an_agent_bucket():
    """The fallback is for records with no agent bucket at all."""
    record = _turn_record(("task:task_00000001", 9_090, 222), ("task:task_00000002", 100, 5))

    found = usage.usage_of(record)

    assert found is not None
    assert found.per_turn_token == 222


def test_the_agent_bucket_wins_whichever_order_it_arrives_in():
    """The rule is the bucket's name, not its position in the map."""
    record = _turn_record(("task:task_00000001", 9_090, 222), ("default", 1_010, 111))

    found = usage.usage_of(record)

    assert found is not None
    assert found.per_turn_token == 111


def test_the_context_line_and_the_json_agree_on_the_last_turn(monkeypatch):
    record = _turn_record(
        ("default", 1_010, 111), ("task:task_00000001", 9_090, 222), context_window=1_000_000
    )
    _wire_usage(monkeypatch, record)

    text = CliRunner().invoke(main, ["conv", "usage", CID[:8]])
    payload = json.loads(CliRunner().invoke(main, ["--json", "conv", "usage", CID[:8]]).output)

    assert text.exit_code == 0, text.output
    assert "111 last turn" in text.output
    assert "222" not in text.output.split("by bucket")[0]
    assert payload["usage"]["per_turn_token"] == 111


def test_a_turnless_default_does_not_shadow_an_agent_that_has_one():
    """5.1: the rule looks at whether the bucket records a turn, not just its name."""
    record = _turn_record(
        ("default", 1_010, 0), ("agent", 1_020, 111), ("task:task_00000001", 9_090, 222)
    )

    found = usage.usage_of(record)

    assert found is not None
    assert found.per_turn_token == 111  # the agent's, not the hidden 0 and not 222


def test_the_conversations_own_bucket_wins_over_a_shaped_session():
    """The own bucket is chosen by shape, not by a name an install may not use.

    `task:` is a delegated sub-agent, so its turn is not the parent's; whatever
    the install calls its own LLM (`my-agent` here, not `default`) is.
    """
    record = _turn_record(("task:task_00000001", 9_090, 222), ("my-agent", 1_010, 333))

    found = usage.usage_of(record)

    assert found is not None
    assert found.per_turn_token == 333


def test_the_first_own_bucket_with_a_turn_wins():
    """Two unshaped buckets: the first that records a turn, so the pick is stable."""
    record = _turn_record(("my-agent", 1_010, 0), ("second-agent", 1_020, 444))

    found = usage.usage_of(record)

    assert found is not None
    assert found.per_turn_token == 444


def test_a_zero_turn_drops_the_clause_instead_of_borrowing_a_subagents():
    """Step 2: an agent bucket with no turn means no turn is claimed at all."""
    record = _turn_record(
        ("default", 1_010, 0), ("task:task_00000001", 9_090, 222), context_window=1_000_000
    )

    found = usage.usage_of(record)

    assert found is not None
    assert found.per_turn_token == 0
    # And the line says only what it knows: no `last turn` beside the window.
    from oh.cli.conv_read import _context_line

    assert _context_line(found) == "1M window"


def test_conversation_json_omits_usage_for_a_record_without_it():
    data = conversation_json(Conversation(id=CID, raw={"id": CID}), "local")

    assert "usage" not in data


def test_conversation_json_keeps_an_unpriced_cost_null():
    record = _cloud(cost=0.0, split={}, prompt=2_410_322, completion=96_211)

    data = conversation_json(Conversation(id=CID, raw=record), "cloud")

    assert data["usage"]["cost"] is None
    assert data["usage"]["tokens"]["prompt"] == 2_410_322


# -- money that must not read as zero ----------------------------------------


def test_a_price_too_small_for_four_decimals_prints_as_a_bound():
    """S1: `$0.0000` is the zero this module promises never to print."""
    record = _cloud(cost=0.00004, split={"USD": 0.00004}, prompt=10, completion=1)

    found = usage.usage_of(record)

    assert found is not None
    assert found.priced
    assert found.money() == "<$0.0001 USD"
    assert "$0.0000" not in found.summary()
    # The JSON still carries the real amount, to six decimals.
    assert found.as_dict()["cost"] == {"amount": 0.00004, "currency": "USD"}


def test_a_price_at_the_smallest_printable_step_prints_plainly():
    found = usage.usage_of(_cloud(cost=0.0001, split={"USD": 0.0001}, prompt=10, completion=1))

    assert found is not None
    assert found.money() == "$0.0001 USD"


def test_a_non_usd_price_too_small_for_four_decimals_prints_as_a_bound():
    found = usage.usage_of(_cloud(cost=0.00002, split={"EUR": 0.00002}, prompt=10, completion=1))

    assert found is not None
    assert found.money() == "<0.0001 EUR"


def test_a_mixed_record_applies_the_bound_per_currency():
    """R1: a sub-cent component must not smuggle `0.0000` back into the mixed list."""
    record = _cloud(cost=2.0, split={"USD": 0.00004, "EUR": 2.0}, prompt=10, completion=1)

    found = usage.usage_of(record)

    assert found is not None
    assert found.money() == "EUR 2.0000 + USD <0.0001"
    assert "0.0000 USD" not in found.money()
    assert "USD 0.0000" not in found.summary()


def test_a_mixed_record_without_sub_cent_parts_is_unchanged():
    record = _cloud(cost=3.0, split={"USD": 1.0, "EUR": 2.0}, prompt=10, completion=1)

    found = usage.usage_of(record)

    assert found is not None
    assert found.money() == "EUR 2.0000 + USD 1.0000"


# -- a corrupt record is data, not a crash ----------------------------------


def test_a_record_with_unreadable_counters_still_renders():
    """M1: a re-typed field must not be the reason a read tracebacks."""
    record = {
        "stats": {
            "usage_to_metrics": {
                "default": {
                    "accumulated_token_usage": {"prompt_tokens": "2.5", "completion_tokens": None},
                    "cost_by_currency": {"USD": "cheap"},
                }
            }
        }
    }

    found = usage.usage_of(record)

    assert found is None  # nothing readable and no money: no usage to show


def test_a_record_whose_counters_are_strings_of_digits_is_read():
    record = {"metrics": {"accumulated_token_usage": {"prompt_tokens": "42"}}}

    found = usage.usage_of(record)

    assert found is not None
    assert found.tokens.prompt == 42


def test_a_conversation_with_a_corrupt_record_still_shows(monkeypatch):
    """M1, end to end: `conv show` prints, it does not traceback."""
    record = {
        "id": CID,
        "stats": {
            "usage_to_metrics": {"default": {"accumulated_token_usage": {"prompt_tokens": "2.5"}}}
        },
    }
    _wire(monkeypatch, record)

    result = CliRunner().invoke(main, ["conv", "show", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "Traceback" not in result.output
    assert "usage" not in result.output


# -- the SDK's own scale -----------------------------------------------------


def test_abbr_carries_into_the_next_unit_instead_of_printing_1000k():
    assert usage.abbr(999) == "999"
    assert usage.abbr(999_999) == "1M"
    assert usage.abbr(999_995) == "1M"
    assert usage.abbr(994_000) == "994K"
    assert usage.abbr(999_999_999) == "1B"


def test_conv_show_prints_usage_from_the_record_it_already_read(monkeypatch):
    record = _cloud(
        cost=1.8342,
        split={"USD": 1.8342},
        prompt=2_410_322,
        completion=96_211,
        cache_read=1_870_441,
    )
    target = _wire(monkeypatch, record)

    result = CliRunner().invoke(main, ["conv", "show", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "- usage: 2.51M tok" in result.output
    assert "cache 78%" in result.output
    assert "$1.8342 USD" in result.output
    # Exactly the two calls `conv show` made before usage existed.
    assert target.calls == ["resolve_id", "get"]


def test_conv_show_says_nothing_about_money_for_a_free_model(monkeypatch):
    _wire(monkeypatch, _cloud(cost=0.0, split={}, prompt=2_410_322, completion=96_211))

    result = CliRunner().invoke(main, ["conv", "show", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "- usage: 2.51M tok" in result.output
    assert "$" not in result.output


def test_conv_show_leaves_out_the_row_when_the_record_has_no_usage(monkeypatch):
    target = _wire(monkeypatch, {"id": CID, "title": "old"})

    result = CliRunner().invoke(main, ["conv", "show", CID[:8]])

    assert result.exit_code == 0, result.output
    assert "usage" not in result.output
    assert target.calls == ["resolve_id", "get"]


def test_conv_show_json_carries_usage_without_an_extra_call(monkeypatch):
    target = _wire(monkeypatch, _cloud(cost=0.0, split={}, prompt=10, completion=2))

    result = CliRunner().invoke(main, ["--json", "conv", "show", CID[:8]])

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["usage"]["tokens"]["completion"] == 2
    assert data["usage"]["cost"] is None
    assert target.calls == ["resolve_id", "get"]


def test_usage_survives_a_record_whose_metrics_arrive_as_nulls():
    """A cloud row the webhook has not synced carries the field and no numbers."""
    record = {"id": CID, "metrics": {"accumulated_cost": None, "accumulated_token_usage": None}}

    assert usage.usage_of(record) is None


def test_a_stale_record_still_reports_what_it_has():
    """A hand-built record with only some counters must not throw."""
    record = {"metrics": {"accumulated_token_usage": {"prompt_tokens": 5}}}

    found = usage.usage_of(record)

    assert found is not None
    assert found.tokens.prompt == 5
    assert found.tokens.total == 5
    assert found.money() is None


def test_parse_timestamp_is_untouched_by_this_change():
    """Guard: usage reading must not reinterpret the record's own timestamps."""
    from oh.models import parse_timestamp

    assert parse_timestamp("2026-12-24T09:12:00") == datetime(
        2026, 12, 24, 9, 12, tzinfo=timezone.utc
    )


# -- the window total `oh usage` builds --------------------------------------


def test_total_sums_records_and_counts_what_it_could_not_price():
    priced = usage.usage_of(_cloud(cost=0.5, prompt=1_000, completion=100))
    unpriced = usage.usage_of(_cloud(prompt=400, completion=40))

    total = usage.Total().record(priced).record(unpriced)

    assert total.conversations == 2
    assert total.tokens.total == 1_540
    assert total.priced == 1
    assert total.unpriced == 1
    assert total.unpriced_tokens == 440
    assert total.cost == 0.5
    assert total.money() == "$0.5000 USD"


def test_total_resolves_each_record_before_summing():
    """A mixed window totals its records, not its counters.

    `Tokens.input_tokens` decides LiteLLM-vs-ACP shape per ledger. Applied to the
    *sum* of an ACP record (cached input booked outside `prompt`) and a LiteLLM one
    (cached input inside it), the ACP record's cache is dropped: 610 + 10,010 was
    reported as 10,020. The `--by conversation` rows are one-member totals, so the
    window total has to agree with them.
    """
    acp = usage.Usage(tokens=usage.Tokens(prompt=100, completion=10, cache_read=500))
    litellm = usage.Usage(tokens=usage.Tokens(prompt=10_000, completion=10, cache_read=5_000))

    window = usage.Total().record(acp).record(litellm)

    assert window.tokens.total == acp.tokens.total + litellm.tokens.total
    assert window.tokens.total == 10_620
    # The raw counters still sum, so a `--json` reader sees the real buckets.
    assert window.tokens.cache_read == 5_500
    # And each row on its own is unchanged.
    assert usage.Total().record(acp).tokens.total == 610
    assert usage.Total().record(litellm).tokens.total == 10_010


def test_total_never_adds_unlike_currencies():
    dollars = usage.usage_of(_cloud(split={"USD": 1.0}, prompt=10))
    euros = usage.usage_of(_cloud(split={"EUR": 2.0}, prompt=20))

    total = usage.Total().record(dollars).record(euros)

    assert total.cost is None
    assert total.money() == "EUR 2.0000 + USD 1.0000"
    assert usage.cost_json(total.cost_by_currency)["cost"] is None


def test_total_counts_a_record_with_no_usage_separately():
    total = usage.Total().record(usage.usage_of(_cloud(prompt=5))).record(None)

    assert total.conversations == 1
    assert total.without_usage == 1
    # An unreadable record is not a zeroed one: it must not land in the unpriced
    # count, which would claim it spent tokens nobody could price.
    assert total.unpriced == 1
    assert usage.Total().record(None).unpriced == 0


def test_split_groups_buckets_by_model_and_kind():
    found = usage.usage_of(_with_buckets())

    by_model = usage.split(found, "model")
    by_kind = usage.split(found, "kind")

    assert set(by_model) == {"claude-sonnet-4-5", "default"}
    assert by_model["claude-sonnet-4-5"][0].total == 1_040_000 + 29_000
    assert by_model["default"][0].total == 112_000
    assert set(by_kind) == {"default", "sub-agent", "condenser"}
    assert by_kind["default"][1] == {"USD": 1.5}


def test_split_falls_back_to_the_conversation_model_without_buckets():
    found = usage.usage_of(_cloud(prompt=700, completion=70))

    by_model = usage.split(found, "model", "openhands/deepseek-v4.1-flash")
    by_kind = usage.split(found, "kind")

    assert by_model["openhands/deepseek-v4.1-flash"][0].total == 770
    # One flat snapshot names no kind, so the row is everything, not a guess.
    assert set(by_kind) == {"all"}
    assert by_kind["all"][0].total == 770


def test_split_keeps_each_models_own_money():
    """A bucket's ledger is that session's spend, so a model's total is their sum."""
    found = usage.usage_of(_with_buckets())

    by_model = usage.split(found, "model")

    assert by_model["claude-sonnet-4-5"][1] == {"USD": 1.55}
    assert by_model["default"][1] == {"USD": 0.3}
    # The parts add up to the record's own total, so nothing is dropped or doubled.
    assert found.cost_by_currency == {"USD": 1.85}
    assert sum(money["USD"] for _tokens, money in by_model.values()) == 1.85


def test_conv_usage_shows_each_rows_own_money(monkeypatch):
    """A bucket's ledger is its own, so a row's cost is that bucket's spend."""
    _wire_usage(monkeypatch, _with_buckets())

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--by", "bucket"])

    assert result.exit_code == 0, result.output
    body = result.output.split("by bucket")[1]
    assert "$1.5000 USD" in body  # the agent's own bucket
    assert "$0.3000 USD" in body  # the delegated bucket
    assert "$0.0500 USD" in body  # the condenser


def test_conv_usage_drops_a_row_that_spent_nothing(monkeypatch):
    record = _local(
        ("default", _bucket("m", 1_000, 100, cost=0.25)),
        ("resolution_judge", _bucket("m", 0, 0)),
    )
    _wire_usage(monkeypatch, record)

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--by", "bucket"])

    assert result.exit_code == 0, result.output
    assert "default" in result.output
    # A bucket with no tokens is not a row of the table.
    assert "resolution_judge" not in result.output


def test_conv_usage_json_groups_carry_money(monkeypatch):
    _wire_usage(monkeypatch, _with_buckets())

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--by", "model", "--json"])

    payload = json.loads(result.output)
    assert payload["by"] == "model"
    groups = {row["key"]: row for row in payload["groups"]}
    assert groups["claude-sonnet-4-5"]["cost"] == {"amount": 1.55, "currency": "USD"}
    assert groups["default"]["cost"] == {"amount": 0.3, "currency": "USD"}
    # `models` keeps its old shape: a count per model, not an object.
    assert payload["models"] == {"claude-sonnet-4-5": 1_069_000, "default": 112_000}


def test_conv_usage_json_has_no_groups_unless_by_was_asked(monkeypatch):
    _wire_usage(monkeypatch, _with_buckets())

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--json"])

    payload = json.loads(result.output)
    assert "by" not in payload and "groups" not in payload


def test_conv_usage_says_where_the_money_came_from(monkeypatch):
    """Once, under the table: the record does not say which figure was billed."""
    _wire_usage(monkeypatch, _with_buckets())

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--by", "bucket"])

    assert result.output.count("estimated from model pricing") == 1


def test_conv_usage_says_nothing_about_estimates_when_unpriced(monkeypatch):
    record = _local(("default", _bucket("m", 1_000, 100)))
    _wire_usage(monkeypatch, record)

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--by", "bucket"])

    assert result.exit_code == 0, result.output
    assert "$" not in result.output
    assert "estimated from model pricing" not in result.output


# -- conv usage --by day -----------------------------------------------------


def _stats_event(when: str, prompt: int, completion: int = 0, cost: float | None = None) -> dict:
    bucket = {"accumulated_token_usage": {"prompt_tokens": prompt, "completion_tokens": completion}}
    if cost is not None:
        bucket["accumulated_cost"] = cost
        bucket["cost_by_currency"] = {"USD": cost}
    return {
        "kind": "ConversationStateUpdateEvent",
        "key": "stats",
        "timestamp": when,
        "value": {"usage_to_metrics": {"default": bucket}},
    }


def _local_day(when: str) -> str:
    """The local calendar day a UTC timestamp lands on — the day a row is named for.

    The series is local wall-clock, so a test cannot hardcode a date: CI runs in
    UTC and a developer's machine does not.
    """
    return datetime.fromisoformat(when.replace("Z", "+00:00")).astimezone().date().isoformat()


def test_conv_usage_by_day_splits_a_conversation_across_days(monkeypatch):
    record = _local(("default", _bucket("m", 31_000_000, 1_010_000, cost=0.048)))
    stats = [
        _stats_event("2026-11-11T02:00:00+00:00", 1_000, 100, 0.010),
        _stats_event("2026-11-11T03:00:00+00:00", 30_000_000, 1_000_000, 0.045),
        _stats_event("2026-11-12T02:00:00+00:00", 31_000_000, 1_010_000, 0.048),
    ]
    target = _wire_usage(monkeypatch, record)
    target.stats = stats

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--by", "day"])

    assert result.exit_code == 0, result.output
    body = result.output.split("by day")[1]
    # Two local days, the baseline row, and shares that add up with it.
    assert "before first snapshot" in body
    assert _local_day("2026-11-11T03:00:00+00:00") in body
    assert _local_day("2026-11-12T02:00:00+00:00") in body
    assert "$0.0480 USD" in result.output  # the conversation total still leads


def test_conv_usage_by_day_json_carries_the_series_and_the_baseline(monkeypatch):
    record = _local(("default", _bucket("m", 31_000_000, 1_010_000, cost=0.048)))
    stats = [
        _stats_event("2026-11-11T02:00:00+00:00", 1_000, 100, 0.010),
        _stats_event("2026-11-11T03:00:00+00:00", 30_000_000, 1_000_000, 0.045),
        _stats_event("2026-11-12T02:00:00+00:00", 31_000_000, 1_010_000, 0.048),
    ]
    target = _wire_usage(monkeypatch, record)
    target.stats = stats

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--by", "day", "--json"])

    payload = json.loads(result.output)
    assert payload["by"] == "day"
    assert payload["baseline"]["tokens"]["total"] == 1_100
    days = {row["date"]: row for row in payload["days"]}
    assert set(days) == {
        _local_day("2026-11-11T03:00:00+00:00"),
        _local_day("2026-11-12T02:00:00+00:00"),
    }
    # Days plus baseline reconcile with the record's own total.
    total = sum(row["tokens"]["total"] for row in payload["days"])
    assert total + payload["baseline"]["tokens"]["total"] == payload["usage"]["tokens"]["total"]
    # `models` keeps its old shape alongside the new members.
    assert payload["models"] == {"m": 32_010_000}


def test_conv_usage_by_day_dates_a_cloud_record_with_no_snapshots(monkeypatch):
    record = _cloud(cost=1.0, prompt=1_000)
    record["updated_at"] = "2026-12-24T23:17:58Z"
    _wire_usage(monkeypatch, record, kind="cloud")

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--by", "day"])

    assert result.exit_code == 0, result.output
    assert _local_day("2026-12-24T23:17:58Z") in result.output
    assert "updated_at day" in result.output
    # It is one whole-conversation row, not a measured split.
    assert "$1.0000 USD" in result.output


def test_conv_usage_by_day_splits_a_cloud_record_from_its_events(monkeypatch):
    """Cloud records are flat, but their events still carry per-bucket snapshots."""
    record = _cloud(cost=0.048, prompt=31_000_000, completion=1_010_000)
    record["updated_at"] = "2026-11-12T02:04:08Z"
    target = _wire_usage(monkeypatch, record, kind="cloud")
    target.stats = [
        _stats_event("2026-11-11T02:00:00+00:00", 1_000, 100, 0.010),
        _stats_event("2026-11-11T03:00:00+00:00", 30_000_000, 1_000_000, 0.045),
        _stats_event("2026-11-12T02:00:00+00:00", 31_000_000, 1_010_000, 0.048),
    ]

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--by", "day", "--json"])

    payload = json.loads(result.output)
    days = {row["date"]: row for row in payload["days"]}
    assert set(days) == {
        _local_day("2026-11-11T03:00:00+00:00"),
        _local_day("2026-11-12T02:00:00+00:00"),
    }
    assert all(row["dated"] is False for row in days.values())


def test_conv_usage_by_day_on_a_record_with_no_snapshots(monkeypatch):
    record = _local(("default", _bucket("m", 1_000, 100, cost=0.25)))
    _wire_usage(monkeypatch, record)

    result = CliRunner().invoke(main, ["conv", "usage", CID[:8], "--by", "day"])

    assert result.exit_code == 0, result.output
    assert "by day unavailable" in result.output

"""Per-day usage: the delta series and the baseline it leaves behind."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from oh import days, usage


def _snapshot(prompt: int, completion: int = 0, cost: float | None = None) -> dict:
    bucket = {"accumulated_token_usage": {"prompt_tokens": prompt, "completion_tokens": completion}}
    if cost is not None:
        bucket["accumulated_cost"] = cost
        bucket["cost_by_currency"] = {"USD": cost}
    return {"usage_to_metrics": {"default": bucket}}


def _event(when: datetime, prompt: int, completion: int = 0, cost: float | None = None) -> dict:
    return {
        "kind": "ConversationStateUpdateEvent",
        "key": "stats",
        "timestamp": when.isoformat(),
        "value": _snapshot(prompt, completion, cost),
    }


def _local(day: int, hour: int = 12, minute: int = 0) -> datetime:
    """A local wall-clock instant, as an aware datetime."""
    return datetime(2026, 11, day, hour, minute, tzinfo=datetime.now().astimezone().tzinfo)


def test_day_series_reconciles_with_the_record_total():
    events = [
        _event(_local(10), 1_000, 100, 0.10),
        _event(_local(11), 5_000, 500, 0.50),
        _event(_local(11, 13), 8_000, 800, 0.80),
    ]

    series = days.day_series(events)

    # The last snapshot's cumulative is what the record reports; days plus the
    # baseline must equal it, in tokens and in money.
    assert series.total == 8_800
    assert series.cost_by_currency == {"USD": 0.80}
    assert series.baseline.total == 1_100
    assert sum(day.total for day in series.days) + series.baseline.total == 8_800
    money = sum(sum(day.cost_by_currency.values()) for day in series.days) + sum(
        series.baseline_cost.values()
    )
    assert round(money, 6) == 0.80


def test_a_multi_day_conversation_splits_by_local_day():
    """`2f4bd7e0`'s shape: a burst on one day, a smaller one after midnight."""
    events = [
        _event(_local(10, 20), 1_000, 100, 0.010),
        _event(_local(10, 21), 30_000_000, 1_000_000, 0.045),
        _event(_local(11, 20), 31_000_000, 1_010_000, 0.048),
    ]

    series = days.day_series(events)

    assert [day.date for day in series.days] == ["2026-11-11", "2026-11-10"]
    by_date = {day.date: day for day in series.days}
    assert by_date["2026-11-10"].total == 30_000_000 + 1_000_000 - 1_100
    assert by_date["2026-11-11"].total == 1_000_000 + 10_000
    assert round(by_date["2026-11-10"].cost_by_currency["USD"], 6) == 0.035
    assert round(by_date["2026-11-11"].cost_by_currency["USD"], 6) == 0.003


def test_a_single_day_conversation_has_one_row():
    """`ffb941ec`'s shape: everything happened in one sitting."""
    start = _local(13, 23)
    events = [
        _event(start, 1_000),
        _event(start + timedelta(minutes=2), 20_000),
        _event(start + timedelta(minutes=4), 30_000),
    ]

    series = days.day_series(events)

    assert len(series.days) == 1
    assert series.days[0].date == "2026-11-13"
    assert series.days[0].total == 29_000
    assert series.baseline.total == 1_000


def test_a_snapshot_after_local_midnight_lands_on_the_new_day():
    """The day is the machine's, so 00:30 local is the new date even in UTC."""
    before = _local(11, hour=23, minute=50)
    after = _local(12, hour=0, minute=10)
    events = [_event(before, 1_000), _event(after, 4_000)]

    series = days.day_series(events)

    assert [day.date for day in series.days] == ["2026-11-12"]
    assert series.days[0].total == 3_000


def test_the_first_snapshot_is_a_baseline_not_a_day():
    series = days.day_series([_event(_local(10), 12_345)])

    assert series.days == []
    assert series.baseline.total == 12_345
    assert series.snapshots == 1


def test_a_reset_never_makes_a_negative_day():
    """A fork or condenser rewrite can move the counter backwards."""
    events = [
        _event(_local(10), 10_000, 1_000, 1.0),
        _event(_local(11), 2_000, 200, 0.2),
    ]

    series = days.day_series(events)

    assert series.days == []  # the later snapshot grew nothing
    assert series.baseline.total == 11_000


def test_no_snapshots_means_no_rows():
    series = days.day_series([])

    assert series.days == []
    assert series.baseline.total == 0
    assert series.snapshots == 0


def test_events_arrive_newest_first_and_are_sorted():
    later = _event(_local(11), 9_000)
    earlier = _event(_local(10), 3_000)

    series = days.day_series([later, earlier])

    assert series.baseline.total == 3_000
    assert series.days[0].date == "2026-11-11"


def test_snapshot_totals_reads_both_shapes():
    plain = _snapshot(1_000, 100)
    wrapped = {"stats": plain}

    assert usage.snapshot_totals(plain)[0].total == 1_100
    assert usage.snapshot_totals(wrapped)[0].total == 1_100
    assert usage.snapshot_totals({})[0].total == 0


def test_days_are_sorted_newest_first():
    events = [
        _event(_local(9), 1_000),
        _event(_local(10), 2_000),
        _event(_local(11), 3_000),
    ]

    series = days.day_series(events)

    # The earliest snapshot is the baseline, so it is not a day row.
    assert [day.date for day in series.days] == ["2026-11-11", "2026-11-10"]


def test_the_series_carries_a_truncation_flag_for_the_caller():
    series = days.day_series([_event(_local(10), 1_000)])
    from dataclasses import replace

    assert replace(series, truncated=True).truncated is True


def test_utc_timestamps_are_rendered_in_local_days():
    """A UTC instant near midnight is the previous or next local date."""
    when = datetime(2026, 11, 11, 3, 0, tzinfo=timezone.utc)

    series = days.day_series([_event(when, 1_000), _event(when + timedelta(hours=1), 2_000)])

    expected = (when + timedelta(hours=1)).astimezone().date().isoformat()
    assert series.days[0].date == expected

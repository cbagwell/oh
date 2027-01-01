"""The budget shapes: what each figure means, and what must never be printed."""

import pytest

from oh.budget import Budget, Credits, Member, Report, available, money, number


def test_money_keeps_two_places_for_a_cap_and_four_for_a_spend():
    assert money(20.0) == "$20.00"
    assert money(11.25652981993599, places=4) == "$11.2565"
    assert money(None) == "-"


def test_money_prints_a_zero_balance_but_bounds_a_fraction_of_a_cent():
    """A balance of nothing is the fact that stops you; a sub-cent spend is not zero."""
    assert money(0.0) == "$0.00"
    assert money(0.004) == "<$0.01"
    assert money(-0.004) == "<$0.01"


def test_number_reads_the_string_the_credits_route_sends():
    assert number("8.74") == pytest.approx(8.74)
    assert number(3) == pytest.approx(3.0)
    assert number(3.5) == pytest.approx(3.5)


def test_number_rejects_what_is_not_a_figure():
    """A bool is an int in Python, and a null is "never observed", not a zero."""
    assert number(None) is None
    assert number(True) is None
    assert number("") is None
    assert number("n/a") is None


def test_me_block_computes_left_and_keeps_the_cycle():
    block = Budget.from_me(
        {
            "enabled": True,
            "monthly_limit": 20.0,
            "current_spend": 3.5,
            "cycle_start_at": "2027-01-01T00:00:00Z",
            "cycle_end_at": "2027-02-01T00:00:00Z",
            "spend_status": "live",
            "org_monthly_limit": 50.0,
            "org_current_spend": 9.1,
        }
    )
    assert block.left == pytest.approx(16.5)
    assert block.of_budget == pytest.approx(0.175)
    assert block.org_limit == pytest.approx(50.0)


def test_a_disabled_budget_has_no_left_to_compute():
    block = Budget.from_me({"enabled": True, "is_disabled": True, "current_spend": 3.5})
    assert block.is_disabled is True
    assert block.left is None


def test_org_block_reads_the_configured_cap_and_the_policy_state():
    block = Budget.from_org(
        {
            "enabled": True,
            "monthly_limit": 200.0,
            "current_spend": 100.0,
            "reset_day": 1,
            "unmapped_spend": 0.5,
            "unmapped_member_count": 2,
            "reconciliation_state": "degraded",
            "budget_policy_matches": False,
            "default_user_monthly_limit": 5.0,
        }
    )
    assert block.limit == pytest.approx(200.0)
    assert block.left == pytest.approx(100.0)
    assert block.reset_day == 1
    assert block.budget_policy_matches is False
    assert block.reconciliation_state == "degraded"


def test_the_gateways_climbing_cap_never_becomes_a_limit():
    """`team_max_budget` is `cycle_start_spend + monthly_limit`, so it grows monthly.

    Month three of a 200/month allowance with 200 already spent per cycle reads
    400 there; the block must keep the configured 200 and ignore the rest.
    """
    block = Budget.from_org(
        {
            "enabled": True,
            "monthly_limit": 200.0,
            "current_spend": 100.0,
            "team_max_budget": 400.0,
            "applied_team_max_budget": 400.0,
            "desired_team_max_budget": 200.0,
            "budget_policy_matches": False,
        }
    )
    assert block.limit == pytest.approx(200.0)
    assert block.left == pytest.approx(100.0)
    assert "400" not in repr(block.json())
    assert "team_max_budget" not in block.json()


def test_a_spend_over_the_cap_keeps_a_negative_left_for_the_caller_to_phrase():
    block = Budget.from_org({"enabled": True, "monthly_limit": 5.0, "current_spend": 5.02})
    assert block.left == pytest.approx(-0.02)


def test_credits_block_prefers_the_billing_route_and_falls_back_to_the_row():
    row = {"lifetime_spend": 11.25, "current_budget": 8.7364}
    assert Credits.from_financial(row, 8.74).credits == pytest.approx(8.74)
    assert Credits.from_financial(row, None).credits == pytest.approx(8.7364)


def test_credits_block_has_no_limit_to_print():
    """The allocation is spend plus balance, so it is not a figure of its own."""
    block = Credits.from_financial({"lifetime_spend": 11.25, "max_budget": 19.99}, 8.74)
    assert block.json() == {
        "lifetime_spend": 11.25,
        "team_lifetime_spend": None,
        "credits": 8.74,
        "spend_status": None,
    }
    # The member route sends no observation time, so no key pretends it has one.
    assert "spend_observed_at" not in block.json()


def test_a_lifetime_member_row_has_no_allocation_and_names_its_own_fields():
    member = Member.from_financial(
        {"user_id": "u1", "email": "a@example.com", "lifetime_spend": 2.0, "current_budget": 8.0}
    )
    assert member.limit is None
    assert member.json() == {
        "user_id": "u1",
        "email": "a@example.com",
        "name": None,
        "basis": "lifetime",
        "lifetime_spend": 2.0,
        "credits": 8.0,
    }


def test_a_cycle_member_row_carries_the_effective_limit_and_the_override_flag():
    member = Member.from_org_user(
        {
            "user_id": "u1",
            "user_email": "a@example.com",
            "current_spend": 4.0,
            "monthly_limit": 5.0,
            "effective_monthly_limit": 40.0,
            "is_override": True,
        }
    )
    assert member.effective_limit == pytest.approx(40.0)
    assert member.left == pytest.approx(36.0)
    assert member.json()["is_override"] is True
    assert member.json()["limit"] == pytest.approx(5.0)


def test_report_json_keeps_the_two_shapes_apart():
    credits = Report(view="credits", credits=Credits.from_financial({"lifetime_spend": 1.0}, 2.0))
    payload = credits.json(host="cloud", kind="cloud", with_members=False)
    assert payload["view"] == "credits"
    assert payload["credits"]["lifetime_spend"] == pytest.approx(1.0)
    assert payload["me"] is None
    assert "users" not in payload

    cycle = Report(
        view="budget",
        me=Budget.from_me({"enabled": True, "monthly_limit": 5.0, "current_spend": 1.0}),
    )
    payload = cycle.json(host="cloud", kind="cloud", with_members=True)
    assert payload["me"]["left"] == pytest.approx(4.0)
    assert payload["users"] == []


def test_available_is_the_tighter_of_the_two_caps():
    me = Budget.from_me({"enabled": True, "monthly_limit": 20.0, "current_spend": 3.5})
    org = Budget.from_org({"enabled": True, "monthly_limit": 50.0, "current_spend": 9.1})
    assert available(me, org) == pytest.approx(16.5)

    tight_org = Budget.from_org({"enabled": True, "monthly_limit": 50.0, "current_spend": 45.0})
    assert available(me, tight_org) == pytest.approx(5.0)


def test_available_needs_both_sides_before_calling_a_figure_the_tighter_one():
    """One known cap is not a `min`: no line beats a number that is not one."""
    me = Budget.from_me({"enabled": True, "monthly_limit": 20.0, "current_spend": 3.5})
    uncapped_org = Budget.from_org({"enabled": True, "monthly_limit": None, "current_spend": None})
    assert available(me, uncapped_org) is None
    assert available(me, None) is None
    assert available(None, None) is None


def test_available_floors_an_over_cap_side_at_zero():
    me = Budget.from_me({"enabled": True, "monthly_limit": 5.0, "current_spend": 5.02})
    org = Budget.from_org({"enabled": True, "monthly_limit": 50.0, "current_spend": 9.1})
    assert me.left is not None and me.left < 0
    assert available(me, org) == 0.0


def test_available_is_none_when_the_member_has_no_cap_of_their_own():
    me = Budget.from_me({"enabled": True, "is_disabled": True, "monthly_limit": 20.0})
    org = Budget.from_org({"enabled": True, "monthly_limit": 50.0, "current_spend": 9.1})
    assert me.left is None
    assert available(me, org) is None


def test_report_available_reaches_the_json():
    report = Report(
        view="budget",
        me=Budget.from_me({"enabled": True, "monthly_limit": 20.0, "current_spend": 3.5}),
        org=Budget.from_org({"enabled": True, "monthly_limit": 50.0, "current_spend": 9.1}),
    )
    payload = report.json(host="cloud", kind="cloud", with_members=False)
    assert payload["available"] == pytest.approx(16.5)

    credits = Report(view="credits", credits=Credits.from_financial({"lifetime_spend": 1.0}, 2.0))
    assert credits.json(host="cloud", kind="cloud", with_members=False)["available"] is None

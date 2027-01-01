"""Budget and credit shapes, and what each figure means.

Two sources answer "what is left", and they are not the same question. An
Enterprise deployment configures a monthly budget and reports a cycle-to-date
spend (`/budgets/me`, `/budgets`); the hosted service allocates credits and
reports a lifetime spend against them (`/members/financial`, `/billing/credits`).
Both read LiteLLM's ledger rather than the conversation records, so neither loses
a conversation the user deleted — and neither can be split by day or by
conversation, which is why `oh budget` carries no conversation list.

Everything here is pure: the routes live on `CloudTarget`, the command in
`oh/cli/budget.py`.
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: LiteLLM budgets and credits are dollars; the wire carries no currency code.
CURRENCY = "USD"


def money(amount: float | None, *, places: int = 2) -> str:
    """`$11.26`, `$11.2565` at four places, `<$0.01` under a cent, or `-` for none.

    A budget amount is a fact even at zero — `$0.00` left is what stops you, not a
    missing price — so this differs from `usage.money_text`, which refuses to print
    a zero because there it would mean "unpriced". Two places suit a cap and a
    balance; a lifetime spend keeps the four `oh` prints costs at.
    """
    if amount is None:
        return "-"
    if amount and round(abs(amount), places) == 0:
        return f"<${10**-places:.{places}f}"
    return f"${amount:,.{places}f}"


def number(value: object) -> float | None:
    """A JSON number or numeric string, or None — a bool and a blank are no figure.

    `/billing/credits` sends its amount as a string (`"8.74"`), while the budget
    routes send numbers, so both have to read.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def text(value: object) -> str | None:
    """A non-empty string field, or None."""
    return value if isinstance(value, str) and value else None


def left(limit: float | None, spent: float | None) -> float | None:
    """`limit - spent`, or None when either figure is missing.

    Kept negative when the spend went over: that is a fact, and the caller says
    `over by $X` rather than clamping it to a `$0.00` left that would read as
    "nothing to spend" when the truth is "nothing left and then some".
    """
    if limit is None or spent is None:
        return None
    return round(limit - spent, 6)


@dataclass(frozen=True)
class Budget:
    """One block: what was spent, the cap it is measured against, and the cycle."""

    #: `cycle` for an Enterprise budget (resets on `reset_day`), `lifetime` for
    #: the hosted credits view (a running total against an allocation).
    basis: str = "cycle"
    spent: float | None = None
    limit: float | None = None
    left: float | None = None
    cycle_start_at: str | None = None
    cycle_end_at: str | None = None
    spend_status: str | None = None
    spend_observed_at: str | None = None
    is_override: bool = False
    is_disabled: bool = False
    limit_updated_at: str | None = None
    # Org block only: the policy behind the cap, and what it does not account for.
    reset_day: int | None = None
    default_user_monthly_limit: float | None = None
    unmapped_spend: float | None = None
    unmapped_member_count: int | None = None
    reconciliation_state: str | None = None
    #: Whether the policy the console holds and the one the gateway enforces agree.
    #: Kept as a boolean on purpose: the two dollar figures behind it are the
    #: gateway's climbing lifetime cap (`cycle_start_spend + monthly_limit`), which
    #: grows every cycle and must never be printed as if it were a limit.
    budget_policy_matches: bool | None = None
    org_spent: float | None = None
    org_limit: float | None = None

    @property
    def of_budget(self) -> float | None:
        """The share of the cap spent, as a fraction; None when a figure is missing."""
        if self.spent is None or not self.limit:
            return None
        return self.spent / self.limit

    @classmethod
    def from_me(cls, payload: dict) -> Budget:
        """`/budgets/me`: the caller's own cycle, with the org's totals alongside."""
        spent = number(payload.get("current_spend"))
        limit = number(payload.get("monthly_limit"))
        disabled = bool(payload.get("is_disabled"))
        return cls(
            spent=spent,
            limit=limit,
            left=None if disabled else left(limit, spent),
            cycle_start_at=text(payload.get("cycle_start_at")),
            cycle_end_at=text(payload.get("cycle_end_at")),
            spend_status=text(payload.get("spend_status")),
            spend_observed_at=text(payload.get("spend_observed_at")),
            is_override=bool(payload.get("is_override")),
            is_disabled=disabled,
            limit_updated_at=text(payload.get("limit_updated_at")),
            org_spent=number(payload.get("org_current_spend")),
            org_limit=number(payload.get("org_monthly_limit")),
        )

    @classmethod
    def from_org(cls, payload: dict) -> Budget:
        """`/budgets`: the organization's policy, its spend, and its reconciliation."""
        spent = number(payload.get("current_spend"))
        limit = number(payload.get("monthly_limit"))
        reset_day = payload.get("reset_day")
        matches = payload.get("budget_policy_matches")
        return cls(
            spent=spent,
            limit=limit,
            left=left(limit, spent),
            cycle_start_at=text(payload.get("cycle_start_at")),
            cycle_end_at=text(payload.get("cycle_end_at")),
            spend_status=text(payload.get("spend_status")),
            spend_observed_at=text(payload.get("spend_observed_at")),
            reset_day=reset_day if isinstance(reset_day, int) else None,
            default_user_monthly_limit=number(payload.get("default_user_monthly_limit")),
            unmapped_spend=number(payload.get("unmapped_spend")),
            unmapped_member_count=payload.get("unmapped_member_count")
            if isinstance(payload.get("unmapped_member_count"), int)
            else None,
            reconciliation_state=text(payload.get("reconciliation_state")),
            budget_policy_matches=matches if isinstance(matches, bool) else None,
        )

    def json(self) -> dict:
        """The block as `--json` prints it: every figure the server gave, plus the derived ones."""
        percent = self.of_budget
        return {
            "basis": self.basis,
            "spent": self.spent,
            "limit": self.limit,
            "left": self.left,
            "of_budget": round(percent * 100, 1) if percent is not None else None,
            "cycle_start_at": self.cycle_start_at,
            "cycle_end_at": self.cycle_end_at,
            "spend_status": self.spend_status,
            "spend_observed_at": self.spend_observed_at,
            "is_override": self.is_override,
            "is_disabled": self.is_disabled,
            "limit_updated_at": self.limit_updated_at,
            "reset_day": self.reset_day,
            "default_user_monthly_limit": self.default_user_monthly_limit,
            "unmapped_spend": self.unmapped_spend,
            "unmapped_member_count": self.unmapped_member_count,
            "reconciliation_state": self.reconciliation_state,
            "budget_policy_matches": self.budget_policy_matches,
            "org_spent": self.org_spent,
            "org_limit": self.org_limit,
        }


def available(*budgets: Budget | None) -> float | None:
    """The tighter of the caps, and only when every one of them is known.

    LiteLLM enforces the member's cap and the organization's at the same time, so
    what a turn can still spend is the smaller of the two — the figure the
    console's Your Budget page shows (`min(user remaining, org remaining)`).

    A side with no cap, or a figure the server did not report, leaves no second
    number to compare: the smaller of one figure is not a `min`, so the line is
    left out rather than presented as if it were the tightest of two. A side
    already over its cap contributes 0 rather than a negative, which would
    otherwise be the smaller figure and hide the side that really binds.
    """
    if not budgets or any(budget is None or budget.left is None for budget in budgets):
        return None
    return min(max(budget.left, 0.0) for budget in budgets)


@dataclass(frozen=True)
class Credits:
    """The hosted view: a lifetime spend against a prepaid balance.

    Neither figure is a cycle figure, so neither resets — not at the turn of a
    month, and not when credits are added, which moves the balance and leaves the
    spend alone. There is deliberately no cap here: the balance is the cap, and
    printing it beside the other two would only restate `spend + balance`.

    The table shows the balance alone. A member's lifetime spend — and the team's
    total more so — is more than the console tells every member, so both travel
    only in `--json`, where the API already exposes them.
    """

    lifetime_spend: float | None = None
    #: Every member's spend added up. JSON only: printing it in the table would
    #: tell each member what the whole team spends, which is more than the
    #: console shows them.
    team_lifetime_spend: float | None = None
    credits: float | None = None
    #: `live`, `stale` or `unavailable` — the member route's own word for the read
    #: behind the spend figures. It carries no observation time, unlike the
    #: Enterprise budget routes, so there is no `spend_observed_at` here to fill.
    spend_status: str | None = None

    @classmethod
    def from_financial(
        cls,
        row: dict,
        credits: float | None,
        status: str | None = None,
        team_lifetime_spend: float | None = None,
    ) -> Credits:
        """A member row plus `/billing/credits`, the two reads this view needs.

        `credits` comes from the billing route when it answers; the row's
        `current_budget` is the same figure from the list read, and the fallback
        when billing is not configured on the host.
        """
        return cls(
            lifetime_spend=number(row.get("lifetime_spend")),
            team_lifetime_spend=team_lifetime_spend,
            credits=credits if credits is not None else number(row.get("current_budget")),
            spend_status=status,
        )

    def json(self) -> dict:
        return {
            "lifetime_spend": self.lifetime_spend,
            "team_lifetime_spend": self.team_lifetime_spend,
            "credits": self.credits,
            "spend_status": self.spend_status,
        }


@dataclass(frozen=True)
class Member:
    """One per-user row, from the org block or from the member financial list."""

    user_id: str
    email: str | None = None
    name: str | None = None
    spent: float | None = None
    limit: float | None = None
    effective_limit: float | None = None
    left: float | None = None
    disabled: bool = False
    override: bool = False
    basis: str = "cycle"

    @property
    def label(self) -> str:
        return self.email or self.name or self.user_id

    @classmethod
    def from_org_user(cls, payload: dict) -> Member:
        limit = number(payload.get("monthly_limit"))
        effective = number(payload.get("effective_monthly_limit"))
        spent = number(payload.get("current_spend"))
        return cls(
            user_id=str(payload.get("user_id") or ""),
            email=text(payload.get("user_email")),
            name=text(payload.get("user_name")),
            spent=spent,
            limit=limit,
            effective_limit=effective,
            left=left(effective if effective is not None else limit, spent),
            disabled=bool(payload.get("is_disabled")),
            override=bool(payload.get("is_override")),
        )

    @classmethod
    def from_financial(cls, payload: dict) -> Member:
        """A member financial row: lifetime spend and the balance left of it.

        No allocation is kept: on this plane the allocation is exactly the spend
        plus the balance, so printing all three would restate two of them.
        """
        return cls(
            user_id=str(payload.get("user_id") or ""),
            email=text(payload.get("email")),
            spent=number(payload.get("lifetime_spend")),
            left=number(payload.get("current_budget")),
            basis="lifetime",
        )

    def json(self) -> dict:
        """The row under the names its own plane uses, never both."""
        data: dict = {
            "user_id": self.user_id,
            "email": self.email,
            "name": self.name,
            "basis": self.basis,
        }
        if self.basis == "lifetime":
            data["lifetime_spend"] = self.spent
            data["credits"] = self.left
            return data
        data["spent"] = self.spent
        data["limit"] = self.limit
        data["effective_limit"] = self.effective_limit
        data["left"] = self.left
        data["is_disabled"] = self.disabled
        data["is_override"] = self.override
        return data


@dataclass
class Report:
    """Everything one `oh budget` run read, ready to print."""

    view: str = "budget"
    credits: Credits | None = None
    me: Budget | None = None
    org: Budget | None = None
    members: list[Member] = field(default_factory=list)
    members_total: int | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def available(self) -> float | None:
        """What can still be spent under both caps; None unless both are known.

        The proxy enforces both, so one cap alone cannot answer what is spendable:
        a figure that ignored the smaller of the two would be a promise the proxy
        breaks. `available()` returns None when either side is missing a `left`.
        """
        return available(self.me, self.org)

    def json(self, *, host: str, kind: str, with_members: bool) -> dict:
        payload: dict = {
            "host": host,
            "kind": kind,
            "view": self.view,
            "currency": CURRENCY,
            "credits": self.credits.json() if self.credits else None,
            "me": self.me.json() if self.me else None,
            "org": self.org.json() if self.org else None,
            "available": self.available,
            "notes": self.notes,
        }
        if with_members:
            payload["users"] = [member.json() for member in self.members]
            payload["users_total"] = self.members_total
        return payload

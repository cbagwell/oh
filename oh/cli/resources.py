"""Command line interface for `oh`."""

from __future__ import annotations

import json as jsonlib
import re
import shlex
import sys
from calendar import monthrange
from datetime import datetime, timedelta, timezone

import click

from .. import targets, ui
from ..models import (
    API_KEY_LEVEL_ORG_ROLE_GATES,
    API_KEY_LEVEL_ORG_ROLE_PERMISSIONS,
    API_KEY_LEVELS,
    API_KEY_STATUSES,
    api_key_levels_available,
    api_key_status,
    parse_timestamp,
)
from .common import (
    UsageError,
    cloud_target,
    guard_secret,
    handles_errors,
    load_resolved,
    main,
    short_time,
)

SHELLS = ("posix", "fish", "powershell", "cmd")


def _fish_quote(value: str) -> str:
    """fish single quotes: only `\\` and `\\'` are escapes inside them."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _powershell_quote(value: str) -> str:
    """PowerShell single quotes: a literal quote is doubled, nothing else."""
    return "'" + value.replace("'", "''") + "'"


def shell_assignment(shell: str, name: str, value: str) -> str:
    """One exported environment variable, in the syntax of `shell`."""
    if shell == "fish":
        return f"set -gx {name} {_fish_quote(value)}"
    if shell == "powershell":
        return f"$env:{name} = {_powershell_quote(value)}"
    if shell == "cmd":
        # cmd has no quoting that survives every value; the quoted form keeps
        # spaces and & | ^ literal, and a %VAR% reference is the known limit.
        return f'set "{name}={value}"'
    return f"export {name}={shlex.quote(value)}"


def _read_secret_value(value: str | None, stdin: bool) -> str:
    if value is not None:
        return value
    if stdin or not sys.stdin.isatty():
        data = sys.stdin.read()
        if data.strip():
            return data.rstrip("\n")
    prompted = click.prompt("value", hide_input=True)
    if not prompted:
        raise UsageError("no secret value given")
    return prompted


@main.group("secret")
def secret_group() -> None:
    """Manage custom secrets.

    Local hosts share the agent server's store; cloud uses the account's secrets.
    """


@secret_group.command("list")
@click.option("--limit", default=50, show_default=True, type=click.IntRange(min=1))
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def secret_list(ctx: click.Context, limit: int, host_arg: str | None) -> None:
    """List secret names (values are never returned)."""
    as_json = ctx.obj["json"]
    resolved = load_resolved(host_arg)
    with targets.target_for(resolved.host) as target:
        items = target.secrets(limit=limit)

    if as_json:
        click.echo(jsonlib.dumps(items, indent=2))
        return
    if not items:
        ui.warn("no secrets")
        return
    ui.table(
        [ui.Col("NAME", width=32), ui.Col("DESCRIPTION")],
        [
            [
                ui.cell(item.get("name", "-"), ui.ID_STYLE),
                ui.cell(item.get("description") or "-", "dim"),
            ]
            for item in items
        ],
    )


@secret_group.command("set")
@click.argument("name")
@click.option("--value", help="Secret value (prefer stdin or the prompt).")
@click.option("--value-stdin", is_flag=True, help="Read the value from stdin.")
@click.option("--description", help="Human-readable description.")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def secret_set(
    ctx: click.Context,
    name: str,
    value: str | None,
    value_stdin: bool,
    description: str | None,
    host_arg: str | None,
) -> None:
    """Create or update a secret."""
    secret_value = _read_secret_value(value, value_stdin)
    resolved = load_resolved(host_arg)
    with targets.target_for(resolved.host) as target:
        target.set_secret(name, secret_value, description)

    if ctx.obj["json"]:
        click.echo(jsonlib.dumps({"name": name, "set": True}))
    else:
        ui.success(f"stored secret [key]{ui.escape(name)}[/]")


@secret_group.command("unset")
@click.argument("name")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def secret_unset(ctx: click.Context, name: str, yes: bool, host_arg: str | None) -> None:
    """Delete a secret."""
    if not yes and not sys.stdin.isatty():
        raise UsageError("refusing to delete without a confirmation prompt; pass --yes")
    if not yes:
        click.confirm(f"delete secret {name}?", abort=True)
    resolved = load_resolved(host_arg)
    with targets.target_for(resolved.host) as target:
        target.unset_secret(name)

    if ctx.obj["json"]:
        click.echo(jsonlib.dumps({"name": name, "deleted": True}))
    else:
        ui.success(f"removed secret [key]{ui.escape(name)}[/]")


@main.group("key")
def key_group() -> None:
    """Manage OpenHands Cloud API keys.

    These are access tokens for the cloud API (what `oh auth login --api-key` and
    OH_TOKEN accept), not LLM provider keys.
    """


def _org_cell(item: dict) -> tuple[str, str]:
    """Which org a key is bound to: its name, its id, or `all orgs` when unbound.

    Unbound is the case worth noticing — that key follows the account's current
    organization, which the web UI can change — so it is marked, never blank.
    """
    org_id = item.get("org_id")
    if org_id is None:
        return "all orgs", ui.ATTENTION_STYLE
    return str(item.get("org_name") or org_id), ui.META_STYLE


@key_group.command("list")
@click.option(
    "--status",
    "status_filter",
    type=click.Choice(API_KEY_STATUSES),
    help="Only keys in this state (as the cloud UI shows it).",
)
@click.option(
    "--ids",
    "ids_only",
    is_flag=True,
    help="Print ids only, one per line, for shell loops (no jq needed).",
)
@click.option("--wide", is_flag=True, help="Show every column regardless of terminal width.")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def key_list(
    ctx: click.Context,
    status_filter: str | None,
    ids_only: bool,
    wide: bool,
    host_arg: str | None,
) -> None:
    """List API keys, newest first."""
    as_json = ctx.obj["json"]
    if ids_only and as_json:
        raise UsageError("--ids and --json are different outputs; pick one")
    resolved = load_resolved(host_arg)
    with cloud_target(resolved, "API keys") as target:
        items = target.api_keys()
        # Names are resolved only where they are shown: `--ids` never needs them,
        # and an unreadable org list still leaves the id saying which org.
        org_names = (
            target.organization_names()
            if not ids_only and any(item.get("org_id") for item in items)
            else {}
        )

    # The server has no filter and no status column: both are derived here, the
    # same way the cloud UI derives them. `org_name` is resolved for display and
    # added to `--json` alongside the untouched `org_id`.
    keys = [
        {
            **item,
            "status": api_key_status(item),
            "org_name": org_names.get(str(item.get("org_id"))) if item.get("org_id") else None,
        }
        for item in items
    ]
    keys.sort(key=lambda item: item.get("id") or 0, reverse=True)
    if status_filter:
        keys = [item for item in keys if item["status"] == status_filter]

    if ids_only:
        for item in keys:
            click.echo(item.get("id"))
        return
    if as_json:
        click.echo(jsonlib.dumps(keys, indent=2))
        return
    if not keys:
        ui.warn("no API keys" + (f" in status {status_filter}" if status_filter else ""))
        return

    width = ui.console.width
    # Six columns fit 110 characters (by borrowing a little from NAME) and eight
    # need 150, so at 110-149 the access columns take the two slots CREATED and
    # LAST USED used to hold; `--wide` shows all eight at any width. A key with
    # no org binding is the surprising case, so when the column is hidden the
    # hint below the table names it rather than letting it go blank.
    show_access = wide or width >= 110
    show_times = wide or width >= 150
    cols = [ui.Col("ID", width=8), ui.Col("NAME")]
    if show_access:
        cols += [ui.Col("LEVEL", width=18), ui.Col("ORG", width=16)]
    cols += [ui.Col("STATUS", width=8), ui.Col("EXPIRES", width=16)]
    if show_times:
        cols.append(ui.Col("CREATED", width=16))
        cols.append(ui.Col("LAST USED", width=16))
    # NAME takes what is left, never more than it held before the new columns.
    cols[1] = ui.Col("NAME", width=min(36, ui.budget(cols, minimum=24)) if show_access else 36)
    rows = []
    for item in keys:
        values = {
            "ID": ui.cell(str(item.get("id", "-")), ui.ID_STYLE),
            "NAME": item.get("name") or "-",
            "LEVEL": (item.get("token_role") or "-", ui.META_STYLE),
            "ORG": _org_cell(item),
            "STATUS": ui.cell(item["status"], ui.status_style(item["status"])),
            "EXPIRES": (short_time(item.get("expires_at")), ui.META_STYLE),
            "CREATED": (short_time(item.get("created_at")), ui.META_STYLE),
            "LAST USED": (short_time(item.get("last_used_at")), ui.META_STYLE),
        }
        rows.append([values[col.header] for col in cols])
    # `--wide` promises every column: let the table be as wide as it needs even
    # when the terminal is narrower, instead of ellipsising the columns away.
    ui.table(cols, rows, width=ui.natural_width(cols, 0) if wide else None)
    if not show_access:
        unbound = sum(1 for item in keys if item.get("org_id") is None)
        if unbound:
            noun = "key" if unbound == 1 else "keys"
            ui.hint(f"{unbound} {noun} not bound to an org (all orgs); --wide shows LEVEL and ORG")


_EXPIRE_RE = re.compile(r"^(\d+)([hdwmy])$")
#: Every unit the flag accepts, in the order the help lists them.
_EXPIRE_UNITS = ("h", "d", "w", "m", "y")


def _add_months(when: datetime, months: int) -> datetime:
    """Add calendar months, clamping to the last day when the month is shorter.

    A key made on the 31st should expire on the 30th (or the 28th/29th) rather
    than sliding into the following month, which is what adding days would do.
    """
    index = when.month - 1 + months
    year, month = when.year + index // 12, index % 12 + 1
    return when.replace(year=year, month=month, day=min(when.day, monthrange(year, month)[1]))


def parse_expiry(text: str) -> datetime:
    """Resolve `12h` / `30d` / `2w` / `6m` / `1y` to an instant, counted from now (UTC)."""
    match = _EXPIRE_RE.match(text.strip().lower())
    if not match:
        raise UsageError(
            f"cannot parse --expire {text!r}; use a count and one of "
            f"{', '.join(_EXPIRE_UNITS)} (--expires-at takes a timestamp instead)"
        )
    amount, unit = int(match.group(1)), match.group(2)
    if amount <= 0:
        raise UsageError(f"--expire {text!r} is not in the future")
    now = datetime.now(timezone.utc)
    try:
        if unit == "h":
            return now + timedelta(hours=amount)
        if unit == "d":
            return now + timedelta(days=amount)
        if unit == "w":
            return now + timedelta(weeks=amount)
        return _add_months(now, amount * (12 if unit == "y" else 1))
    except (OverflowError, ValueError) as exc:
        raise UsageError(f"--expire {text!r} is past the last representable date") from exc


def parse_instant(text: str) -> datetime:
    """An ISO-8601 expiry; without an offset it is read as UTC, the way the API reads it."""
    try:
        parsed = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise UsageError(
            f"cannot parse --expires-at {text!r}; use an ISO-8601 timestamp, "
            "e.g. 2027-01-31T00:00:00Z"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    if parsed <= datetime.now(timezone.utc):
        raise UsageError(f"--expires-at {text!r} is not in the future")
    return parsed


def _utc_stamp(value: datetime) -> str:
    """An instant the way `key list` prints one, so two of them compare at a glance."""
    return short_time(value.astimezone(timezone.utc).isoformat())


def _stored_expiry(requested: datetime | None, payload: dict) -> tuple[str, str | None]:
    """The expiry the server stored, and a warning when it is not the one asked for.

    The response describes the row that was persisted; a difference means the
    server overrode the request, which must not pass silently.
    """
    actual_text = payload.get("expires_at")
    actual = parse_timestamp(actual_text)
    if actual is None:
        warning = (
            None
            if requested is None
            else f"the server stored no expiry; asked for {_utc_stamp(requested)} UTC"
        )
        return "never", warning
    if requested is not None and abs((actual - requested).total_seconds()) > 60:
        return short_time(actual_text), (
            f"the server stored {short_time(actual_text)} UTC "
            f"rather than the requested {_utc_stamp(requested)} UTC"
        )
    return short_time(actual_text), None


@key_group.command("create")
@click.argument("name")
@click.option(
    "--access",
    "access",
    metavar="LEVEL",
    help="What the key may do: read_only, agent_runner, automation_builder, "
    "org_auditor, org_admin, provisioner or full_access. Omitted, the server's "
    "own default (full_access) stands.",
)
@click.option(
    "--expire",
    metavar="DURATION",
    help="Lifetime from now, in UTC: 12h, 30d, 2w, 6m, 1y.",
)
@click.option(
    "--expires-at",
    metavar="TIMESTAMP",
    help="Absolute ISO-8601 expiry, e.g. 2027-01-31T00:00:00Z. "
    "A timestamp without an offset is read as UTC.",
)
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def key_create(
    ctx: click.Context,
    name: str,
    access: str | None,
    expire: str | None,
    expires_at: str | None,
    host_arg: str | None,
) -> None:
    """Create an API key (printed once).

    With neither --expire nor --expires-at the key never expires, which is what
    the server stores when the field is omitted. An expiry is fixed at creation:
    changing it means creating another key.

    Units: h hours, d days, w weeks, m calendar months, y calendar years
    (12 months). The day is clamped in a shorter month: Jan 31 + 1m is Feb 28,
    or Feb 29 in a leap year.

    The access level is also fixed at creation. It can never do more than your
    own role allows; the org-role-gated levels your account cannot create are
    refused up front, and the rest are the server's call.
    """
    as_json = ctx.obj["json"]
    if expire and expires_at:
        raise UsageError("pass only one of --expire, --expires-at")
    level = None
    if access is not None:
        level = access.strip().lower().replace("-", "_")
        if not level:
            raise UsageError(f"--access was empty; use one of {', '.join(API_KEY_LEVELS)}")
        if level not in API_KEY_LEVELS:
            raise UsageError(
                f"unknown access level {access!r}; use one of {', '.join(API_KEY_LEVELS)}"
            )
    when = None
    if expire:
        when = parse_expiry(expire)
    elif expires_at:
        when = parse_instant(expires_at)
    resolved = load_resolved(host_arg)
    with cloud_target(resolved, "API keys") as target:
        # Only `org_admin` can be judged here. `org_auditor` and `provisioner` are
        # gated by permissions a *super* role can hold, which `/users/me` does not
        # report, so they go through untouched rather than being refused for the
        # super-admins who hold them.
        if level in API_KEY_LEVEL_ORG_ROLE_GATES:
            available = api_key_levels_available(target.my_permissions())
            if level not in available:
                needed = API_KEY_LEVEL_ORG_ROLE_PERMISSIONS[level]
                raise UsageError(
                    f"--access {level} is not available to this account"
                    + (f" (needs {needed})" if needed else "")
                    + f"; available: {', '.join(available)}"
                )
        payload = target.create_api_key(name, expires_at=when, token_role=level)

    expires, surprise = _stored_expiry(when, payload)
    if as_json:
        click.echo(jsonlib.dumps(payload, indent=2))
        if surprise:
            ui.warn(surprise)
        return
    # Echo the duration only when the server stored it: "(in 30d)" beside a
    # different instant would contradict the warning printed under it.
    echo_duration = f" (in {expire})" if expire and not surprise else ""
    ui.success(f"created key [host]{ui.escape(name)}[/] (id {payload.get('id', '?')})")
    ui.note(f"expires: {expires}{echo_duration}")
    if level is not None and payload.get("token_role"):
        ui.note(f"access: {payload['token_role']}")
    if surprise:
        ui.warn(surprise)
    click.echo(payload.get("key") or "")
    ui.warn("this value is shown once; store it now")


@key_group.command("delete")
@click.argument("key_id", nargs=-1, required=True)
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def key_delete(
    ctx: click.Context, key_id: tuple[str, ...], yes: bool, host_arg: str | None
) -> None:
    """Delete API keys by id (`oh key list --ids` feeds this)."""
    if not yes and not sys.stdin.isatty():
        raise UsageError("refusing to delete without a confirmation prompt; pass --yes")
    as_json = ctx.obj["json"]
    wanted = list(dict.fromkeys(key_id))
    resolved = load_resolved(host_arg)
    with cloud_target(resolved, "API keys") as target:
        # Resolve every id before deleting any: an unknown id must not leave the
        # batch half-applied. One listing also names the keys in the prompt.
        known = {str(item.get("id")): item for item in target.api_keys()}
        unknown = [value for value in wanted if value not in known]
        if unknown:
            raise UsageError(
                f"no such API key: {', '.join(unknown)}; ids come from `oh key list` on this host"
            )
        current = target.current_api_key() or {}
        doomed = [known[value] for value in wanted]
        self_deleting = [item for item in doomed if str(item.get("id")) == str(current.get("id"))]
        if self_deleting:
            ui.warn(
                f"key {self_deleting[0].get('id')} is the credential this host is using; "
                "deleting it logs `oh` out of this host"
            )
        if not yes:
            if len(doomed) == 1:
                item = doomed[0]
                click.confirm(
                    f"delete API key {item.get('id')} ({item.get('name') or '-'})?", abort=True
                )
            else:
                for item in doomed:
                    ui.note(f"{item.get('id')}  {item.get('name') or '-'} ({api_key_status(item)})")
                click.confirm(f"delete {len(doomed)} API keys?", abort=True)
        results: list[tuple[str, str | None]] = []
        for item in doomed:
            key_value = str(item.get("id"))
            try:
                target.delete_api_key(key_value)
            except targets.TargetError as exc:
                # One refusal does not stop the rest: report it and carry on.
                results.append((key_value, str(exc)))
                if len(doomed) > 1:
                    ui.warn(f"{key_value}: {exc}")
                continue
            results.append((key_value, None))
            if not as_json:
                ui.success(f"deleted API key [key]{key_value}[/]")

    failures = [(value, error) for value, error in results if error]
    if len(results) == 1:
        # One id keeps the old contract: the error surfaces, nothing is batched.
        if failures:
            raise targets.TargetError(failures[0][1])
        payload = {"id": results[0][0], "deleted": True}
    else:
        payload = {
            "deleted": [value for value, error in results if not error],
            "failed": [{"id": value, "error": error} for value, error in failures],
        }
    if as_json:
        click.echo(jsonlib.dumps(payload, indent=2))
    if failures:
        sys.exit(1)


@main.group("llm")
def llm_group() -> None:
    """Manage the OpenHands LLM key (BYOR) used by local agents.

    This is the model credential — distinct from `oh key`, which manages cloud
    access keys.
    """


@llm_group.command("status")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def llm_status(ctx: click.Context, host_arg: str | None) -> None:
    """Report whether BYOR (bring your own runtime) keys are allowed."""
    as_json = ctx.obj["json"]
    resolved = load_resolved(host_arg)
    with cloud_target(resolved, "the LLM key") as target:
        permitted = target.llm_byor_permitted()
        base_url = target.llm_base_url()

    if as_json:
        click.echo(jsonlib.dumps({"byor_permitted": permitted, "base_url": base_url}))
        return
    if permitted:
        ui.success("BYOR permitted: this account can fetch an LLM key")
    else:
        ui.warn("BYOR not permitted for this account")
    if base_url:
        ui.note(f"base url: {base_url}")


@llm_group.command("key")
@click.option("--force", is_flag=True, help="Print even when stdout is a terminal.")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def llm_key_cmd(ctx: click.Context, force: bool, host_arg: str | None) -> None:
    """Print the LLM key (fetched, or generated if missing)."""
    as_json = ctx.obj["json"]
    resolved = load_resolved(host_arg)
    with cloud_target(resolved, "the LLM key") as target:
        key = target.llm_key()
        base_url = target.llm_base_url()

    if not key:
        raise click.ClickException("the server returned no LLM key")
    guard_secret(force)
    if as_json:
        click.echo(jsonlib.dumps({"key": key, "base_url": base_url}, indent=2))
        return
    click.echo(key)
    ui.warn("this is a model credential; treat it like a password")


@llm_group.command("rotate")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@click.option("--force", is_flag=True, help="Print even when stdout is a terminal.")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def llm_rotate_cmd(ctx: click.Context, yes: bool, force: bool, host_arg: str | None) -> None:
    """Replace the LLM key (the old one stops working)."""
    as_json = ctx.obj["json"]
    resolved = load_resolved(host_arg)
    with cloud_target(resolved, "the LLM key") as target:
        if not yes:
            click.confirm(
                "rotate the LLM key? anything using the current key will break",
                abort=True,
            )
        key = target.llm_rotate()
        base_url = target.llm_base_url()

    if not key:
        raise click.ClickException("the server did not return a new key")
    guard_secret(force)
    if as_json:
        click.echo(jsonlib.dumps({"key": key, "base_url": base_url}, indent=2))
        return
    click.echo(key)
    ui.warn("rotated: update every consumer of the old key")


@llm_group.command("export")
@click.option("--format", "fmt", type=click.Choice(["env", "json"]), default="env")
@click.option(
    "--shell",
    type=click.Choice(SHELLS),
    default=None,
    help="Assignment syntax for --format env (default: posix).",
)
@click.option("--force", is_flag=True, help="Print even when stdout is a terminal.")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def llm_export(
    ctx: click.Context, fmt: str, shell: str | None, force: bool, host_arg: str | None
) -> None:
    """Print the key and base URL as environment variables.

    `eval "$(oh llm export)"` for bash and zsh; `--shell fish` (or powershell,
    cmd) prints that shell's syntax instead.
    """
    if shell and fmt == "json":
        raise UsageError("--shell is for --format env; pick one")
    resolved = load_resolved(host_arg)
    with cloud_target(resolved, "the LLM key") as target:
        key = target.llm_key()
        base_url = target.llm_base_url()

    if not key:
        raise click.ClickException("the server returned no LLM key")
    guard_secret(force)
    if fmt == "json":
        click.echo(jsonlib.dumps({"LLM_API_KEY": key, "LLM_BASE_URL": base_url}, indent=2))
        return
    shell = shell or "posix"
    click.echo(shell_assignment(shell, "LLM_API_KEY", key))
    if base_url:
        click.echo(shell_assignment(shell, "LLM_BASE_URL", base_url))
    else:
        ui.warn("set LLM_BASE_URL to your deployment's LLM proxy")

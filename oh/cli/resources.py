"""Command line interface for `oh`."""

from __future__ import annotations

import json as jsonlib
import shlex
import sys

import click

from .. import targets, ui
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


@key_group.command("list")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def key_list(ctx: click.Context, host_arg: str | None) -> None:
    """List API keys."""
    as_json = ctx.obj["json"]
    resolved = load_resolved(host_arg)
    with cloud_target(resolved, "API keys") as target:
        items = target.api_keys()

    if as_json:
        click.echo(jsonlib.dumps(items, indent=2))
        return
    if not items:
        ui.warn("no API keys")
        return
    ui.table(
        [
            ui.Col("ID", width=8),
            ui.Col("NAME", width=36),
            ui.Col("CREATED", width=16),
            ui.Col("LAST USED", width=16),
        ],
        [
            [
                ui.cell(str(item.get("id", "-")), ui.ID_STYLE),
                item.get("name") or "-",
                (short_time(item.get("created_at")), ui.META_STYLE),
                (short_time(item.get("last_used_at")), ui.META_STYLE),
            ]
            for item in items
        ],
    )


@key_group.command("create")
@click.argument("name")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def key_create(ctx: click.Context, name: str, host_arg: str | None) -> None:
    """Create an API key (printed once)."""
    as_json = ctx.obj["json"]
    resolved = load_resolved(host_arg)
    with cloud_target(resolved, "API keys") as target:
        payload = target.create_api_key(name)

    if as_json:
        click.echo(jsonlib.dumps(payload, indent=2))
        return
    ui.success(f"created key [host]{ui.escape(name)}[/] (id {payload.get('id', '?')})")
    click.echo(payload.get("key") or "")
    ui.warn("this value is shown once; store it now")


@key_group.command("delete")
@click.argument("key_id")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def key_delete(ctx: click.Context, key_id: str, yes: bool, host_arg: str | None) -> None:
    """Delete an API key by id."""
    resolved = load_resolved(host_arg)
    with cloud_target(resolved, "API keys") as target:
        if not yes:
            click.confirm(f"delete API key {key_id}?", abort=True)
        target.delete_api_key(key_id)

    if ctx.obj["json"]:
        click.echo(jsonlib.dumps({"id": key_id, "deleted": True}))
    else:
        ui.success(f"deleted API key [key]{key_id}[/]")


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

"""Command line interface for `oh`."""

from __future__ import annotations

import json as jsonlib
import os
import shlex
import sys

import click
import yaml
from rich.text import Text

from .. import auth as authlib
from .. import config as cfglib
from .. import ui
from ..config import Host, derive_name, normalize_url
from .common import (
    AuthRequired,
    UsageError,
    guard_secret,
    handles_errors,
    http_client,
    kind_label,
    main,
    read_api_key,
    source_for,
    truncate,
)


@main.group()
def auth() -> None:
    """Manage hosts and credentials."""


def _check_credential_flags(api_key: str | None, stdin: bool, token_env: str | None) -> None:
    """Reject credential flags that would verify a key the host never stores."""
    given = [
        flag
        for flag, present in (
            ("--api-key", bool(api_key)),
            ("--api-key-stdin", stdin),
            ("--token-env", bool(token_env)),
        )
        if present
    ]
    if len(given) > 1:
        raise UsageError(f"pass only one of {', '.join(given)}")
    if token_env and not (os.environ.get(token_env) or "").strip():
        raise UsageError(
            f"--token-env {token_env} is not set; export it (or pass --api-key) "
            "so the credential can be verified"
        )


@auth.command("login")
@click.option("--host", "host_url", help="Base URL. Omit to auto-discover a local agent server.")
@click.option("--name", help="Host name (alias) used by other commands.")
@click.option("--api-key", help="Credential. Local: session key. Cloud: an API key.")
@click.option("--api-key-stdin", is_flag=True, help="Read the credential from stdin.")
@click.option("--token-env", help="Read the credential from this env var at use time (not stored).")
@click.option(
    "--kind", type=click.Choice(["local", "cloud"]), help="Force the protocol (inferred otherwise)."
)
@click.option(
    "--device-flow/--no-device-flow",
    default=None,
    help="Cloud: browser device flow (default) or a pasted key.",
)
@click.option("--use", is_flag=True, help="Make this host current, even if one already is.")
@click.option("--force", is_flag=True, help="Replace an existing host with the same name.")
@click.option("--no-browser", is_flag=True, help="Do not open a browser during device flow.")
@click.pass_context
@handles_errors
def auth_login(
    ctx: click.Context,
    host_url: str | None,
    name: str | None,
    api_key: str | None,
    api_key_stdin: bool,
    token_env: str | None,
    kind: str | None,
    device_flow: bool | None,
    use: bool,
    force: bool,
    no_browser: bool,
) -> None:
    """Log in to a local agent server or an OpenHands Cloud host."""
    as_json = ctx.obj["json"]
    if host_url is None:
        host_url = (ctx.obj or {}).get("host")
    _check_credential_flags(api_key, api_key_stdin, token_env)
    cfg = cfglib.load()
    supplied_key = read_api_key(api_key, api_key_stdin, token_env)

    if host_url:
        base = normalize_url(host_url)
        with http_client() as client:
            probed, detail = authlib.probe(client, base)
        kind = kind or probed
        if not kind:
            raise AuthRequired(f"{base} answered neither an agent server nor a cloud app server")
    else:
        if kind == "cloud":
            base = cfglib.DEFAULT_CLOUD_HOST
            detail = {}
        else:
            with http_client() as client:
                found = authlib.find_local_hosts(client)
            if not found:
                if not sys.stdin.isatty():
                    raise AuthRequired(
                        "no local agent server found; pass --host (or --host "
                        f"{cfglib.DEFAULT_CLOUD_HOST} for cloud)"
                    )
                host_url = click.prompt(
                    "Host URL", default=cfglib.DEFAULT_CLOUD_HOST, show_default=True
                )
                base = normalize_url(host_url)
                with http_client() as client:
                    probed, detail = authlib.probe(client, base)
                kind = kind or probed
                if not kind:
                    raise AuthRequired(f"{base} answered neither protocol")
            else:
                base, detail = found[0]
                kind = "local"

    resolved_name = name or derive_name(base, kind)
    existing = cfg.hosts.get(resolved_name)
    if existing and not force:
        raise UsageError(
            f"host {resolved_name!r} already exists; pass --name or --force to replace it"
        )

    source = source_for(api_key_stdin, token_env)
    method = "api_key"
    key = supplied_key
    if key is None and kind == "local":
        discovered = authlib.discover_local_key()
        if discovered:
            source, key = discovered
    if key is None and kind == "cloud" and device_flow is not False:
        with ui.console.status("Waiting for authorization…", spinner="dots"):
            key = authlib.device_login(
                base,
                echo=lambda message: ui.err_console.print(f"[dim]{message}[/]"),
                open_browser=not no_browser,
            )
        method = "device"
    if key is None:
        if not sys.stdin.isatty():
            raise AuthRequired("no credential supplied; pass --api-key or --token-env")
        key = click.prompt(f"Credential for {base}", hide_input=True)
        if not key:
            raise AuthRequired("no credential supplied")

    host = Host(
        name=resolved_name,
        kind=kind,
        host=base,
        auth_method=method,
        api_key=None if source else key,
        source=source,
    )
    if existing:
        host.id = existing.id
        host.connection_revision = existing.connection_revision + 1

    try:
        with ui.console.status(f"Verifying {base}…", spinner="dots"):
            info = authlib.verify(host, key)
    except authlib.AuthError as exc:
        raise AuthRequired(str(exc)) from exc

    host.last_verified = cfglib.now_iso()
    if kind == "cloud":
        user = info.get("user") or {}
        host.account = (
            user.get("email")
            or user.get("username")
            or (user.get("user") if isinstance(user.get("user"), str) else None)
        )
        host.is_saas = info.get("is_saas")
    cfg.add(host, use=use)
    path = cfglib.save(cfg)

    detail_text = f"v{info['version']}" if kind == "local" else (host.account or "authenticated")
    if as_json:
        click.echo(
            jsonlib.dumps(
                {
                    "name": host.name,
                    "kind": host.kind,
                    "host": host.host,
                    "auth": host.auth_method,
                    "source": host.source,
                    "account": host.account,
                    "current": cfg.current_host == host.name,
                    "config": str(path),
                },
                indent=2,
            )
        )
        return
    ui.success(
        f"Logged in to [host]{host.name}[/] ({kind_label(kind)}) at {host.host}"
        f" [dim]({detail_text})[/]"
    )
    ui.note(f"credential: {host.source or 'stored in ' + str(path)}")
    if cfg.current_host == host.name:
        ui.note(f"current host: {host.name}")
    else:
        ui.note(
            f"current host is {cfg.current_host}; run `oh auth switch {host.name}` to change it"
        )


@auth.command("list")
@click.option("--verify", is_flag=True, help="Check every credential live.")
@click.option("--wide", is_flag=True, help="Show the protocol (kind) column.")
@click.pass_context
@handles_errors
def auth_list(ctx: click.Context, verify: bool, wide: bool) -> None:
    """List configured hosts."""
    as_json = ctx.obj["json"]
    cfg = cfglib.load()

    rows = []
    for name in sorted(cfg.hosts):
        host = cfg.hosts[name]
        health = host.last_verified or "never"
        if verify:
            try:
                info = authlib.verify(host)
                health = f"ok (v{info['version']})" if info["kind"] == "local" else "ok"
            except authlib.AuthError as exc:
                health = f"error: {exc}"
        rows.append(
            {
                "name": name,
                "kind": host.kind,
                "host": host.host,
                "auth": host.auth_method if not host.source else host.source.split(":")[0],
                "current": name == cfg.current_host,
                "connection_revision": host.connection_revision,
                "health": health,
            }
        )

    if as_json:
        click.echo(jsonlib.dumps({"current_host": cfg.current_host, "hosts": rows}, indent=2))
        return
    if not rows:
        ui.warn("no hosts configured; run `oh auth login`")
        return

    width = ui.console.width
    show_auth = wide or width >= 78
    show_kind = wide
    show_health = wide or width >= 70
    name_width = min(24, max([len(row["name"]) + 2 for row in rows] + [6]))

    cols = [ui.Col("NAME", width=name_width), ui.Col("HOST")]
    if show_auth:
        cols.append(ui.Col("AUTH", width=8))
    if show_kind:
        cols.append(ui.Col("KIND", width=15))
    if show_health:
        cols.append(ui.Col("HEALTH"))

    flexible = ui.budget(cols, minimum=20)
    if show_health:
        host_budget = max(18, flexible * 3 // 5)
        health_budget = max(12, flexible - host_budget)
    else:
        host_budget, health_budget = max(18, flexible), 0

    body = []
    for row in rows:
        name = Text()
        name.append(row["name"], style="bold" if row["current"] else "")
        if row["current"]:
            name.append(" *", style="green")
        values = {
            "NAME": name,
            "HOST": truncate(row["host"], host_budget),
            "AUTH": (row["auth"], "dim"),
            "KIND": (kind_label(row["kind"]), "dim"),
            "HEALTH": (
                truncate(row["health"], health_budget) if health_budget else "",
                ui.health_style(row["health"]),
            ),
        }
        body.append([values[col.header] for col in cols])

    if wide:
        longest = max((len(row["host"]) for row in rows), default=12)
        ui.table(cols, body, width=ui.natural_width(cols, longest))
    else:
        ui.table(cols, body)


@auth.command("status")
@click.argument("name", required=False)
@click.option("--verbose", is_flag=True, help="Explain how the host was chosen.")
@click.option("--no-verify", is_flag=True, help="Skip live checks (use last known state).")
@click.pass_context
@handles_errors
def auth_status(ctx: click.Context, name: str | None, verbose: bool, no_verify: bool) -> None:
    """Show hosts and check them, gh-style."""
    as_json = ctx.obj["json"]
    cfg = cfglib.load()
    if not cfg.hosts:
        raise AuthRequired("no hosts configured; run `oh auth login`")
    targets = [cfg.get(name)] if name else [cfg.hosts[key] for key in sorted(cfg.hosts)]

    results = []
    for host in targets:
        entry = {
            "name": host.name,
            "kind": host.kind,
            "host": host.host,
            "account": host.account,
            "current": cfg.current_host == host.name,
            "source": host.source,
            "ok": True,
            "info": None,
            "error": None,
        }
        if not no_verify:
            try:
                entry["info"] = authlib.verify(host)
            except authlib.AuthError as exc:
                entry["ok"] = False
                entry["error"] = str(exc)
        results.append((host, entry))

    if as_json:
        click.echo(
            jsonlib.dumps(
                {
                    "current_host": cfg.current_host,
                    "hosts": [entry for _, entry in results],
                },
                indent=2,
            )
        )
    else:
        for index, (host, entry) in enumerate(results):
            if index:
                ui.console.print()
            _print_status_block(host, entry, verbose)

    failed = [host for host, entry in results if not entry["ok"]]
    if failed:
        current_failed = any(host.name == cfg.current_host for host in failed)
        message = f"could not authenticate to {', '.join(sorted(h.name for h in failed))}"
        raise AuthRequired(message) if current_failed else click.ClickException(message)


def _print_status_block(host: Host, entry: dict, verbose: bool) -> None:
    if entry["ok"]:
        info = entry["info"] or {}
        detail = (
            f"v{info['version']}" if host.kind == "local" else (host.account or "authenticated")
        )
        ui.success(
            f"Logged in to [host]{host.name}[/] ({kind_label(host.kind)}) at {host.host}"
            f" [dim]({detail})[/]"
        )
    else:
        ui.failure(f"Could not authenticate to [host]{host.name}[/]: {entry['error']}")
    ui.note(f"credential: {host.source or 'inline'} ({ui.masked(authlib.resolve_key(host))})")
    if host.kind == "cloud" and host.account:
        ui.note(f"account: {host.account}")
    if host.kind == "cloud" and host.is_saas is not None:
        ui.note(f"deployment: {'saas' if host.is_saas else 'self-hosted'}")
    if entry["current"]:
        ui.note("current host: true")
    if verbose:
        ui.note(f"kind: {kind_label(host.kind)}; last verified: {host.last_verified or 'never'}")


@auth.command("switch")
@click.argument("name")
@click.pass_context
@handles_errors
def auth_switch(ctx: click.Context, name: str) -> None:
    """Make NAME the current host."""
    cfg = cfglib.load()
    cfg.get(name)
    cfg.current_host = name
    cfglib.save(cfg)
    if ctx.obj["json"]:
        click.echo(jsonlib.dumps({"current_host": name}, indent=2))
    else:
        ui.success(f"current host is now [host]{ui.escape(name)}[/]")


@auth.command("rename")
@click.argument("old")
@click.argument("new")
@click.pass_context
@handles_errors
def auth_rename(ctx: click.Context, old: str, new: str) -> None:
    """Rename a host."""
    cfg = cfglib.load()
    cfg.rename(old, new)
    cfglib.save(cfg)
    if ctx.obj["json"]:
        click.echo(jsonlib.dumps({"old": old, "new": new}, indent=2))
    else:
        ui.success(f"renamed {old} to [host]{new}[/]")


@auth.command("remove")
@click.argument("name")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@click.pass_context
@handles_errors
def auth_remove(ctx: click.Context, name: str, yes: bool) -> None:
    """Forget a host and its credential."""
    cfg = cfglib.load()
    cfg.get(name)
    if not yes:
        click.confirm(f"remove host {name!r} and its credential?", abort=True)
    cfg.remove(name)
    cfglib.save(cfg)
    if ctx.obj["json"]:
        click.echo(jsonlib.dumps({"removed": name}, indent=2))
    else:
        ui.success(f"removed [host]{ui.escape(name)}[/]")


@auth.command("token")
@click.argument("name", required=False)
@click.option("--force", is_flag=True, help="Print even when stdout is a terminal.")
@click.pass_context
@handles_errors
def auth_token(ctx: click.Context, name: str | None, force: bool) -> None:
    """Print a host credential (for scripting)."""
    cfg = cfglib.load()
    host = cfg.get(name) if name else cfg.current()
    if host is None:
        raise AuthRequired("no host configured; run `oh auth login`")
    key = authlib.resolve_key(host)
    if not key:
        raise AuthRequired(f"no credential available for {host.name!r}")
    guard_secret(force)
    if ctx.obj["json"]:
        click.echo(jsonlib.dumps({"host": host.name, "token": key}, indent=2))
        return
    click.echo(key)


@auth.command("export")
@click.option("--format", "fmt", type=click.Choice(["env", "yaml"]), default="env")
@click.option("--force", is_flag=True, help="Print even when stdout is a terminal.")
@click.pass_context
@handles_errors
def auth_export(ctx: click.Context, fmt: str, force: bool) -> None:
    """Export the current host for CI."""
    cfg = cfglib.load()
    host = cfg.current()
    if host is None:
        raise AuthRequired("no host configured; run `oh auth login`")
    key = authlib.resolve_key(host)
    if not key:
        raise AuthRequired(f"no credential available for {host.name!r}")
    guard_secret(force)
    if ctx.obj["json"]:
        click.echo(jsonlib.dumps({"OH_HOST": host.name, "OH_TOKEN": key}, indent=2))
    elif fmt == "yaml":
        click.echo(
            yaml.safe_dump({"OH_HOST": host.name, "OH_TOKEN": key}, sort_keys=False), nl=False
        )
    else:
        click.echo(f"export OH_HOST={shlex.quote(host.name)}")
        click.echo(f"export OH_TOKEN={shlex.quote(key)}")

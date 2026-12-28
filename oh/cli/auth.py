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
from .. import targets, ui
from ..config import Host, derive_name, normalize_url
from ..models import api_key_status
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


def _read_supplied_key(api_key: str | None, stdin: bool) -> str | None:
    """The key given on the command line, or None when neither flag was used.

    An empty value is refused rather than installed: it would fail verification
    with a message about the host, pointing the user at the wrong thing.
    `--api-key-stdin` reads exactly one line: a second non-empty line means the
    pipe carried something other than one key (a file of keys, or a stray
    paste), and guessing which line is the credential would be worse than
    refusing.
    """
    if api_key is not None and stdin:
        raise UsageError("pass only one of --api-key, --api-key-stdin")
    if api_key is None and not stdin:
        return None
    flag = "--api-key" if api_key is not None else "--api-key-stdin"
    if api_key is not None:
        key = api_key.strip()
    else:
        key = sys.stdin.readline().strip()
        if sys.stdin.readline().strip():
            raise UsageError(
                "--api-key-stdin reads exactly one line; stdin carried more "
                "(pipe one key, or pass --api-key)"
            )
    if not key:
        raise UsageError(f"{flag} was empty; pass the API key to install")
    return key


def _device_authorize(base: str, no_browser: bool) -> str:
    """Run the OAuth device flow and return the token it issues."""
    with ui.console.status("Waiting for authorization…", spinner="dots"):
        return authlib.device_login(
            base,
            echo=lambda message: ui.err_console.print(f"[dim]{message}[/]"),
            open_browser=not no_browser,
        )


def _probe_key_id(host: Host) -> int | None:
    """Which remote API key this credential is, when the host can still say.

    Advisory metadata: a login must never fail because this lookup did, and an
    already-expired token cannot answer at all (it 401s), which is why the id is
    also recorded in the config for a later `auth refresh` to use.
    """
    if host.kind != "cloud":
        return None
    try:
        with targets.target_for(host) as target:
            record = target.current_api_key()
        return int(record["id"]) if record and record.get("id") is not None else None
    except Exception:  # best effort: no credential metadata is worth failing a login
        return None


def _account_of(info: dict) -> str | None:
    """The account a `/users/me` payload names, by whichever field it fills."""
    user = info.get("user") or {}
    return (
        user.get("email")
        or user.get("username")
        or (user.get("user") if isinstance(user.get("user"), str) else None)
    )


def _key_json(record: dict | None) -> dict | None:
    """A key record as `key list --json` prints it, status included."""
    return {**record, "status": api_key_status(record)} if record else None


def _retire_old_key(
    host: Host, old_key_id: int | None, *, prune: bool
) -> tuple[dict | None, dict | None]:
    """Delete the key `refresh` replaced, but only once it has expired.

    A key that is still valid may be in use somewhere else (CI, another
    machine), so it is reported and left alone: only a dead key is safe to
    remove. Returns `(removed, kept)`.
    """
    if old_key_id is None or str(old_key_id) == str(host.key_id):
        return None, None
    try:
        with targets.target_for(host) as target:
            record = target.api_key_record(old_key_id)
            if record is None:
                return None, None
            if not prune or api_key_status(record) != "expired":
                return None, record
            target.delete_api_key(old_key_id)
    except targets.TargetError as exc:
        # The new credential is already verified and saved, so retiring the old
        # key is best effort: a failure here must not turn a good refresh into
        # an error the user reads as "log in again".
        ui.warn(f"could not retire key {old_key_id}: {exc}")
        return None, None
    return record, None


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
            f"host {resolved_name!r} already exists; "
            f"run `oh auth refresh {resolved_name}` to renew its credential "
            "(or pass --force to replace the host itself)"
        )

    source = source_for(api_key_stdin, token_env)
    method = "api_key"
    key = supplied_key
    if key is None and kind == "local":
        discovered = authlib.discover_local_key()
        if discovered:
            source, key = discovered
    if key is None and kind == "cloud" and device_flow is not False:
        key = _device_authorize(base, no_browser)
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
        host.account = _account_of(info)
        host.is_saas = info.get("is_saas")
        host.key_id = _probe_key_id(host)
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


@auth.command("refresh")
@click.argument("name", required=False)
@click.option(
    "--api-key",
    help="Install a manually created key instead of the device flow "
    "(in your shell history and ps; prefer --api-key-stdin).",
)
@click.option(
    "--api-key-stdin",
    is_flag=True,
    help="Read exactly one line from stdin as the key to install.",
)
@click.option("--no-prune", is_flag=True, help="Keep the expired key this host was using.")
@click.option("--no-browser", is_flag=True, help="Do not open a browser during device flow.")
@click.pass_context
@handles_errors
def auth_refresh(
    ctx: click.Context,
    name: str | None,
    api_key: str | None,
    api_key_stdin: bool,
    no_prune: bool,
    no_browser: bool,
) -> None:
    """Renew a host's credential in place, like `gh auth refresh`.

    Same host, same name, new credential: the entry keeps its identity and bumps
    its revision. The default is the cloud device flow; `--api-key` (or better,
    `--api-key-stdin`) installs a long-lived key you created in the cloud UI
    instead, which is how an Enterprise host moves off short-lived device keys.
    An expired key this host was using is deleted afterwards; a key that is still
    valid is reported and left alone, because another machine or a CI job may be
    using it.
    """
    as_json = ctx.obj["json"]
    cfg = cfglib.load()
    host_name = name or cfg.current_host
    if not host_name:
        raise AuthRequired("no hosts configured; run `oh auth login`")
    host = cfg.get(host_name)
    if host.source:
        raise UsageError(
            f"the credential for {host.name!r} lives in {host.source}; "
            "`oh` re-reads it on every request, so there is nothing to refresh"
        )
    if host.kind != "cloud":
        raise UsageError(
            f"{host.name!r} is a local agent server, whose session key is not renewable; "
            f"run `oh auth login --host {host.host} --force --api-key ...` to store a new one"
        )

    # Read the old key's id before the token is replaced: with the old token
    # still in hand, a host that predates `key_id` can say which key it is.
    old_key_id = host.key_id if host.key_id is not None else _probe_key_id(host)

    supplied = _read_supplied_key(api_key, api_key_stdin)
    if supplied is None:
        method = "device"
        key = _device_authorize(host.host, no_browser)
    else:
        method = "api_key"
        key = supplied
    renewed = Host(
        name=host.name,
        kind=host.kind,
        host=host.host,
        auth_method=method,
        api_key=key,
    )
    renewed.id = host.id
    renewed.connection_revision = host.connection_revision + 1
    try:
        info = authlib.verify(renewed, key)
    except authlib.AuthError as exc:
        # Nothing is saved: the stored credential and the old key stay as they were.
        raise AuthRequired(str(exc)) from exc

    renewed.last_verified = cfglib.now_iso()
    renewed.account = _account_of(info)
    renewed.is_saas = info.get("is_saas")
    renewed.key_id = _probe_key_id(renewed)
    cfg.add(renewed)
    path = cfglib.save(cfg)
    removed, kept = _retire_old_key(renewed, old_key_id, prune=not no_prune)

    if as_json:
        click.echo(
            jsonlib.dumps(
                {
                    "name": renewed.name,
                    "kind": renewed.kind,
                    "host": renewed.host,
                    "auth": renewed.auth_method,
                    "account": renewed.account,
                    "key_id": renewed.key_id,
                    "connection_revision": renewed.connection_revision,
                    "removed_key": _key_json(removed),
                    "kept_key": _key_json(kept),
                    "current": cfg.current_host == renewed.name,
                    "config": str(path),
                },
                indent=2,
            )
        )
        return
    ui.success(
        f"Refreshed [host]{renewed.name}[/] at {renewed.host}"
        f" [dim]({renewed.account or 'authenticated'})[/]"
    )
    if supplied is None:
        ui.note(f"credential: stored in {path}")
    else:
        ui.note(f"credential: replaced with the supplied API key, stored in {path}")
    if removed:
        ui.note(f"removed expired key [key]{removed.get('id')}[/] ({removed.get('name') or '-'})")
    elif kept:
        detail = "kept: --no-prune" if no_prune else "kept: still valid"
        ui.note(
            f"old key [key]{kept.get('id')}[/] ({kept.get('name') or '-'}) {detail} "
            f"until {str(kept.get('expires_at'))[:10] or 'unknown'}; "
            f"remove it with `oh key delete {kept.get('id')}`"
        )
    elif supplied is not None:
        ui.note("superseded key: none recorded for this host, so nothing was deleted")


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

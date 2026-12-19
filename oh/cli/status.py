"""Command line interface for `oh`."""

from __future__ import annotations

import json as jsonlib
import os

import click

from .. import auth as authlib
from .. import targets, ui
from ..config import ConfigError
from .common import (
    AuthRequired,
    handles_errors,
    kind_label,
    load_resolved,
    main,
)


@main.command("status")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.option("--verbose", is_flag=True, help="Explain how the host was chosen.")
@click.pass_context
@handles_errors
def status_cmd(ctx: click.Context, host_arg: str | None, verbose: bool) -> None:
    """Show the resolved host and check it live."""
    as_json = ctx.obj["json"]
    try:
        resolved = load_resolved(host_arg)
    except ConfigError as exc:
        # The host could not even be resolved (a dead OH_HOST, no config): still
        # give `--json` a payload, then fail with the usual usage exit code.
        if as_json:
            asked = host_arg or os.environ.get("OH_HOST")
            click.echo(
                jsonlib.dumps(
                    {
                        "host": asked,
                        "kind": None,
                        "url": asked,
                        "source": None,
                        "ok": False,
                        "info": None,
                        "error": str(exc),
                    },
                    indent=2,
                )
            )
        raise

    ok, info, error = True, None, None
    failure: Exception | None = None
    try:
        info = authlib.verify(resolved.host)
    except (authlib.AuthError, targets.AuthRejected, targets.TargetError) as exc:
        # A down host is not an auth failure, but `--json` must still see a payload.
        ok, error, failure = False, str(exc), exc

    payload = {
        "host": resolved.host.name,
        "kind": resolved.host.kind,
        "url": resolved.host.host,
        "source": resolved.source,
        "ok": ok,
        "info": info,
        "error": error,
    }
    if as_json:
        click.echo(jsonlib.dumps(payload, indent=2))
    elif ok:
        detail = (
            f"v{info['version']}"
            if resolved.host.kind == "local"
            else (resolved.host.account or "authenticated")
        )
        ui.success(
            f"Logged in to [host]{resolved.host.name}[/] "
            f"({kind_label(resolved.host.kind)}) at {resolved.host.host} [dim]({detail})[/]"
        )
    if verbose and not as_json:
        ui.note(f"source: {resolved.source}")
    if failure is not None:
        message = f"{resolved.host.name}: {error}"
        if isinstance(failure, (authlib.AuthError, targets.AuthRejected)):
            raise AuthRequired(message)
        raise click.ClickException(message)

"""Command line interface for `oh`."""

from __future__ import annotations

import json as jsonlib
import sys

import click

from .. import targets, ui
from .common import (
    UsageError,
    cloud_target,
    handles_errors,
    load_resolved,
    main,
    short_time,
)


@main.group("sandbox")
def sandbox_group() -> None:
    """Inspect and manage sandboxes (cloud hosts)."""


@sandbox_group.command("list")
@click.option("--limit", default=30, show_default=True, type=click.IntRange(min=1))
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def sandbox_list(ctx: click.Context, limit: int, host_arg: str | None) -> None:
    """List sandboxes."""
    as_json = ctx.obj["json"]
    resolved = load_resolved(host_arg)
    with cloud_target(resolved, "sandboxes") as target:
        items = target.sandboxes(limit=limit)

    if as_json:
        click.echo(jsonlib.dumps(items, indent=2))
        return
    if not items:
        ui.warn("no sandboxes")
        return
    ui.table(
        [
            ui.Col("ID"),
            ui.Col("STATUS", width=9),
            ui.Col("SPEC"),
            ui.Col("WARM", width=5),
            ui.Col("CREATED", width=16),
        ],
        [_sandbox_row(item) for item in items],
    )


def _sandbox_row(item: dict) -> list[ui.Cell]:
    status = targets.sandbox_label(item.get("status")) or "-"
    return [
        (item.get("id", "-"), ui.ID_STYLE),
        ui.cell(status, ui.status_style(status)),
        ui.cell(item.get("sandbox_spec_id") or "-", "dim"),
        ui.cell("yes" if item.get("from_warm_pool") else "no", "dim"),
        (short_time(item.get("created_at")), ui.META_STYLE),
    ]


@sandbox_group.command("specs")
@click.option("--limit", default=30, show_default=True, type=click.IntRange(min=1))
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def sandbox_specs(ctx: click.Context, limit: int, host_arg: str | None) -> None:
    """List sandbox templates."""
    as_json = ctx.obj["json"]
    resolved = load_resolved(host_arg)
    with cloud_target(resolved, "sandboxes") as target:
        items = target.sandbox_specs(limit=limit)

    if as_json:
        click.echo(jsonlib.dumps(items, indent=2))
        return
    if not items:
        ui.warn("no sandbox specs")
        return
    ui.table(
        [ui.Col("ID"), ui.Col("NAME"), ui.Col("WORKING_DIR")],
        [
            [
                (item.get("id", "-"), ui.ID_STYLE),
                item.get("name") or "-",
                ui.cell(item.get("working_dir") or "-", "dim"),
            ]
            for item in items
        ],
    )


def _sandbox_action(name: str, action: str, progress: str, *, confirm: bool = False) -> None:
    @handles_errors
    def command(ctx, identifier, host_arg, yes=False):
        if confirm and not yes and not sys.stdin.isatty():
            raise UsageError("refusing to delete without a confirmation prompt; pass --yes")
        resolved = load_resolved(host_arg)
        with cloud_target(resolved, "sandboxes") as target:
            sandbox_id = target.resolve_sandbox(identifier)
            if confirm and not yes:
                click.confirm(f"delete sandbox {sandbox_id}?", abort=True)
            action_call = getattr(target, f"sandbox_{name}")
            with ui.console.status(progress):
                action_call(sandbox_id)

        payload = {"sandbox_id": sandbox_id, action: True}
        if ctx.obj["json"]:
            click.echo(jsonlib.dumps(payload, indent=2))
        else:
            ui.success(f"{action} sandbox [key]{sandbox_id}[/]")

    command.__name__ = f"sandbox_{name}"
    command.__doc__ = f"{name.capitalize()} a sandbox (accepts a sandbox or conversation id)."
    wrapped = click.argument("identifier", required=True)(click.pass_context(command))
    if confirm:
        wrapped = click.option("--yes", is_flag=True, help="Do not ask for confirmation.")(wrapped)
    wrapped = click.option("--host", "host_arg", help="Host name or URL.")(wrapped)
    sandbox_group.command(name)(wrapped)


_sandbox_action("stop", "stopped", "stopping…")
_sandbox_action("start", "started", "starting (a cold sandbox can take a minute)…")
_sandbox_action("delete", "deleted", "deleting…", confirm=True)

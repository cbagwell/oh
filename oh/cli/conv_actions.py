"""Command line interface for `oh`."""

from __future__ import annotations

import json as jsonlib
import sys
from pathlib import Path

import click

from .. import targets, ui
from .common import (
    UsageError,
    conversation_json,
    handles_errors,
    load_resolved,
    truncate,
)
from .conv import _conversation_only, _message_text, conv, validate_start_flags


@conv.command("new")
@click.option("-t", "--task", help="Message to seed the conversation.")
@click.option("-f", "--file", help="Read the message from a file.")
@click.option("--repo", help="Cloud: repository to clone (owner/name).")
@click.option("--branch", help="Cloud: branch to check out.")
@click.option("--workspace", help="Local: working directory (default: current).")
@click.option("--sandbox", "sandbox_id", help="Cloud: start inside an existing sandbox.")
@click.option("--no-run", is_flag=True, help="Send the message without running the agent.")
@click.option("--no-wait", is_flag=True, help="Return the start task instead of waiting.")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def conv_new(
    ctx: click.Context,
    task: str | None,
    file: str | None,
    repo: str | None,
    branch: str | None,
    workspace: str | None,
    sandbox_id: str | None,
    no_run: bool,
    no_wait: bool,
    host_arg: str | None,
) -> None:
    """Create a conversation (and run it, unless --no-run)."""
    as_json = ctx.obj["json"]
    message = _message_text(task, file)
    resolved = load_resolved(host_arg)
    validate_start_flags(
        resolved.host.kind,
        repo=repo,
        branch=branch,
        workspace=workspace,
        sandbox_id=sandbox_id,
    )
    with targets.target_for(resolved.host) as target:
        with ui.console.status("creating the conversation…") as spinner:
            result = target.create(
                message,
                repo=repo,
                branch=branch,
                run=not no_run,
                sandbox_id=sandbox_id,
                workspace=workspace,
                wait=not no_wait,
                on_progress=lambda status: spinner.update(
                    f"creating the conversation… ({status.get('status')})"
                ),
            )
        kind = target.host.kind

    payload = {
        "task_id": result.task_id,
        "conversation_id": result.conversation_id,
        "status": result.status,
        "ready": result.ready,
        "conversation": (
            conversation_json(result.conversation, kind) if result.conversation else None
        ),
    }
    if as_json:
        click.echo(jsonlib.dumps(payload, indent=2))
        return
    if result.conversation:
        title = result.conversation.title or ""
        ui.success(f"created [host]{result.conversation.id}[/] {ui.escape(title)}".rstrip())
        ui.note(f"status: {result.conversation.status or 'unknown'}")
        if result.conversation.sandbox_status:
            ui.note(f"sandbox: {result.conversation.sandbox_status.lower()}")
        ui.note(f"ui: {result.conversation.ui_url}")
    else:
        ui.warn(
            f"start task {result.task_id} is {result.status}; the conversation id is not ready yet"
        )
        ui.note("check with: oh conv list")


@conv.command("send")
@click.argument("conversation", required=True)
@click.option("-t", "--text", help="Message text (or pipe it on stdin).")
@click.option("--no-run", is_flag=True, help="Queue the message without running the agent.")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def conv_send(
    ctx: click.Context,
    conversation: str,
    text: str | None,
    no_run: bool,
    host_arg: str | None,
) -> None:
    """Send a message to a conversation."""
    as_json = ctx.obj["json"]
    message = _message_text(text, None)
    resolved = load_resolved(host_arg)
    with targets.target_for(resolved.host) as target:
        item = _conversation_only(target, conversation)
        with ui.console.status("sending…") as spinner:
            started = target.send(
                item.id,
                message,
                run=not no_run,
                on_start=lambda: spinner.update("the sandbox was stopped — starting it…"),
            )

    payload = {"conversation_id": item.id, "sent": True, "run": not no_run, "started": started}
    if as_json:
        click.echo(jsonlib.dumps(payload, indent=2))
        return
    if started:
        ui.hint("the sandbox was stopped, so it was started first")
    ui.success(f"sent to [host]{item.id}[/]" + ("" if no_run else " and running"))


def _lifecycle(
    verb: str, action: str, progress: str, doc: str, *, interrupt_flag: bool = False
) -> None:
    """Shared body for stop/start (the machine) and pause/resume (the loop)."""

    @handles_errors
    def command(ctx, conversation, host_arg, interrupt=False):
        resolved = load_resolved(host_arg)
        method = "interrupt" if interrupt else verb
        with targets.target_for(resolved.host) as target:
            item = _conversation_only(target, conversation)
            with ui.console.status("interrupting…" if interrupt else progress):
                outcome = getattr(target, method)(item.id)

        payload = {
            "conversation_id": item.id,
            "action": method,
            "effective": outcome.done,
            "detail": outcome.detail,
        }
        if ctx.obj["json"]:
            click.echo(jsonlib.dumps(payload, indent=2))
        elif outcome.done:
            detail = f" — {ui.escape(outcome.detail)}" if outcome.detail else ""
            ui.success(f"{'interrupted' if interrupt else action} [host]{item.id}[/]{detail}")
        else:
            ui.warn(f"{ui.escape(outcome.detail)} ([host]{item.id}[/])")

    command.__name__ = f"conv_{verb}"
    command.__doc__ = doc
    wrapped = click.pass_context(command)
    if interrupt_flag:
        wrapped = click.option(
            "--interrupt",
            is_flag=True,
            help="Cancel the current step now instead of letting it finish.",
        )(wrapped)
    wrapped = click.option("--host", "host_arg", help="Host name or URL.")(wrapped)
    conv.command(verb)(click.argument("conversation", required=True)(wrapped))


def _print_tags(tags: dict) -> None:
    if not tags:
        ui.warn("no tags")
        return
    ui.table(
        [ui.Col("KEY", width=20), ui.Col("VALUE")],
        [[(key, ui.ID_STYLE), value] for key, value in sorted(tags.items())],
    )


@conv.command("tags")
@click.argument("conversation", nargs=-1, required=True)
@click.option(
    "--set",
    "set_pairs",
    multiple=True,
    metavar="KEY=VALUE",
    help="Set a tag (repeatable).",
)
@click.option(
    "--unset", "unset_keys", multiple=True, metavar="KEY", help="Remove a tag (repeatable)."
)
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def conv_tags(
    ctx: click.Context,
    conversation: tuple[str, ...],
    set_pairs: tuple[str, ...],
    unset_keys: tuple[str, ...],
    host_arg: str | None,
) -> None:
    """Show or edit a conversation's tags (the UI calls them labels).

    One id prints its tags; several ids need `--set` or `--unset`, which apply to
    every one of them. Tags are reversible: `--unset` removes one again.
    """
    as_json = ctx.obj["json"]
    patch: dict = {}
    for pair in set_pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise UsageError(f"--set expects KEY=VALUE, got {pair!r}")
        patch[key] = value
    for key in unset_keys:
        patch[key] = None

    if not patch and len(conversation) > 1:
        raise UsageError("give one id to read tags; several need --set or --unset")
    if as_json and len(conversation) > 1:
        # No batch shape is worth inventing: one record's tags is the payload.
        raise UsageError("--json prints one conversation's tags; run it once per id")

    resolved = load_resolved(host_arg)
    failures = 0
    with targets.target_for(resolved.host) as target:
        # Resolve every id before changing any: a typo or an ambiguous prefix
        # must not leave a batch half-applied.
        items = _unique_by_id([_conversation_only(target, value) for value in conversation])

        if len(items) == 1:
            item = items[0]
            tags = target.update_tags(item.id, patch) if patch else target.get(item.id).tags or {}
            if as_json:
                click.echo(jsonlib.dumps({"conversation_id": item.id, "tags": tags}, indent=2))
                return
            _print_tags(tags)
            return

        changed = 0
        for item in items:
            try:
                target.update_tags(item.id, patch)
            except targets.TargetError as exc:
                # One refusal does not stop the rest: report it with the id and
                # carry on, then exit non-zero below.
                failures += 1
                ui.warn(f"{item.id}: {exc}")
                continue
            changed += 1
            ui.success(f"tagged [host]{item.id}[/]")

    if failures:
        ui.note(f"{changed} of {len(items)} conversations tagged")
        sys.exit(1)
    ui.note(f"{changed} conversations tagged")


def _unique_by_id(items: list[targets.Conversation]) -> list[targets.Conversation]:
    """Drop repeated ids, keeping the order they were given in."""
    by_id: dict[str, targets.Conversation] = {}
    for item in items:
        by_id.setdefault(item.id, item)
    return list(by_id.values())


@conv.command("delete")
@click.argument("conversation", nargs=-1, required=True)
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def conv_delete(
    ctx: click.Context, conversation: tuple[str, ...], yes: bool, host_arg: str | None
) -> None:
    """Delete conversations (sandbox ids go to `oh sandbox delete`)."""
    if not yes and not sys.stdin.isatty():
        raise UsageError("refusing to delete without a confirmation prompt; pass --yes")
    as_json = ctx.obj["json"]
    resolved = load_resolved(host_arg)
    with targets.target_for(resolved.host) as target:
        # Resolve every id before deleting any: a typo or an ambiguous prefix
        # must not leave the batch half-applied.
        items = _unique_by_id([_conversation_only(target, value) for value in conversation])
        if not yes:
            if len(items) == 1:
                title = truncate(items[0].title or "(untitled)", 60)
                click.confirm(f"delete conversation {items[0].id} ({title})?", abort=True)
            else:
                for item in items:
                    ui.note(f"{item.id}  {truncate(item.title or '(untitled)', 60)}")
                click.confirm(f"delete {len(items)} conversations?", abort=True)
        results: list[tuple[targets.Conversation, str | None]] = []
        for item in items:
            try:
                target.delete(item.id)
            except targets.TargetError as exc:
                # One refusal does not stop the rest: report it and carry on.
                # A single id reports through the normal error path below.
                results.append((item, str(exc)))
                if len(items) > 1:
                    ui.warn(f"{item.id}: {exc}")
                continue
            results.append((item, None))
            if not as_json:
                ui.success(f"deleted [host]{item.id}[/]")

    failures = [(item.id, error) for item, error in results if error]
    if len(items) == 1:
        # One id keeps the old contract: the error surfaces, nothing is batched.
        if failures:
            raise targets.TargetError(failures[0][1])
        payload = {"conversation_id": items[0].id, "deleted": True}
    else:
        payload = {
            "deleted": [item.id for item, error in results if not error],
            "failed": [{"conversation_id": cid, "error": error} for cid, error in failures],
        }
    if as_json:
        click.echo(jsonlib.dumps(payload, indent=2))
    if failures:
        sys.exit(1)


@conv.command("download")
@click.argument("conversation", required=True)
@click.option("-o", "--output", default=".", show_default=True, help="Directory for the archive.")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def conv_download(ctx: click.Context, conversation: str, output: str, host_arg: str | None) -> None:
    """Download the conversation trajectory as a zip."""
    resolved = load_resolved(host_arg)
    with targets.target_for(resolved.host) as target:
        conversation_id = target.resolve_id(conversation)
        with ui.console.status("Downloading…"):
            path = target.download(conversation_id, Path(output))

    payload = {"conversation_id": conversation_id, "path": str(path)}
    if ctx.obj["json"]:
        click.echo(jsonlib.dumps(payload, indent=2))
    else:
        ui.success(f"saved [key]{path}[/] ({path.stat().st_size:,} bytes)")


_lifecycle(
    "stop",
    "stopped",
    "stopping the sandbox…",
    "Stop a conversation's sandbox (cloud; the UI calls it Stop).",
)
_lifecycle(
    "start",
    "started",
    "starting the sandbox (a cold start can take a minute)…",
    "Start a stopped conversation's sandbox (cloud; the UI calls it Start).",
)
_lifecycle(
    "pause",
    "paused",
    "pausing…",
    "Pause the agent after the current step (--interrupt cancels it now).",
    interrupt_flag=True,
)
_lifecycle(
    "resume",
    "resumed",
    "resuming…",
    "Resume a paused agent.",
)

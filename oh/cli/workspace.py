"""Commands that work inside a conversation's workspace: `oh conv exec|file|open`.

They hang off `conv` because they are addressed by conversation id, like every
other `conv` subcommand; sandbox ids belong to `oh sandbox`.
"""

from __future__ import annotations

import json as jsonlib
import shlex
import sys
from pathlib import Path

import click

from .. import targets, ui
from .common import (
    UsageError,
    handles_errors,
    load_resolved,
)
from .conv import conv


def _conversation_cwd(target: targets.Target, conversation_id: str) -> str | None:
    """The conversation's own directory, when its plane reports one.

    Local conversations record their working directory, so `exec` runs where the
    agent works instead of the agent server's own cwd (the shared workspaces
    directory). The cloud app server reports no workspace, and a cloud sandbox
    already opens in the project, so there None leaves the server default alone.
    """
    try:
        return target.get(conversation_id).workspace or None
    except targets.TargetError:
        return None


def _sandbox_for(target: targets.Target, conversation_id: str, start: bool) -> targets.Sandbox:
    """The conversation's sandbox, resuming a stopped cloud one when asked.

    A stopped cloud sandbox reports no session key, so `target.sandbox()` refuses
    it with NotReady. Resuming blocks until the sandbox answers (a cold start can
    take a minute), which is why it is opt-in rather than automatic. The local
    plane has no sandbox lifecycle to drive, so the flag changes nothing there.
    """
    try:
        return target.sandbox(conversation_id)
    except targets.NotReady:
        if not start:
            raise
    target.start(conversation_id)
    return target.sandbox(conversation_id)


@conv.command(
    "exec",
    context_settings={"ignore_unknown_options": True, "allow_interspersed_args": True},
)
@click.argument("conversation")
@click.argument("command", nargs=-1, type=click.UNPROCESSED, required=True)
@click.option(
    "--cwd",
    help="Working directory inside the sandbox (default: the conversation's workspace).",
)
@click.option(
    "--start",
    is_flag=True,
    help="Start a stopped sandbox first (cloud; blocking). A no-op where there is none.",
)
@click.option("--timeout", type=int, help="Seconds before the command is killed.")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def exec_cmd(
    ctx: click.Context,
    conversation: str,
    command: tuple[str, ...],
    cwd: str | None,
    start: bool,
    timeout: int | None,
    host_arg: str | None,
) -> None:
    """Run a command in a conversation's sandbox."""
    as_json = ctx.obj["json"]
    args = list(command)
    if args and args[0] == "--":
        args.pop(0)
    resolved = load_resolved(host_arg)
    with targets.target_for(resolved.host) as target:
        conversation_id = target.resolve_id(conversation)
        if cwd is None:
            cwd = _conversation_cwd(target, conversation_id)
        with _sandbox_for(target, conversation_id, start) as sandbox:
            result = sandbox.exec(shlex.join(args), cwd=cwd, timeout=timeout)

    if as_json:
        click.echo(jsonlib.dumps(result, indent=2))
    else:
        if result.get("stdout"):
            click.echo(result["stdout"], nl=False)
        if result.get("stderr"):
            click.echo(result["stderr"], nl=False, err=True)
    sys.exit(int(result.get("exit_code") or 0))


@conv.group("file")
def file_group() -> None:
    """Read and write files in a conversation's workspace."""


@file_group.command("get")
@click.argument("conversation")
@click.argument("remote")
@click.option("-o", "--output", help="Write here instead of stdout.")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def file_get(
    ctx: click.Context,
    conversation: str,
    remote: str,
    output: str | None,
    host_arg: str | None,
) -> None:
    """Download a file from the sandbox."""
    as_json = ctx.obj["json"]
    if not output and as_json:
        raise UsageError("--json needs -o/--output; file contents are binary")

    resolved = load_resolved(host_arg)
    with targets.target_for(resolved.host) as target:
        conversation_id = target.resolve_id(conversation)
        with target.sandbox(conversation_id) as sandbox:
            written = 0
            if output:
                path = Path(output).expanduser()
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "wb") as handle:
                    for chunk in sandbox.iter_file(remote):
                        handle.write(chunk)
                        written += len(chunk)
            else:
                for chunk in sandbox.iter_file(remote):
                    sys.stdout.buffer.write(chunk)
                    written += len(chunk)
                sys.stdout.buffer.flush()

    if not output:
        return
    if as_json:
        click.echo(jsonlib.dumps({"remote": remote, "output": str(path), "bytes": written}))
    else:
        ui.success(f"saved [key]{path}[/] ({written:,} bytes)")


@file_group.command("put")
@click.argument("conversation")
@click.argument("local")
@click.argument("remote")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def file_put(
    ctx: click.Context, conversation: str, local: str, remote: str, host_arg: str | None
) -> None:
    """Upload a local file into the sandbox."""
    local_path = Path(local).expanduser()
    try:
        size = local_path.stat().st_size
        handle = open(local_path, "rb")
    except OSError as exc:
        raise UsageError(f"cannot read {local}: {exc}") from exc

    with handle:
        resolved = load_resolved(host_arg)
        with targets.target_for(resolved.host) as target:
            conversation_id = target.resolve_id(conversation)
            with target.sandbox(conversation_id) as sandbox:
                sandbox.upload_file(remote, handle)

    if ctx.obj["json"]:
        click.echo(jsonlib.dumps({"local": local, "remote": remote, "bytes": size}))
    else:
        ui.success(f"uploaded {size:,} bytes to [key]{remote}[/]")


@conv.command("open")
@click.argument("conversation")
@click.option("--vscode", is_flag=True, help="Print the sandbox VS Code URL instead of the UI URL.")
@click.option(
    "--raw",
    is_flag=True,
    help=(
        "Print the agent server's editor URL verbatim, for a local server whose "
        "editor port you publish. Local only: on cloud that answer is an "
        "internal localhost address."
    ),
)
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def open_cmd(
    ctx: click.Context,
    conversation: str,
    vscode: bool,
    raw: bool,
    host_arg: str | None,
) -> None:
    """Print a link to a conversation (or its sandbox editor)."""
    if raw and not vscode:
        raise UsageError("--raw only means something with --vscode")
    resolved = load_resolved(host_arg)
    if raw and resolved.host.kind == "cloud":
        raise UsageError(
            "--raw is local only: cloud's editor is reachable through the exposed "
            "URL, and the agent server answers with an internal localhost address"
        )
    with targets.target_for(resolved.host) as target:
        conversation_id = target.resolve_id(conversation)
        if vscode:
            with target.sandbox(conversation_id) as sandbox:
                url = sandbox.vscode_url(raw=raw)
            if not url:
                raise click.ClickException("no VS Code server is running in this sandbox")
        else:
            url = target.get(conversation_id).ui_url

    if ctx.obj["json"]:
        click.echo(jsonlib.dumps({"conversation_id": conversation_id, "url": url}))
    else:
        click.echo(url)

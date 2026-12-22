"""Command line interface for `oh`."""

from __future__ import annotations

import json as jsonlib

import click
from click.shell_completion import get_completion_class

from .. import config as cfglib
from .. import targets
from ..errors import NotFound
from .common import (
    UsageError,
    handles_errors,
    load_resolved,
    main,
)

# A 404 from `oh api` is nearly always the other plane's path prefix, because the
# two APIs are unrelated trees: the agent server serves /api, cloud serves /api/v1.
_PLANE_HINTS = {
    "local": (
        "this host is a local agent server, whose API lives under /api "
        "(try /health or /api/settings); /api/v1 belongs to OpenHands Cloud"
    ),
    "cloud": (
        "this host is OpenHands Cloud, whose API lives under /api/v1 "
        "(try /api/v1/users/me); bare /api paths belong to the local agent server"
    ),
}


def plane_hint(path: str, kind: str | None) -> str:
    """The other-plane explanation for a 404, or '' when the prefix fits the host."""
    if kind == "local" and path.startswith("/api/v1"):
        return _PLANE_HINTS["local"]
    if kind and kind != "local" and path.startswith("/api/") and not path.startswith("/api/v1"):
        return _PLANE_HINTS["cloud"]
    return ""


@main.command("api")
@click.argument("path")
@click.option("-X", "--method", default="GET", show_default=True, help="HTTP method.")
@click.option("-d", "--data", help="JSON request body.")
@click.option(
    "--plane",
    type=click.Choice(["app", "sandbox"]),
    default="app",
    show_default=True,
    help="Which API to call.",
)
@click.option("--conv", "conversation", help="Conversation id (required for --plane sandbox).")
@click.option("--host", "host_arg", help="Host name or URL.")
@click.pass_context
@handles_errors
def api_cmd(
    ctx: click.Context,
    path: str,
    method: str,
    data: str | None,
    plane: str,
    conversation: str | None,
    host_arg: str | None,
) -> None:
    """Call an API path directly and print the JSON response."""
    if not path.startswith("/"):
        raise UsageError("path must start with '/'")
    body = None
    if data:
        try:
            body = jsonlib.loads(data)
        except ValueError as exc:
            raise UsageError(f"--data is not valid JSON: {exc}") from exc

    resolved = load_resolved(host_arg)
    try:
        with targets.target_for(resolved.host) as target:
            if plane == "sandbox":
                if not conversation:
                    raise UsageError("--plane sandbox needs --conv <conversation id>")
                conversation_id = target.resolve_id(conversation)
                with target.sandbox(conversation_id) as sandbox:
                    response = sandbox._request(method.upper(), path, json_body=body)
            else:
                response = target._request(method.upper(), path, json_body=body)
    except NotFound as exc:
        hint = plane_hint(path, getattr(resolved.host, "kind", None))
        if not hint:
            raise
        raise NotFound(f"{exc}\n       hint: {hint}", status_code=exc.status_code) from None

    try:
        click.echo(jsonlib.dumps(response.json(), indent=2))
    except ValueError:
        click.echo(response.text)


@main.command("completion")
@click.argument("shell", type=click.Choice(["bash", "zsh", "fish"]))
def completion_cmd(shell: str) -> None:
    """Print a shell completion script."""
    completion_class = get_completion_class(shell)
    if completion_class is None:
        raise UsageError(f"no completion support for {shell}")
    click.echo(completion_class(main, {}, "oh", "_OH_COMPLETE").source())


@main.group("config")
def config_group() -> None:
    """Inspect the oh configuration."""


@config_group.command("path")
@click.pass_context
def config_path_cmd(ctx: click.Context) -> None:
    """Print the config file location."""
    path = cfglib.config_path()
    if ctx.obj["json"]:
        click.echo(jsonlib.dumps({"path": str(path)}))
    else:
        click.echo(path)


@config_group.command("list")
@click.pass_context
@handles_errors
def config_list(ctx: click.Context) -> None:
    """Print the whole config as JSON."""
    cfg = cfglib.load()
    data = cfg.to_dict()
    for host in data["hosts"].values():
        host["auth"].pop("api_key", None)
    click.echo(jsonlib.dumps(data, indent=2))

"""Shared CLI plumbing: the root group, output flags, error mapping, helpers."""

from __future__ import annotations

import functools
import json as jsonlib
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import click
import httpx

from .. import config as cfglib
from .. import resolve, targets, ui
from ..config import ConfigError

EXIT_USAGE = 2
EXIT_AUTH = 4


def kind_label(kind: str) -> str:
    return "agent-server" if kind == "local" else "cloud"


def guard_secret(force: bool = False) -> None:
    """Refuse to print a credential onto a terminal unless `force`.

    Pipes and redirects are unaffected, so scripts keep working.
    """
    if sys.stdout.isatty() and not force:
        raise UsageError("refusing to print a credential to a terminal; pass --force")


class UsageError(click.ClickException):
    exit_code = EXIT_USAGE


class AuthRequired(click.ClickException):
    exit_code = EXIT_AUTH


def handles_errors(fn):
    """Map config/transport exceptions onto CLI exit codes in one place.

    Every command used to carry its own copy of this five-handler block.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ConfigError as exc:
            raise UsageError(str(exc)) from exc
        except targets.AmbiguousId as exc:
            print_ambiguous(exc)
            raise UsageError(f"ambiguous id {exc.prefix!r}; use a longer prefix") from exc
        except targets.InvalidArgument as exc:
            raise UsageError(str(exc)) from exc
        except targets.AuthRejected as exc:
            raise AuthRequired(str(exc)) from exc
        except targets.AuthError as exc:
            raise AuthRequired(str(exc)) from exc
        except httpx.HTTPError as exc:
            # Nothing should reach this net (transport maps its own errors), but a
            # stray httpx failure must never surface as a traceback.
            raise click.ClickException(f"cannot reach the host: {exc}") from exc
        except targets.NotReady as exc:
            raise click.ClickException(str(exc)) from exc
        except targets.TargetError as exc:
            raise click.ClickException(str(exc)) from exc

    return wrapper


def http_client(timeout: float = 15.0) -> httpx.Client:
    return httpx.Client(timeout=timeout, follow_redirects=True)


def read_api_key(api_key: str | None, stdin: bool, env_var: str | None) -> str | None:
    """The credential named by the flags, or None when none was given.

    None lets the caller fall back to discovery or a prompt. An empty value is
    refused rather than installed: it would fail verification with a message
    about the host, pointing the user at the wrong thing.
    `--api-key-stdin` reads exactly one line: a second non-empty line means the
    pipe carried something other than one key (a file of keys, or a stray
    paste), and guessing which line is the credential would be worse than
    refusing.
    """
    given = [
        flag
        for flag, present in (
            ("--api-key", api_key is not None),
            ("--api-key-stdin", stdin),
            ("--token-env", bool(env_var)),
        )
        if present
    ]
    if len(given) > 1:
        raise UsageError(f"pass only one of {', '.join(given)}")
    if not given:
        return None
    if api_key is not None:
        key = api_key.strip()
    elif stdin:
        key = sys.stdin.readline().strip()
        if sys.stdin.readline().strip():
            raise UsageError(
                "--api-key-stdin reads exactly one line; stdin carried more "
                "(pipe one key, or pass --api-key)"
            )
    else:
        key = (os.environ.get(env_var) or "").strip()
        if not key:
            raise UsageError(
                f"--token-env {env_var} is not set; export it (or pass --api-key) "
                "so the credential can be verified"
            )
    if not key:
        raise UsageError(f"{given[0]} was empty; pass the API key to install")
    return key


def source_for(stdin: bool, env_var: str | None) -> str | None:
    if env_var:
        return f"env:{env_var}"
    return None


def _json_callback(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    """Let `--json` appear after the subcommand, not only before it."""
    if value:
        ctx.ensure_object(dict)["json"] = True


def _json_option() -> click.Option:
    return click.Option(
        ["--json", "as_json"],
        is_flag=True,
        expose_value=False,
        callback=_json_callback,
        help="Machine-readable output.",
    )


def _debug_callback(_ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    if value:
        targets.set_debug(True)


def _debug_option() -> click.Option:
    return click.Option(
        ["--debug", "debug"],
        is_flag=True,
        expose_value=False,
        callback=_debug_callback,
        help="Log each request (plane and URL, never credentials).",
    )


def _host_callback(ctx: click.Context, _param: click.Parameter, value: str | None) -> None:
    if value:
        ctx.ensure_object(dict)["host"] = value


_HOST_HELP = "Host name or URL (a command's own --host wins over this one)."


def _host_option() -> click.Option:
    return click.Option(
        ["--host", "host"],
        expose_value=False,
        callback=_host_callback,
        help=_HOST_HELP,
    )


def add_global_flags(group: click.Group) -> None:
    """Attach `--json`, `--debug` and `--host` to every command, groups included.

    `--host` is only attached where a command has no `--host` of its own, so
    `oh --host acme conv list`, `oh conv --host acme list` and
    `oh conv list --host acme` all work and the closest one wins.
    """
    for command in group.commands.values():
        names = {getattr(param, "name", None) for param in command.params}
        opts = {opt for param in command.params for opt in getattr(param, "opts", [])}
        if "as_json" not in names:
            command.params.append(_json_option())
        if "debug" not in names:
            command.params.append(_debug_option())
        if "--host" not in opts:
            command.params.append(_host_option())
        if isinstance(command, click.Group):
            add_global_flags(command)


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.option("--host", "host", expose_value=False, callback=_host_callback, help=_HOST_HELP)
@click.option(
    "--debug",
    is_flag=True,
    expose_value=False,
    callback=_debug_callback,
    help="Log each request (plane and URL, never credentials).",
)
@click.version_option(package_name="openhands-oh", prog_name="oh")
@click.pass_context
def main(ctx: click.Context, as_json: bool) -> None:
    """A gh-style CLI for OpenHands Cloud and Agent Canvas."""
    ctx.ensure_object(dict)
    ctx.obj["json"] = as_json


def short_time(value: str | None) -> str:
    return str(value)[:16].replace("T", " ") if value else "-"


def truncate(value: str | None, width: int = 40) -> str:
    text = (value or "-").replace("\n", " ")
    return text if len(text) <= width else text[: width - 1] + "…"


def short_workspace(value: str | None, width: int = 32) -> str:
    """A workspace path for a narrow column: home as `~`, the directory name kept.

    Local workspaces live under a shared root and are usually named after the
    conversation id, so the directory is what tells rows apart — a conversation
    can run in another conversation's directory. Keep the directory whole and
    cut the name from the same end the ID column shows, so the two line up.
    """
    text = (value or "").strip().replace("\n", " ")
    if not text:
        return "-"
    home = os.path.expanduser("~")
    if home and home != "~" and (text == home or text.startswith(home + os.sep)):
        text = "~" + text[len(home) :]
    if len(text) <= width:
        return text
    directory, sep, name = text.rpartition(os.sep)
    if sep and len(directory) + 5 <= width:
        room = width - len(directory) - 1
        return f"{directory}{sep}{name[: room - 1]}…"
    return text[: width - 1] + "…"


def conversation_json(item: targets.Conversation, kind: str) -> dict:
    """A conversation as `--json` prints it, tagged with the plane it came from.

    Both planes share one schema, so a field a plane has no concept of is null:
    local conversations never have `repo`, `branch`, `trigger` or a sandbox, and
    cloud conversations never have a `workspace`. `kind` is what separates such
    a null from a value the plane can have but this conversation has not set.

    `usage` is appended last, and only when the record carries it: it is the one
    field whose absence is normal (an older conversation, a cloud row the webhook
    has not synced), and printing `null` there would read as "spent nothing".
    """
    data = {"kind": kind, **item.as_dict()}
    usage = item.usage
    if usage:
        data["usage"] = usage.as_dict()
    return data


def print_ambiguous(exc: targets.AmbiguousId) -> None:
    """List the candidates, on stderr, so `--json` stdout stays machine-readable."""
    ctx = click.get_current_context(silent=True)
    as_json = bool(ctx is not None and ctx.obj and ctx.obj.get("json"))
    if as_json:
        payload = {
            "error": "ambiguous id",
            "prefix": exc.prefix,
            "matches": [
                {
                    "id": item.id,
                    "title": item.title,
                    "status": item.status,
                    "updated_at": item.updated_at,
                }
                for item in exc.matches
            ],
        }
        click.echo(jsonlib.dumps(payload), err=True)
        return
    ui.warn(f"{ui.escape(repr(exc.prefix))} matches {len(exc.matches)} conversations:")
    ui.table(
        [
            ui.Col("ID", width=8),
            ui.Col("TITLE"),
            ui.Col("STATUS", width=8),
            ui.Col("UPDATED", width=16),
        ],
        [
            [
                item.id[:8],
                item.title or "(untitled)",
                item.status or "-",
                short_time(item.updated_at),
            ]
            for item in exc.matches[:10]
        ],
        stderr=True,
    )


def cloud_target(resolved: resolve.Resolved, feature: str) -> targets.CloudTarget:
    """Return the target for a cloud-only feature, or explain why it can't be."""
    if resolved.host.kind != "cloud":
        raise UsageError(f"{feature} is a cloud concept; a local host has no such resource")
    target = targets.target_for(resolved.host)
    assert isinstance(target, targets.CloudTarget)
    return target


def load_resolved(host_arg: str | None) -> resolve.Resolved:
    """Resolve the host a command should use.

    A command's own `--host` wins; otherwise the global one (`oh --host ... cmd`)
    applies, then `OH_HOST`, then the configured current host.
    """
    if host_arg is None:
        ctx = click.get_current_context(silent=True)
        obj = getattr(ctx, "obj", None)
        if isinstance(obj, dict):
            host_arg = obj.get("host")
    return resolve.resolve(cfglib.load(), host_arg)


RELATIVE_TIME_RE = re.compile(r"^(\d+)([mhdw])$")
_TIME_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


def parse_when(value: str | None) -> datetime | None:
    """Parse `7d` / `12h` / `30m` / `2w` or an ISO date into an aware datetime."""
    if not value:
        return None
    text = value.strip()
    match = RELATIVE_TIME_RE.match(text.lower())
    if match:
        delta = timedelta(**{_TIME_UNITS[match.group(2)]: int(match.group(1))})
        return datetime.now(timezone.utc) - delta
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise UsageError(f"cannot parse time {value!r}; use 7d, 12h or an ISO date") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def parse_tags(pairs: tuple[str, ...]) -> dict[str, str]:
    """Turn repeatable `KEY=VALUE` options into a dict."""
    tags: dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise UsageError(f"--tag expects KEY=VALUE, got {pair!r}")
        tags[key] = value
    return tags


def archived_partition(archived: bool, active: bool) -> bool | None:
    """Tri-state partition filter: None means both.

    Shared by every command that takes `--archived`/`--active`, so the flags mean
    the same thing (and refuse the same combination) wherever they appear.
    """
    if archived and active:
        raise UsageError("--active and --archived are mutually exclusive")
    if archived:
        return True
    if active:
        return False
    return None


def conversation_filters(
    *,
    status: str | None = None,
    repo: str | None = None,
    workspace: str | None = None,
    title_contains: str | None = None,
    tag_pairs: tuple[str, ...] = (),
    since: str | None = None,
    until: str | None = None,
    has_tags: tuple[str, ...] = (),
    without_tags: tuple[str, ...] = (),
    automations: bool | None = None,
    archived: bool | None = None,
    children: bool | None = None,
    parent_id: str | None = None,
    with_children: bool | None = None,
) -> targets.Filters:
    return targets.Filters(
        status=status,
        repo=repo,
        workspace=os.path.expanduser(workspace) if workspace else None,
        title_contains=title_contains,
        tags=parse_tags(tag_pairs),
        since=parse_when(since),
        until=parse_when(until),
        has_tags=has_tags,
        without_tags=without_tags,
        automations=automations,
        archived=archived,
        children=children,
        parent_id=parent_id,
        with_children=with_children,
    )


def check_plane_filters(target: targets.Target, *, repo: str | None, workspace: str | None) -> None:
    """Refuse the identity filter the plane has no concept of.

    Each plane names a conversation's project one way: cloud clones a repository,
    a local agent server works from a directory. The other flag can only match
    zero rows, which reads as "no conversations" rather than "wrong flag".
    """
    if repo and not target.HAS_REPOS:
        raise UsageError(
            "a local agent server has no repositories; its conversations run in a "
            "workspace directory (filter with --workspace)"
        )
    if workspace and target.HAS_REPOS:
        raise UsageError(
            "cloud conversations run in a cloned repository, not a workspace (filter with --repo)"
        )

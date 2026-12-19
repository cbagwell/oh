"""Host resolution: --host > OH_HOST > current_host.

Conversations are always addressed explicitly. There is deliberately no
directory -> conversation mapping: on cloud there is usually no local checkout,
and on a local agent server the workspace directory *is* the conversation, so a
directory link mostly creates ambiguity (two conversations on one directory,
stale paths, hidden state).
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import httpx

from . import auth as authlib
from .config import Config, ConfigError, Host, normalize_url


@dataclass
class Resolved:
    host: Host
    source: str


def _ephemeral(url: str, client: httpx.Client | None = None) -> Host:
    """A URL passed directly: never written to config, credential from OH_TOKEN."""
    base = normalize_url(url)
    owns = client is None
    client = client or httpx.Client(timeout=15.0, follow_redirects=True)
    try:
        kind, _detail = authlib.probe(client, base)
    finally:
        if owns:
            client.close()
    if not kind:
        raise ConfigError(f"{base} answered neither an agent server nor a cloud app server")
    return Host(name=base, kind=kind, host=base, api_key=None, source="env:OH_TOKEN")


def resolve(
    config: Config,
    host_arg: str | None = None,
    client: httpx.Client | None = None,
) -> Resolved:
    if host_arg:
        if host_arg in config.hosts:
            return Resolved(config.get(host_arg), "--host")
        if "://" in host_arg or host_arg.startswith(("localhost", "127.0.0.1")):
            return Resolved(_ephemeral(host_arg, client), "--host (url)")
        raise ConfigError(
            f"unknown host {host_arg!r} (configured: {', '.join(sorted(config.hosts)) or 'none'})"
        )

    env = os.environ.get("OH_HOST")
    if env:
        if env in config.hosts:
            return Resolved(config.get(env), "OH_HOST")
        if "://" in env or env.startswith(("localhost", "127.0.0.1")):
            return Resolved(_ephemeral(env, client), "OH_HOST (url)")
        raise ConfigError(f"OH_HOST={env!r} is not a configured host or a URL")

    current = config.current()
    if current:
        return Resolved(current, "current_host")

    raise ConfigError("no host configured; run `oh auth login`")

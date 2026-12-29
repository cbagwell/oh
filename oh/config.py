"""Config and host registry for `oh`.

Mirrors the Agent Canvas backend model: a host has an id (stable), a name
(user-facing), a kind (protocol), a base URL and a credential.
"""

from __future__ import annotations

import os
import re
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

CONFIG_VERSION = 1
DEFAULT_CLOUD_HOST = "https://app.all-hands.dev"
LOOPBACK = {"localhost", "127.0.0.1", "::1", "[::1]"}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,38}$")
# The agent-canvas ingress only: it is what routes `/vscode` to a local editor.
# The bare agent server's own port (18000 by default) has no editor route, so
# offering it steers `auth login` to a host where `conv open --vscode` breaks.
# An explicit `--host` still reaches either.
LOCAL_CANDIDATES = ("http://localhost:8000",)


class ConfigError(Exception):
    pass


def config_dir() -> Path:
    override = os.environ.get("OH_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base).expanduser() if base else Path.home() / ".config"
    return root / "oh"


def config_path() -> Path:
    return config_dir() / "config.yml"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def hostname_of(url: str) -> str:
    parsed = urlparse(url if "//" in url else f"//{url}")
    return (parsed.hostname or url).lower()


def normalize_url(url: str) -> str:
    """A base URL with no trailing slash.

    A scheme-less loopback address is a local Agent Canvas, which speaks plain
    http; everything else defaults to https. Embedded credentials are refused
    rather than stored and printed: `oh auth login` is the way to hold a key.
    """
    url = url.strip().rstrip("/")
    if "//" not in url:
        scheme = "http" if hostname_of(url) in LOOPBACK else "https"
        url = f"{scheme}://{url}"
    parsed = urlparse(url)
    if parsed.username or parsed.password:
        raise ConfigError(
            f"{hostname_of(url)} has a username or password in the URL; "
            "credentials belong in `oh auth login`, not the host"
        )
    return url


def validate_name(name: str) -> str:
    if not NAME_RE.match(name):
        raise ConfigError(
            f"invalid host name {name!r}: use lowercase letters, digits, '.', '_' or '-' "
            "(max 39 chars)"
        )
    return name


def derive_name(url: str, kind: str) -> str:
    hostname = hostname_of(url)
    if kind == "cloud" and hostname == "app.all-hands.dev":
        return "cloud"
    if kind == "local" and hostname in LOOPBACK:
        return "local"
    slug = re.sub(r"[^a-z0-9]+", "-", hostname).strip("-")
    return (slug or "host")[:39]


@dataclass
class Host:
    name: str
    kind: str  # "local" (agent server) | "cloud" (app server)
    host: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    auth_method: str = "api_key"  # "api_key" | "device"
    api_key: str | None = None
    # Where the credential really lives: "file:/path", "env:VAR", or None (inline).
    source: str | None = None
    account: str | None = None
    is_saas: bool | None = None
    last_verified: str | None = None
    connection_revision: int = 0
    # Which remote API key this credential is. Recorded because an expired
    # token can no longer answer `/api/keys/current`, and `auth refresh` needs
    # the id to retire the dead key it is replacing.
    key_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "host": self.host,
            "auth": {"method": self.auth_method},
            "connection_revision": self.connection_revision,
        }
        if self.api_key is not None:
            data["auth"]["api_key"] = self.api_key
        if self.source:
            data["auth"]["source"] = self.source
        if self.key_id is not None:
            data["key_id"] = self.key_id
        for key in ("account", "is_saas", "last_verified"):
            value = getattr(self, key)
            if value is not None:
                data[key] = value
        return data

    @classmethod
    def from_dict(cls, name: str, data: dict[str, Any]) -> Host:
        host = data.get("host")
        if not isinstance(host, str) or not host:
            raise ConfigError(f"host {name!r} has no 'host' entry")
        auth = data.get("auth") or {}
        revision = data.get("connection_revision", 0) or 0
        try:
            revision = int(revision)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"host {name!r} has a non-numeric connection_revision") from exc
        # `key_id` is advisory metadata, not identity: a bad value is dropped
        # rather than failing the whole config the way a bad revision does.
        key_id = data.get("key_id")
        try:
            key_id = int(key_id) if key_id is not None else None
        except (TypeError, ValueError):
            key_id = None
        return cls(
            name=name,
            kind=data.get("kind", "local"),
            host=host,
            id=data.get("id") or uuid.uuid4().hex[:8],
            auth_method=auth.get("method", "api_key"),
            api_key=auth.get("api_key"),
            source=auth.get("source"),
            account=data.get("account"),
            is_saas=data.get("is_saas"),
            last_verified=data.get("last_verified"),
            connection_revision=revision,
            key_id=key_id,
        )


@dataclass
class Config:
    current_host: str | None = None
    hosts: dict[str, Host] = field(default_factory=dict)

    # -- queries ---------------------------------------------------------
    def get(self, name: str) -> Host:
        try:
            return self.hosts[name]
        except KeyError:
            known = ", ".join(sorted(self.hosts)) or "none"
            raise ConfigError(f"unknown host {name!r} (configured: {known})") from None

    def current(self) -> Host | None:
        if self.current_host and self.current_host in self.hosts:
            return self.hosts[self.current_host]
        return None

    # -- mutations -------------------------------------------------------
    def add(self, host: Host, use: bool = False) -> Host:
        self.hosts[host.name] = host
        if use or not self.current_host:
            self.current_host = host.name
        return host

    def remove(self, name: str) -> None:
        self.get(name)
        del self.hosts[name]
        if self.current_host == name:
            self.current_host = next(iter(self.hosts), None)

    def rename(self, old: str, new: str) -> None:
        host = self.get(old)
        validate_name(new)
        if new in self.hosts:
            raise ConfigError(f"host {new!r} already exists")
        host.name = new
        self.hosts = {(new if key == old else key): value for key, value in self.hosts.items()}
        if self.current_host == old:
            self.current_host = new

    # -- persistence -----------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "version": CONFIG_VERSION,
            "current_host": self.current_host,
            "hosts": {name: host.to_dict() for name, host in self.hosts.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Config:
        hosts: dict[str, Host] = {}
        for name, value in (data.get("hosts") or {}).items():
            if not isinstance(value, dict):
                raise ConfigError(f"host {name!r} is not a mapping")
            hosts[name] = Host.from_dict(name, value)
        return cls(current_host=data.get("current_host"), hosts=hosts)


def load() -> Config:
    path = config_path()
    if not path.exists():
        return Config()
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as exc:
        # PyYAML's message spans several lines; the CLI prints one line per error.
        detail = " ".join(str(exc).split())
        raise ConfigError(f"cannot parse {path}: {detail}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} is not a mapping")
    version = data.get("version")
    if version is not None and version != CONFIG_VERSION:
        raise ConfigError(
            f"{path} is version {version}; this oh understands version {CONFIG_VERSION}"
        )
    return Config.from_dict(data)


def save(config: Config) -> Path:
    directory = config_dir()
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    path = config_path()
    # A unique temp name per writer: two `oh` runs must not replace each other's file.
    fd, tmp_name = tempfile.mkstemp(dir=directory, prefix=".config-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(yaml.safe_dump(config.to_dict(), sort_keys=False))
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return path

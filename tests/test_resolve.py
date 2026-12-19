import httpx
import pytest

from oh import resolve as rs
from oh.config import Config, ConfigError, Host


def make_config():
    config = Config()
    config.add(Host(name="local", kind="local", host="http://localhost:8000"))
    config.add(Host(name="cloud", kind="cloud", host="https://cloud"))
    return config


def test_current_host_used(monkeypatch):
    monkeypatch.delenv("OH_HOST", raising=False)
    resolved = rs.resolve(make_config())
    assert resolved.host.name == "local"
    assert resolved.source == "current_host"


def test_flag_beats_env(monkeypatch):
    monkeypatch.setenv("OH_HOST", "local")
    resolved = rs.resolve(make_config(), host_arg="cloud")
    assert resolved.host.name == "cloud"
    assert resolved.source == "--host"


def test_env_beats_current(monkeypatch):
    monkeypatch.setenv("OH_HOST", "cloud")
    resolved = rs.resolve(make_config())
    assert resolved.host.name == "cloud"
    assert resolved.source == "OH_HOST"


def test_unknown_name_errors_with_choices(monkeypatch):
    monkeypatch.delenv("OH_HOST", raising=False)
    with pytest.raises(ConfigError) as exc:
        rs.resolve(make_config(), host_arg="nope")
    assert "local" in str(exc.value)


def test_no_hosts_configured(monkeypatch):
    monkeypatch.delenv("OH_HOST", raising=False)
    with pytest.raises(ConfigError):
        rs.resolve(Config())


def test_url_is_ephemeral_and_probed():
    def handler(request):
        if request.url.path == "/server_info":
            return httpx.Response(200, json={"version": "1.0"})
        return httpx.Response(404, json={})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        resolved = rs.resolve(Config(), host_arg="http://box.lan:3000", client=client)
    assert resolved.host.kind == "local"
    assert resolved.host.source == "env:OH_TOKEN"
    assert resolved.source == "--host (url)"


def test_url_without_protocol_errors():
    def handler(request):
        return httpx.Response(404, json={})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ConfigError):
            rs.resolve(Config(), host_arg="http://nowhere.invalid", client=client)

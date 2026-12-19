import os
import stat

import pytest

from oh import config as cfg


def test_derive_name_defaults():
    assert cfg.derive_name("https://app.all-hands.dev", "cloud") == "cloud"
    assert cfg.derive_name("http://localhost:8000", "local") == "local"
    assert cfg.derive_name("http://127.0.0.1:8000", "local") == "local"
    assert cfg.derive_name("https://openhands.acme.internal", "cloud") == "openhands-acme-internal"


def test_validate_name_rejects_uppercase():
    with pytest.raises(cfg.ConfigError):
        cfg.validate_name("WorkBox")


def test_roundtrip_and_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))
    config = cfg.Config()
    host = cfg.Host(name="local", kind="local", host="http://localhost:8000", api_key="k")
    config.add(host)
    path = cfg.save(config)

    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700

    loaded = cfg.load()
    assert loaded.current_host == "local"
    assert loaded.hosts["local"].api_key == "k"
    assert loaded.hosts["local"].id == host.id


def test_rename_moves_current(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))
    config = cfg.Config()
    config.add(cfg.Host(name="local", kind="local", host="http://localhost:8000"))

    config.rename("local", "work-box")

    assert list(config.hosts) == ["work-box"]
    assert config.current_host == "work-box"


def test_legacy_links_key_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))
    path = cfg.config_path()
    path.parent.mkdir(parents=True)
    path.write_text(
        "version: 1\n"
        "current_host: local\n"
        "hosts:\n"
        "  local:\n"
        "    id: abc\n"
        "    kind: local\n"
        "    host: http://localhost:8000\n"
        "links:\n"
        "  - path: /tmp/x\n"
        "    host: local\n"
    )

    loaded = cfg.load()
    assert list(loaded.hosts) == ["local"]
    assert "links" not in loaded.to_dict()


def test_remove_clears_current(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))
    config = cfg.Config()
    config.add(cfg.Host(name="a", kind="local", host="http://a"))
    config.add(cfg.Host(name="b", kind="cloud", host="http://b"))

    config.remove("a")

    assert config.current_host == "b"
    assert "a" not in config.hosts


def test_unknown_host_lists_configured(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))
    config = cfg.Config()
    config.add(cfg.Host(name="local", kind="local", host="http://localhost:8000"))

    with pytest.raises(cfg.ConfigError) as exc:
        config.get("nope")
    assert "local" in str(exc.value)


def _write_config(tmp_path, monkeypatch, body: str):
    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))
    path = cfg.config_path()
    path.parent.mkdir(parents=True)
    path.write_text(body)
    return path


def test_host_without_a_url_is_a_config_error(tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch, "version: 1\nhosts:\n  broken:\n    kind: cloud\n")

    with pytest.raises(cfg.ConfigError) as exc:
        cfg.load()
    assert "broken" in str(exc.value)
    assert "host" in str(exc.value)


def test_non_mapping_host_is_a_config_error(tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch, "version: 1\nhosts:\n  broken: just-a-string\n")

    with pytest.raises(cfg.ConfigError) as exc:
        cfg.load()
    assert "not a mapping" in str(exc.value)


def test_non_numeric_connection_revision_is_a_config_error(tmp_path, monkeypatch):
    _write_config(
        tmp_path,
        monkeypatch,
        "version: 1\nhosts:\n  a:\n    host: http://localhost:8000\n"
        "    connection_revision: soon\n",
    )

    with pytest.raises(cfg.ConfigError) as exc:
        cfg.load()
    assert "connection_revision" in str(exc.value)


def test_unknown_config_version_is_rejected(tmp_path, monkeypatch):
    _write_config(
        tmp_path,
        monkeypatch,
        "version: 99\nhosts:\n  a:\n    host: http://localhost:8000\n",
    )

    with pytest.raises(cfg.ConfigError) as exc:
        cfg.load()
    assert "version 99" in str(exc.value)

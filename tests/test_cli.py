from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from oh import targets as targets_mod
from oh.cli import main
from oh.targets import Conversation


class _FakeTargetBase(targets_mod.Target):
    """Ad-hoc fakes stand in for a real target, so they inherit its shared surface.

    Only `__init__` is overridden: there is no host to wire up, and the routes
    each test needs (`find`, `get`, `pause`, ...) are stubbed on the subclass.
    """

    def __init__(self):
        self.host = SimpleNamespace(name="fake", kind="cloud")
        self.base = "http://fake"
        self._client = None
        self._owns = False


def test_validate_start_flags_rejects_cross_plane_flags():
    from oh.cli import UsageError, validate_start_flags

    # Cloud: --workspace is meaningless (the sandbox clones --repo).
    with pytest.raises(UsageError) as exc:
        validate_start_flags("cloud", repo=None, branch=None, workspace="/tmp/x", sandbox_id=None)
    assert "--workspace" in str(exc.value)

    # Local: the clone flags are meaningless (the directory is the repo).
    for kwargs in (
        {"repo": "acme/api", "branch": None, "workspace": None, "sandbox_id": None},
        {"repo": None, "branch": "main", "workspace": None, "sandbox_id": None},
        {"repo": None, "branch": None, "workspace": None, "sandbox_id": "sbx1"},
    ):
        with pytest.raises(UsageError) as exc:
            validate_start_flags("local", **kwargs)
        assert "cloud hosts" in str(exc.value)

    # Valid combinations pass silently.
    validate_start_flags("cloud", repo="acme/api", branch="main", workspace=None, sandbox_id=None)
    validate_start_flags("local", repo=None, branch=None, workspace="/tmp/x", sandbox_id=None)


def test_json_accepted_after_subcommand(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))
    result = CliRunner().invoke(main, ["conv", "list", "--json"])
    assert "No such option" not in result.output
    # No hosts configured in the temp dir: it should be a config error, not a usage error.
    assert result.exit_code == 2


def test_json_accepted_before_subcommand(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))
    result = CliRunner().invoke(main, ["--json", "conv", "list"])
    assert "No such option" not in result.output
    assert result.exit_code == 2


def test_json_available_on_auth_and_config_commands(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))
    runner = CliRunner()
    for argv in (["auth", "list", "--json"], ["config", "path", "--json"]):
        result = runner.invoke(main, argv)
        assert "No such option" not in result.output


def test_help_shows_json_once():
    result = CliRunner().invoke(main, ["conv", "list", "--help"])
    assert result.exit_code == 0
    assert result.output.count("--json") == 1


def test_version_flag_reads_distribution_metadata():
    result = CliRunner().invoke(main, ["--version"])

    assert result.exit_code == 0, result.output
    assert result.output.startswith("oh, version ")
    assert "No package metadata" not in result.output


def test_json_available_on_a_group(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))

    result = CliRunner().invoke(main, ["conv", "--json", "list"])

    assert "No such option" not in result.output
    assert result.exit_code == 2


def test_config_path_json(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))

    result = CliRunner().invoke(main, ["config", "path", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["path"].endswith("config.yml")


def test_config_list_hides_stored_keys(tmp_path, monkeypatch):
    _write_host(
        tmp_path,
        monkeypatch,
        name="local",
        kind="local",
        host="http://localhost:8000",
        api_key="super-secret-value",
    )

    result = CliRunner().invoke(main, ["config", "list"])

    assert result.exit_code == 0, result.output
    assert "super-secret-value" not in result.output
    assert "local" in result.output


def test_completion_script_renders():
    result = CliRunner().invoke(main, ["completion", "bash"])

    assert result.exit_code == 0, result.output
    assert "_oh_completion" in result.output


def test_token_env_must_be_set(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))
    monkeypatch.delenv("OH_MISSING_KEY", raising=False)

    result = CliRunner().invoke(
        main, ["auth", "login", "--host", "http://127.0.0.1:9", "--token-env", "OH_MISSING_KEY"]
    )

    assert result.exit_code == 2
    assert "OH_MISSING_KEY" in result.output
    assert "not set" in result.output


def test_credential_flags_are_mutually_exclusive(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))

    result = CliRunner().invoke(
        main,
        ["auth", "login", "--host", "http://127.0.0.1:9", "--api-key", "k", "--token-env", "OH_X"],
    )

    assert result.exit_code == 2
    assert "only one of" in result.output


def _exec_harness(monkeypatch, *, workspace=None, get_raises=False, stopped=False):
    """Point `conv exec` at a target whose sandbox records how it was called."""

    from oh import targets as targets_mod
    from oh.cli import workspace as workspace_mod

    seen = {}

    class FakeSandbox:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def exec(self, command, cwd=None, timeout=None):
            seen.update(command=command, cwd=cwd, timeout=timeout)
            return {"stdout": "", "stderr": "", "exit_code": 0}

    class FakeTarget(_FakeTargetBase):
        def resolve_id(self, value, max_scan=500):
            return value

        def get(self, conversation_id):
            if get_raises:
                raise targets_mod.TargetError("not found")
            return SimpleNamespace(workspace=workspace)

        def sandbox(self, conversation_id):
            if stopped and not seen.get("started"):
                raise targets_mod.NotReady("the sandbox is stopped", status_code=409)
            return FakeSandbox()

        def start(self, conversation_id):
            seen["started"] = True
            return targets_mod.LifecycleOutcome(True)

    monkeypatch.setattr(
        workspace_mod,
        "load_resolved",
        lambda host_arg: SimpleNamespace(host=object(), source="test"),
    )
    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: FakeTarget())
    return seen


def test_conv_exec_runs_in_the_conversation_workspace(monkeypatch):
    seen = _exec_harness(monkeypatch, workspace="/w/project")

    result = CliRunner().invoke(main, ["conv", "exec", "c1", "--", "git", "status"])

    assert result.exit_code == 0, result.output
    assert seen["command"] == "git status"
    assert seen["cwd"] == "/w/project"


def test_conv_exec_cwd_flag_wins_over_the_workspace(monkeypatch):
    seen = _exec_harness(monkeypatch, workspace="/w/project")

    result = CliRunner().invoke(main, ["conv", "exec", "c1", "--cwd", "/tmp", "--", "ls"])

    assert result.exit_code == 0, result.output
    assert seen["cwd"] == "/tmp"


def test_conv_exec_empty_cwd_asks_for_the_server_default(monkeypatch):
    """`--cwd ""` is the escape hatch: no cwd is sent, the server picks."""
    seen = _exec_harness(monkeypatch, workspace="/w/project")

    result = CliRunner().invoke(main, ["conv", "exec", "c1", "--cwd", "", "--", "ls"])

    assert result.exit_code == 0, result.output
    assert seen["cwd"] == ""


def test_conv_exec_without_a_reported_workspace_leaves_cwd_to_the_server(monkeypatch):
    seen = _exec_harness(monkeypatch, get_raises=True)

    result = CliRunner().invoke(main, ["conv", "exec", "c1", "--", "ls"])

    assert result.exit_code == 0, result.output
    assert seen["cwd"] is None


def test_conv_exec_keeps_a_cwd_after_the_double_dash_in_the_command(monkeypatch):
    """Past `--` the shell owns the words: `--cwd` there is the command's."""
    seen = _exec_harness(monkeypatch, workspace="/w/project")

    result = CliRunner().invoke(main, ["conv", "exec", "c1", "--", "ls", "--cwd", "/x"])

    assert result.exit_code == 0, result.output
    assert seen["command"] == "ls --cwd /x"
    assert seen["cwd"] == "/w/project"


def test_conv_exec_propagates_the_remote_exit_code(monkeypatch):
    from oh import targets as targets_mod
    from oh.cli import workspace as workspace_mod

    class FakeSandbox:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def exec(self, command, cwd=None, timeout=None):
            return {"stdout": "", "stderr": "boom\n", "exit_code": 7}

    class FakeTarget(_FakeTargetBase):
        def resolve_id(self, value, max_scan=500):
            return value

        def get(self, conversation_id):
            raise targets_mod.TargetError("not found")

        def sandbox(self, conversation_id):
            return FakeSandbox()

    monkeypatch.setattr(
        workspace_mod,
        "load_resolved",
        lambda host_arg: SimpleNamespace(host=object(), source="test"),
    )
    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: FakeTarget())

    result = CliRunner().invoke(main, ["conv", "exec", "c1", "--", "false"])

    assert result.exit_code == 7
    assert "boom" in result.output


def test_conv_exec_start_resumes_a_stopped_sandbox(monkeypatch):
    seen = _exec_harness(monkeypatch, workspace="/w", stopped=True)

    result = CliRunner().invoke(main, ["conv", "exec", "c1", "--start", "--", "ls"])

    assert result.exit_code == 0, result.output
    assert seen["started"] is True
    assert seen["command"] == "ls"


def test_conv_exec_keeps_the_stopped_sandbox_refusal_without_start(monkeypatch):
    seen = _exec_harness(monkeypatch, workspace="/w", stopped=True)

    result = CliRunner().invoke(main, ["conv", "exec", "c1", "--", "ls"])

    assert result.exit_code == 1
    assert "stopped" in result.output
    assert "started" not in seen


def test_conv_exec_start_does_nothing_when_the_sandbox_is_up(monkeypatch):
    seen = _exec_harness(monkeypatch, workspace="/w")

    result = CliRunner().invoke(main, ["conv", "exec", "c1", "--start", "--", "ls"])

    assert result.exit_code == 0, result.output
    assert "started" not in seen


def _write_host(tmp_path, monkeypatch, **host_kwargs):
    from oh import config as cfglib

    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))
    config = cfglib.Config()
    config.add(cfglib.Host(**host_kwargs))
    cfglib.save(config)


def test_auth_export_quotes_values(tmp_path, monkeypatch):
    import yaml

    _write_host(
        tmp_path,
        monkeypatch,
        name="local",
        kind="local",
        host="http://localhost:8000",
        api_key="a b$c`d",
    )

    result = CliRunner().invoke(main, ["auth", "export"])

    assert result.exit_code == 0, result.output
    assert "export OH_HOST=local" in result.output
    assert "export OH_TOKEN='a b$c`d'" in result.output

    result = CliRunner().invoke(main, ["auth", "export", "--format", "yaml"])

    assert result.exit_code == 0, result.output
    assert yaml.safe_load(result.output) == {"OH_HOST": "local", "OH_TOKEN": "a b$c`d"}


def test_llm_export_quotes_values(tmp_path, monkeypatch):
    from oh import targets as targets_mod

    _write_host(
        tmp_path,
        monkeypatch,
        name="cloud",
        kind="cloud",
        host="https://cloud.test",
        api_key="k",
    )

    class FakeCloud(targets_mod.CloudTarget):
        def llm_key(self):
            return "sk-a b$c"

        def llm_base_url(self):
            return "https://llm.test/v1"

    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: FakeCloud(host))

    result = CliRunner().invoke(main, ["llm", "export"])

    assert result.exit_code == 0, result.output
    assert "export LLM_API_KEY='sk-a b$c'" in result.output
    assert "export LLM_BASE_URL=https://llm.test/v1" in result.output


def _llm_export_harness(tmp_path, monkeypatch, *, key="sk-a b$c", base_url="https://llm.test/v1"):
    from oh import targets as targets_mod

    _write_host(
        tmp_path, monkeypatch, name="cloud", kind="cloud", host="https://cloud.test", api_key="k"
    )

    class FakeCloud(targets_mod.CloudTarget):
        def llm_key(self):
            return key

        def llm_base_url(self):
            return base_url

    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: FakeCloud(host))


def test_llm_export_shell_fish(tmp_path, monkeypatch):
    _llm_export_harness(tmp_path, monkeypatch)

    result = CliRunner().invoke(main, ["llm", "export", "--shell", "fish"])

    assert result.exit_code == 0, result.output
    assert "set -gx LLM_API_KEY 'sk-a b$c'" in result.output
    assert "set -gx LLM_BASE_URL 'https://llm.test/v1'" in result.output


def test_llm_export_shell_powershell(tmp_path, monkeypatch):
    _llm_export_harness(tmp_path, monkeypatch, key="sk-it's")

    result = CliRunner().invoke(main, ["llm", "export", "--shell", "powershell"])

    assert result.exit_code == 0, result.output
    assert "$env:LLM_API_KEY = 'sk-it''s'" in result.output


def test_llm_export_shell_cmd(tmp_path, monkeypatch):
    _llm_export_harness(tmp_path, monkeypatch)

    result = CliRunner().invoke(main, ["llm", "export", "--shell", "cmd"])

    assert result.exit_code == 0, result.output
    assert 'set "LLM_API_KEY=sk-a b$c"' in result.output


def test_llm_export_refuses_shell_with_json(tmp_path, monkeypatch):
    _llm_export_harness(tmp_path, monkeypatch)

    result = CliRunner().invoke(main, ["llm", "export", "--shell", "fish", "--format", "json"])

    assert result.exit_code == 2
    assert "pick one" in result.output


@pytest.mark.parametrize(
    ("shell", "value", "expected"),
    [
        ("posix", "a b$c`d", "export K='a b$c`d'"),
        ("fish", "a\\b", "set -gx K 'a\\\\b'"),
        ("fish", "a'b", "set -gx K 'a\\'b'"),
        ("powershell", "a'b", "$env:K = 'a''b'"),
        ("cmd", "a b", 'set "K=a b"'),
    ],
)
def test_shell_assignment_quoting(shell, value, expected):
    from oh.cli.resources import shell_assignment

    assert shell_assignment(shell, "K", value) == expected


def test_auth_token_json_is_an_object(tmp_path, monkeypatch):
    _write_host(
        tmp_path,
        monkeypatch,
        name="local",
        kind="local",
        host="http://localhost:8000",
        api_key="k",
    )

    result = CliRunner().invoke(main, ["auth", "token", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"host": "local", "token": "k"}


def test_auth_export_json_is_an_object(tmp_path, monkeypatch):
    _write_host(
        tmp_path,
        monkeypatch,
        name="local",
        kind="local",
        host="http://localhost:8000",
        api_key="k",
    )

    result = CliRunner().invoke(main, ["auth", "export", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"OH_HOST": "local", "OH_TOKEN": "k"}


def test_guard_secret_refuses_a_terminal(monkeypatch):
    from oh.cli import common

    monkeypatch.setattr(common.sys, "stdout", SimpleNamespace(isatty=lambda: True))

    with pytest.raises(common.UsageError) as exc:
        common.guard_secret()
    assert "--force" in str(exc.value)

    common.guard_secret(force=True)


def test_guard_secret_refuses_a_forced_terminal(monkeypatch):
    from oh import ui
    from oh.cli import common

    # A pager shows the secret on the same screen a terminal would.
    monkeypatch.setattr(common.sys, "stdout", SimpleNamespace(isatty=lambda: False))
    monkeypatch.setattr(ui, "FORCED_TERMINAL", True)

    with pytest.raises(common.UsageError):
        common.guard_secret()


def test_force_terminal_accepted_before_and_after_subcommand(tmp_path, monkeypatch):
    from oh import ui

    calls = []
    monkeypatch.setattr(ui, "force_terminal", lambda: calls.append(True))
    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))
    for args in (
        ["--tty", "conv", "list"],
        ["-T", "conv", "list"],
        ["conv", "--tty", "list"],
        ["conv", "-T", "list"],
        ["conv", "list", "--tty"],
        ["conv", "list", "-T"],
    ):
        result = CliRunner().invoke(main, args)
        assert "No such option" not in result.output
        # No hosts configured: a config error, which means the flag parsed.
        assert result.exit_code == 2
    assert len(calls) == 6


def test_force_terminal_is_not_a_flag_any_more(monkeypatch):
    """`--tty` replaced it before release; the old spelling must stay unknown."""
    from oh import ui

    calls = []
    monkeypatch.setattr(ui, "force_terminal", lambda: calls.append(True))

    result = CliRunner().invoke(main, ["conv", "logs", "c1", "--force-terminal"])

    assert result.exit_code == 2
    assert "No such option" in result.output
    assert calls == [], "the option must not exist at all, not quietly work"


def test_force_terminal_reconfigures_the_console(monkeypatch):
    from oh import ui

    class FakeTarget(_FakeTargetBase):
        def find(self, filters, limit=30):
            return []

        def count(self, filters):
            return 0

    monkeypatch.setattr(ui, "console", ui.console)
    monkeypatch.setattr(ui, "err_console", ui.err_console)
    monkeypatch.setattr(ui, "FORCED_TERMINAL", False)
    monkeypatch.setattr(ui, "terminal_width", lambda: 99)
    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list", "-T"])

    assert result.exit_code == 0, result.output
    assert ui.console.width == 99
    assert ui.console.is_terminal


@pytest.mark.parametrize(
    "args",
    [
        ["auth", "token"],
        ["auth", "export"],
        ["llm", "key"],
        ["llm", "rotate"],
        ["llm", "export"],
    ],
)
def test_credential_commands_offer_force(args):
    result = CliRunner().invoke(main, [*args, "--help"])

    assert result.exit_code == 0, result.output
    assert "--force" in result.output


class _ApiResponse:
    """The slice of `httpx.Response` that `oh api` reads."""

    def __init__(self, payload=None, text=""):
        self.payload = payload
        self.text = text

    def json(self):
        if self.payload is None:
            raise ValueError("not JSON")
        return self.payload


def _api_harness(monkeypatch, *, payload=None, text=None, kind="cloud", error=None):
    """Point `oh api` at a fake target that records requests."""
    from oh import targets as targets_mod
    from oh.cli import dev

    seen = []

    class FakeSandbox:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def _request(self, method, path, json_body=None):
            seen.append(("sandbox", method, path, json_body))
            return _ApiResponse(payload, text or "")

    class FakeTarget(_FakeTargetBase):
        def resolve_id(self, value, max_scan=500):
            return value

        def _request(self, method, path, json_body=None):
            seen.append(("app", method, path, json_body))
            if error is not None:
                raise error
            return _ApiResponse(payload, text or "")

        def sandbox(self, conversation_id):
            return FakeSandbox()

    monkeypatch.setattr(
        dev,
        "load_resolved",
        lambda host_arg: SimpleNamespace(host=SimpleNamespace(kind=kind), source="test"),
    )
    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: FakeTarget())
    return seen


def test_api_calls_the_app_plane_and_prints_json(monkeypatch):
    seen = _api_harness(monkeypatch, payload={"login": "me"})

    result = CliRunner().invoke(main, ["api", "/api/v1/users/me"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"login": "me"}
    assert seen == [("app", "GET", "/api/v1/users/me", None)]


def test_api_sends_a_body_and_method(monkeypatch):
    seen = _api_harness(monkeypatch, payload={"ok": True})

    result = CliRunner().invoke(
        main, ["api", "/api/v1/things", "-X", "POST", "-d", '{"name": "x"}']
    )

    assert result.exit_code == 0, result.output
    assert seen == [("app", "POST", "/api/v1/things", {"name": "x"})]


def test_api_can_target_the_sandbox_plane(monkeypatch):
    seen = _api_harness(monkeypatch, payload=[])

    result = CliRunner().invoke(
        main, ["api", "/api/conversations/c1/events", "--plane", "sandbox", "--conv", "c1"]
    )

    assert result.exit_code == 0, result.output
    assert seen == [("sandbox", "GET", "/api/conversations/c1/events", None)]


def test_api_echoes_a_non_json_response(monkeypatch):
    _api_harness(monkeypatch, text="plain text")

    result = CliRunner().invoke(main, ["api", "/api/v1/raw"])

    assert result.exit_code == 0, result.output
    assert result.output.strip() == "plain text"


def test_api_rejects_a_path_without_a_leading_slash(monkeypatch):
    _api_harness(monkeypatch, payload={})

    result = CliRunner().invoke(main, ["api", "api/v1/users/me"])

    assert result.exit_code == 2
    assert "must start with" in result.output


def test_api_explains_a_cloud_path_on_a_local_host(monkeypatch):
    from oh.errors import NotFound

    _api_harness(
        monkeypatch, kind="local", error=NotFound("not found: /api/v1/users/me", status_code=404)
    )

    result = CliRunner().invoke(main, ["api", "/api/v1/users/me"])

    assert result.exit_code == 1
    assert "not found: /api/v1/users/me" in result.output
    assert "hint: this host is a local agent server" in result.output
    assert "/api/v1 belongs to OpenHands Cloud" in result.output


def test_api_explains_a_local_path_on_a_cloud_host(monkeypatch):
    from oh.errors import NotFound

    _api_harness(monkeypatch, kind="cloud", error=NotFound("not found: /api/settings"))

    result = CliRunner().invoke(main, ["api", "/api/settings"])

    assert result.exit_code == 1
    assert "hint: this host is OpenHands Cloud" in result.output


def test_api_leaves_a_matching_prefix_404_alone(monkeypatch):
    from oh.errors import NotFound

    _api_harness(monkeypatch, kind="local", error=NotFound("not found: /api/nope"))

    result = CliRunner().invoke(main, ["api", "/api/nope"])

    assert result.exit_code == 1
    assert "not found: /api/nope" in result.output
    assert "hint:" not in result.output


def test_parse_when_relative_and_iso():
    from datetime import datetime

    from oh.cli import UsageError
    from oh.cli.common import parse_when

    week_ago = parse_when("7d")
    assert week_ago is not None
    assert 6 < (datetime.now(timezone.utc) - week_ago).total_seconds() / 86400 < 8

    assert parse_when("2026-12-01T10:00:00Z") == datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    # a naive date is treated as UTC
    assert parse_when("2026-12-01").tzinfo is not None
    assert parse_when(None) is None

    with pytest.raises(UsageError):
        parse_when("yesterday-ish")


def test_bad_tag_filter_is_a_usage_error(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))

    result = CliRunner().invoke(main, ["conv", "list", "--tag", "broken"])

    assert result.exit_code == 2
    assert "KEY=VALUE" in result.output


def _fake_target(monkeypatch, target, kind="cloud"):
    """Point every CLI command at `target`, wherever the command lives.

    Each module binds `load_resolved` itself (`from .common import load_resolved`),
    so patching one module leaves the others reading the real config. Discover
    them instead of listing them, so moving a command cannot silently un-patch it.
    `kind` is what a command reads off the resolved host to pick a plane.
    """
    import importlib
    import pkgutil

    from oh import targets as targets_mod
    from oh.cli import __path__ as cli_path

    def resolved(_arg):
        return SimpleNamespace(host=SimpleNamespace(name="fake", kind=kind))

    patched = 0
    for info in pkgutil.iter_modules(cli_path):
        module = importlib.import_module(f"oh.cli.{info.name}")
        if hasattr(module, "load_resolved"):
            monkeypatch.setattr(module, "load_resolved", resolved)
            patched += 1
    assert patched >= 5, patched
    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: target)


def test_conv_send_reports_when_it_started(monkeypatch):

    class FakeTarget(_FakeTargetBase):
        host = SimpleNamespace(name="cloud")

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_id(self, value):
            return value

        def get(self, conversation_id):
            return Conversation(id=conversation_id)

        def send(self, conversation_id, message, run=True, on_start=None):
            if on_start:
                on_start()
            return True

    _fake_target(monkeypatch, FakeTarget())

    human = CliRunner().invoke(main, ["conv", "send", "c" * 32, "-t", "hi"])
    assert human.exit_code == 0, human.output
    assert "started first" in human.output

    machine = CliRunner().invoke(main, ["conv", "send", "c" * 32, "-t", "hi", "--json"])
    assert machine.exit_code == 0, machine.output
    assert '"started": true' in machine.output


def test_conv_delete_sends_a_sandbox_id_to_oh_sandbox(monkeypatch):

    class FakeTarget(_FakeTargetBase):
        def _scan_prefix(self, prefix, max_scan, params=None):
            return [], 5  # nothing matches a sandbox id

        def delete(self, conversation_id):  # pragma: no cover - must not be reached
            raise AssertionError("delete must not run for an unknown id")

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "delete", "3RJQQE41sPjfTcI9JBXAXg", "--yes"])

    assert result.exit_code == 2
    assert "sandbox ids go to `oh sandbox`" in result.output


def test_conv_pause_reports_a_no_op_as_a_warning(monkeypatch):
    from oh.targets import LifecycleOutcome

    class FakeTarget(_FakeTargetBase):
        host = SimpleNamespace(name="local")

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_id(self, value):
            return value

        def get(self, conversation_id):
            return Conversation(id=conversation_id, status="finished")

        def pause(self, conversation_id):
            return LifecycleOutcome(False, "nothing to pause: the conversation is finished")

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "pause", "c" * 32])
    assert result.exit_code == 0, result.output
    assert "nothing to pause" in result.output
    assert "✓" not in result.output

    machine = CliRunner().invoke(main, ["conv", "pause", "c" * 32, "--json"])
    assert machine.exit_code == 0, machine.output
    assert '"effective": false' in machine.output


def test_conv_pause_reports_a_pending_pause_truthfully(monkeypatch):
    from oh.targets import LifecycleOutcome

    class FakeTarget(_FakeTargetBase):
        host = SimpleNamespace(name="local")

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_id(self, value):
            return value

        def get(self, conversation_id):
            return Conversation(id=conversation_id, status="running")

        def pause(self, conversation_id):
            return LifecycleOutcome(True, "the current step finishes first")

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "pause", "c" * 32])
    assert result.exit_code == 0, result.output
    assert "paused" in result.output
    assert "the current step finishes first" in result.output


def test_conv_pause_sends_a_sandbox_id_to_oh_sandbox(monkeypatch):

    class FakeTarget(_FakeTargetBase):
        def _scan_prefix(self, prefix, max_scan, params=None):
            return [], 5  # nothing matches a sandbox id

        def pause(self, conversation_id):  # pragma: no cover - must not be reached
            raise AssertionError("pause must not run for an unknown id")

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "pause", "3RJQQE41sPjfTcI9JBXAXg"])

    assert result.exit_code == 2
    assert "sandbox ids go to `oh sandbox`" in result.output


def test_conv_pause_interrupt_flag_switches_to_the_interrupt_route(monkeypatch):
    from oh.targets import LifecycleOutcome

    calls = []

    class FakeTarget(_FakeTargetBase):
        host = SimpleNamespace(name="local")

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_id(self, value):
            return value

        def get(self, conversation_id):
            return Conversation(id=conversation_id, status="running")

        def pause(self, conversation_id):  # pragma: no cover - the flag must switch verbs
            raise AssertionError("--interrupt must not call pause")

        def interrupt(self, conversation_id):
            calls.append(conversation_id)
            return LifecycleOutcome(True)

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "pause", "c" * 32, "--interrupt"])
    assert result.exit_code == 0, result.output
    assert calls == ["c" * 32]
    assert "interrupted" in result.output

    machine = CliRunner().invoke(main, ["conv", "pause", "c" * 32, "--interrupt", "--json"])
    assert machine.exit_code == 0, machine.output
    assert '"action": "interrupt"' in machine.output


def test_conv_new_creates_a_conversation(monkeypatch):
    """`new` creates; `start` is the pod verb, so the two must not collide."""
    from oh.cli import conv_actions
    from oh.targets import StartResult

    seen = {}

    class FakeTarget(_FakeTargetBase):
        host = SimpleNamespace(name="cloud")

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def create(self, message, **kwargs):
            seen["message"] = message
            return StartResult(
                task={"id": "task1", "status": "READY"},
                conversation=Conversation(id="abc123", title="Hi"),
            )

    _fake_target(monkeypatch, FakeTarget())
    monkeypatch.setattr(
        conv_actions,
        "load_resolved",
        lambda arg: SimpleNamespace(host=SimpleNamespace(kind="cloud")),
    )

    result = CliRunner().invoke(main, ["conv", "new", "-t", "do the thing"])
    assert result.exit_code == 0, result.output
    assert seen["message"] == "do the thing"
    assert "abc123" in result.output


def test_conv_stop_on_a_local_host_points_at_pause(monkeypatch):
    from oh.errors import InvalidArgument

    class FakeTarget(_FakeTargetBase):
        host = SimpleNamespace(name="local")

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_id(self, value):
            return value

        def get(self, conversation_id):
            return Conversation(id=conversation_id)

        def stop(self, conversation_id):
            raise InvalidArgument(
                "local conversations have no sandbox to stop; use `oh conv pause`"
            )

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "stop", "c" * 32])

    assert result.exit_code == 2
    assert "oh conv pause" in result.output


def test_conv_list_hints_when_rows_remain_beyond_the_window(monkeypatch):

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=30):
            # A plane that has more than the window: the probe asks for one row
            # past it, so honouring `limit` is what makes the hint appear.
            return [Conversation(id=f"{i}" * 32, title=f"c{i}") for i in range(limit)]

        def count(self, filters):
            return 143

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list", "--limit", "2"])

    assert result.exit_code == 0, result.output
    # The count sits directly under the table, no blank line: it belongs to the rows.
    assert "\nshowing 2 of 143 — raise --limit to 143\n" in result.output
    assert "143 total" not in result.output


def test_conv_list_colours_the_status_column(monkeypatch):
    from io import StringIO

    from rich.console import Console

    from oh import ui

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=30):
            return [Conversation(id="c1" * 16, title="busy", status="running")]

        def count(self, filters):
            return 1

    _fake_target(monkeypatch, FakeTarget())
    out = StringIO()
    monkeypatch.setattr(
        ui, "console", Console(width=120, file=out, force_terminal=True, no_color=False)
    )

    result = CliRunner().invoke(main, ["conv", "list"])

    assert result.exit_code == 0, result.output
    assert "\x1b[32mrunning" in out.getvalue()

    # `--json` is for pipelines: it never carries escape sequences.
    machine = CliRunner().invoke(main, ["conv", "list", "--json"])
    assert "\x1b[" not in machine.stdout


def test_conv_list_json_reports_truncation_in_the_payload(monkeypatch):

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=30):
            # More rows than the window: a search that has another row.
            return [
                Conversation(id=f"c{index + 1}" * 16, title=f"row {index}")
                for index in range(limit)
            ]

        def count(self, filters):
            return 99

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list", "--json", "--limit", "1"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert [item["id"] for item in payload["conversations"]] == ["c1" * 16]
    assert payload["limit"] == 1
    assert payload["total"] == 99
    assert payload["truncated"] is True
    assert result.stderr == ""  # nothing for a pipeline to trip over


def test_conv_list_silent_when_the_window_covers_everything(monkeypatch):

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=30):
            return [Conversation(id="c1" * 16, title="only")]

        def count(self, filters):
            return 1

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list"])

    assert result.exit_code == 0, result.output
    assert "raise --limit" not in result.output
    assert "raise --limit" not in result.stderr


def test_conv_list_ids_prints_one_id_per_line(monkeypatch):

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=30):
            return [Conversation(id="a" * 32), Conversation(id="b" * 32)]

        def count(self, filters):
            return 2

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list", "--ids"])

    assert result.exit_code == 0, result.output
    assert result.stdout.split() == ["a" * 32, "b" * 32]
    assert result.stderr == ""


def test_conv_list_ids_warns_on_stderr_when_the_window_is_full(monkeypatch):
    """A loop over a silently truncated list skips rows, so the warning must show."""

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=30):
            return [
                Conversation(id=f"c{index + 1}" * 16, title=f"row {index}")
                for index in range(limit)
            ]

        def count(self, filters):
            return 99

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list", "--ids", "--limit", "1"])

    assert result.exit_code == 0, result.output
    assert result.stdout.split() == ["c1" * 16]
    assert "showing 1 of 99 ids" in result.stderr
    assert "--limit" in result.stderr


def test_conv_list_ids_quiet_when_the_total_is_exactly_the_window(monkeypatch):

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=30):
            return [Conversation(id="c1" * 16)]

        def count(self, filters):
            return 1

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list", "--ids", "--limit", "1"])

    assert result.exit_code == 0, result.output
    assert result.stdout.split() == ["c1" * 16]
    assert result.stderr == ""


def test_conv_list_ids_flags_a_full_window_when_the_total_is_hidden(monkeypatch):
    """Client-side filters hide the total, so a full window is the best warning."""

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=30):
            return [Conversation(id="c1" * 16)]

        def count(self, filters):
            return None

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list", "--ids", "--limit", "1"])

    assert result.exit_code == 0, result.output
    assert result.stdout.split() == ["c1" * 16]
    assert "at most --limit=1" in result.stderr


def test_conv_list_ids_refuses_to_share_the_output_with_json(monkeypatch):

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=30):
            return []

        def count(self, filters):
            return 0

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list", "--ids", "--json"])

    assert result.exit_code == 2
    assert "pick one" in result.output


def test_conv_list_workspace_finds_the_conversation_using_a_shared_directory(monkeypatch):
    """The README's orphan recipe asks this before suggesting `rm -rf`.

    A directory is not an orphan just because no conversation is named after it:
    two conversations can work in one shared project directory, and `conv show`
    on that directory's name answers "no such conversation" for both. The
    recipe's safety therefore rests on this question as well -- and on an empty
    answer being exit 0 with nothing on stdout, which is what `[ -z "$(...)" ]`
    reads.
    """

    shared = "/home/me/workspace/project/db15481403c043b89f0016277585e6e1"
    dir_name = "db15481403c043b89f0016277585e6e1"  # the id shape, and no conversation's id

    class FakeTarget(_FakeTargetBase):
        SERVER_FILTERS = frozenset({"status"})

        def _search(self, limit, page_id=None, params=None):
            return [Conversation(id="c1" * 16, workspace=shared)], None

        def count(self, filters):
            return 1

        def get(self, conversation_id):
            raise targets_mod.NotFound(f"not found: {conversation_id}", status_code=404)

    _fake_target(monkeypatch, FakeTarget(), kind="local")

    # The answer the old recipe stopped at: the directory's name is no id.
    alone = CliRunner().invoke(main, ["conv", "show", dir_name])
    assert alone.exit_code == 1, alone.exit_code

    in_use = CliRunner().invoke(
        main, ["conv", "list", "--workspace", dir_name, "--limit", "1000", "--ids"]
    )
    assert in_use.exit_code == 0, in_use.output
    assert in_use.stdout.split() == ["c1" * 16]
    assert in_use.stderr == "", "a window wider than the catalog warns about nothing"

    unused = CliRunner().invoke(
        main, ["conv", "list", "--workspace", "f" * 32, "--limit", "1000", "--ids"]
    )
    assert unused.exit_code == 0, unused.output
    assert unused.stdout == ""
    assert unused.stderr == ""


def test_conv_list_passes_metadata_filters(monkeypatch):

    seen = {}

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            seen["filters"] = filters
            seen["limit"] = limit
            return []

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(
        main,
        [
            "conv",
            "list",
            "--title-contains",
            "squash",
            "--tag",
            "team=platform",
            "--status",
            "running",
            "--since",
            "7d",
            "--limit",
            "5",
        ],
    )

    assert result.exit_code == 0, result.output
    filters = seen["filters"]
    assert filters.title_contains == "squash"
    assert filters.tags == {"team": "platform"}
    assert filters.status == "running"
    assert filters.since is not None
    # One row past the window: that probe is what makes truncation exact.
    assert seen["limit"] == 6


def test_conv_find_prints_matches(monkeypatch):
    from oh.targets import Conversation, MessageMatches

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            assert limit == 30  # default --scan caps the candidates
            return [
                Conversation(id="c1" * 16, title="Squash work", updated_at="2026-12-18T21:00:00Z"),
                Conversation(id="c2" * 16, title="Unrelated", updated_at="2026-12-17T09:00:00Z"),
            ]

        def search_messages(self, conversation_id, text, *, max_matches=3, max_events=2000):
            assert text == "squash"
            if conversation_id.startswith("c1"):
                event = {
                    "kind": "MessageEvent",
                    "llm_message": {"content": [{"type": "text", "text": "squash them all"}]},
                }
                return MessageMatches(2, [event])
            return MessageMatches(0)

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "find", "squash"])

    assert result.exit_code == 0, result.output
    assert "2 matches" in result.output
    assert "c1c1c1c1" in result.output
    assert "Squash work" in result.output
    assert "squash them all" in result.output
    assert "c2c2c2c2" not in result.output


def test_conv_find_reports_a_partial_scan(monkeypatch):
    """With more conversations than --scan, say how many were left unsearched."""
    from oh.targets import Conversation, MessageMatches

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            assert limit == 30
            return [Conversation(id="c1" * 16, title="Squash work")]

        def count(self, filters):
            return 143

        def search_messages(self, conversation_id, text, *, max_matches=3, max_events=2000):
            return MessageMatches(0)

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "find", "squash"])

    assert result.exit_code == 0, result.output
    assert "searched 1 of 143 conversations" in result.output
    assert "raise --scan to 143" in result.output


def test_conv_find_json_carries_the_scan_coverage(monkeypatch):
    from oh.targets import Conversation, MessageMatches

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            return [Conversation(id="c1" * 16, title="Squash work")]

        def count(self, filters):
            return 143

        def search_messages(self, conversation_id, text, *, max_matches=3, max_events=2000):
            return MessageMatches(0)

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "find", "squash", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["scanned"] == 1
    assert payload["total"] == 143
    assert payload["truncated"] is True
    assert result.stderr == ""


def test_conv_find_scan_zero_walks_every_conversation(monkeypatch):
    from oh.targets import MessageMatches

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            assert limit is None  # --scan 0 means no cap
            return []

        def search_messages(self, conversation_id, text, *, max_matches=3, max_events=2000):
            return MessageMatches(0)

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "find", "squash", "--scan", "0"])

    assert result.exit_code == 0, result.output


def test_conv_find_searches_children_without_asking_for_them(monkeypatch):
    """The plane returns children on every read, so `find` sets no children filter."""
    from oh.targets import MessageMatches

    seen = {}

    class FakeTarget(_FakeTargetBase):
        def find(self, filters, limit=20):
            seen["children"] = filters.children
            return []

        def search_messages(self, conversation_id, text, *, max_matches=3, max_events=2000):
            return MessageMatches(0)

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "find", "squash"])

    assert result.exit_code == 0, result.output
    assert seen["children"] is None


def test_conv_find_keeps_the_total_when_the_plane_can_count(monkeypatch):
    """With server-side filters the count covers the same rows the scan walked."""
    from oh.targets import Conversation, MessageMatches

    class FakeTarget(_FakeTargetBase):
        def find(self, filters, limit=20):
            return [Conversation(id="c1" * 16, title="Squash work")]

        def count(self, filters):
            return 143

        def search_messages(self, conversation_id, text, *, max_matches=3, max_events=2000):
            return MessageMatches(0)

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "find", "squash", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    # 143 rows exist and only the default --scan window was read, so the total is
    # honest and the payload says the scan stopped short.
    assert payload["total"] == 143
    assert payload["truncated"] is True


def test_conv_find_flags_a_full_window_when_it_cannot_count(monkeypatch):
    """A missing total must not read as "nothing was cut" — a full window is partial."""
    from oh.targets import Conversation, MessageMatches

    class FakeTarget(_FakeTargetBase):
        def find(self, filters, limit=20):
            return [Conversation(id=f"{index:032x}", title=f"c{index}") for index in range(limit)]

        def count(self, filters):
            return 99

        def search_messages(self, conversation_id, text, *, max_matches=3, max_events=2000):
            return MessageMatches(0)

    _fake_target(monkeypatch, FakeTarget())

    # `--status` runs on the client, so the plane's count covers more than the scan.
    result = CliRunner().invoke(
        main, ["conv", "find", "squash", "--scan", "2", "--status", "running"]
    )

    assert result.exit_code == 0, result.output
    assert "raise --scan" in result.output

    payload = json.loads(
        CliRunner()
        .invoke(
            main, ["conv", "find", "squash", "--scan", "2", "--status", "running", "--json"]
        )
        .stdout
    )
    assert payload["total"] is None
    assert payload["truncated"] is True


def test_conv_find_reports_no_hits(monkeypatch):
    from oh.targets import Conversation, MessageMatches

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            return [Conversation(id="c1" * 16, title="Something")]

        def search_messages(self, conversation_id, text, *, max_matches=3, max_events=2000):
            return MessageMatches(0)

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "find", "missing"])

    assert result.exit_code == 0, result.output
    assert "no message matched 'missing'" in result.output


def test_conv_list_passes_tag_and_automation_filters(monkeypatch):

    seen = {}

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            seen["filters"] = filters
            return []

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(
        main,
        [
            "conv",
            "list",
            "--has-tag",
            "pinned",
            "--without-tag",
            "archived",
            "--no-automations",
        ],
    )

    assert result.exit_code == 0, result.output
    filters = seen["filters"]
    assert filters.has_tags == ("pinned",)
    assert filters.without_tags == ("archived",)
    assert filters.automations is False


def test_conv_list_automations_flag_defaults_to_no_filter(monkeypatch):

    seen = {}

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            seen["filters"] = filters
            return []

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list"])

    assert result.exit_code == 0, result.output
    assert seen["filters"].automations is None
    assert seen["filters"].empty


def test_conv_find_passes_tag_and_automation_filters(monkeypatch):
    from oh.targets import Conversation, MessageMatches

    seen = {}

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            seen["filters"] = filters
            return [Conversation(id="c1" * 16, title="t")]

        def search_messages(self, conversation_id, text, *, max_matches=3, max_events=2000):
            return MessageMatches(1, [])

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(
        main, ["conv", "find", "x", "--without-tag", "archived", "--automations"]
    )

    assert result.exit_code == 0, result.output
    assert seen["filters"].without_tags == ("archived",)
    assert seen["filters"].automations is True


def test_conv_list_passes_archived_flag(monkeypatch):

    seen = {}

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            seen["filters"] = filters
            return []

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list", "--archived"])

    assert result.exit_code == 0, result.output
    assert seen["filters"].archived is True


def test_conv_list_defaults_to_every_partition(monkeypatch):

    seen = {}

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            seen["filters"] = filters
            return []

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list"])

    assert result.exit_code == 0, result.output
    assert seen["filters"].archived is None


def test_conv_list_active_flag(monkeypatch):

    seen = {}

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            seen["filters"] = filters
            return []

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list", "--active"])

    assert result.exit_code == 0, result.output
    assert seen["filters"].archived is False


def test_conv_list_rejects_active_with_archived():
    result = CliRunner().invoke(main, ["conv", "list", "--active", "--archived"])

    assert result.exit_code == 2
    assert "mutually exclusive" in result.output


def _list_with(monkeypatch, items, *, has_sandboxes=False, has_repos=False):

    class FakeTarget(_FakeTargetBase):
        HAS_SANDBOXES = has_sandboxes
        HAS_REPOS = has_repos

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            return items

        def count(self, filters):
            return len(items)

    _fake_target(monkeypatch, FakeTarget())


def test_conv_list_shows_archived_in_status_column(monkeypatch):
    """The UI archives by tag; those rows must not read as their stale status."""
    item = Conversation(
        id="abc12345" + "0" * 24,
        title="Old work",
        status="paused",
        updated_at="2026-12-19T15:55:18Z",
        tags={"archived": "true"},
    )
    _list_with(monkeypatch, [item])

    result = CliRunner().invoke(main, ["conv", "list"])

    assert result.exit_code == 0, result.output
    assert "archived" in result.output
    assert "paused" not in result.output


@pytest.mark.parametrize(
    "args", [["conv", "list"], ["conv", "find", "text"], ["sandbox", "list"]], ids=str
)
def test_list_commands_default_to_30(args):
    """gh's default for list commands is 30; one convention across the CLI."""
    result = CliRunner().invoke(main, [*args, "--help"])

    assert result.exit_code == 0, result.output
    assert "[default: 30" in result.output
    assert "x>=1" in result.output  # 0 rows is a usage error, not an empty table


def test_list_commands_reject_limit_zero():
    """`--limit 0` used to print nothing and exit 0; it is a usage error now."""
    for args in (["conv", "list"], ["conv", "find", "text"], ["sandbox", "list"]):
        result = CliRunner().invoke(main, [*args, "--limit", "0"])

        assert result.exit_code == 2, result.output
        assert "x>=1" in result.output


def test_cloud_list_folds_a_stopped_sandbox_into_status(monkeypatch):
    """One STATUS column: the agent's state, else the sandbox's, in our words.

    The app server calls a stopped sandbox PAUSED; the CLI says stopped, because
    "paused" here means a paused agent loop (`oh conv pause`).
    """
    item = Conversation(
        id="baa56c43" + "0" * 24,
        title="Initial Greeting",
        status=None,
        sandbox_status="PAUSED",
        updated_at="2026-12-19T16:26:33Z",
    )
    _list_with(monkeypatch, [item], has_sandboxes=True)

    result = CliRunner().invoke(main, ["conv", "list", "--wide"])

    assert result.exit_code == 0, result.output
    assert "SANDBOX" not in result.output
    assert "stopped" in result.output
    assert "paused" not in result.output


def test_cloud_list_prefers_the_live_status_over_the_sandbox(monkeypatch):
    item = Conversation(
        id="baa56c43" + "0" * 24,
        title="Initial Greeting",
        status="finished",
        sandbox_status="PAUSED",
        updated_at="2026-12-19T16:26:33Z",
    )
    _list_with(monkeypatch, [item], has_sandboxes=True)

    result = CliRunner().invoke(main, ["conv", "list", "--wide"])

    assert result.exit_code == 0, result.output
    assert "finished" in result.output
    assert "stopped" not in result.output


def test_cloud_list_calls_a_missing_sandbox_archived(monkeypatch):
    item = Conversation(
        id="68c7d7ad" + "0" * 24,
        title="Old work",
        status=None,
        sandbox_status="MISSING",
        updated_at="2026-08-01T23:43:00Z",
    )
    _list_with(monkeypatch, [item], has_sandboxes=True)

    result = CliRunner().invoke(main, ["conv", "list", "--wide"])

    assert result.exit_code == 0, result.output
    assert "archived" in result.output
    assert "missing" not in result.output


@pytest.mark.parametrize("args", [["conv", "list"], ["conv", "list", "--wide"]], ids=str)
def test_local_list_has_no_sandbox_column(monkeypatch, args):
    """Local conversations have no sandbox; STATUS is their execution status."""
    item = Conversation(
        id="abc12345" + "0" * 24,
        title="Local work",
        status="running",
        workspace="/tmp/ws",
        updated_at="2026-12-19T15:55:18Z",
    )
    _list_with(monkeypatch, [item], has_sandboxes=False)

    result = CliRunner().invoke(main, args)

    assert result.exit_code == 0, result.output
    assert "SANDBOX" not in result.output
    assert "running" in result.output


@pytest.mark.parametrize("args", [["conv", "list"], ["conv", "list", "--wide"]], ids=str)
def test_conv_list_shows_the_workspace_on_a_plane_without_repos(monkeypatch, args):
    """A local conversation has a workspace directory, not a repository."""
    item = Conversation(
        id="abc12345" + "0" * 24,
        title="Local work",
        status="finished",
        workspace="/tmp/ws/proj",
        updated_at="2026-12-19T15:55:18Z",
    )
    _list_with(monkeypatch, [item], has_repos=False)

    result = CliRunner().invoke(main, args)

    assert result.exit_code == 0, result.output
    assert "WORKSPACE" in result.output
    assert "REPO" not in result.output
    assert "/tmp/ws/proj" in result.output


def test_conv_list_shows_the_repo_on_a_plane_with_repos(monkeypatch):
    item = Conversation(
        id="abc12345" + "0" * 24,
        title="Cloud work",
        status="running",
        repo="acme/api",
        updated_at="2026-12-19T15:55:18Z",
    )
    _list_with(monkeypatch, [item], has_sandboxes=True, has_repos=True)

    result = CliRunner().invoke(main, ["conv", "list"])

    assert result.exit_code == 0, result.output
    assert "REPO" in result.output
    assert "acme/api" in result.output
    assert "WORKSPACE" not in result.output


def test_conv_list_rejects_the_repo_filter_where_there_are_no_repos(monkeypatch):
    _list_with(monkeypatch, [], has_repos=False)

    result = CliRunner().invoke(main, ["conv", "list", "--repo", "acme/api"])

    assert result.exit_code == 2, result.output
    assert "--workspace" in result.output


def test_conv_list_rejects_the_workspace_filter_where_there_is_no_workspace(monkeypatch):
    _list_with(monkeypatch, [], has_sandboxes=True, has_repos=True)

    result = CliRunner().invoke(main, ["conv", "list", "--workspace", "/tmp/ws"])

    assert result.exit_code == 2, result.output
    assert "--repo" in result.output


def test_conv_find_rejects_the_repo_filter_where_there_are_no_repos(monkeypatch):
    _list_with(monkeypatch, [], has_repos=False)

    result = CliRunner().invoke(main, ["conv", "find", "squash", "--repo", "acme/api"])

    assert result.exit_code == 2, result.output
    assert "--workspace" in result.output


def test_conv_list_expands_home_in_the_workspace_filter(monkeypatch):
    seen = {}

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            seen["workspace"] = filters.workspace
            return []

        def count(self, filters):
            return 0

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list", "--workspace", "~/code/acme"])

    assert result.exit_code == 0, result.output
    assert seen["workspace"] == str(Path.home() / "code" / "acme")


def test_short_workspace_keeps_the_directory_and_cuts_the_name():
    from oh.cli.common import short_workspace

    long_id = "a2fae1e7" + "0" * 24
    short = short_workspace(f"{Path.home()}/workspace/project/{long_id}", 32)

    assert short == f"~/workspace/project/{long_id[:11]}…"
    assert len(short) == 32
    # A path that fits is shown whole, with home abbreviated.
    assert short_workspace(f"{Path.home()}/code/acme/api", 32) == "~/code/acme/api"
    assert short_workspace("/tmp/ws", 32) == "/tmp/ws"
    assert short_workspace(None, 32) == "-"
    assert short_workspace("", 32) == "-"


def test_conv_show_names_the_workspace_on_a_plane_without_repos(monkeypatch):
    item = Conversation(
        id="abc12345" + "0" * 24,
        title="Work",
        status="finished",
        workspace="/tmp/ws/proj",
    )

    result = _show_with(monkeypatch, item, has_sandboxes=False)

    assert result.exit_code == 0, result.output
    assert "- workspace: /tmp/ws/proj" in result.output
    assert "- repo:" not in result.output


def test_conv_show_keeps_the_repo_row_on_a_plane_with_repos(monkeypatch):
    item = Conversation(
        id="abc12345" + "0" * 24,
        title="Work",
        status="running",
        repo="acme/api",
        branch="main",
    )

    result = _show_with(monkeypatch, item, has_sandboxes=True, has_repos=True)

    assert result.exit_code == 0, result.output
    assert "- repo: acme/api@main" in result.output
    assert "- workspace:" not in result.output


def _plane_target(item, kind):
    """A fake target on a named plane, so `--json` can be checked for `kind`."""

    class FakeTarget(_FakeTargetBase):
        def __init__(self):
            super().__init__()
            self.host = SimpleNamespace(name=kind, kind=kind)

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_id(self, value):
            return item.id

        def get(self, conversation_id):
            return item

        def find(self, filters, limit=30):
            return [item]

        def count(self, filters):
            return 1

    return FakeTarget()


def test_conv_list_json_tags_each_row_with_its_plane(monkeypatch):
    item = Conversation(id="c1" * 16, title="local work", workspace="/tmp/ws")
    _fake_target(monkeypatch, _plane_target(item, "local"))

    result = CliRunner().invoke(main, ["conv", "list", "--json"])

    assert result.exit_code == 0, result.output
    row = json.loads(result.stdout)["conversations"][0]
    assert row["kind"] == "local"
    # One schema on both planes: a field this plane cannot fill stays, as null.
    assert row["repo"] is None
    assert row["workspace"] == "/tmp/ws"


def test_conv_show_json_tags_the_record_with_its_plane(monkeypatch):
    item = Conversation(id="abc12345" + "0" * 24, title="Work", workspace="/tmp/ws")
    _fake_target(monkeypatch, _plane_target(item, "local"))

    result = CliRunner().invoke(main, ["conv", "show", item.id[:8], "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["kind"] == "local"
    assert payload["id"] == item.id
    assert payload["repo"] is None


def test_conv_find_json_tags_matches_with_their_plane(monkeypatch):
    from oh.targets import MessageMatches

    item = Conversation(id="c1" * 16, title="hit", workspace="/tmp/ws")

    class FakeTarget(_FakeTargetBase):
        def __init__(self):
            super().__init__()
            self.host = SimpleNamespace(name="local", kind="local")

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            return [item]

        def search_messages(self, conversation_id, text, *, max_matches=3, max_events=2000):
            return MessageMatches(1, [{"kind": "MessageEvent"}])

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "find", "hit", "--json"])

    assert result.exit_code == 0, result.output
    match = json.loads(result.stdout)["matches"][0]
    assert match["conversation"]["kind"] == "local"


def test_conv_new_json_tags_the_conversation_with_its_plane(monkeypatch):
    from oh.cli import conv_actions
    from oh.targets import StartResult

    item = Conversation(id="abc123", title="Hi", workspace="/tmp/ws")

    class FakeTarget(_FakeTargetBase):
        def __init__(self):
            super().__init__()
            self.host = SimpleNamespace(name="local", kind="local")

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def create(self, message, **kwargs):
            return StartResult(task={"id": "task1", "status": "READY"}, conversation=item)

    _fake_target(monkeypatch, FakeTarget())
    monkeypatch.setattr(
        conv_actions,
        "load_resolved",
        lambda arg: SimpleNamespace(host=SimpleNamespace(kind="local")),
    )

    result = CliRunner().invoke(main, ["conv", "new", "-t", "hi", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["conversation"]["kind"] == "local"


def test_conv_show_labels_tag_archiving(monkeypatch):

    item = Conversation(
        id="abc12345" + "0" * 24,
        title="Old work",
        status="paused",
        tags={"archived": "true"},
    )

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_id(self, value):
            return item.id

        def get(self, conversation_id):
            return item

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "show", "abc12345"])

    assert result.exit_code == 0, result.output
    assert "archived: yes (tag)" in result.output


def _show_with(monkeypatch, item, *, has_sandboxes, has_repos=False):
    class FakeTarget(_FakeTargetBase):
        HAS_SANDBOXES = has_sandboxes
        HAS_REPOS = has_repos

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_id(self, value):
            return item.id

        def get(self, conversation_id):
            return item

    _fake_target(monkeypatch, FakeTarget())
    return CliRunner().invoke(main, ["conv", "show", item.id[:8]])


def test_conv_show_folds_a_stopped_sandbox_into_status(monkeypatch):
    item = Conversation(
        id="abc12345" + "0" * 24,
        title="Work",
        status=None,
        sandbox_status="PAUSED",
        sandbox_id="sb1",
    )

    result = _show_with(monkeypatch, item, has_sandboxes=True)

    assert result.exit_code == 0, result.output
    assert "- status: stopped" in result.output
    # The sandbox row keeps the id, which is what `oh sandbox` takes.
    assert "- sandbox: stopped (sb1)" in result.output
    assert "paused" not in result.output


def test_conv_show_on_local_has_no_sandbox_row(monkeypatch):
    item = Conversation(id="abc12345" + "0" * 24, title="Work", status="finished")

    result = _show_with(monkeypatch, item, has_sandboxes=False)

    assert result.exit_code == 0, result.output
    assert "- status: finished" in result.output
    assert "sandbox" not in result.output


def test_conv_list_keeps_real_status_for_active_rows(monkeypatch):
    item = Conversation(
        id="def12345" + "0" * 24,
        title="Live work",
        status="running",
        updated_at="2026-12-19T15:55:18Z",
    )
    _list_with(monkeypatch, [item])

    result = CliRunner().invoke(main, ["conv", "list"])

    assert result.exit_code == 0, result.output
    assert "running" in result.output
    assert "archived" not in result.output


def test_conv_list_marks_archived_when_status_column_hidden(monkeypatch):
    from rich.console import Console

    from oh import ui

    item = Conversation(
        id="abc12345" + "0" * 24,
        title="Old work",
        status="paused",
        updated_at="2026-12-19T15:55:18Z",
        tags={"archived": "true"},
    )
    _list_with(monkeypatch, [item])
    # The table drops STATUS below 70 columns, so the marker falls back to the title.
    monkeypatch.setattr(ui, "console", Console(width=60))

    result = CliRunner().invoke(main, ["conv", "list"])

    assert result.exit_code == 0, result.output
    assert "Old work (archived)" in result.output
    assert "STATUS" not in result.output


def test_conv_find_marks_archived_conversations(monkeypatch):
    from oh.targets import MessageMatches

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            return [
                Conversation(
                    id="c1" * 16,
                    title="Old work",
                    updated_at="2026-12-18T21:00:00Z",
                    tags={"archived": "true"},
                )
            ]

        def search_messages(self, conversation_id, text, *, max_matches=3, max_events=2000):
            event = {
                "kind": "MessageEvent",
                "llm_message": {"content": [{"type": "text", "text": "squash them all"}]},
            }
            return MessageMatches(1, [event])

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "find", "squash"])

    assert result.exit_code == 0, result.output
    assert "Old work (archived)" in result.output


def test_status_reports_an_unreachable_host_cleanly(monkeypatch):
    """A down host is one line of prose, not an httpx traceback."""
    from oh import auth as authlib
    from oh.cli import status

    host = SimpleNamespace(name="dead", kind="local", host="http://127.0.0.1:9")
    monkeypatch.setattr(
        status, "load_resolved", lambda arg: SimpleNamespace(host=host, source="test")
    )

    def boom(_host):
        raise targets_mod.TargetError("cannot reach http://127.0.0.1:9")

    monkeypatch.setattr(authlib, "verify", boom)

    result = CliRunner().invoke(main, ["status"])

    assert result.exit_code == 1
    assert "dead: cannot reach http://127.0.0.1:9" in result.output
    assert "Traceback" not in result.output


def test_status_json_reports_a_down_host_and_still_emits_a_payload(monkeypatch):
    from oh import auth as authlib
    from oh.cli import status

    host = SimpleNamespace(name="dead", kind="local", host="http://127.0.0.1:9")
    monkeypatch.setattr(
        status, "load_resolved", lambda arg: SimpleNamespace(host=host, source="test")
    )

    def boom(_host):
        raise targets_mod.TargetError("cannot reach http://127.0.0.1:9")

    monkeypatch.setattr(authlib, "verify", boom)

    result = CliRunner().invoke(main, ["status", "--json"])

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["host"] == "dead"
    assert "cannot reach" in payload["error"]


def test_status_maps_a_rejected_credential_to_the_auth_exit_code(monkeypatch):
    from oh import auth as authlib
    from oh.cli import status

    host = SimpleNamespace(name="cloudy", kind="cloud", host="https://app.example")
    monkeypatch.setattr(
        status, "load_resolved", lambda arg: SimpleNamespace(host=host, source="test")
    )

    def boom(_host):
        raise targets_mod.AuthRejected("401 unauthorized")

    monkeypatch.setattr(authlib, "verify", boom)

    result = CliRunner().invoke(main, ["status"])

    assert result.exit_code == 4
    assert "cloudy: 401 unauthorized" in result.output


def test_ambiguous_id_lists_the_candidates(monkeypatch):
    from oh.targets import AmbiguousId

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_id(self, value):
            raise AmbiguousId(
                value,
                [
                    Conversation(id="a" * 32, title="First candidate"),
                    Conversation(id="b" * 32, title="Second candidate"),
                ],
            )

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "show", "abcd"])

    assert result.exit_code == 2, result.output
    assert "First candidate" in result.output
    assert "Second candidate" in result.output
    assert "use a longer prefix" in result.output


def test_ambiguous_id_json_keeps_stdout_machine_readable(monkeypatch):
    from oh.targets import AmbiguousId

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_id(self, value):
            raise AmbiguousId(value, [Conversation(id="a" * 32, title="Only candidate")])

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "show", "abcd", "--json"])

    assert result.exit_code == 2
    assert result.stdout == ""
    # The payload is the first stderr line; click appends its own Error: line.
    payload = json.loads(result.stderr.splitlines()[0])
    assert payload["prefix"] == "abcd"
    assert payload["matches"][0]["title"] == "Only candidate"


def test_table_escapes_markup_from_the_server(monkeypatch):
    from io import StringIO

    from rich.console import Console

    from oh import ui

    buf = StringIO()
    monkeypatch.setattr(ui, "console", Console(file=buf, width=80, no_color=True))

    ui.table([ui.Col("TITLE")], [["[bold red]not markup[/]"]])

    assert "[bold red]not markup[/]" in buf.getvalue()


def test_renderer_escapes_a_conversation_error_detail():
    """Built from a real `ConversationErrorEvent`; `"ErrorEvent"` is not a kind.

    The fixture used to be `{"kind": "ErrorEvent", ...}`, which no OpenHands server
    emits -- so this test passed while the renderer had no branch a real server
    could ever reach, and an errored conversation rendered as an empty view.
    """
    from io import StringIO

    from rich.console import Console

    from oh import render

    buf = StringIO()
    renderer = render.ConversationRenderer(console=Console(file=buf, width=100, no_color=True))

    renderer.render(
        [
            {
                "kind": "ConversationErrorEvent",
                "source": "environment",
                "code": "[bold red]boom[/]",
                "detail": "[not-a-tag] boom",
                "classification": {"kind": "auth", "retryable": False, "user_action": "settings"},
            }
        ]
    )

    assert "[not-a-tag] boom" in buf.getvalue()
    assert "[bold red]boom[/]" in buf.getvalue()


def _logs_event(kind, *, source="agent", tool=None, action=None, observation=None, id="e", **extra):
    event = {"kind": kind, "id": id, "source": source, "timestamp": "2026-12-19T10:00:00"}
    if tool:
        event["tool_name"] = tool
    if action is not None:
        event["action"] = action
    if observation is not None:
        event["observation"] = observation
    event.update(extra)
    return event


def _terminal_command(command="ls -la", output="file1\nfile2", id="t1"):
    return [
        _logs_event(
            "ActionEvent",
            tool="terminal",
            action={"kind": "TerminalAction", "command": command},
            id=id,
        ),
        _logs_event(
            "ObservationEvent",
            source="environment",
            tool="terminal",
            observation={
                "kind": "TerminalObservation",
                "exit_code": 0,
                "content": [{"type": "text", "text": output}],
            },
            id=id + "-obs",
        ),
    ]


class _LogsTarget(_FakeTargetBase):
    """Serves event pages and records the filters the command asked for.

    Like the cloud API, it ignores `source` unless a test opts in: the command
    must filter client-side on every plane.
    """

    def __init__(self, pages, *, honour_source=False):
        super().__init__()
        self.pages = pages
        self.calls = []
        self.honour_source = honour_source

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def resolve_id(self, value):
        return "c1" * 16

    def events_page(
        self,
        conversation_id,
        *,
        limit=100,
        kind=None,
        source=None,
        sort_order=None,
        page_id=None,
    ):
        self.calls.append(
            {
                "limit": limit,
                "kind": kind,
                "source": source,
                "sort_order": sort_order,
                "page_id": page_id,
            }
        )
        index = int(page_id or 0)
        batch = self.pages[index] if index < len(self.pages) else []
        if self.honour_source and source:
            batch = [event for event in batch if event.get("source") == source]
        next_page = str(index + 1) if index + 1 < len(self.pages) else None
        return batch[:limit], next_page


def test_conv_logs_renders_messages(monkeypatch):
    target = _LogsTarget(
        [
            [
                {
                    "kind": "MessageEvent",
                    "source": "user",
                    "llm_message": {
                        "role": "user",
                        "content": [{"type": "text", "text": "hello from the log"}],
                    },
                }
            ]
        ]
    )
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(main, ["conv", "logs", "c1"])

    assert result.exit_code == 0, result.output
    assert "hello from the log" in result.output


_LLM_AUTH_EVENT = {
    "kind": "ConversationErrorEvent",
    "id": "e9",
    "source": "environment",
    "timestamp": "2026-12-26T20:14:01",
    "code": "LLMAuthenticationError",
    "detail": "Your LLM API key appears to be invalid or has expired.",
    "classification": {"kind": "auth", "retryable": False, "user_action": "settings"},
}


def test_conv_logs_renders_a_conversation_error(monkeypatch):
    """The bug this branch fixes: an errored run showed nothing at all."""
    target = _LogsTarget(
        [
            [
                _logs_event(
                    "MessageEvent",
                    source="user",
                    llm_message={"role": "user", "content": [{"type": "text", "text": "go"}]},
                ),
                _LLM_AUTH_EVENT,
            ]
        ]
    )
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(main, ["conv", "logs", "c1"])

    assert result.exit_code == 0, result.output
    assert "✗ LLMAuthenticationError · the run ended · auth · fix: settings" in result.output
    assert "Your LLM API key appears to be invalid or has expired." in result.output


def test_conv_logs_kind_filter_for_an_error_kind_is_not_an_empty_view(monkeypatch):
    """`--kind ConversationErrorEvent` used to print zero bytes and exit 0."""
    target = _LogsTarget([[_LLM_AUTH_EVENT]])
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(main, ["conv", "logs", "c1", "--kind", "ConversationErrorEvent"])

    assert result.exit_code == 0, result.output
    assert result.output.strip(), "the error kind rendered nothing"
    assert "LLMAuthenticationError" in result.output


def test_conv_logs_raw_shows_the_error_message(monkeypatch):
    target = _LogsTarget([[_LLM_AUTH_EVENT]])
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(main, ["conv", "logs", "c1", "--raw"])

    assert result.exit_code == 0, result.output
    # The kind was always on the line; the message is what used to be missing.
    assert "ConversationErrorEvent" in result.output
    assert (
        "LLMAuthenticationError: Your LLM API key appears to be invalid or has expired."
        in result.output
    )


def test_conv_logs_json_is_still_the_raw_event(monkeypatch):
    target = _LogsTarget([[_LLM_AUTH_EVENT]])
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(main, ["conv", "logs", "c1", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == [_LLM_AUTH_EVENT]


def test_rendering_an_error_costs_no_request(monkeypatch):
    """Display-only: the fetches must not change because an error is now drawn.

    Compared against the same conversation with the error event replaced by a
    plain message, so the only difference between the two runs is what got
    rendered -- not how many pages were asked for, or with which filters.
    """
    pages_with = [
        [
            _logs_event(
                "MessageEvent",
                source="user",
                llm_message={"role": "user", "content": [{"type": "text", "text": "go"}]},
            ),
            _LLM_AUTH_EVENT,
        ]
    ]
    pages_without = [
        [
            _logs_event(
                "MessageEvent",
                source="user",
                llm_message={"role": "user", "content": [{"type": "text", "text": "go"}]},
            ),
            _logs_event("MessageEvent", source="agent", llm_message={"role": "agent"}),
        ]
    ]

    calls = {}
    for name, pages in (("with", pages_with), ("without", pages_without)):
        target = _LogsTarget(pages)
        _fake_target(monkeypatch, target)
        result = CliRunner().invoke(main, ["conv", "logs", "c1"])
        assert result.exit_code == 0, result.output
        calls[name] = target.calls

    assert calls["with"] == calls["without"]
    assert len(calls["with"]) == 1, calls["with"]


def test_conv_logs_tool_filter_takes_comma_lists_and_repeats(monkeypatch):
    target = _LogsTarget(
        [
            [
                _logs_event(
                    "ActionEvent",
                    tool="terminal",
                    action={"kind": "TerminalAction", "command": "ls"},
                ),
                _logs_event("ActionEvent", tool="file_editor", action={"kind": "FileEditorAction"}),
                _logs_event(
                    "ActionEvent", tool="task_tracker", action={"kind": "TaskTrackerAction"}
                ),
                _logs_event("ActionEvent", tool="browser", action={"kind": "BrowserAction"}),
            ]
        ]
    )
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(
        main,
        [
            "conv",
            "logs",
            "c1",
            "--raw",
            "--from-start",
            "--tool",
            "terminal,file_editor",
            "--tool",
            "task_tracker",
        ],
    )

    assert result.exit_code == 0, result.output
    assert result.output.count("ActionEvent") == 3
    assert "BrowserAction" not in result.output


def test_conv_logs_unknown_tool_is_not_rejected(monkeypatch):
    """Tool names are free-form: a hard-coded list would reject valid tools."""
    target = _LogsTarget(
        [
            [
                _logs_event(
                    "ActionEvent",
                    tool="terminal",
                    action={"kind": "TerminalAction", "command": "ls"},
                )
            ]
        ]
    )
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(main, ["conv", "logs", "c1", "--tool", "brand_new_tool"])

    assert result.exit_code == 0, result.output
    assert "no events from tool brand_new_tool" in result.output
    assert "tools in the scanned window: terminal" in result.output


def test_conv_logs_kind_filter_hints_at_tool(monkeypatch):
    """`--kind TerminalAction` matches nothing; say what to use instead."""
    target = _LogsTarget([[]])
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(main, ["conv", "logs", "c1", "--kind", "TerminalAction"])

    assert result.exit_code == 0, result.output
    assert "no events of kind TerminalAction" in result.output
    assert "--tool" in result.output


def test_conv_logs_kind_takes_a_list_and_filters_client_side(monkeypatch):
    """ActionEvent + ObservationEvent = steps only, without the chatter."""
    target = _LogsTarget(
        [
            [
                _logs_event(
                    "MessageEvent",
                    source="user",
                    llm_message={"role": "user", "content": [{"type": "text", "text": "chatter"}]},
                ),
                *_terminal_command(),
            ]
        ]
    )
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(
        main,
        ["conv", "logs", "c1", "--raw", "--from-start", "--kind", "ActionEvent,ObservationEvent"],
    )

    assert result.exit_code == 0, result.output
    assert "ActionEvent" in result.output and "ObservationEvent" in result.output
    assert "MessageEvent" not in result.output
    # The events API takes one kind; a list must not be pushed down as one.
    assert target.calls[0]["kind"] is None


def test_conv_logs_single_kind_is_pushed_down(monkeypatch):
    target = _LogsTarget([[_logs_event("ActionEvent", tool="terminal")]])
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(main, ["conv", "logs", "c1", "--kind", "ActionEvent"])

    assert result.exit_code == 0, result.output
    assert target.calls[0]["kind"] == "ActionEvent"


def test_conv_logs_expand_shows_a_preview_and_double_expand_shows_all(monkeypatch):
    output = "\n".join(f"line {n}" for n in range(1, 11))
    target = _LogsTarget([_terminal_command(output=output)])
    _fake_target(monkeypatch, target)

    preview = CliRunner().invoke(
        main, ["conv", "logs", "c1", "--tool", "terminal", "-x", "--from-start"]
    )
    full = CliRunner().invoke(
        main, ["conv", "logs", "c1", "--tool", "terminal", "-xx", "--from-start"]
    )

    assert preview.exit_code == 0, preview.output
    assert "line 6" in preview.output
    assert "more lines" in preview.output
    assert "line 10" not in preview.output

    assert full.exit_code == 0, full.output
    assert "line 10" in full.output
    assert "more lines" not in full.output


class _FollowTarget(_LogsTarget):
    """The first call is the history window; later calls are the stream."""

    def __init__(self, initial, later):
        super().__init__([initial])
        self.later = later
        self.follow_calls = 0

    def events_page(self, *args, **kwargs):
        self.follow_calls += 1
        if self.follow_calls == 1:
            return super().events_page(*args, **kwargs)
        return self.later, None


def _one_poll(monkeypatch):
    """Let the follow loop poll once, then stop it as Ctrl-C would."""
    polls = {"n": 0}

    def sleep(_seconds):
        polls["n"] += 1
        if polls["n"] > 1:
            raise KeyboardInterrupt

    monkeypatch.setattr("time.sleep", sleep)


def test_conv_logs_follow_keeps_the_view_at_full_output(monkeypatch):
    output = "\n".join(f"line {n}" for n in range(1, 11))
    target = _FollowTarget([], _terminal_command(command="make test", output=output))
    _fake_target(monkeypatch, target)
    _one_poll(monkeypatch)

    result = CliRunner().invoke(main, ["conv", "logs", "c1", "-f"])

    assert result.exit_code == 0, result.output
    assert "Ran `make test`" in result.output
    assert "line 10" in result.output
    assert "more lines" not in result.output


def test_conv_logs_follow_honours_an_explicit_preview(monkeypatch):
    output = "\n".join(f"line {n}" for n in range(1, 11))
    target = _FollowTarget([], _terminal_command(output=output))
    _fake_target(monkeypatch, target)
    _one_poll(monkeypatch)

    result = CliRunner().invoke(main, ["conv", "logs", "c1", "-f", "-x"])

    assert result.exit_code == 0, result.output
    assert "more lines" in result.output
    assert "line 10" not in result.output


def test_conv_logs_follow_raw_still_streams_event_lines(monkeypatch):
    target = _FollowTarget([], _terminal_command())
    _fake_target(monkeypatch, target)
    _one_poll(monkeypatch)

    result = CliRunner().invoke(main, ["conv", "logs", "c1", "-f", "--raw"])

    assert result.exit_code == 0, result.output
    assert "ActionEvent" in result.output and "ObservationEvent" in result.output
    assert "Ran `" not in result.output


def test_conv_logs_follow_ignores_events_older_than_the_window(monkeypatch):
    """A poll page still holds older events; they are not news."""
    shown = _logs_event(
        "ActionEvent",
        tool="terminal",
        action={"kind": "TerminalAction", "command": "already shown"},
        id="shown",
        timestamp="2026-12-19T10:00:05",
    )
    older = _logs_event(
        "ActionEvent",
        tool="terminal",
        action={"kind": "TerminalAction", "command": "older than the window"},
        id="older",
        timestamp="2026-12-19T10:00:01",
    )
    newer = _logs_event(
        "ActionEvent",
        tool="terminal",
        action={"kind": "TerminalAction", "command": "brand new"},
        id="newer",
        timestamp="2026-12-19T10:00:09",
    )
    target = _FollowTarget([shown], [older, shown, newer])
    _fake_target(monkeypatch, target)
    _one_poll(monkeypatch)

    result = CliRunner().invoke(main, ["conv", "logs", "c1", "-f"])

    assert result.exit_code == 0, result.output
    assert "brand new" in result.output
    assert "older than the window" not in result.output


def test_conv_logs_limit_counts_matches_not_events(monkeypatch):
    """`--limit` is matches, not events fetched: page past non-matching events."""
    target = _LogsTarget(
        [
            [_logs_event("MessageEvent", source="user")],
            _terminal_command(id="b"),
        ]
    )
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(
        main, ["conv", "logs", "c1", "--tool", "terminal", "--limit", "2", "--raw", "--from-start"]
    )

    assert result.exit_code == 0, result.output
    assert result.output.count("ActionEvent") == 1
    assert result.output.count("ObservationEvent") == 1
    assert len(target.calls) == 2, "should page until two matches are found"


def test_conv_logs_scan_bound_stops_and_says_so(monkeypatch):
    """A scan above the limit is still a stop, and the view says it was cut."""
    target = _LogsTarget(
        [
            [_logs_event("MessageEvent", source="user")] * 2 + _terminal_command(id="a"),
            [_logs_event("MessageEvent", source="user")] * 4,
            [_logs_event("MessageEvent", source="user")],
        ]
    )
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(
        main, ["conv", "logs", "c1", "--tool", "terminal", "--limit", "5", "--scan", "6", "--raw"]
    )

    assert result.exit_code == 0, result.output
    assert "examined 6 event(s) and stopped" in result.output
    assert [call["limit"] for call in target.calls] == [6, 2]


def test_conv_logs_scan_below_the_limit_is_raised_to_it(monkeypatch):
    """`--scan 2 --limit 5` examines five events, not two: the answer is not cut."""
    target = _LogsTarget(
        [
            [_logs_event("MessageEvent", source="user"), *_terminal_command(id="a")],
            _terminal_command(id="b"),
        ]
    )
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(
        main, ["conv", "logs", "c1", "--tool", "terminal", "--limit", "5", "--scan", "2", "--raw"]
    )

    assert result.exit_code == 0, result.output
    assert "examined" not in result.output
    # Five events were examined, so both pages were read.
    assert [call["limit"] for call in target.calls] == [5, 2]
    assert result.output.count("ActionEvent") == 2


def test_conv_logs_scan_default_is_ten_times_the_limit(monkeypatch):
    target = _LogsTarget([[_logs_event("MessageEvent", source="user")] * 4] * 3)
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(main, ["conv", "logs", "c1", "--limit", "4", "--raw"])

    assert result.exit_code == 0, result.output
    # 0 keeps the old default: a 40-event budget is ten pages of four.
    assert [call["limit"] for call in target.calls] == [40]


def test_conv_logs_limit_all_reads_the_whole_stream(monkeypatch):
    target = _LogsTarget(
        [
            [_logs_event("MessageEvent", source="user", id="a")],
            _terminal_command(id="b"),
            [_logs_event("MessageEvent", source="agent", id="c")],
        ]
    )
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(main, ["conv", "logs", "c1", "--limit", "all", "--raw"])

    assert result.exit_code == 0, result.output
    assert "examined" not in result.output
    for event_id in ("a", "b", "c"):
        assert event_id in result.output
    # Nothing was cut, so no hint claims a lower bound either.
    assert "sub-agent delegation" not in result.output


def test_conv_logs_limit_all_keeps_the_json_shape(monkeypatch):
    target = _LogsTarget(
        [[_logs_event("MessageEvent", source="user", id="a")], _terminal_command(id="b")]
    )
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(main, ["conv", "logs", "c1", "--limit", "all", "--json"])

    assert result.exit_code == 0, result.output
    events = json.loads(result.output)
    assert isinstance(events, list)
    assert [event["id"] for event in events] == ["a", "b", "b-obs"]


def test_conv_logs_limit_all_with_from_start_keeps_the_oldest_first(monkeypatch):
    target = _LogsTarget(
        [
            [_logs_event("MessageEvent", source="user", id="oldest")],
            [_logs_event("MessageEvent", source="agent", id="newest")],
        ]
    )
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(
        main, ["conv", "logs", "c1", "--limit", "all", "--from-start", "--json"]
    )

    assert result.exit_code == 0, result.output
    assert [event["id"] for event in json.loads(result.output)] == ["oldest", "newest"]


def test_conv_logs_limit_all_refuses_a_scan_cap(monkeypatch):
    _fake_target(monkeypatch, _LogsTarget([[]]))

    result = CliRunner().invoke(main, ["conv", "logs", "c1", "--limit", "all", "--scan", "10"])

    assert result.exit_code == 2
    assert "drop --scan" in result.output


@pytest.mark.parametrize("value", ["nope", "0", "-3", "1.5"])
def test_conv_logs_limit_rejects_anything_but_a_count_or_all(monkeypatch, value):
    _fake_target(monkeypatch, _LogsTarget([[]]))

    result = CliRunner().invoke(main, ["conv", "logs", "c1", "--limit", value])

    assert result.exit_code == 2
    assert "--limit" in result.output


def test_conv_logs_help_names_the_window_rules():
    result = CliRunner().invoke(main, ["conv", "logs", "--help"])

    assert result.exit_code == 0, result.output
    assert "N|all" in result.output
    assert "never below --limit" in result.output
    # The short alias and the long name share the help line, so both are
    # discoverable.
    assert "-T, --tty" in result.output


def test_conv_logs_source_filter_is_applied_client_side(monkeypatch):
    """The cloud API drops unknown filters, so the command must re-check."""
    target = _LogsTarget(
        [
            [
                _logs_event(
                    "MessageEvent",
                    source="agent",
                    llm_message={
                        "role": "assistant",
                        "content": [{"type": "text", "text": "from agent"}],
                    },
                ),
                _logs_event(
                    "MessageEvent",
                    source="user",
                    llm_message={
                        "role": "user",
                        "content": [{"type": "text", "text": "from user"}],
                    },
                ),
            ]
        ]
    )
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(
        main, ["conv", "logs", "c1", "--source", "agent", "--raw", "--from-start"]
    )

    assert result.exit_code == 0, result.output
    assert "from agent" in result.output
    assert "from user" not in result.output


def test_conv_logs_json_applies_the_filters(monkeypatch):
    target = _LogsTarget(
        [
            [
                *_terminal_command(),
                _logs_event("ActionEvent", tool="file_editor", action={"kind": "FileEditorAction"}),
            ]
        ]
    )
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(
        main, ["conv", "logs", "c1", "--json", "--tool", "terminal", "--from-start"]
    )

    assert result.exit_code == 0, result.output
    assert {event["tool_name"] for event in json.loads(result.output)} == {"terminal"}


def test_conv_open_prints_the_ui_url(monkeypatch):

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_id(self, value):
            return "c1" * 16

        def get(self, conversation_id):
            return Conversation(id=conversation_id, ui_url="https://app.example/c/1")

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "open", "c1"])

    assert result.exit_code == 0, result.output
    assert "https://app.example/c/1" in result.output


def test_conv_open_vscode_cloud_prints_the_editor_token(monkeypatch):
    """`--json` carries the URL the proxy accepts, not the session key."""
    import httpx

    def handler(request):
        return httpx.Response(200, json={"url": "http://localhost:60001/?tkn=editor-token"})

    class FakeTarget(_FakeTargetBase):
        def resolve_id(self, value):
            return "c1" * 16

        def sandbox(self, conversation_id):
            return targets_mod.Sandbox(
                "https://rt.example",
                "session-api-key",
                conversation_id,
                client=httpx.Client(transport=httpx.MockTransport(handler)),
                exposed_urls={
                    "VSCODE": "https://vscode-abc.prod-runtime.all-hands.dev/"
                    "?tkn=session-api-key&folder=%2Fworkspace%2Fproject"
                },
            )

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["--json", "conv", "open", "c1", "--vscode"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "conversation_id": "c1" * 16,
        "url": "https://vscode-abc.prod-runtime.all-hands.dev/"
        "?tkn=editor-token&folder=%2Fworkspace%2Fproject",
    }


def test_conv_open_vscode_disabled_editor_is_one_line_and_no_url(monkeypatch):
    """A 503 from the editor route never half-prints a URL.

    The deployment's own sentence survives, so "disabled" is not mistaken for a
    transport fault, and stdout stays empty for a script that would open it.
    """
    import httpx

    detail = "VSCode is disabled in configuration. Set enable_vscode=true to enable."

    def handler(request):
        return httpx.Response(503, json={"detail": detail})

    class FakeTarget(_FakeTargetBase):
        def resolve_id(self, value):
            return "c1" * 16

        def sandbox(self, conversation_id):
            return targets_mod.Sandbox(
                "http://localhost:18000",
                "sk",
                conversation_id,
                client=httpx.Client(transport=httpx.MockTransport(handler)),
                working_dir="/workspace/project",
            )

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "open", "c1", "--vscode"])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert len(result.stderr.strip().splitlines()) == 1
    assert detail in result.stderr


def test_conv_open_vscode_missing_route_is_one_line_and_no_url(monkeypatch):
    """A 404 from the editor route is an error, not a fallback to the exposed URL."""
    import httpx

    exposed = "https://vscode-abc.prod-runtime.all-hands.dev/?tkn=k&folder=%2Fworkspace"

    def handler(request):
        return httpx.Response(404, json={"detail": "Not Found"})

    class FakeTarget(_FakeTargetBase):
        def resolve_id(self, value):
            return "c1" * 16

        def sandbox(self, conversation_id):
            return targets_mod.Sandbox(
                "https://rt.example",
                "sk",
                conversation_id,
                client=httpx.Client(transport=httpx.MockTransport(handler)),
                exposed_urls={"VSCODE": exposed},
            )

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "open", "c1", "--vscode"])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert len(result.stderr.strip().splitlines()) == 1
    assert "/api/vscode/url" in result.stderr


def test_conv_open_vscode_derives_the_container_origin(monkeypatch):
    """No flag: the origin `--host` names replaces the editor's internal port."""
    import httpx

    def handler(request):
        return httpx.Response(
            200,
            json={"url": "http://localhost:19000/vscode/?tkn=editor-token&folder=%2Fw"},
        )

    class FakeTarget(_FakeTargetBase):
        def resolve_id(self, value):
            return "c1" * 16

        def sandbox(self, conversation_id):
            return targets_mod.Sandbox(
                "http://localhost:8000",
                "sk",
                conversation_id,
                client=httpx.Client(transport=httpx.MockTransport(handler)),
            )

    _fake_target(monkeypatch, FakeTarget(), kind="local")

    result = CliRunner().invoke(main, ["conv", "open", "c1", "--vscode"])

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == ("http://localhost:8000/vscode/?tkn=editor-token&folder=%2Fw")


def test_conv_open_vscode_raw_prints_the_servers_url(monkeypatch):
    """`--raw` is the escape for a local agent server whose editor port you publish."""
    import httpx

    def handler(request):
        return httpx.Response(
            200,
            json={"url": "http://localhost:19000/vscode/?tkn=editor-token&folder=%2Fw"},
        )

    class FakeTarget(_FakeTargetBase):
        def resolve_id(self, value):
            return "c1" * 16

        def sandbox(self, conversation_id):
            return targets_mod.Sandbox(
                "http://localhost:8000",
                "sk",
                conversation_id,
                client=httpx.Client(transport=httpx.MockTransport(handler)),
            )

    _fake_target(monkeypatch, FakeTarget(), kind="local")

    result = CliRunner().invoke(main, ["conv", "open", "c1", "--vscode", "--raw"])

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "http://localhost:19000/vscode/?tkn=editor-token&folder=%2Fw"


def test_conv_open_vscode_raw_prints_a_prefixless_url_too(monkeypatch):
    """No prefix gate either: `--raw` rewrites nothing, prefixed or not."""
    import httpx

    def handler(request):
        return httpx.Response(200, json={"url": "http://localhost:19000/?tkn=editor-token"})

    class FakeTarget(_FakeTargetBase):
        def resolve_id(self, value):
            return "c1" * 16

        def sandbox(self, conversation_id):
            return targets_mod.Sandbox(
                "http://localhost:8000",
                "sk",
                conversation_id,
                client=httpx.Client(transport=httpx.MockTransport(handler)),
            )

    _fake_target(monkeypatch, FakeTarget(), kind="local")

    result = CliRunner().invoke(main, ["conv", "open", "c1", "--vscode", "--raw"])

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "http://localhost:19000/?tkn=editor-token"


def test_conv_open_vscode_raw_is_local_only(monkeypatch):
    """On cloud the answer is an internal address, so there is nothing to pass through."""
    _fake_target(monkeypatch, _FakeTargetBase())

    result = CliRunner().invoke(main, ["conv", "open", "c1", "--vscode", "--raw"])

    assert result.exit_code == 2
    assert result.stdout == ""
    assert "the agent server answers with an internal localhost address" in result.stderr


def test_conv_open_vscode_raw_needs_vscode(monkeypatch):
    """It only means something for the editor, so it is a usage error alone."""
    _fake_target(monkeypatch, _FakeTargetBase())

    result = CliRunner().invoke(main, ["conv", "open", "c1", "--raw"])

    assert result.exit_code == 2
    assert "--vscode" in result.stderr


def test_conv_open_vscode_without_a_server_is_a_clean_error(monkeypatch):

    class FakeSandbox:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def vscode_url(self, raw=False):
            return None

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_id(self, value):
            return "c1" * 16

        def sandbox(self, conversation_id):
            return FakeSandbox()

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "open", "c1", "--vscode"])

    assert result.exit_code == 1
    assert "no VS Code server" in result.output


def test_conv_file_put_then_get_round_trips(monkeypatch, tmp_path):
    from oh.cli import workspace

    stored: dict[str, bytes] = {}

    class FakeSandbox:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def upload_file(self, remote, handle):
            stored[remote] = handle.read()

        def iter_file(self, remote):
            yield stored[remote]

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_id(self, value):
            return "c1" * 16

        def sandbox(self, conversation_id):
            return FakeSandbox()

    monkeypatch.setattr(workspace, "load_resolved", lambda arg: SimpleNamespace(host=object()))
    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: FakeTarget())

    source = tmp_path / "note.txt"
    source.write_text("hello file")
    target_file = tmp_path / "out.txt"

    put = CliRunner().invoke(main, ["conv", "file", "put", "c1", str(source), "/remote/note.txt"])
    assert put.exit_code == 0, put.output
    assert stored["/remote/note.txt"] == b"hello file"

    got = CliRunner().invoke(
        main, ["conv", "file", "get", "c1", "/remote/note.txt", "-o", str(target_file)]
    )
    assert got.exit_code == 0, got.output
    assert target_file.read_bytes() == b"hello file"


def test_sandbox_list_shows_rows_and_json(monkeypatch):
    from oh.cli import sandbox

    class FakeTarget(_FakeTargetBase):
        def __init__(self):
            super().__init__()
            self.host = SimpleNamespace(name="cloudy", kind="cloud", host="https://app.example")

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def sandboxes(self, limit=30):
            return [
                {
                    "id": "sb1",
                    "status": "running",
                    "sandbox_spec_id": "spec-a",
                    "from_warm_pool": True,
                    "created_at": "2026-12-18T21:00:00Z",
                }
            ]

    monkeypatch.setattr(
        sandbox, "load_resolved", lambda arg: SimpleNamespace(host=object(), source="test")
    )
    monkeypatch.setattr(sandbox, "cloud_target", lambda resolved, feature: FakeTarget())

    table = CliRunner().invoke(main, ["sandbox", "list"])
    assert table.exit_code == 0, table.output
    assert "sb1" in table.output
    assert "spec-a" in table.output

    as_json = CliRunner().invoke(main, ["sandbox", "list", "--json"])
    assert as_json.exit_code == 0, as_json.output
    assert json.loads(as_json.stdout)[0]["id"] == "sb1"


def test_sandbox_list_says_stopped_for_a_paused_sandbox(monkeypatch):
    """The API calls it PAUSED; the table must not reuse the agent-loop word."""
    from oh.cli import sandbox

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def sandboxes(self, limit=30):
            return [{"id": "sb2", "status": "PAUSED", "created_at": "2026-12-18T21:00:00Z"}]

    monkeypatch.setattr(
        sandbox, "load_resolved", lambda arg: SimpleNamespace(host=object(), source="test")
    )
    monkeypatch.setattr(sandbox, "cloud_target", lambda resolved, feature: FakeTarget())

    result = CliRunner().invoke(main, ["sandbox", "list"])

    assert result.exit_code == 0, result.output
    assert "stopped" in result.output
    assert "PAUSED" not in result.output
    assert "paused" not in result.output


def _delete_harness(monkeypatch, *, titles=None, refusals=(), missing=()):
    """Point `conv delete` at a target that records ids and can refuse some."""
    from oh.cli import conv_actions

    titles = titles or {}
    deleted: list[str] = []

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def conversation(self, value):
            if value in missing:
                raise targets_mod.NotFound(f"not found: {value}")
            return Conversation(id=value.ljust(32, "0"), title=titles.get(value, "Doomed"))

        def delete(self, conversation_id):
            if conversation_id[:2] in refusals:
                raise targets_mod.TargetError(f"{conversation_id[:2]} is archived")
            deleted.append(conversation_id)

    monkeypatch.setattr(conv_actions, "load_resolved", lambda arg: SimpleNamespace(host=object()))
    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: FakeTarget())
    return deleted


def test_conv_delete_takes_several_ids(monkeypatch):
    deleted = _delete_harness(monkeypatch)

    result = CliRunner().invoke(main, ["conv", "delete", "aa", "bb", "--yes"])

    assert result.exit_code == 0, result.output
    assert [cid[:2] for cid in deleted] == ["aa", "bb"]
    assert result.output.count("deleted") == 2


def test_conv_delete_drops_a_repeated_id(monkeypatch):
    deleted = _delete_harness(monkeypatch)

    result = CliRunner().invoke(main, ["conv", "delete", "aa", "aa", "--yes"])

    assert result.exit_code == 0, result.output
    assert [cid[:2] for cid in deleted] == ["aa"]


def test_conv_delete_resolves_every_id_before_deleting_any(monkeypatch):
    deleted = _delete_harness(monkeypatch, missing={"bb"})

    result = CliRunner().invoke(main, ["conv", "delete", "aa", "bb", "--yes"])

    assert result.exit_code == 1
    assert "not found: bb" in result.output
    assert deleted == []


def test_conv_delete_keeps_going_after_one_refusal(monkeypatch):
    deleted = _delete_harness(monkeypatch, refusals={"aa"})

    result = CliRunner().invoke(main, ["conv", "delete", "aa", "bb", "--yes"])

    assert result.exit_code == 1
    assert "aa".ljust(32, "0") in result.stderr
    assert "archived" in result.stderr
    assert [cid[:2] for cid in deleted] == ["bb"]


def test_conv_delete_single_id_json_keeps_its_shape(monkeypatch):
    _delete_harness(monkeypatch)

    result = CliRunner().invoke(main, ["conv", "delete", "aa", "--yes", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"conversation_id": "aa".ljust(32, "0"), "deleted": True}


def _tags_harness(monkeypatch, *, refusals=(), missing=(), rejected=None):
    """Point `conv tags` at a target that records patches and can refuse some ids.

    `rejected` is a `(id_prefix, error)` pair for the cloud 422 case: the server
    refuses the whole patch, so the fake raises the error `oh` would show.
    """
    from oh.cli import conv_actions

    applied: list[tuple[str, dict]] = []

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def conversation(self, value):
            if value in missing:
                raise targets_mod.NotFound(f"not found: {value}")
            return Conversation(id=value.ljust(32, "0"), title="Tagged")

        def get(self, conversation_id):
            return Conversation(id=conversation_id, tags={"team": "platform"})

        def update_tags(self, conversation_id, patch):
            if conversation_id[:2] in refusals:
                raise targets_mod.TargetError(f"{conversation_id[:2]} is archived")
            if rejected is not None and conversation_id[:2] == rejected[0]:
                raise rejected[1]
            applied.append((conversation_id, dict(patch)))
            tags = {"team": "platform"}
            tags.update({key: value for key, value in patch.items() if value is not None})
            return tags

    monkeypatch.setattr(conv_actions, "load_resolved", lambda arg: SimpleNamespace(host=object()))
    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: FakeTarget())
    return applied


def test_conv_tags_applies_a_batch_and_counts_it(monkeypatch):
    applied = _tags_harness(monkeypatch)

    result = CliRunner().invoke(main, ["conv", "tags", "aa", "bb", "--set", "team=platform"])

    assert result.exit_code == 0, result.output
    assert [cid[:2] for cid, _patch in applied] == ["aa", "bb"]
    assert all(patch == {"team": "platform"} for _cid, patch in applied)
    assert result.output.count("tagged") == 3, "one line per id, then the count"
    assert "2 conversations tagged" in result.output


def test_conv_tags_resolves_every_id_before_changing_any(monkeypatch):
    applied = _tags_harness(monkeypatch, missing={"bb"})

    result = CliRunner().invoke(main, ["conv", "tags", "aa", "bb", "--set", "team=platform"])

    assert result.exit_code == 1
    assert "not found: bb" in result.output
    assert applied == []


def test_conv_tags_keeps_going_after_one_refusal(monkeypatch):
    applied = _tags_harness(monkeypatch, refusals={"aa"})

    result = CliRunner().invoke(main, ["conv", "tags", "aa", "bb", "--set", "team=platform"])

    assert result.exit_code == 1
    assert "aa".ljust(32, "0") in result.stderr
    assert "archived" in result.stderr
    assert [cid[:2] for cid, _patch in applied] == ["bb"]
    assert "1 of 2 conversations tagged" in result.output


def test_conv_tags_applies_a_repeated_id_once(monkeypatch):
    applied = _tags_harness(monkeypatch)

    result = CliRunner().invoke(main, ["conv", "tags", "aa", "aa", "--set", "team=platform"])

    assert result.exit_code == 0, result.output
    assert [cid[:2] for cid, _patch in applied] == ["aa"]
    # One conversation left after de-duplication, so it reads as a single id.
    assert "tagged" not in result.output


def test_conv_tags_refuses_a_multi_id_read(monkeypatch):
    applied = _tags_harness(monkeypatch)

    result = CliRunner().invoke(main, ["conv", "tags", "aa", "bb"])

    assert result.exit_code == 2
    assert "give one id to read tags; several need --set or --unset" in result.output
    assert applied == []


def test_conv_tags_refuses_json_for_several_ids(monkeypatch):
    applied = _tags_harness(monkeypatch)

    result = CliRunner().invoke(main, ["conv", "tags", "aa", "bb", "--set", "k=v", "--json"])

    assert result.exit_code == 2
    assert "run it once per id" in result.output
    assert applied == []


def test_conv_tags_single_id_json_is_unchanged(monkeypatch):
    applied = _tags_harness(monkeypatch)

    edited = CliRunner().invoke(main, ["conv", "tags", "aa", "--set", "team=platform", "--json"])
    read = CliRunner().invoke(main, ["conv", "tags", "aa", "--json"])

    assert edited.exit_code == 0, edited.output
    assert read.exit_code == 0, read.output
    expected = {"conversation_id": "aa".ljust(32, "0"), "tags": {"team": "platform"}}
    assert json.loads(edited.stdout) == expected
    assert json.loads(read.stdout) == expected
    assert [cid[:2] for cid, _patch in applied] == ["aa"]


def test_conv_tags_batch_keeps_going_past_a_422(monkeypatch):
    """A managed key is the server's error: one id fails, the rest still apply."""
    from oh.errors import TargetError

    applied = _tags_harness(
        monkeypatch,
        rejected=(
            "aa",
            TargetError(
                "/api/v1/app-conversations/aa returned 422: Tag key 'acpserver' is "
                "managed by the server and cannot be changed",
                status_code=422,
            ),
        ),
    )

    result = CliRunner().invoke(main, ["conv", "tags", "aa", "bb", "--set", "acpserver=x"])

    assert result.exit_code == 1
    assert "aa".ljust(32, "0") in result.stderr
    assert "Tag key 'acpserver' is managed by the server and cannot be changed" in result.stderr
    assert [cid[:2] for cid, _patch in applied] == ["bb"]
    assert "1 of 2 conversations tagged" in result.output


def test_conv_delete_several_ids_json_batches_the_result(monkeypatch):
    _delete_harness(monkeypatch, refusals={"aa"})

    result = CliRunner().invoke(main, ["conv", "delete", "aa", "bb", "--yes", "--json"])

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["deleted"] == ["bb".ljust(32, "0")]
    assert payload["failed"][0]["conversation_id"] == "aa".ljust(32, "0")
    assert "archived" in payload["failed"][0]["error"]


def test_conv_delete_without_yes_refuses_when_stdin_is_not_a_tty(monkeypatch):
    from oh.cli import conv_actions

    deleted: list[str] = []

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def conversation(self, value):
            return Conversation(id="c1" * 16, title="Doomed")

        def delete(self, conversation_id):
            deleted.append(conversation_id)

    monkeypatch.setattr(conv_actions, "load_resolved", lambda arg: SimpleNamespace(host=object()))
    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: FakeTarget())

    result = CliRunner().invoke(main, ["conv", "delete", "c1"])

    assert result.exit_code == 2
    assert "pass --yes" in result.output
    assert deleted == []


def _fake_sandbox_target(monkeypatch, deleted: list[str]):
    from oh.cli import sandbox

    class FakeTarget:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_sandbox(self, identifier):
            return "sb1"

        def sandbox_delete(self, sandbox_id):
            deleted.append(sandbox_id)

    monkeypatch.setattr(
        sandbox, "load_resolved", lambda arg: SimpleNamespace(host=object(), source="test")
    )
    monkeypatch.setattr(sandbox, "cloud_target", lambda resolved, feature: FakeTarget())


def test_sandbox_delete_without_yes_refuses_when_stdin_is_not_a_tty(monkeypatch):
    deleted: list[str] = []
    _fake_sandbox_target(monkeypatch, deleted)

    result = CliRunner().invoke(main, ["sandbox", "delete", "sb1"])

    assert result.exit_code == 2
    assert "pass --yes" in result.output
    assert deleted == []


def test_sandbox_delete_with_yes_deletes(monkeypatch):
    deleted: list[str] = []
    _fake_sandbox_target(monkeypatch, deleted)

    result = CliRunner().invoke(main, ["sandbox", "delete", "sb1", "--yes", "--json"])

    assert result.exit_code == 0, result.output
    assert deleted == ["sb1"]
    assert json.loads(result.stdout) == {"sandbox_id": "sb1", "deleted": True}


def test_sandbox_stop_needs_no_confirmation(monkeypatch):
    from oh.cli import sandbox

    stopped: list[str] = []

    class FakeTarget:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_sandbox(self, identifier):
            return "sb1"

        def sandbox_stop(self, sandbox_id):
            stopped.append(sandbox_id)

    monkeypatch.setattr(
        sandbox, "load_resolved", lambda arg: SimpleNamespace(host=object(), source="test")
    )
    monkeypatch.setattr(sandbox, "cloud_target", lambda resolved, feature: FakeTarget())

    result = CliRunner().invoke(main, ["sandbox", "stop", "sb1"])

    assert result.exit_code == 0, result.output
    assert stopped == ["sb1"]


def test_secret_unset_without_yes_refuses_before_contacting_the_host(monkeypatch):
    from oh.cli import resources

    def unreachable(_arg):
        raise AssertionError("resolved the host before asking for confirmation")

    monkeypatch.setattr(resources, "load_resolved", unreachable)

    result = CliRunner().invoke(main, ["secret", "unset", "OPENAI_API_KEY"])

    assert result.exit_code == 2
    assert "pass --yes" in result.output


def test_status_json_still_emits_a_payload_when_the_host_cannot_be_resolved(monkeypatch):
    from oh.cli import status
    from oh.config import ConfigError

    def unresolvable(_arg):
        raise ConfigError(
            "http://127.0.0.1:9 answered neither an agent server nor a cloud app server"
        )

    monkeypatch.setattr(status, "load_resolved", unresolvable)

    result = CliRunner().invoke(main, ["status", "--json"])

    assert result.exit_code == 2
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "answered neither" in payload["error"]


def test_conv_list_does_not_claim_a_total_when_a_filter_runs_client_side(monkeypatch):
    from oh.targets import Conversation

    class FakeTarget(_FakeTargetBase):
        # The cloud plane filters titles itself; status stays client-side.
        SERVER_FILTERS = frozenset({"title_contains"})

        def find(self, filters=None, limit=30):
            return [
                Conversation(id=f"c{index}" * 8, title=f"row {index}")
                for index in range(limit)
            ]

        def count(self, filters):
            return 26

    _fake_target(monkeypatch, FakeTarget())

    local = CliRunner().invoke(main, ["conv", "list", "--status", "running", "--limit", "1"])
    assert local.exit_code == 0, local.output
    assert local.output.splitlines()[-1] == (
        "showing 1 — more exist; total unknown (the filters run after the window)"
    )
    assert "26" not in local.output

    server_side = CliRunner().invoke(
        main, ["conv", "list", "--title-contains", "one", "--limit", "1"]
    )
    assert server_side.exit_code == 0, server_side.output
    assert server_side.output.splitlines()[-1] == "showing 1 of 26 — raise --limit to 26"


def test_conv_list_summary_drops_its_reason_when_the_line_would_not_fit(monkeypatch):
    """A wrapped count reads as a row, so a narrow table keeps the fact and drops the why."""
    from io import StringIO

    from rich.console import Console

    from oh import ui
    from oh.targets import Conversation

    class FakeTarget(_FakeTargetBase):
        SERVER_FILTERS = frozenset()

        def find(self, filters=None, limit=30):
            return [Conversation(id="c1" * 16, title="only") for _ in range(limit)]

    _fake_target(monkeypatch, FakeTarget())
    out = StringIO()
    monkeypatch.setattr(ui, "console", Console(width=40, file=out, force_terminal=True))

    result = CliRunner().invoke(main, ["conv", "list", "--status", "running", "--limit", "2"])

    assert result.exit_code == 0, result.output
    assert "showing 2 — more exist; total unknown" in out.getvalue()
    assert "the filters run after the window" not in out.getvalue()


def test_conv_list_does_not_claim_a_total_the_rows_contradict(monkeypatch):
    """A count above a complete window is not a total: the plane lost or repeated a row."""
    from oh.targets import Conversation

    class FakeTarget(_FakeTargetBase):
        SERVER_FILTERS = frozenset()

        def find(self, filters=None, limit=30):
            return [Conversation(id="c1" * 16, title="only")]

        def count(self, filters):
            return 7

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["total"] is None
    assert payload["truncated"] is False


def test_debug_is_accepted_before_the_group():
    result = CliRunner().invoke(main, ["--debug", "--help"])

    assert result.exit_code == 0, result.output
    assert "Usage:" in result.output


def test_a_broken_config_file_is_one_clean_line(tmp_path, monkeypatch):
    config_dir = tmp_path / "oh"
    config_dir.mkdir()
    (config_dir / "config.yml").write_text("hosts: [oops\n")
    monkeypatch.setenv("OH_CONFIG_DIR", str(config_dir))

    result = CliRunner().invoke(main, ["status"])

    assert result.exit_code == 2
    assert "cannot parse" in result.output
    error_lines = [line for line in result.output.splitlines() if line.startswith("Error:")]
    assert len(error_lines) == 1


def test_load_resolved_uses_the_global_host_and_a_command_host_wins(monkeypatch):
    from oh.cli import common
    from oh.resolve import Resolved

    seen: list[str | None] = []

    def fake_resolve(config, host_arg=None, client=None):
        seen.append(host_arg)
        return Resolved(host=SimpleNamespace(), source="test")

    monkeypatch.setattr(common.cfglib, "load", lambda: object())
    monkeypatch.setattr(common.resolve, "resolve", fake_resolve)

    with main.make_context("oh", ["--host", "acme"]):
        common.load_resolved(None)  # the global flag
        common.load_resolved("other")  # the command's own --host wins

    assert seen == ["acme", "other"]


def test_global_host_works_on_a_group_too(monkeypatch):
    from oh import targets as targets_mod
    from oh.cli import common
    from oh.resolve import Resolved

    host = SimpleNamespace(name="acme", kind="cloud", host="http://acme.invalid", account="me")
    monkeypatch.setattr(common.cfglib, "load", lambda: object())
    monkeypatch.setattr(
        common.resolve,
        "resolve",
        lambda config, host_arg=None, client=None: Resolved(host=host, source="test"),
    )

    class FakeTarget(_FakeTargetBase):
        def find(self, filters=None, limit=30):
            return []

        def count(self, filters):
            return 0

    seen: list[str] = []
    target = FakeTarget()

    def fake_target_for(h, client=None):
        seen.append(h.name)
        return target

    monkeypatch.setattr(targets_mod, "target_for", fake_target_for)

    result = CliRunner().invoke(main, ["conv", "--host", "acme", "list", "--json"])

    assert result.exit_code == 0, result.output
    assert seen == ["acme"]


def test_global_host_selects_the_host_for_a_command(monkeypatch):
    from oh.cli import common, status
    from oh.resolve import Resolved

    host = SimpleNamespace(name="acme", kind="cloud", host="http://acme.invalid", account="me")

    monkeypatch.setattr(common.cfglib, "load", lambda: object())
    monkeypatch.setattr(
        common.resolve,
        "resolve",
        lambda config, host_arg=None, client=None: Resolved(host=host, source=f"--host {host_arg}"),
    )
    monkeypatch.setattr(status.authlib, "verify", lambda h: {"version": "1.2.3", "account": "me"})

    result = CliRunner().invoke(main, ["--host", "acme", "status", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["host"] == "acme"
    assert payload["source"] == "--host acme"


def test_global_host_reaches_auth_login():
    result = CliRunner().invoke(
        main, ["--host", "http://127.0.0.1:9", "auth", "login", "--api-key", "k"]
    )

    assert result.exit_code == 4
    assert "http://127.0.0.1:9" in result.output


# -- API keys --------------------------------------------------------------

EXPIRED_KEY = {
    "id": 150071,
    "name": "Device Link Access Key (P9MGD7NR)",
    "created_at": "2026-12-17T03:40:49Z",
    "expires_at": "2026-12-24T03:40:49Z",
    "not_before": None,
}
LIVE_KEY = {
    "id": 153023,
    "name": "Device Link Access Key (CKD8BSKL)",
    "created_at": "2026-12-24T22:28:25Z",
    "expires_at": "2999-12-31T22:28:25Z",
    "not_before": None,
}


def _key_cloud(tmp_path, monkeypatch, *, keys=None, current=153023, failures=(), org_names=None):
    """A cloud host whose key endpoints are fakes; returns what was deleted."""
    _write_host(
        tmp_path, monkeypatch, name="cloud", kind="cloud", host="https://cloud.test", api_key="k"
    )
    seen = {"deleted": [], "org_calls": 0}
    names = dict(org_names or {})

    class FakeCloud(targets_mod.CloudTarget):
        def api_keys(self):
            return [dict(item) for item in keys if item.get("id") not in seen["deleted"]]

        def organization_names(self):
            seen["org_calls"] += 1
            return dict(names)

        def current_api_key(self):
            return {"id": current} if current is not None else None

        def delete_api_key(self, key_id):
            if str(key_id) in failures:
                raise targets_mod.TargetError(f"key {key_id} is gone")
            seen["deleted"].append(int(key_id))

    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: FakeCloud(host))
    return seen


def test_key_list_shows_the_status_and_expiry(tmp_path, monkeypatch):
    _key_cloud(tmp_path, monkeypatch, keys=[EXPIRED_KEY, LIVE_KEY])

    result = CliRunner().invoke(main, ["key", "list"])

    assert result.exit_code == 0, result.output
    assert "STATUS" in result.output
    assert "EXPIRES" in result.output
    assert "expired" in result.output
    assert "active" in result.output
    assert "2026-12-24 03:40" in result.output


ORG_ID = "68c21495-c65d-40b3-b546-4ad55d752e20"
ORG_OTHER = "11111111-2222-3333-4444-555555555555"

BOUND_KEY = {
    "id": 160123,
    "name": "laptop",
    "created_at": "2026-12-24T22:28:25Z",
    "expires_at": "2027-12-24T22:28:25Z",
    "not_before": None,
    "org_id": ORG_ID,
    "token_role": "agent_runner",
}
UNBOUND_KEY = {
    "id": 160124,
    "name": "ci",
    "created_at": "2026-12-25T10:00:00Z",
    "expires_at": None,
    "not_before": None,
    "org_id": None,
    "token_role": "full_access",
}
FOREIGN_KEY = {
    "id": 160125,
    "name": "other",
    "created_at": "2026-12-26T10:00:00Z",
    "expires_at": None,
    "not_before": None,
    "org_id": ORG_OTHER,
    "token_role": "read_only",
}


def _key_list_at_width(monkeypatch, width: int) -> None:
    """Render tables at a chosen terminal width (piped output is 200 by default)."""
    from rich.console import Console

    from oh import ui as ui_module

    monkeypatch.setattr(ui_module, "console", Console(width=width))


def test_key_list_shows_the_level_and_the_org_name(tmp_path, monkeypatch):
    _key_cloud(tmp_path, monkeypatch, keys=[BOUND_KEY], org_names={ORG_ID: "acme"})

    result = CliRunner().invoke(main, ["key", "list"])

    assert result.exit_code == 0, result.output
    assert "LEVEL" in result.output
    assert "ORG" in result.output
    assert "agent_runner" in result.output
    assert "acme" in result.output


def test_key_list_marks_a_key_that_is_not_bound_to_an_org(tmp_path, monkeypatch):
    """Unbound is the surprising case (it follows the current org), so it is labelled."""
    _key_cloud(tmp_path, monkeypatch, keys=[UNBOUND_KEY], org_names={ORG_ID: "acme"})

    result = CliRunner().invoke(main, ["key", "list"])

    assert result.exit_code == 0, result.output
    assert "all orgs" in result.output


def test_key_list_shows_the_org_id_when_the_name_is_unknown(tmp_path, monkeypatch):
    _key_cloud(tmp_path, monkeypatch, keys=[FOREIGN_KEY], org_names={})

    result = CliRunner().invoke(main, ["key", "list"])

    assert result.exit_code == 0, result.output
    # The column ellipsises a uuid, so the prefix is what identifies the org.
    assert ORG_OTHER[:13] in result.output


def test_key_list_does_not_ask_for_org_names_without_bound_keys(tmp_path, monkeypatch):
    seen = _key_cloud(tmp_path, monkeypatch, keys=[UNBOUND_KEY], org_names={ORG_ID: "acme"})

    result = CliRunner().invoke(main, ["key", "list"])

    assert result.exit_code == 0, result.output
    assert seen["org_calls"] == 0, "no key is bound, so the extra request is not worth it"


def test_key_list_asks_for_org_names_when_a_key_is_bound(tmp_path, monkeypatch):
    seen = _key_cloud(tmp_path, monkeypatch, keys=[BOUND_KEY], org_names={ORG_ID: "acme"})

    result = CliRunner().invoke(main, ["key", "list"])

    assert result.exit_code == 0, result.output
    assert seen["org_calls"] == 1


def test_key_list_json_carries_the_org_name_additively(tmp_path, monkeypatch):
    _key_cloud(tmp_path, monkeypatch, keys=[BOUND_KEY, UNBOUND_KEY], org_names={ORG_ID: "acme"})

    result = CliRunner().invoke(main, ["key", "list", "--json"])

    assert result.exit_code == 0, result.output
    payload = {item["id"]: item for item in json.loads(result.stdout)}
    bound, unbound = payload[160123], payload[160124]
    # additive: nothing lost or renamed
    assert bound["org_id"] == ORG_ID
    assert bound["token_role"] == "agent_runner"
    assert bound["expires_at"] == BOUND_KEY["expires_at"]
    assert bound["status"] == "active"
    assert bound["org_name"] == "acme"
    assert unbound["org_id"] is None
    assert unbound["org_name"] is None


def test_key_list_hides_the_access_columns_when_narrow(tmp_path, monkeypatch):
    _key_list_at_width(monkeypatch, 100)
    _key_cloud(tmp_path, monkeypatch, keys=[BOUND_KEY], org_names={ORG_ID: "acme"})

    result = CliRunner().invoke(main, ["key", "list"])

    assert result.exit_code == 0, result.output
    assert "LEVEL" not in result.output
    assert "ORG" not in result.output
    assert "STATUS" in result.output, "the columns that always fit stay"


def test_key_list_hint_names_an_unbound_key_when_the_column_is_hidden(tmp_path, monkeypatch):
    _key_list_at_width(monkeypatch, 100)
    _key_cloud(tmp_path, monkeypatch, keys=[UNBOUND_KEY, BOUND_KEY], org_names={ORG_ID: "acme"})

    result = CliRunner().invoke(main, ["key", "list"])

    assert result.exit_code == 0, result.output
    assert "1 key not bound to an org (all orgs)" in result.output
    assert "--wide shows LEVEL and ORG" in result.output


def test_key_list_ids_makes_no_org_lookup(tmp_path, monkeypatch):
    """`--ids` is the scripting surface; it must not pay for names it never shows."""
    seen = _key_cloud(tmp_path, monkeypatch, keys=[BOUND_KEY], org_names={ORG_ID: "acme"})

    result = CliRunner().invoke(main, ["key", "list", "--ids"])

    assert result.exit_code == 0, result.output
    assert result.stdout.split() == ["160123"]
    assert seen["org_calls"] == 0


def test_key_list_shows_the_access_columns_from_110_columns(tmp_path, monkeypatch):
    """Six columns fit 110 by borrowing from NAME; the timestamps need 150."""
    _key_list_at_width(monkeypatch, 110)
    _key_cloud(tmp_path, monkeypatch, keys=[BOUND_KEY], org_names={ORG_ID: "acme"})

    result = CliRunner().invoke(main, ["key", "list"])

    assert result.exit_code == 0, result.output
    assert "LEVEL" in result.output and "ORG" in result.output
    assert "CREATED" not in result.output
    widest = max(len(line) for line in result.output.splitlines())
    assert widest <= 110, "the six columns must still fit the terminal"


def test_key_list_shows_the_access_columns_at_120_and_timestamps_later(tmp_path, monkeypatch):
    _key_list_at_width(monkeypatch, 120)
    _key_cloud(tmp_path, monkeypatch, keys=[BOUND_KEY], org_names={ORG_ID: "acme"})

    result = CliRunner().invoke(main, ["key", "list"])

    assert result.exit_code == 0, result.output
    assert "LEVEL" in result.output and "ORG" in result.output
    assert "CREATED" not in result.output, "timestamps need their own width"


def test_key_list_wide_forces_every_column(tmp_path, monkeypatch):
    _key_list_at_width(monkeypatch, 80)
    _key_cloud(tmp_path, monkeypatch, keys=[BOUND_KEY], org_names={ORG_ID: "acme"})

    result = CliRunner().invoke(main, ["key", "list", "--wide"])

    assert result.exit_code == 0, result.output
    for header in ("LEVEL", "ORG", "CREATED", "LAST USED"):
        assert header in result.output


def test_key_list_filters_by_status(tmp_path, monkeypatch):
    _key_cloud(tmp_path, monkeypatch, keys=[EXPIRED_KEY, LIVE_KEY])

    result = CliRunner().invoke(main, ["key", "list", "--status", "expired"])

    assert result.exit_code == 0, result.output
    assert "150071" in result.output
    assert "153023" not in result.output


def test_key_list_json_carries_the_derived_status(tmp_path, monkeypatch):
    _key_cloud(tmp_path, monkeypatch, keys=[EXPIRED_KEY, LIVE_KEY])

    result = CliRunner().invoke(main, ["key", "list", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert [item["status"] for item in payload] == ["active", "expired"]
    assert payload[0]["expires_at"] == LIVE_KEY["expires_at"]


def test_key_list_ids_prints_one_id_per_line(tmp_path, monkeypatch):
    _key_cloud(tmp_path, monkeypatch, keys=[EXPIRED_KEY, LIVE_KEY])

    result = CliRunner().invoke(main, ["key", "list", "--ids"])

    assert result.exit_code == 0, result.output
    assert result.stdout.split() == ["153023", "150071"]


def test_key_list_ids_composes_with_the_status_filter(tmp_path, monkeypatch):
    """This is the pipe that feeds `key delete`; it must honour --status."""
    _key_cloud(tmp_path, monkeypatch, keys=[EXPIRED_KEY, LIVE_KEY])

    result = CliRunner().invoke(main, ["key", "list", "--status", "expired", "--ids"])

    assert result.exit_code == 0, result.output
    assert result.stdout.split() == ["150071"]


def test_key_list_ids_refuses_to_share_the_output_with_json(tmp_path, monkeypatch):
    _key_cloud(tmp_path, monkeypatch, keys=[EXPIRED_KEY])

    result = CliRunner().invoke(main, ["key", "list", "--ids", "--json"])

    assert result.exit_code == 2
    assert "pick one" in result.output


def test_key_delete_takes_several_ids(tmp_path, monkeypatch):
    seen = _key_cloud(tmp_path, monkeypatch, keys=[EXPIRED_KEY, LIVE_KEY])

    result = CliRunner().invoke(main, ["key", "delete", "150071", "153023", "--yes", "--json"])

    assert result.exit_code == 0, result.output
    assert seen["deleted"] == [150071, 153023]
    assert json.loads(result.stdout) == {"deleted": ["150071", "153023"], "failed": []}


def test_key_delete_dedupes_ids(tmp_path, monkeypatch):
    seen = _key_cloud(tmp_path, monkeypatch, keys=[EXPIRED_KEY])

    result = CliRunner().invoke(main, ["key", "delete", "150071", "150071", "--yes"])

    assert result.exit_code == 0, result.output
    assert seen["deleted"] == [150071]


def test_key_delete_keeps_the_single_id_contract(tmp_path, monkeypatch):
    _key_cloud(tmp_path, monkeypatch, keys=[EXPIRED_KEY])

    result = CliRunner().invoke(main, ["key", "delete", "150071", "--yes", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"id": "150071", "deleted": True}


def test_key_delete_unknown_id_deletes_nothing(tmp_path, monkeypatch):
    seen = _key_cloud(tmp_path, monkeypatch, keys=[EXPIRED_KEY])

    result = CliRunner().invoke(main, ["key", "delete", "150071", "999999", "--yes"])

    assert result.exit_code == 2
    assert "no such API key: 999999" in result.output
    assert seen["deleted"] == []


def test_key_delete_refuses_without_yes_when_piped(tmp_path, monkeypatch):
    seen = _key_cloud(tmp_path, monkeypatch, keys=[EXPIRED_KEY])

    result = CliRunner().invoke(main, ["key", "delete", "150071"])

    assert result.exit_code == 2
    assert "pass --yes" in result.output
    assert seen["deleted"] == []


def test_key_delete_reports_a_failure_and_keeps_going(tmp_path, monkeypatch):
    seen = _key_cloud(tmp_path, monkeypatch, keys=[EXPIRED_KEY, LIVE_KEY], failures={"150071"})

    result = CliRunner().invoke(main, ["key", "delete", "150071", "153023", "--yes", "--json"])

    assert result.exit_code == 1
    assert seen["deleted"] == [153023]
    payload = json.loads(result.stdout)
    assert payload["deleted"] == ["153023"]
    assert payload["failed"] == [{"id": "150071", "error": "key 150071 is gone"}]


def test_key_delete_warns_before_removing_the_credential_in_use(tmp_path, monkeypatch):
    _key_cloud(tmp_path, monkeypatch, keys=[LIVE_KEY], current=153023)

    result = CliRunner().invoke(main, ["key", "delete", "153023", "--yes"])

    assert result.exit_code == 0, result.output
    assert "logs `oh` out of this host" in result.output


# -- key create ------------------------------------------------------------

CREATED_KEY = {
    "id": 160001,
    "name": "laptop",
    "created_at": "2026-12-28T13:00:00Z",
    "last_used_at": None,
    "not_before": None,
    "expires_at": "2027-12-28T13:00:00Z",
    "org_id": None,
    "token_role": "full_access",
    "key": "oh_secret_value",
}

#: What an org owner holds (a subset of the real list): enough for six levels,
#: not `create_organization`, so `provisioner` is the one they cannot create.
OWNER_PERMISSIONS = [
    "view_org_conversations",
    "edit_org_settings",
    "manage_api_keys",
    "view_billing",
]


def _key_create_cloud(
    tmp_path, monkeypatch, *, response=None, error=None, permissions=OWNER_PERMISSIONS
):
    """A cloud host whose `key create` is a fake; returns the calls it recorded.

    The fake echoes back the expiry and level it was handed, the way the app
    server does; `response=` replaces that to model a server that stored
    something else.
    """
    _write_host(
        tmp_path, monkeypatch, name="cloud", kind="cloud", host="https://cloud.test", api_key="k"
    )
    seen = {"calls": [], "permission_calls": 0}

    class FakeCloud(targets_mod.CloudTarget):
        def my_permissions(self):
            seen["permission_calls"] += 1
            return None if permissions is None else list(permissions)

        def create_api_key(self, name, *, expires_at=None, token_role=None):
            seen["calls"].append({"name": name, "expires_at": expires_at, "token_role": token_role})
            if error is not None:
                raise targets_mod.TargetError(error)
            if response is not None:
                return dict(response)
            payload = dict(CREATED_KEY)
            if expires_at is not None:
                # The server stores naive UTC and hands the instant back; mirror that.
                payload["expires_at"] = (
                    expires_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                )
            if token_role is not None:
                payload["token_role"] = token_role
            return payload

    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: FakeCloud(host))
    return seen


def test_key_create_without_an_expiry_asks_for_none(tmp_path, monkeypatch):
    seen = _key_create_cloud(tmp_path, monkeypatch)

    result = CliRunner().invoke(main, ["key", "create", "laptop"])

    assert result.exit_code == 0, result.output
    assert seen["calls"] == [{"name": "laptop", "expires_at": None, "token_role": None}]
    assert seen["permission_calls"] == 0, "no level asked for, so no permission lookup"
    assert "oh_secret_value" in result.stdout
    assert "expires: 2027-12-28 13:00" in result.output
    assert "access:" not in result.output, "the level was not asked for, so it is not announced"


def test_key_create_expire_counts_from_now(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    seen = _key_create_cloud(tmp_path, monkeypatch)
    before = datetime.now(timezone.utc)

    result = CliRunner().invoke(main, ["key", "create", "laptop", "--expire", "30d"])

    assert result.exit_code == 0, result.output
    expires_at = seen["calls"][0]["expires_at"]
    assert expires_at.tzinfo is not None
    assert abs((expires_at - (before + timedelta(days=30))).total_seconds()) < 120
    assert "(in 30d)" in result.output


def test_key_create_expires_at_takes_an_instant_in_any_offset(tmp_path, monkeypatch):
    from datetime import datetime

    seen = _key_create_cloud(tmp_path, monkeypatch)

    result = CliRunner().invoke(
        main, ["key", "create", "laptop", "--expires-at", "2027-02-01T02:00:00+02:00"]
    )

    assert result.exit_code == 0, result.output
    assert seen["calls"][0]["expires_at"] == datetime(2027, 2, 1, 0, 0, tzinfo=timezone.utc)
    assert "expires: 2027-02-01 00:00" in result.output


def test_key_create_expires_at_reads_a_bare_date_as_utc(tmp_path, monkeypatch):
    from datetime import datetime

    seen = _key_create_cloud(tmp_path, monkeypatch)

    result = CliRunner().invoke(main, ["key", "create", "laptop", "--expires-at", "2027-02-01"])

    assert result.exit_code == 0, result.output
    assert seen["calls"][0]["expires_at"] == datetime(2027, 2, 1, tzinfo=timezone.utc)


def test_key_create_refuses_both_expiry_flags(tmp_path, monkeypatch):
    seen = _key_create_cloud(tmp_path, monkeypatch)

    result = CliRunner().invoke(
        main,
        ["key", "create", "laptop", "--expire", "30d", "--expires-at", "2027-02-01T00:00:00Z"],
    )

    assert result.exit_code == 2
    assert "pass only one of --expire, --expires-at" in result.output
    assert seen["calls"] == []


@pytest.mark.parametrize("bad", ["next-week", "30", "30days", "1.5h", "1y2m", "90s"])
def test_key_create_refuses_a_malformed_duration(tmp_path, monkeypatch, bad):
    seen = _key_create_cloud(tmp_path, monkeypatch)

    result = CliRunner().invoke(main, ["key", "create", "laptop", "--expire", bad])

    assert result.exit_code == 2
    assert "cannot parse --expire" in result.output
    assert seen["calls"] == []


def test_key_create_refuses_a_zero_duration(tmp_path, monkeypatch):
    seen = _key_create_cloud(tmp_path, monkeypatch)

    for unit in ("0d", "0m"):
        result = CliRunner().invoke(main, ["key", "create", "laptop", "--expire", unit])

        assert result.exit_code == 2, result.output
        assert "not in the future" in result.output

    assert seen["calls"] == []


def test_key_create_refuses_a_past_instant(tmp_path, monkeypatch):
    seen = _key_create_cloud(tmp_path, monkeypatch)

    result = CliRunner().invoke(
        main, ["key", "create", "laptop", "--expires-at", "2020-01-01T00:00:00Z"]
    )

    assert result.exit_code == 2
    assert "not in the future" in result.output
    assert seen["calls"] == []


def test_key_create_refuses_an_unparseable_instant(tmp_path, monkeypatch):
    seen = _key_create_cloud(tmp_path, monkeypatch)

    result = CliRunner().invoke(
        main, ["key", "create", "laptop", "--expires-at", "2027-13-01T00:00:00Z"]
    )

    assert result.exit_code == 2
    assert "cannot parse --expires-at" in result.output
    assert seen["calls"] == []


def test_key_create_says_never_when_the_server_stored_no_expiry(tmp_path, monkeypatch):
    _key_create_cloud(tmp_path, monkeypatch, response={**CREATED_KEY, "expires_at": None})

    result = CliRunner().invoke(main, ["key", "create", "laptop"])

    assert result.exit_code == 0, result.output
    assert "expires: never" in result.output


def test_key_create_warns_when_the_server_overrode_the_expiry(tmp_path, monkeypatch):
    """The response is the record: a different expiry must not pass silently."""
    _key_create_cloud(
        tmp_path, monkeypatch, response={**CREATED_KEY, "expires_at": "2027-01-04T13:00:00Z"}
    )

    result = CliRunner().invoke(main, ["key", "create", "laptop", "--expire", "30d"])

    assert result.exit_code == 0, result.output
    assert "2027-01-04 13:00" in result.output
    assert "rather than the requested" in result.output
    assert "(in 30d)" not in result.output, "the duration must not contradict the instant shown"


def test_key_create_warns_when_the_server_dropped_the_expiry(tmp_path, monkeypatch):
    _key_create_cloud(tmp_path, monkeypatch, response={**CREATED_KEY, "expires_at": None})

    result = CliRunner().invoke(
        main, ["key", "create", "laptop", "--expires-at", "2027-02-01T00:00:00Z"]
    )

    assert result.exit_code == 0, result.output
    assert "the server stored no expiry" in result.output


def test_key_create_json_carries_the_server_expiry(tmp_path, monkeypatch):
    seen = _key_create_cloud(tmp_path, monkeypatch)

    result = CliRunner().invoke(main, ["key", "create", "laptop", "--expire", "30d", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["key"] == "oh_secret_value"
    assert payload["expires_at"] == seen["calls"][0]["expires_at"].isoformat().replace(
        "+00:00", "Z"
    )


def test_key_create_json_keeps_an_override_warning_off_stdout(tmp_path, monkeypatch):
    _key_create_cloud(
        tmp_path, monkeypatch, response={**CREATED_KEY, "expires_at": "2027-01-04T13:00:00Z"}
    )

    result = CliRunner().invoke(main, ["key", "create", "laptop", "--expire", "30d", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["expires_at"] == "2027-01-04T13:00:00Z"
    assert "rather than the requested" in result.stderr


def test_key_create_puts_the_expiry_on_the_wire(tmp_path, monkeypatch):
    """Through the real CloudTarget and transport: the body the server receives."""
    import httpx

    _write_host(
        tmp_path, monkeypatch, name="cloud", kind="cloud", host="https://cloud.test", api_key="k"
    )
    seen = []

    def handler(request):
        seen.append(json.loads(request.read() or b"{}"))
        return httpx.Response(200, json=dict(CREATED_KEY))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(
        targets_mod,
        "target_for",
        lambda host, client_=None: targets_mod.CloudTarget(host, client),
    )

    result = CliRunner().invoke(
        main, ["key", "create", "laptop", "--expires-at", "2027-12-28T13:00:00Z"]
    )

    assert result.exit_code == 0, result.output
    assert seen == [{"name": "laptop", "expires_at": "2027-12-28T13:00:00Z"}]


def test_key_create_surfaces_a_server_refusal(tmp_path, monkeypatch):
    detail = (
        "/api/keys returned 422: [{'type': 'value_error', 'loc': ['body', 'expires_at'], "
        "'msg': 'Value error, Expiration date cannot be in the past'}]"
    )
    seen = _key_create_cloud(tmp_path, monkeypatch, error=detail)

    result = CliRunner().invoke(
        main, ["key", "create", "laptop", "--expires-at", "2027-02-01T00:00:00Z"]
    )

    assert result.exit_code == 1
    assert "Expiration date cannot be in the past" in result.output
    assert "422" in result.output
    assert len(seen["calls"]) == 1


def test_key_create_access_is_sent_when_asked(tmp_path, monkeypatch):
    seen = _key_create_cloud(tmp_path, monkeypatch)

    result = CliRunner().invoke(main, ["key", "create", "laptop", "--access", "read_only"])

    assert result.exit_code == 0, result.output
    assert seen["calls"] == [{"name": "laptop", "expires_at": None, "token_role": "read_only"}]
    assert "access: read_only" in result.output


def test_key_create_access_is_case_and_dash_insensitive(tmp_path, monkeypatch):
    seen = _key_create_cloud(tmp_path, monkeypatch)

    result = CliRunner().invoke(main, ["key", "create", "laptop", "--access", "AGENT-RUNNER"])

    assert result.exit_code == 0, result.output
    assert seen["calls"][0]["token_role"] == "agent_runner"


def test_key_create_access_carries_an_expiry_too(tmp_path, monkeypatch):
    from datetime import datetime

    seen = _key_create_cloud(tmp_path, monkeypatch)

    result = CliRunner().invoke(
        main,
        ["key", "create", "laptop", "--access", "org_admin", "--expires-at", "2027-02-01"],
    )

    assert result.exit_code == 0, result.output
    call = seen["calls"][0]
    assert call["token_role"] == "org_admin"
    assert call["expires_at"] == datetime(2027, 2, 1, tzinfo=timezone.utc)


def test_key_create_refuses_an_unknown_access_level(tmp_path, monkeypatch):
    seen = _key_create_cloud(tmp_path, monkeypatch)

    result = CliRunner().invoke(main, ["key", "create", "laptop", "--access", "wizard"])

    assert result.exit_code == 2
    assert "unknown access level 'wizard'" in result.output
    for level in ("read_only", "agent_runner", "automation_builder", "provisioner", "full_access"):
        assert level in result.output
    assert seen["calls"] == []


def test_key_create_refuses_an_empty_access_level(tmp_path, monkeypatch):
    """`--access ""` must not fall through to the server's widest default."""
    seen = _key_create_cloud(tmp_path, monkeypatch)

    result = CliRunner().invoke(main, ["key", "create", "laptop", "--access", ""])

    assert result.exit_code == 2
    assert "--access was empty" in result.output
    assert seen["calls"] == [], "nothing was created"


def test_key_create_refuses_an_org_gated_level_the_account_lacks(tmp_path, monkeypatch):
    """`org_admin` needs `edit_org_settings`, which a plain member does not hold."""
    seen = _key_create_cloud(tmp_path, monkeypatch, permissions=["manage_api_keys"])

    result = CliRunner().invoke(main, ["key", "create", "laptop", "--access", "org_admin"])

    assert result.exit_code == 2
    flat = " ".join(result.output.split())
    assert "--access org_admin is not available to this account" in flat
    assert "needs edit_org_settings" in flat
    assert ("available: read_only, agent_runner, automation_builder, full_access") in flat
    assert seen["calls"] == [], "nothing was created"


def test_key_create_sends_provisioner_without_asking_local_permissions(tmp_path, monkeypatch):
    """`create_organization` is a super role `/users/me` never reports, so the CLI
    cannot judge it: it must send the level and let the server answer, not refuse
    it for every account (the console can show it only because it reads the
    org-scoped `/organizations/{id}/me`)."""
    seen = _key_create_cloud(tmp_path, monkeypatch)

    result = CliRunner().invoke(main, ["key", "create", "laptop", "--access", "provisioner"])

    assert result.exit_code == 0, result.output
    assert seen["permission_calls"] == 0, "no org-role permission set can answer for it"
    assert seen["calls"][0]["token_role"] == "provisioner"


@pytest.mark.parametrize(
    "level", ["read_only", "agent_runner", "automation_builder", "full_access"]
)
def test_key_create_always_offered_levels_skip_the_permission_lookup(tmp_path, monkeypatch, level):
    seen = _key_create_cloud(tmp_path, monkeypatch)

    result = CliRunner().invoke(main, ["key", "create", "laptop", "--access", level])

    assert result.exit_code == 0, result.output
    assert seen["permission_calls"] == 0
    assert seen["calls"][0]["token_role"] == level


def test_key_create_sends_org_auditor_even_without_the_org_permission(tmp_path, monkeypatch):
    """A superadmin gets `view_org_conversations` from the Super Admin dashboard,
    which `/users/me` does not report, so this level must not be gated locally."""
    seen = _key_create_cloud(tmp_path, monkeypatch, permissions=["manage_api_keys"])

    result = CliRunner().invoke(main, ["key", "create", "laptop", "--access", "org_auditor"])

    assert result.exit_code == 0, result.output
    assert seen["calls"][0]["token_role"] == "org_auditor"


def test_key_create_sends_an_org_gated_level_when_permissions_are_unreadable(
    tmp_path,
    monkeypatch,
):
    """Degrade, never guess: unreadable permissions leave the decision to the server."""
    seen = _key_create_cloud(tmp_path, monkeypatch, permissions=None)

    result = CliRunner().invoke(main, ["key", "create", "laptop", "--access", "org_admin"])

    assert result.exit_code == 0, result.output
    assert seen["calls"][0]["token_role"] == "org_admin"


def test_key_create_surfaces_a_role_refusal(tmp_path, monkeypatch):
    """The real refusal is a 403, which the transport maps to an auth rejection."""
    import httpx

    _write_host(
        tmp_path, monkeypatch, name="cloud", kind="cloud", host="https://cloud.test", api_key="k"
    )
    seen = []

    def handler(request):
        if request.url.path == "/api/v1/users/me":
            return httpx.Response(200, json={"permissions": ["edit_org_settings"]})
        seen.append(json.loads(request.read() or b"{}"))
        return httpx.Response(
            403,
            json={"detail": "Your role cannot create a key with access level 'org_admin'"},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(
        targets_mod,
        "target_for",
        lambda host, client_=None: targets_mod.CloudTarget(host, client),
    )

    result = CliRunner().invoke(main, ["key", "create", "laptop", "--access", "org_admin"])

    assert result.exit_code == 4, "a 403 is an auth rejection, as everywhere else"
    flat = " ".join(result.output.split())
    assert "credential rejected" in flat
    assert "Your role cannot create a key with access level 'org_admin'" in flat
    assert seen == [{"name": "laptop", "token_role": "org_admin"}]


def test_key_create_help_lists_the_levels():
    result = CliRunner().invoke(main, ["key", "create", "--help"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    for level in (
        "read_only",
        "agent_runner",
        "automation_builder",
        "org_auditor",
        "org_admin",
        "provisioner",
        "full_access",
    ):
        assert level in flat
    assert "the server's own default (full_access) stands" in flat


def test_api_key_levels_available_covers_only_org_role_gates():
    from oh.models import (
        API_KEY_LEVEL_ORG_ROLE_GATES,
        API_KEY_LEVELS,
        api_key_levels_available,
    )

    # Only `org_admin` is enforced locally; the rest are the server's call
    # (`org_auditor` and `provisioner` can be held through a super role).
    assert API_KEY_LEVEL_ORG_ROLE_GATES == ("org_admin",)
    # Nothing known about the account: every level, so the server decides.
    assert api_key_levels_available(None) == list(API_KEY_LEVELS)
    # A plain member: the three base levels and full_access.
    assert api_key_levels_available([]) == [
        "read_only",
        "agent_runner",
        "automation_builder",
        "full_access",
    ]
    # An org owner (this user's live permission set, cut down to the gates).
    assert api_key_levels_available(OWNER_PERMISSIONS) == [
        "read_only",
        "agent_runner",
        "automation_builder",
        "org_auditor",
        "org_admin",
        "full_access",
    ]
    # `provisioner` never appears, even if the input carries its permission: that
    # gate is a super role `/users/me` does not report, so the CLI must not judge
    # it (see API_KEY_LEVEL_ORG_ROLE_GATES).
    assert "provisioner" not in api_key_levels_available(
        OWNER_PERMISSIONS + ["create_organization"]
    )


def test_key_create_help_states_the_units_and_the_utc_rule():
    result = CliRunner().invoke(main, ["key", "create", "--help"])

    assert result.exit_code == 0, result.output
    assert "--expire" in result.output
    assert "--expires-at" in result.output
    assert "read as UTC" in result.output
    assert "never expires" in result.output
    flat = " ".join(result.output.split())
    assert "h hours, d days, w weeks, m calendar months" in flat
    assert "y calendar years (12 months)" in flat
    assert "90m" not in flat and "minute" not in flat.lower(), "m is months now, not minutes"


def test_parse_expiry_m_is_a_calendar_month():
    from datetime import datetime, timedelta, timezone

    from oh.cli.common import add_months
    from oh.cli.resources import parse_expiry

    # Jan 31 + 1m is Feb 28 (Feb 29 in a leap year): clamped, not 30 days, not Mar 3.
    assert add_months(datetime(2026, 1, 31, 12, tzinfo=timezone.utc), 1) == datetime(
        2026, 2, 28, 12, tzinfo=timezone.utc
    )
    assert add_months(datetime(2028, 1, 31, 12, tzinfo=timezone.utc), 1) == datetime(
        2028, 2, 29, 12, tzinfo=timezone.utc
    )
    # y is exactly twelve months, so a leap day clamps rather than rolling over.
    assert add_months(datetime(2028, 2, 29, 12, tzinfo=timezone.utc), 12) == datetime(
        2029, 2, 28, 12, tzinfo=timezone.utc
    )

    now = datetime.now(timezone.utc)
    assert parse_expiry("1m") > now + timedelta(days=27), "m must mean months, not minutes"
    assert parse_expiry("1y") > now + timedelta(days=360)


def test_parse_expiry_accepts_hours_days_and_weeks():
    from datetime import datetime, timedelta, timezone

    from oh.cli.resources import parse_expiry

    now = datetime.now(timezone.utc)
    for text, delta in (
        ("12h", timedelta(hours=12)),
        ("30d", timedelta(days=30)),
        ("2w", timedelta(weeks=2)),
    ):
        got = parse_expiry(text)
        assert got.tzinfo is not None
        assert abs((got - (now + delta)).total_seconds()) < 120


# -- auth refresh ----------------------------------------------------------

NEW_KEY = {
    "id": 154000,
    "name": "Device Link Access Key (NEWCODE1)",
    "created_at": "2026-12-24T22:28:25Z",
    "expires_at": "2999-12-31T22:28:25Z",
    "not_before": None,
}


def _refresh_harness(
    tmp_path,
    monkeypatch,
    *,
    keys,
    current_ids,
    host_kwargs=None,
    verify_raises=None,
    list_raises=None,
):
    """A cloud host plus fake device flow; returns the FakeCloud state."""
    from oh import config as cfglib
    from oh.cli import auth as auth_cli

    kwargs = {
        "name": "cloud",
        "kind": "cloud",
        "host": "https://cloud.test",
        "api_key": "old-token",
        **({"key_id": 150071} if host_kwargs is None else host_kwargs),
    }
    _write_host(tmp_path, monkeypatch, **kwargs)
    original_id = cfglib.load().get("cloud").id

    seen = {"deleted": [], "probes": 0, "device_calls": 0, "verified": []}

    class FakeCloud(targets_mod.CloudTarget):
        def api_keys(self):
            if list_raises is not None:
                raise list_raises
            return [dict(item) for item in keys if item.get("id") not in seen["deleted"]]

        def current_api_key(self):
            # `current_ids` is consumed one call at a time: the probe before the
            # refresh sees the old token's key, later calls see the new one.
            index = min(seen["probes"], len(current_ids) - 1)
            seen["probes"] += 1
            return {"id": current_ids[index]} if current_ids[index] is not None else None

        def delete_api_key(self, key_id):
            seen["deleted"].append(int(key_id))

    monkeypatch.setattr(targets_mod, "target_for", lambda host, client=None: FakeCloud(host))

    def fake_device_login(base, **kwargs):
        seen["device_calls"] += 1
        return "new-token"

    def fake_verify(host, key=None, **kwargs):
        seen["verified"].append(key)
        if verify_raises is not None:
            raise verify_raises
        return {"kind": "cloud", "user": {"email": "chris@example.com"}, "is_saas": True}

    monkeypatch.setattr(auth_cli.authlib, "device_login", fake_device_login)
    monkeypatch.setattr(auth_cli.authlib, "verify", fake_verify)
    seen["original_id"] = original_id
    return seen


def test_auth_refresh_replaces_the_credential_and_retires_the_expired_key(tmp_path, monkeypatch):
    from oh import config as cfglib

    seen = _refresh_harness(
        tmp_path, monkeypatch, keys=[EXPIRED_KEY, LIVE_KEY], current_ids=[153023]
    )

    result = CliRunner().invoke(main, ["auth", "refresh"])

    assert result.exit_code == 0, result.output
    host = cfglib.load().get("cloud")
    assert host.api_key == "new-token"
    assert host.key_id == 153023
    assert host.connection_revision == 1
    assert host.id == seen["original_id"], "the host keeps its identity"
    assert host.account == "chris@example.com"
    assert seen["deleted"] == [150071], "only the expired key is removed"
    assert "removed expired key 150071" in result.output


def test_auth_refresh_keeps_a_still_valid_old_key(tmp_path, monkeypatch):
    """It may be in use on another machine, so it is reported, not deleted."""
    from oh import config as cfglib

    seen = _refresh_harness(
        tmp_path,
        monkeypatch,
        keys=[LIVE_KEY, NEW_KEY],
        # `key_id` is already known, so the only probe is the post-refresh one
        # with the new token.
        current_ids=[154000],
        host_kwargs={"key_id": 153023},
    )

    result = CliRunner().invoke(main, ["auth", "refresh"])

    assert result.exit_code == 0, result.output
    assert seen["deleted"] == []
    assert cfglib.load().get("cloud").key_id == 154000
    assert "still valid" in result.output
    assert "oh key delete 153023" in result.output


def test_auth_refresh_honours_no_prune(tmp_path, monkeypatch):
    from oh import config as cfglib

    seen = _refresh_harness(
        tmp_path, monkeypatch, keys=[EXPIRED_KEY, LIVE_KEY], current_ids=[153023]
    )

    result = CliRunner().invoke(main, ["auth", "refresh", "--no-prune"])

    assert result.exit_code == 0, result.output
    assert seen["deleted"] == []
    assert cfglib.load().get("cloud").api_key == "new-token"
    assert "--no-prune" in result.output


def test_auth_refresh_finds_the_old_key_when_the_host_predates_key_id(tmp_path, monkeypatch):
    """A host logged in before `key_id` existed asks while the old token works."""
    from oh import config as cfglib

    seen = _refresh_harness(
        tmp_path,
        monkeypatch,
        keys=[EXPIRED_KEY, LIVE_KEY],
        current_ids=[150071, 153023],
        host_kwargs={"key_id": None},
    )

    result = CliRunner().invoke(main, ["auth", "refresh"])

    assert result.exit_code == 0, result.output
    assert seen["probes"] == 2, "one probe with the old token, one with the new"
    assert seen["deleted"] == [150071]
    assert cfglib.load().get("cloud").key_id == 153023


def test_auth_refresh_saves_nothing_when_the_new_token_is_rejected(tmp_path, monkeypatch):
    from oh import auth as authlib
    from oh import config as cfglib

    _refresh_harness(
        tmp_path,
        monkeypatch,
        keys=[EXPIRED_KEY],
        current_ids=[150071],
        verify_raises=authlib.AuthError("cloud key rejected"),
    )

    result = CliRunner().invoke(main, ["auth", "refresh"])

    assert result.exit_code == 4
    assert "rejected" in result.output
    host = cfglib.load().get("cloud")
    assert host.api_key == "old-token", "the working credential is left untouched"
    assert host.connection_revision == 0


def test_auth_refresh_refuses_a_source_backed_host(tmp_path, monkeypatch):
    _write_host(
        tmp_path,
        monkeypatch,
        name="cloud",
        kind="cloud",
        host="https://cloud.test",
        source="env:CLOUD_TOKEN",
    )

    result = CliRunner().invoke(main, ["auth", "refresh", "cloud"])

    assert result.exit_code == 2
    assert "env:CLOUD_TOKEN" in result.output
    assert "nothing to refresh" in result.output


def test_auth_refresh_refuses_a_local_host(tmp_path, monkeypatch):
    _write_host(
        tmp_path,
        monkeypatch,
        name="local",
        kind="local",
        host="http://localhost:8000",
        api_key="session-key",
    )

    result = CliRunner().invoke(main, ["auth", "refresh", "local"])

    assert result.exit_code == 2
    assert "not renewable" in result.output


def test_auth_refresh_names_the_current_host_when_none_is_given(tmp_path, monkeypatch):
    from oh import config as cfglib

    _refresh_harness(tmp_path, monkeypatch, keys=[EXPIRED_KEY, LIVE_KEY], current_ids=[153023])

    result = CliRunner().invoke(main, ["auth", "refresh", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["name"] == "cloud"
    assert payload["auth"] == "device", "no key was supplied, so the device flow ran"
    assert payload["key_id"] == 153023
    assert payload["removed_key"]["id"] == 150071
    assert payload["kept_key"] is None
    assert payload["config"] == str(cfglib.config_path())


def test_auth_refresh_survives_a_key_listing_failure(tmp_path, monkeypatch):
    """Retiring the old key is best effort: the refresh already succeeded."""
    from oh import config as cfglib

    _refresh_harness(
        tmp_path,
        monkeypatch,
        keys=[EXPIRED_KEY, LIVE_KEY],
        current_ids=[153023],
        list_raises=targets_mod.TargetError("cannot list keys (503)"),
    )

    result = CliRunner().invoke(main, ["auth", "refresh"])

    assert result.exit_code == 0, result.output
    assert "Refreshed cloud" in result.output
    assert cfglib.load().get("cloud").api_key == "new-token"
    assert "could not retire key 150071" in result.output


MANUAL_KEY = "ent_0123456789abcdef0123456789abcdef"


def test_auth_refresh_installs_a_supplied_key(tmp_path, monkeypatch):
    """A long-lived key made by hand replaces the device flow entirely."""
    from oh import config as cfglib

    seen = _refresh_harness(
        tmp_path, monkeypatch, keys=[EXPIRED_KEY, LIVE_KEY], current_ids=[153023]
    )

    result = CliRunner().invoke(main, ["auth", "refresh", "--api-key", MANUAL_KEY])

    assert result.exit_code == 0, result.output
    assert seen["device_calls"] == 0, "the device flow must not run"
    assert seen["verified"] == [MANUAL_KEY], "the supplied key is what gets verified"
    host = cfglib.load().get("cloud")
    assert host.api_key == MANUAL_KEY
    assert host.auth_method == "api_key"
    assert host.key_id == 153023, "its id is learned from the host, for the next refresh"
    assert host.connection_revision == 1
    assert host.id == seen["original_id"]
    assert seen["deleted"] == [150071], "the retire rule is unchanged"
    assert "replaced with the supplied API key" in result.output
    assert "removed expired key 150071" in result.output


def test_auth_refresh_reads_the_supplied_key_from_stdin(tmp_path, monkeypatch):
    from oh import config as cfglib

    _refresh_harness(tmp_path, monkeypatch, keys=[EXPIRED_KEY, LIVE_KEY], current_ids=[153023])

    result = CliRunner().invoke(
        main, ["auth", "refresh", "--api-key-stdin"], input=MANUAL_KEY + "\n"
    )

    assert result.exit_code == 0, result.output
    assert cfglib.load().get("cloud").api_key == MANUAL_KEY, "the newline is stripped"


def test_auth_refresh_stdin_refuses_a_second_line(tmp_path, monkeypatch):
    """`--api-key-stdin` promises one line, so two must not be merged or ignored."""
    from oh import config as cfglib

    seen = _refresh_harness(tmp_path, monkeypatch, keys=[EXPIRED_KEY], current_ids=[150071])

    result = CliRunner().invoke(
        main, ["auth", "refresh", "--api-key-stdin"], input="first-key\nsecond-key\n"
    )

    assert result.exit_code == 2
    assert "reads exactly one line" in result.output
    assert "first-key" not in result.output and "second-key" not in result.output
    assert seen["verified"] == [], "nothing is verified"
    assert seen["device_calls"] == 0
    assert cfglib.load().get("cloud").api_key == "old-token", "nothing is written"


def test_auth_refresh_refuses_both_key_flags(tmp_path, monkeypatch):
    from oh import config as cfglib

    seen = _refresh_harness(tmp_path, monkeypatch, keys=[EXPIRED_KEY], current_ids=[150071])

    result = CliRunner().invoke(
        main, ["auth", "refresh", "--api-key", MANUAL_KEY, "--api-key-stdin"], input="other\n"
    )

    assert result.exit_code == 2
    assert "only one of --api-key, --api-key-stdin" in result.output
    assert seen["verified"] == [] and seen["device_calls"] == 0
    assert cfglib.load().get("cloud").api_key == "old-token"


@pytest.mark.parametrize(
    ("argv", "stdin"),
    [
        (["--api-key", ""], None),
        (["--api-key", "  "], None),
        (["--api-key-stdin"], ""),
        (["--api-key-stdin"], " \n"),
    ],
)
def test_auth_refresh_refuses_an_empty_key(tmp_path, monkeypatch, argv, stdin):
    from oh import config as cfglib

    seen = _refresh_harness(tmp_path, monkeypatch, keys=[EXPIRED_KEY], current_ids=[150071])

    result = CliRunner().invoke(main, ["auth", "refresh", *argv], input=stdin)

    assert result.exit_code == 2
    assert "was empty" in result.output
    assert seen["verified"] == []
    assert cfglib.load().get("cloud").api_key == "old-token"


def test_auth_refresh_leaves_the_config_alone_when_the_key_is_rejected(tmp_path, monkeypatch):
    from oh import auth as authlib
    from oh import config as cfglib

    seen = _refresh_harness(
        tmp_path,
        monkeypatch,
        keys=[EXPIRED_KEY],
        current_ids=[150071],
        verify_raises=authlib.AuthError("cloud key rejected by https://cloud.test"),
    )

    result = CliRunner().invoke(main, ["auth", "refresh", "--api-key", MANUAL_KEY])

    assert result.exit_code == 4
    assert "rejected" in result.output, "the server's reason is surfaced"
    host = cfglib.load().get("cloud")
    assert host.api_key == "old-token"
    assert host.key_id == 150071
    assert host.connection_revision == 0
    assert seen["deleted"] == []


def test_auth_refresh_json_reports_a_supplied_key_install(tmp_path, monkeypatch):
    from oh import config as cfglib

    _refresh_harness(tmp_path, monkeypatch, keys=[EXPIRED_KEY, LIVE_KEY], current_ids=[153023])

    result = CliRunner().invoke(
        main, ["auth", "refresh", "--json", "--api-key-stdin"], input=MANUAL_KEY + "\n"
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["name"] == "cloud"
    assert payload["host"] == "https://cloud.test"
    assert payload["auth"] == "api_key", "how the credential was replaced"
    assert payload["key_id"] == 153023
    assert payload["connection_revision"] == 1
    assert payload["removed_key"]["id"] == 150071
    assert payload["kept_key"] is None
    assert payload["config"] == str(cfglib.config_path())


def test_auth_refresh_never_prints_a_supplied_key(tmp_path, monkeypatch):
    """A key on the command line is still a credential: no surface echoes it."""
    from oh import auth as authlib
    from oh import config as cfglib

    secret = "ent-hyg1ene-0123456789abcdef0123456789"
    _refresh_harness(tmp_path, monkeypatch, keys=[EXPIRED_KEY, LIVE_KEY], current_ids=[153023])

    installed = CliRunner().invoke(
        main, ["auth", "refresh", "--api-key-stdin"], input=secret + "\n"
    )

    assert installed.exit_code == 0, installed.output
    assert installed.exception is None
    assert secret not in installed.stdout and secret not in installed.stderr
    path = cfglib.config_path()
    assert oct(path.stat().st_mode & 0o777) == "0o600", "the config holding it stays private"

    # A rejected key changes nothing, so it reaches neither the output nor disk.
    _refresh_harness(
        tmp_path,
        monkeypatch,
        keys=[EXPIRED_KEY],
        current_ids=[150071],
        verify_raises=authlib.AuthError("cloud key rejected by https://cloud.test"),
    )
    rejected = CliRunner().invoke(main, ["auth", "refresh", "--api-key-stdin"], input=secret + "\n")

    assert rejected.exit_code == 4
    assert secret not in rejected.stdout and secret not in rejected.stderr
    assert secret not in path.read_text()


def test_auth_refresh_help_prefers_the_stdin_flag():
    result = CliRunner().invoke(main, ["auth", "refresh", "--help"])

    assert result.exit_code == 0
    flat = " ".join(result.output.split())
    assert "--api-key-stdin" in flat
    assert "prefer --api-key-stdin" in flat, "--api-key lands in shell history and the process list"


def test_auth_login_suggests_refresh_for_an_existing_host(tmp_path, monkeypatch):
    """The collision error must name the new verb, not just say "no"."""
    import httpx

    from oh.cli import auth as auth_cli

    _write_host(tmp_path, monkeypatch, name="cloud", kind="cloud", host="https://app.all-hands.dev")

    def handler(request):
        if request.url.path == "/api/v1/users/me":
            return httpx.Response(401, json={"detail": "unauthenticated"})
        return httpx.Response(404, json={"detail": "Not Found"})

    monkeypatch.setattr(
        auth_cli,
        "http_client",
        lambda timeout=15.0: httpx.Client(transport=httpx.MockTransport(handler)),
    )

    result = CliRunner().invoke(
        main, ["auth", "login", "--host", "https://app.all-hands.dev", "--api-key", "k"]
    )

    assert result.exit_code == 2
    assert "oh auth refresh cloud" in result.output


def test_auth_login_accepts_the_bare_agent_server_explicitly(tmp_path, monkeypatch):
    """Dropping 18000 from auto-detection must not drop support for it."""
    import httpx

    from oh import auth as authlib
    from oh import config as cfglib
    from oh.cli import auth as auth_cli

    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))

    def handler(request):
        if request.url.path == "/api/settings":
            return httpx.Response(200, json={})
        if request.url.path == "/server_info":
            return httpx.Response(200, json={"version": "1.0", "title": "OpenHands Agent Server"})
        return httpx.Response(404, json={"detail": "Not Found"})

    monkeypatch.setattr(
        auth_cli,
        "http_client",
        lambda timeout=15.0: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    real_verify = authlib.verify
    monkeypatch.setattr(
        authlib,
        "verify",
        lambda host, key=None: real_verify(
            host, key, client=httpx.Client(transport=httpx.MockTransport(handler))
        ),
    )

    result = CliRunner().invoke(
        main, ["auth", "login", "--host", "http://localhost:18000", "--api-key", "k"]
    )

    assert result.exit_code == 0, result.output
    assert cfglib.load().get("local").host == "http://localhost:18000"


def _login_harness(monkeypatch, tmp_path):
    """An agent server that answers the probe, recording every key it verifies."""
    import httpx

    from oh import auth as authlib
    from oh.cli import auth as auth_cli

    monkeypatch.setenv("OH_CONFIG_DIR", str(tmp_path / "oh"))
    seen = {"verified": []}

    def handler(request):
        if request.url.path == "/api/settings":
            return httpx.Response(200, json={})
        if request.url.path == "/server_info":
            return httpx.Response(200, json={"version": "1.0", "title": "OpenHands Agent Server"})
        return httpx.Response(404, json={"detail": "Not Found"})

    monkeypatch.setattr(
        auth_cli,
        "http_client",
        lambda timeout=15.0: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    real_verify = authlib.verify

    def verify(host, key=None):
        seen["verified"].append(key)
        return real_verify(host, key, client=httpx.Client(transport=httpx.MockTransport(handler)))

    monkeypatch.setattr(authlib, "verify", verify)
    return seen


def test_auth_login_reads_the_supplied_key_from_stdin(tmp_path, monkeypatch):
    """`echo $AGENT_SERVER_API_KEY | oh auth login --api-key-stdin`, as the README shows."""
    from oh import config as cfglib

    seen = _login_harness(monkeypatch, tmp_path)

    result = CliRunner().invoke(
        main,
        ["auth", "login", "--host", "http://localhost:18000", "--api-key-stdin"],
        input="sk-from-stdin\n",
    )

    assert result.exit_code == 0, result.output
    assert seen["verified"] == ["sk-from-stdin"], "the newline is stripped"
    assert cfglib.load().get("local").api_key == "sk-from-stdin"


def test_auth_login_stdin_refuses_a_second_line(tmp_path, monkeypatch):
    """`--api-key-stdin` promises one line, so two must not be merged or ignored."""
    from oh import config as cfglib

    seen = _login_harness(monkeypatch, tmp_path)

    result = CliRunner().invoke(
        main,
        ["auth", "login", "--host", "http://localhost:18000", "--api-key-stdin"],
        input="first-key\nsecond-key\n",
    )

    assert result.exit_code == 2
    assert "reads exactly one line" in result.output
    assert "first-key" not in result.output and "second-key" not in result.output
    assert seen["verified"] == [], "nothing is verified"
    assert cfglib.load().hosts == {}, "nothing is written"


def test_auth_login_refuses_both_key_flags(tmp_path, monkeypatch):
    seen = _login_harness(monkeypatch, tmp_path)

    result = CliRunner().invoke(
        main,
        [
            "auth",
            "login",
            "--host",
            "http://localhost:18000",
            "--api-key",
            "k",
            "--api-key-stdin",
        ],
        input="other\n",
    )

    assert result.exit_code == 2
    assert "only one of --api-key, --api-key-stdin" in result.output
    assert seen["verified"] == []


@pytest.mark.parametrize(
    ("argv", "stdin"),
    [
        (["--api-key", ""], None),
        (["--api-key", "  "], None),
        (["--api-key-stdin"], ""),
        (["--api-key-stdin"], " \n"),
    ],
)
def test_auth_login_refuses_an_empty_key(tmp_path, monkeypatch, argv, stdin):
    """An empty key must not fall through to key discovery and log in anyway."""
    from oh import config as cfglib

    seen = _login_harness(monkeypatch, tmp_path)

    result = CliRunner().invoke(
        main, ["auth", "login", "--host", "http://localhost:18000", *argv], input=stdin
    )

    assert result.exit_code == 2
    assert "was empty" in result.output
    assert seen["verified"] == []
    assert cfglib.load().hosts == {}


# -- parent/child tree -----------------------------------------------------


def _tree_target(monkeypatch, items):
    """A target that serves `items` in order and applies the real filters."""

    class FakeTarget(_FakeTargetBase):
        HAS_REPOS = False
        SERVER_FILTERS = frozenset()

        def find(self, filters=None, limit=30):
            filters = filters or targets_mod.Filters()
            return [item for item in items if self._matches(item, filters)][:limit]

        def count(self, filters=None):
            return len(items)

        def resolve_id(self, value, max_scan=500):
            return value

        def get(self, conversation_id):
            return next(item for item in items if item.id == conversation_id)

    target = FakeTarget()
    _fake_target(monkeypatch, target)
    return target


def _tree_items():
    return [
        Conversation(id="aaaaaaaa-1", title="newest", updated_at="2026-12-24T00:00:00Z"),
        Conversation(id="bbbbbbbb-2", title="parent", updated_at="2026-12-23T00:00:00Z"),
        Conversation(
            id="cccccccc-3",
            title="child one",
            parent_id="bbbbbbbb-2",
            updated_at="2026-12-19T00:00:00Z",
        ),
        Conversation(
            id="dddddddd-4",
            title="child two",
            parent_id="bbbbbbbb-2",
            updated_at="2026-12-18T00:00:00Z",
        ),
        Conversation(
            id="eeeeeeee-5",
            title="orphan",
            parent_id="ffffffff-9",
            updated_at="2026-12-17T00:00:00Z",
        ),
    ]


def test_conv_list_tree_nests_children_and_counts_them(monkeypatch):
    _tree_target(monkeypatch, _tree_items())

    result = CliRunner().invoke(main, ["conv", "list", "--tree", "--wide"])

    assert result.exit_code == 0, result.output
    lines = [line for line in result.output.splitlines() if line.strip()]
    # Header, then newest / parent / its two children / the orphan; then the count.
    assert [line.split()[0] for line in lines[1:6]] == [
        "aaaaaaaa",
        "bbbbbbbb",
        "├─",
        "└─",
        "eeeeeeee",
    ]
    assert lines[6] == "5 conversations"
    # An orphan prints at the top level, so the marker says why it is not nested.
    assert "↑ orphan" in lines[5]
    assert "↑ = a sub-conversation whose parent is not in this list" in result.output
    assert "(2 children)" in result.output
    assert "cccccccc" in lines[3] and "child one" in lines[3]
    assert "dddddddd" in lines[4]


def test_conv_list_flat_by_default_keeps_the_old_order(monkeypatch):
    _tree_target(monkeypatch, _tree_items())

    result = CliRunner().invoke(main, ["conv", "list", "--wide"])

    assert result.exit_code == 0, result.output
    assert "├─" not in result.output
    assert "(2 children)" not in result.output
    ids = [line.split()[0] for line in result.output.splitlines()[1:6] if line.strip()]
    assert ids == ["aaaaaaaa", "bbbbbbbb", "cccccccc", "dddddddd", "eeeeeeee"]


def test_conv_list_tree_and_flat_report_the_same_total(monkeypatch):
    """One population: `--tree` no longer needs a count the search cannot match."""

    _tree_target(monkeypatch, _tree_items())

    flat = CliRunner().invoke(main, ["conv", "list", "--json"])
    tree = CliRunner().invoke(main, ["conv", "list", "--tree", "--json"])

    assert flat.exit_code == 0, flat.output
    assert tree.exit_code == 0, tree.output
    assert json.loads(flat.stdout)["total"] == 5
    assert json.loads(tree.stdout)["total"] == 5


def test_conv_list_tree_json_stays_flat_with_the_links(monkeypatch):
    _tree_target(monkeypatch, _tree_items())

    result = CliRunner().invoke(main, ["conv", "list", "--tree", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert [item["id"] for item in payload["conversations"]] == [
        "aaaaaaaa-1",
        "bbbbbbbb-2",
        "cccccccc-3",
        "dddddddd-4",
        "eeeeeeee-5",
    ]
    child = payload["conversations"][2]
    assert child["parent_conversation_id"] == "bbbbbbbb-2"


def test_conv_list_parent_shows_only_that_conversations_children(monkeypatch):
    _tree_target(monkeypatch, _tree_items())

    result = CliRunner().invoke(main, ["conv", "list", "--parent", "bbbbbbbb-2", "--wide"])

    assert result.exit_code == 0, result.output
    ids = [line.split()[0] for line in result.output.splitlines()[1:3] if line.strip()]
    assert ids == ["cccccccc", "dddddddd"]


def test_conv_list_roots_hides_every_child(monkeypatch):
    _tree_target(monkeypatch, _tree_items())

    result = CliRunner().invoke(main, ["conv", "list", "--roots", "--wide"])

    assert result.exit_code == 0, result.output
    ids = [line.split()[0] for line in result.output.splitlines()[1:3] if line.strip()]
    # `--roots` keeps rows whose parent field is empty, which stays true no
    # matter what the window loaded. `eeeeeeee` names a parent, so it is a child
    # here even though `--tree` would render it at the top level as an orphan.
    assert ids == ["aaaaaaaa", "bbbbbbbb"]


def test_conv_list_refuses_roots_with_parent(monkeypatch):
    _tree_target(monkeypatch, _tree_items())

    result = CliRunner().invoke(main, ["conv", "list", "--roots", "--parent", "bbbbbbbb-2"])

    assert result.exit_code == 2
    assert "pick one" in result.output


def test_conv_list_tree_says_when_children_fell_outside_the_window(monkeypatch):
    """A parent's count is window-scoped, so say so instead of letting it mislead.

    The local plane reports every child id on the row, so the shortfall is exact.
    """
    items = _tree_items()
    items[1].child_ids = ["cccccccc-3", "dddddddd-4"]  # the parent knows both
    _tree_target(monkeypatch, items)

    result = CliRunner().invoke(main, ["conv", "list", "--tree", "--limit", "3"])

    assert result.exit_code == 0, result.output
    assert "(1 child)" in result.output
    assert (
        "showing 3 of 5 — raise --limit to 5 · 1 sub-conversation outside this list"
        in result.output
    )


def test_conv_list_tree_stays_quiet_when_it_cannot_know(monkeypatch):
    """A cloud search row carries no child ids, so there is nothing to compare."""
    _tree_target(monkeypatch, _tree_items())  # child_ids left empty, like cloud

    result = CliRunner().invoke(main, ["conv", "list", "--tree", "--limit", "3"])

    assert result.exit_code == 0, result.output
    assert "outside this list" not in result.output


def test_conv_list_flat_stays_quiet_when_every_child_is_in_the_window(monkeypatch):
    """Flat mode never nests, so presence is decided by the result set, not counts."""
    items = _tree_items()
    items[1].child_ids = ["cccccccc-3", "dddddddd-4"]  # both are listed too
    _tree_target(monkeypatch, items)

    flat = CliRunner().invoke(main, ["conv", "list", "--wide"])
    tree = CliRunner().invoke(main, ["conv", "list", "--wide", "--tree"])

    assert flat.exit_code == 0, flat.output
    assert tree.exit_code == 0, tree.output
    assert "cccccccc" in flat.output and "dddddddd" in flat.output
    assert "outside this list" not in flat.output
    assert "outside this list" not in tree.output


def test_conv_list_flat_says_when_a_child_is_missing_from_the_result(monkeypatch):
    """A `--limit` that cuts a child must still be reported, singular or plural."""
    items = _tree_items()
    items[1].child_ids = ["cccccccc-3", "dddddddd-4"]
    _tree_target(monkeypatch, items)

    one = CliRunner().invoke(main, ["conv", "list", "--limit", "3"])
    one_tree = CliRunner().invoke(main, ["conv", "list", "--limit", "3", "--tree"])
    both = CliRunner().invoke(main, ["conv", "list", "--limit", "2"])
    both_tree = CliRunner().invoke(main, ["conv", "list", "--limit", "2", "--tree"])

    assert one.exit_code == 0, one.output
    assert (
        "showing 3 of 5 — raise --limit to 5 · 1 sub-conversation outside this list"
        in one.output
    )
    # Flat and `--tree` count the same window, so they cannot disagree.
    assert one_tree.output.count("outside this list") == 1
    assert "· 1 sub-conversation outside this list" in one_tree.output
    assert both.exit_code == 0, both.output
    assert "· 2 sub-conversations outside this list" in both.output
    assert "· 2 sub-conversations outside this list" in both_tree.output


def test_conv_list_flat_counts_a_child_present_even_when_it_is_not_nested(monkeypatch):
    """A child with a broken parent link still shows up, so it is not missing."""
    items = _tree_items()
    items[1].child_ids = ["cccccccc-3"]
    items[2].parent_id = None  # renders as an orphan; `--tree` cannot nest it
    _tree_target(monkeypatch, items)

    flat = CliRunner().invoke(main, ["conv", "list", "--wide"])
    tree = CliRunner().invoke(main, ["conv", "list", "--wide", "--tree"])

    assert "outside this list" not in flat.output
    assert "outside this list" not in tree.output


def test_conv_list_roots_does_not_claim_children_are_outside(monkeypatch):
    """`--roots` excludes children by design, so none of them are missing."""
    items = _tree_items()
    items[1].child_ids = ["cccccccc-3", "dddddddd-4"]
    _tree_target(monkeypatch, items)

    result = CliRunner().invoke(main, ["conv", "list", "--roots", "--wide"])

    assert result.exit_code == 0, result.output
    assert "outside this list" not in result.output


def test_conv_list_parent_does_not_claim_children_are_outside(monkeypatch):
    """`--parent` asks for one parent's children; a grandchild is not missing."""
    items = _tree_items()
    items[2].child_ids = ["99999999-9"]  # a grandchild this window never held
    _tree_target(monkeypatch, items)

    result = CliRunner().invoke(main, ["conv", "list", "--parent", "bbbbbbbb-2", "--wide"])

    assert result.exit_code == 0, result.output
    assert "outside this list" not in result.output


def test_conv_list_tree_ids_print_in_tree_order(monkeypatch):
    _tree_target(monkeypatch, _tree_items())

    result = CliRunner().invoke(main, ["conv", "list", "--tree", "--ids"])

    assert result.exit_code == 0, result.output
    assert result.stdout.split() == [
        "aaaaaaaa-1",
        "bbbbbbbb-2",
        "cccccccc-3",
        "dddddddd-4",
        "eeeeeeee-5",
    ]


def test_conv_show_prints_the_parent_and_children(monkeypatch):
    items = [
        Conversation(id="bbbbbbbb-2", title="parent", child_ids=["cccccccc-3"]),
    ]
    _tree_target(monkeypatch, items)

    result = CliRunner().invoke(main, ["conv", "show", "bbbbbbbb-2"])

    assert result.exit_code == 0, result.output
    assert "- parent: -" in result.output
    assert "- children: cccccccc-3" in result.output


def test_conv_show_prints_the_parent_of_a_child(monkeypatch):
    items = [Conversation(id="cccccccc-3", title="child", parent_id="bbbbbbbb-2")]
    _tree_target(monkeypatch, items)

    result = CliRunner().invoke(main, ["conv", "show", "cccccccc-3"])

    assert result.exit_code == 0, result.output
    assert "- parent: bbbbbbbb-2" in result.output
    assert "- children: -" in result.output


# -- oh usage ----------------------------------------------------------------


def _usage_record(
    cid,
    *,
    model="openhands/deepseek-v4.1-flash",
    tags=None,
    buckets=None,
    prompt=1000,
    completion=100,
    cache_read=0,
    cost=0.0,
    updated_at=None,
):
    """A conversation whose record carries usage: buckets for local, metrics for cloud."""
    raw = {"id": cid}
    if buckets is None:
        metrics = {
            "accumulated_token_usage": {
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "cache_read_tokens": cache_read,
            }
        }
        if cost:
            metrics["accumulated_cost"] = cost
            metrics["cost_by_currency"] = {"USD": cost}
        raw["metrics"] = metrics
    else:
        raw["stats"] = {"usage_to_metrics": buckets}
    return Conversation(
        id=cid,
        title=f"title {cid[:4]}",
        model=model,
        tags=tags or {},
        raw=raw,
        # `oh usage` defaults to the last seven days, so a record dated "now" is
        # inside the window whatever day the suite runs; a test that wants a
        # particular day passes one (and `--since all` if it predates the window).
        updated_at=updated_at or datetime.now(timezone.utc).isoformat(),
    )


def _usage_bucket(model, prompt, completion, cache_read=0, cost=0.0):
    snapshot = {
        "model_name": model,
        "accumulated_token_usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "cache_read_tokens": cache_read,
        },
    }
    if cost:
        snapshot["accumulated_cost"] = cost
        snapshot["cost_by_currency"] = {"USD": cost}
    return snapshot


def _usage_target(
    monkeypatch, records, *, total=None, kind="local", stats=None, deleted=None, rows=None
):
    """Point `oh usage` at a fixed window, recording the filters it asked for.

    `stats` maps a conversation id to the state events its walk should see, so a
    `--by day` test can give one conversation a series and another none.
    `deleted` are the conversations only the deleted-inclusive route returns, and
    `rows` is the size that route reports for the whole list (default: all it
    returned); a plane given neither answers `HAS_DELETED = False`.
    """
    seen = {}
    events_by_conversation = stats or {}

    class FakeTarget(_FakeTargetBase):
        SERVER_FILTERS = frozenset({"since", "until"}) if kind == "cloud" else frozenset()
        HAS_DELETED = deleted is not None

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=100):
            seen["filters"] = filters
            # `Target.find` filters client-side; a fake that skipped `_matches`
            # would make every partition look the same.
            matched = [item for item in records if self._matches(item, filters)]
            return matched[:limit]

        def find_with_deleted(self, filters, limit=100):
            seen["filters"] = filters
            matched = [
                item for item in list(deleted or []) + records if self._matches(item, filters)
            ]
            return matched[:limit], rows if rows is not None else len(matched)

        def count(self, filters):
            seen.setdefault("counts", []).append(filters)
            return len(records) if total is None else total

        def count_events(self, conversation_id, kind=None, body=None):
            return len(events_by_conversation.get(conversation_id, []))

        def events_page(
            self,
            conversation_id,
            *,
            limit=100,
            kind=None,
            source=None,
            sort_order=None,
            page_id=None,
        ):
            # Answer the way both planes do: ascending unless asked otherwise, so
            # a walk that does not name an order gets the *oldest* page first. The
            # cursor is a plain offset here; the real one is opaque and
            # order-agnostic, which is why `stats_events` may ask for either.
            seen.setdefault("orders", []).append(sort_order)
            events = [
                event
                for event in events_by_conversation.get(conversation_id, [])
                if kind is None or event.get("kind") == kind
            ]
            events.sort(
                key=lambda event: event["timestamp"], reverse=sort_order == "TIMESTAMP_DESC"
            )
            start = int(page_id or 0)
            page = events[start : start + limit]
            nxt = str(start + limit) if start + limit < len(events) else None
            return page, nxt

    fake = FakeTarget()
    fake.host.kind = kind
    _fake_target(monkeypatch, fake, kind=kind)
    return seen


def _assert_notes_start_after_a_blank_line(output: str, notes: list[str]) -> None:
    """The notes under a table are one block, and a blank line separates it.

    A note that abuts the table reads as one more row, which is the bug this
    guards; the block itself is contiguous, so one blank line covers it.
    """
    lines = output.splitlines()
    starts = [next(i for i, line in enumerate(lines) if note in line) for note in notes]
    first = min(starts)
    assert first > 0 and not lines[first - 1].strip(), f"a note abuts the table:\n{output}"
    assert starts == list(range(first, first + len(starts))), output


def test_conv_usage_by_day_note_is_under_a_blank_line(monkeypatch):
    """The whole-conversation note sits below the day rows, not beside them."""
    record = _usage_record("b" * 32, prompt=500, updated_at="2026-12-24T23:17:58Z")

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_conversation(self, value):
            return record

        def stats_events(self, conversation_id, max_events=None):
            return [], 0, False

    _fake_target(monkeypatch, FakeTarget(), kind="local")

    result = CliRunner().invoke(main, ["conv", "usage", "b" * 32, "--by", "day"])

    assert result.exit_code == 0, result.output
    _assert_notes_start_after_a_blank_line(
        result.output, ["the whole conversation is placed on its updated_at day"]
    )


def test_conv_usage_top_note_is_under_a_blank_line(monkeypatch):
    record = _usage_record(
        "c" * 32,
        buckets={
            "default": _usage_bucket("m", 1_000, 100),
            "condenser": _usage_bucket("m", 20_000, 0),
        },
    )

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_conversation(self, value):
            return record

    _fake_target(monkeypatch, FakeTarget(), kind="local")

    result = CliRunner().invoke(main, ["conv", "usage", "c" * 32, "--by", "bucket", "--top", "1"])

    assert result.exit_code == 0, result.output
    _assert_notes_start_after_a_blank_line(result.output, ["raise --top"])


def test_conv_usage_help_names_the_day_rows_as_local():
    result = CliRunner().invoke(main, ["conv", "usage", "--help"])
    flat = " ".join(result.output.split())

    assert result.exit_code == 0, result.output
    assert "local calendar day" in flat


def test_usage_by_day_notes_are_a_block_under_a_blank_line(monkeypatch):
    records = [
        _usage_record(ch * 32, buckets={"default": _usage_bucket("m", 2_000, 160)})
        for ch in ("a", "b", "c")
    ]
    # Inside the default window, so the table is not clipped away: this test is
    # about where the notes sit, and 80 events each is enough to spend a
    # 100-event budget.
    series = [
        (when, 25 * (index + 1), 2 * (index + 1), None)
        for index, when in enumerate(_stamps(80, start=_recent(1), step=timedelta(minutes=10)))
    ]
    stats = {record.id: _day_events(*series) for record in records}
    _usage_target(monkeypatch, records, total=3, stats=stats)

    result = CliRunner().invoke(main, ["usage", "--by", "day", "--scan-events", "100"])

    assert result.exit_code == 0, result.output
    _assert_notes_start_after_a_blank_line(
        result.output,
        [
            "showing 100 of 240 state events",
            "not read at all",
            "the window defaults to 7d",
        ],
    )


def test_usage_help_states_the_scan_budget():
    """The 100 is the page size, not the floor; the budget says what it costs."""
    result = CliRunner().invoke(main, ["usage", "--help"])
    flat = " ".join(result.output.split())

    assert result.exit_code == 0, result.output
    assert "100 per request" in flat
    assert "stops at this budget" in flat
    assert "baseline row" in flat
    assert "[default: 5000; x>=100]" in flat


def test_usage_help_states_the_local_clock_and_the_seven_day_default():
    result = CliRunner().invoke(main, ["usage", "--help"])
    flat = " ".join(result.output.split())

    assert result.exit_code == 0, result.output
    # Both window options say the days are the reader's own wall clock, and the
    # defaulted window is stated here, not only in the hint under the output.
    assert flat.count("local wall-clock") == 2
    assert "Defaults to 7d" in flat


def test_usage_json_reports_tokens_money_and_what_is_unpriced(monkeypatch):
    records = [
        _usage_record("a" * 32, prompt=1000, completion=100, cost=0.5),
        _usage_record("b" * 32, prompt=400, completion=40),
    ]
    _usage_target(monkeypatch, records, total=2)

    # `--since all` keeps the window unbounded, so `/count` still describes it.
    result = CliRunner().invoke(main, ["usage", "--since", "all", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["kind"] == "local"
    assert payload["scanned"] == 2
    assert payload["total"] == 2
    assert payload["truncated"] is False
    assert payload["usage"]["tokens"]["total"] == 1540
    assert payload["usage"]["cost"] == {"amount": 0.5, "currency": "USD"}
    assert payload["unpriced"] == {"conversations": 1, "tokens": 440}
    assert payload["without_usage"] == 0


def test_usage_json_prints_null_cost_rather_than_zero(monkeypatch):
    _usage_target(monkeypatch, [_usage_record("a" * 32, prompt=900)], total=1)

    result = CliRunner().invoke(main, ["usage", "--json"])

    payload = json.loads(result.output)
    assert payload["usage"]["cost"] is None
    assert "$" not in result.output


def test_usage_summary_names_the_plane_the_count_and_the_unpriced_part(monkeypatch):
    records = [
        _usage_record("a" * 32, prompt=1000, cost=0.5),
        _usage_record("b" * 32, prompt=400),
    ]
    _usage_target(monkeypatch, records, total=2)

    result = CliRunner().invoke(main, ["usage"])

    assert result.exit_code == 0, result.output
    assert "agent-server · 2 conversations" in result.output
    assert "$0.5000 USD (1 of 2 priced; 1 report no price)" in result.output
    assert "500 tok across 1 conversation" in result.output


def test_usage_by_model_uses_each_bucket_model(monkeypatch):
    records = [
        _usage_record(
            "a" * 32,
            buckets={
                "default": _usage_bucket("openhands/deepseek-v4.1-flash", 1_000_000, 10_000),
                "condenser": _usage_bucket("openhands/glm-5.2", 20_000, 0),
            },
        )
    ]
    _usage_target(monkeypatch, records, total=1)

    result = CliRunner().invoke(main, ["usage", "--by", "model"])

    assert result.exit_code == 0, result.output
    assert "MODEL" in result.output
    assert "openhands/deepseek-v4.1-flash" in result.output
    assert "openhands/glm-5.2" in result.output


def test_usage_by_model_shows_money_when_the_conversation_has_one_model(monkeypatch):
    """One model across the record's buckets: the whole cost is that model's."""
    records = [
        _usage_record(
            "a" * 32,
            buckets={
                "default": _usage_bucket("openhands/deepseek-v4.1-flash", 1_000_000, 10_000),
                "condenser": _usage_bucket("openhands/deepseek-v4.1-flash", 20_000, 0, cost=0.25),
            },
        )
    ]
    _usage_target(monkeypatch, records, total=1)

    result = CliRunner().invoke(main, ["usage", "--by", "model"])

    assert result.exit_code == 0, result.output
    assert "$0.2500 USD" in result.output
    assert "*" not in result.output.split("MODEL", 1)[1]
    assert "ran more than one" not in result.output


def test_usage_by_model_splits_money_across_the_buckets_that_reported_it(monkeypatch):
    """`ffb941ec`'s shape: the agent's session priced, the profile's not."""
    records = [
        _usage_record(
            "a" * 32,
            buckets={
                "default": _usage_bucket(
                    "openhands/deepseek-v4-flash", 181_000, 1_200, cost=0.0268
                ),
                "profile:glm-5.2:abc": _usage_bucket("openhands/glm-5.2", 1_400_000, 9_000),
            },
        )
    ]
    _usage_target(monkeypatch, records, total=1)

    result = CliRunner().invoke(main, ["usage", "--by", "model"])

    assert result.exit_code == 0, result.output
    lines = {
        line.split()[0]: line
        for line in result.output.splitlines()
        if line.startswith("openhands/")
    }
    assert "$0.0268 USD" in lines["openhands/deepseek-v4-flash"]
    # The session that reported no price shows no money, and no invented zero.
    assert lines["openhands/glm-5.2"].rstrip().endswith("-")
    assert "0.0000" not in result.output


def test_usage_by_model_right_aligns_its_numeric_columns(monkeypatch, right_aligned):
    """Tokens, cache, cost and share line up on their last digit; the model does not."""
    records = [
        _usage_record(
            "a" * 32,
            buckets={
                "default": _usage_bucket("openhands/deepseek-v4.1-flash", 1_000_000, 10_000),
                "condenser": _usage_bucket("openhands/glm-5.2", 20_000, 0),
            },
        )
    ]
    _usage_target(monkeypatch, records, total=1)
    from rich.console import Console

    from oh import ui

    monkeypatch.setattr(ui, "console", Console(width=100, no_color=True))

    result = CliRunner().invoke(main, ["usage", "--by", "model", "--wide"])

    assert result.exit_code == 0, result.output
    right_aligned(result.output, ("CONV", "TOKENS", "CACHE", "COST", "SHARE"))
    # A name is text: it keeps its left edge.
    name = next(line for line in result.output.splitlines() if line.startswith("openhands/"))
    assert name[0] == "o"


def test_usage_by_conversation_right_aligns_its_numeric_columns(monkeypatch, right_aligned):
    """Tokens and cost line up; the id, the title and the model stay left.

    `--by conversation` has its own column set, so `--by model`'s case does not
    cover it.
    """
    records = [
        _usage_record(
            "a" * 32,
            buckets={"default": _usage_bucket("openhands/deepseek-v4.1-flash", 1_000_000, 10_000)},
        ),
        _usage_record(
            "b" * 32,
            buckets={"default": _usage_bucket("openhands/glm-5.2", 20_000, 0)},
        ),
    ]
    _usage_target(monkeypatch, records, total=2)
    from rich.console import Console

    from oh import ui

    monkeypatch.setattr(ui, "console", Console(width=92, no_color=True))

    result = CliRunner().invoke(main, ["usage", "--by", "conversation"])

    assert result.exit_code == 0, result.output
    right_aligned(result.output, ("TOKENS", "COST"))
    row = next(line for line in result.output.splitlines() if line.startswith("aaaaaaaa"))
    assert row[0] == "a"


def test_usage_by_day_right_aligns_its_numeric_columns(monkeypatch, right_aligned):
    """At a narrow width too: the day label stays left, every figure is flush right."""
    priced = _usage_record(
        "a" * 32, buckets={"default": _usage_bucket("openhands/glm-5.2", 2_000, 160, cost=0.5)}
    )
    free = _usage_record("b" * 32, buckets={"default": _usage_bucket("openhands/glm-5.2", 900, 90)})
    stats = {
        priced.id: _day_events(
            (_recent(2), 1_000, 100, 0.2),
            (_recent(1), 2_000, 160, 0.5),
        ),
        free.id: _day_events(
            (_recent(2), 400, 40, None),
            (_recent(1), 900, 90, None),
        ),
    }
    _usage_target(monkeypatch, [priced, free], total=2, stats=stats)
    from rich.console import Console

    from oh import ui

    monkeypatch.setattr(ui, "console", Console(width=80, no_color=True))

    result = CliRunner().invoke(main, ["usage", "--by", "day"])

    assert result.exit_code == 0, result.output
    right_aligned(result.output, ("CONV", "TOKENS", "SHARE", "COST"))
    day = next(line for line in result.output.splitlines() if line[:2] == "20")
    assert day[0] == "2"


def test_usage_json_sums_each_models_own_buckets(monkeypatch):
    records = [
        _usage_record(
            "a" * 32,
            buckets={
                "default": _usage_bucket(
                    "openhands/deepseek-v4-flash", 181_000, 1_200, cost=0.0268
                ),
                "condenser": _usage_bucket("openhands/deepseek-v4-flash", 71_000, 900, cost=0.0100),
                "profile:glm-5.2:abc": _usage_bucket("openhands/glm-5.2", 1_400_000, 9_000),
            },
        )
    ]
    _usage_target(monkeypatch, records, total=1)

    result = CliRunner().invoke(main, ["usage", "--by", "model", "--json"])

    groups = {row["key"]: row for row in json.loads(result.output)["groups"]}
    assert groups["openhands/deepseek-v4-flash"]["cost"] == {
        "amount": 0.0368,
        "currency": "USD",
    }
    assert groups["openhands/glm-5.2"]["cost"] is None


def test_usage_shows_the_placeholder_model_as_recorded(monkeypatch):
    """A session that never recorded a model keeps `default`, printed as recorded."""
    records = [
        _usage_record(
            "a" * 32,
            buckets={
                "my-agent": _usage_bucket("openhands/glm-5.2", 1_000_000, 10_000),
                "task:task_00000001": _usage_bucket("default", 10_000, 500, cost=0.25),
            },
        )
    ]
    _usage_target(monkeypatch, records, total=1)

    human = CliRunner().invoke(main, ["usage", "--by", "model"])
    machine = CliRunner().invoke(main, ["usage", "--by", "model", "--json"])

    assert human.exit_code == 0, human.output
    # The recorded string is the row, not an invented category, and no hint is
    # printed: the label is the data.
    assert "default" in human.output
    assert "unattributed" not in human.output
    keys = {row["key"]: row["label"] for row in json.loads(machine.output)["groups"]}
    assert keys["default"] == "default"
    assert keys["openhands/glm-5.2"] == "openhands/glm-5.2"


def test_usage_kind_labels_use_sdk_shapes_not_install_names(monkeypatch):
    """An install's own usage ids print verbatim; only the SDK shapes are labelled."""
    records = [
        _usage_record(
            "a" * 32,
            buckets={
                "my-agent": _usage_bucket("m", 1_000_000, 10_000),
                "condenser": _usage_bucket("m", 20_000, 0),
                "task:t1": _usage_bucket("m", 5_000, 100),
            },
        )
    ]
    _usage_target(monkeypatch, records, total=1)

    result = CliRunner().invoke(main, ["usage", "--since", "all", "--by", "kind"])

    assert result.exit_code == 0, result.output
    assert "my-agent" in result.output
    assert "condenser" in result.output
    assert "sub-agent" in result.output
    # No bucket is named `default`, so nothing assumes one exists.
    assert "default" not in result.output


def test_usage_by_kind_labels_the_buckets(monkeypatch):
    records = [
        _usage_record(
            "a" * 32,
            buckets={
                "default": _usage_bucket("m", 1_000_000, 10_000),
                "task:task_00000001": _usage_bucket("m", 50_000, 1_000),
                "condenser": _usage_bucket("m", 20_000, 0),
            },
        )
    ]
    _usage_target(monkeypatch, records, total=1)

    result = CliRunner().invoke(main, ["usage", "--by", "kind"])

    assert result.exit_code == 0, result.output
    # `default` is printed as recorded; the shapes are what get a label.
    for kind in ("default", "sub-agent", "condenser"):
        assert kind in result.output


def test_usage_by_conversation_shows_each_records_own_cost(monkeypatch):
    records = [
        _usage_record("a" * 32, prompt=1000, cost=0.5),
        _usage_record("b" * 32, prompt=400),
    ]
    _usage_target(monkeypatch, records, total=2)

    result = CliRunner().invoke(main, ["usage", "--by", "conversation"])

    assert result.exit_code == 0, result.output
    assert "a" * 8 in result.output
    assert "$0.5000 USD" in result.output
    assert "title bbbb" in result.output


def test_usage_default_partition_is_both_and_flags_narrow_it(monkeypatch):
    records = [
        _usage_record("a" * 32, prompt=1000),
        _usage_record("b" * 32, prompt=400, tags={"archived": "true"}),
    ]
    seen = _usage_target(monkeypatch, records, total=2)

    everything = CliRunner().invoke(main, ["usage", "--json"])
    archived = CliRunner().invoke(main, ["usage", "--archived", "--json"])
    active = CliRunner().invoke(main, ["usage", "--active", "--json"])

    assert seen["filters"].archived is False
    assert json.loads(archived.output)["scanned"] == 1
    assert json.loads(active.output)["scanned"] == 1
    assert json.loads(everything.output)["usage"]["tokens"]["total"] == 1600


def test_usage_archived_and_active_are_mutually_exclusive():
    result = CliRunner().invoke(main, ["usage", "--archived", "--active"])

    assert result.exit_code == 2
    assert "mutually exclusive" in result.output


def test_usage_says_when_the_window_was_cut_short(monkeypatch):
    records = [_usage_record("a" * 32), _usage_record("b" * 32)]
    _usage_target(monkeypatch, records, total=9)

    result = CliRunner().invoke(main, ["usage", "--since", "all", "--limit", "2"])

    assert result.exit_code == 0, result.output
    assert "showing 2 of 9 total — raise --limit to 9 to reach them" in result.output


def test_usage_with_a_client_side_window_cannot_promise_a_total(monkeypatch):
    records = [_usage_record("a" * 32), _usage_record("b" * 32)]
    _usage_target(monkeypatch, records, total=2)

    result = CliRunner().invoke(main, ["usage", "--since", "7d", "--limit", "2", "--json"])

    payload = json.loads(result.output)
    assert payload["total"] is None
    assert payload["truncated"] is False


def test_usage_cloud_by_kind_says_the_plane_reports_one_total(monkeypatch):
    records = [_usage_record("a" * 32, model="openhands/minimax-m2.5", prompt=900)]
    _usage_target(monkeypatch, records, total=1, kind="cloud")

    result = CliRunner().invoke(main, ["usage", "--by", "kind"])

    assert result.exit_code == 0, result.output
    assert "this plane reports one total, not a breakdown" in result.output


def test_usage_on_an_empty_window_warns_and_exits_zero(monkeypatch):
    _usage_target(monkeypatch, [], total=0)

    human = CliRunner().invoke(main, ["usage"])
    machine = CliRunner().invoke(main, ["usage", "--json"])

    assert human.exit_code == 0, human.output
    assert "no conversations in this window" in human.output
    assert json.loads(machine.output)["usage"] is None


def test_usage_rejects_an_unparsable_window():
    result = CliRunner().invoke(main, ["usage", "--since", "nope"])

    assert result.exit_code == 2
    assert "cannot parse time" in result.output


def test_usage_rejects_until_before_since():
    result = CliRunner().invoke(main, ["usage", "--since", "2d", "--until", "3d"])

    assert result.exit_code == 2
    assert "--until must be after --since" in result.output


def test_usage_says_where_the_money_came_from(monkeypatch):
    """One line per run, under the table: the record does not say what was billed."""
    _usage_target(monkeypatch, [_usage_record("a" * 32, prompt=1000, cost=0.5)], total=1)

    result = CliRunner().invoke(main, ["usage"])

    assert result.exit_code == 0, result.output
    assert result.output.count("estimated from model pricing") == 1


def test_usage_says_nothing_about_estimates_when_nothing_is_priced(monkeypatch):
    _usage_target(monkeypatch, [_usage_record("a" * 32, prompt=900)], total=1)

    result = CliRunner().invoke(main, ["usage"])

    assert result.exit_code == 0, result.output
    assert "$" not in result.output
    assert "estimated from model pricing" not in result.output


def test_conv_usage_and_oh_usage_agree_on_the_same_conversation(monkeypatch):
    """One record, two commands: the same tokens, cache rate and money."""
    record = _usage_record(
        "a" * 32,
        buckets={
            "default": _usage_bucket("openhands/deepseek-v4.1-flash", 1_000_000, 10_000, 900_000),
            "condenser": _usage_bucket("openhands/deepseek-v4.1-flash", 20_000, 0, cost=0.25),
        },
    )

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def resolve_conversation(self, value):
            return record

        def find(self, filters, limit=100):
            return [record]

        def count(self, filters):
            return 1

    _fake_target(monkeypatch, FakeTarget(), kind="local")

    one = json.loads(CliRunner().invoke(main, ["conv", "usage", "a" * 32, "--json"]).output)
    many = json.loads(CliRunner().invoke(main, ["usage", "--by", "conversation", "--json"]).output)
    group = many["groups"][0]

    assert one["usage"]["tokens"] == group["tokens"]
    assert one["usage"]["cache_hit_rate"] == group["cache_hit_rate"]
    assert one["usage"]["cost"] == group["cost"]


def _local_period_start(*, year: bool = False):
    """The instant `mtd`/`ytd` should resolve to: 00:00 local, first of the period."""
    from datetime import datetime

    now = datetime.now().astimezone()
    if year:
        now = now.replace(month=1)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def test_parse_when_accepts_month_and_year_to_date():
    from oh.cli.common import parse_when

    assert parse_when("mtd", allow_period=True) == _local_period_start()
    assert parse_when("MTD", allow_period=True) == _local_period_start()
    assert parse_when("ytd", allow_period=True) == _local_period_start(year=True)
    # A period start is not an offset: one month back from now is a different day.
    assert parse_when("1m") != _local_period_start()


def test_parse_when_refuses_a_period_start_as_an_until():
    from oh.cli import UsageError
    from oh.cli.common import parse_when

    for value in ("mtd", "ytd"):
        with pytest.raises(UsageError) as exc:
            parse_when(value)
        assert "use it with --since" in str(exc.value)


def test_parse_when_m_is_a_calendar_month():
    """`m` is a month, the same unit `key create --expire` uses — not a minute."""
    from calendar import monthrange
    from datetime import datetime

    from oh.cli.common import add_months, parse_when

    now = datetime.now(timezone.utc)
    found = parse_when("1m")
    previous_month = now.month - 1 or 12
    previous_year = now.year if now.month > 1 else now.year - 1

    assert (found.year, found.month) == (previous_year, previous_month)
    # The day is clamped, so Jan 31 back one month is Dec 31 and Mar 31 is Feb 28.
    assert found.day == min(now.day, monthrange(found.year, found.month)[1])
    assert add_months(datetime(2026, 3, 31, tzinfo=timezone.utc), -1) == datetime(
        2026, 2, 28, tzinfo=timezone.utc
    )
    assert add_months(datetime(2026, 1, 31, tzinfo=timezone.utc), -1) == datetime(
        2025, 12, 31, tzinfo=timezone.utc
    )


def test_conv_list_since_mtd_starts_at_the_first_of_the_month(monkeypatch):
    seen = {}

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            seen["filters"] = filters
            return []

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list", "--since", "mtd"])

    assert result.exit_code == 0, result.output
    assert seen["filters"].since == _local_period_start()


def test_usage_since_mtd_puts_the_month_start_in_the_window(monkeypatch):
    from datetime import datetime

    _usage_target(monkeypatch, [_usage_record("a" * 32)], total=1)

    result = CliRunner().invoke(main, ["usage", "--since", "mtd", "--json"])

    payload = json.loads(result.output)
    assert datetime.fromisoformat(payload["window"]["since"]) == _local_period_start()


def test_conv_list_since_1m_is_a_calendar_month_back(monkeypatch):
    from datetime import datetime

    from oh.cli.common import add_months

    seen = {}

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            seen["filters"] = filters
            return []

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list", "--since", "1m"])

    assert result.exit_code == 0, result.output
    expected = add_months(datetime.now(timezone.utc), -1)
    assert abs((seen["filters"].since - expected).total_seconds()) < 120


def test_conv_list_since_2m_is_two_calendar_months_back(monkeypatch):
    from datetime import datetime

    from oh.cli.common import add_months

    seen = {}

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            seen["filters"] = filters
            return []

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list", "--since", "2m"])

    assert result.exit_code == 0, result.output
    expected = add_months(datetime.now(timezone.utc), -2)
    assert abs((seen["filters"].since - expected).total_seconds()) < 120


def test_conv_list_rejects_seconds_and_minutes_as_unparseable(monkeypatch):
    """They are not units this grammar has; the error names the ones that work."""
    _fake_target(monkeypatch, _FakeTargetBase())

    for value in ("30min", "90s", "5sec"):
        result = CliRunner().invoke(main, ["conv", "list", "--since", value])
        assert result.exit_code == 2, (value, result.output)
        assert f"cannot parse time {value!r}" in result.output
        assert "12h, 7d, 2m, mtd, ytd" in result.output


def test_conv_list_since_30m_is_thirty_months(monkeypatch):
    """`m` is a month, with no cap: `30m` is thirty months, not half an hour."""
    from datetime import datetime

    from oh.cli.common import add_months

    seen = {}

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            seen["filters"] = filters
            return []

    _fake_target(monkeypatch, FakeTarget())

    for value, months in (("30m", 30), ("13m", 13)):
        result = CliRunner().invoke(main, ["conv", "list", "--since", value])
        assert result.exit_code == 0, result.output
        expected = add_months(datetime.now(timezone.utc), -months)
        assert abs((seen["filters"].since - expected).total_seconds()) < 120


def test_conv_list_rejects_a_period_start_as_until(monkeypatch):
    _fake_target(monkeypatch, _FakeTargetBase())

    result = CliRunner().invoke(main, ["conv", "list", "--until", "mtd"])

    assert result.exit_code == 2
    assert "use it with --since" in result.output


def test_conv_list_accepts_ytd_as_a_since(monkeypatch):
    seen = {}

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            seen["filters"] = filters
            return []

    _fake_target(monkeypatch, FakeTarget())

    result = CliRunner().invoke(main, ["conv", "list", "--since", "ytd"])

    assert result.exit_code == 0, result.output
    assert seen["filters"].since == _local_period_start(year=True)


def _day_events(*rows):
    """`stats` events for a conversation.

    Each row is `(timestamp, prompt, completion, cost[, cache_read[, cache_write]])`.
    The cache counters are optional: most day tests are about the split and the
    money, and a snapshot that omits them reads as zero.
    """
    out = []
    for when, prompt, completion, cost, *cache in rows:
        usage = {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
        }
        if len(cache) > 0:
            usage["cache_read_tokens"] = cache[0]
        if len(cache) > 1:
            usage["cache_write_tokens"] = cache[1]
        bucket = {"accumulated_token_usage": usage}
        if cost is not None:
            bucket["accumulated_cost"] = cost
            bucket["cost_by_currency"] = {"USD": cost}
        out.append(
            {
                "kind": "ConversationStateUpdateEvent",
                "key": "stats",
                "timestamp": when,
                "value": {"usage_to_metrics": {"default": bucket}},
            }
        )
    return out


def _stamps(count, *, start="2026-11-01T02:00:00+00:00", step=timedelta(days=1)):
    """`count` timestamps from `start`, one day apart unless `step` says otherwise.

    A fixture that spells dates as `2026-11-{day:02d}` for day 1..80 asks for
    2026-11-31 and later: `day_series` drops an unparseable stamp, so the counts
    a test asserts stop describing the events it built.
    """
    first = datetime.fromisoformat(start)
    return [(first + step * index).isoformat() for index in range(count)]


def _recent(days_ago: int) -> str:
    """Local noon `days_ago` days back, as a timestamp inside the default window."""
    noon = (datetime.now().astimezone() - timedelta(days=days_ago)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    return noon.isoformat()


def _local_day(when: str) -> str:
    """The local calendar day a UTC timestamp lands on — the day a row is named for.

    The series is local wall-clock, so a test cannot hardcode a date: CI runs in
    UTC and a developer's machine does not.
    """
    from datetime import datetime

    return datetime.fromisoformat(when.replace("Z", "+00:00")).astimezone().date().isoformat()


def test_usage_by_day_splits_the_window_across_local_days(monkeypatch):
    record = _usage_record(
        "a" * 32,
        buckets={"default": _usage_bucket("m", 31_000_000, 1_010_000, cost=0.048)},
    )
    stats = {
        record.id: _day_events(
            ("2026-11-11T02:00:00+00:00", 1_000, 100, 0.010),
            ("2026-11-11T03:00:00+00:00", 30_000_000, 1_000_000, 0.045),
            ("2026-11-12T02:00:00+00:00", 31_000_000, 1_010_000, 0.048),
        )
    }
    _usage_target(monkeypatch, [record], total=1, stats=stats)

    result = CliRunner().invoke(main, ["usage", "--by", "day", "--since", "all"])

    assert result.exit_code == 0, result.output
    body = result.output.split("DAY", 1)[1]
    assert _local_day("2026-11-11T03:00:00+00:00") in body
    assert _local_day("2026-11-12T02:00:00+00:00") in body
    assert "before first snapshot" in body
    # Each day carries its own share of the money.
    assert "$0.0350 USD" in body and "$0.0030 USD" in body


def test_usage_by_day_json_carries_days_baseline_and_events(monkeypatch):
    record = _usage_record(
        "a" * 32,
        buckets={"default": _usage_bucket("m", 31_000_000, 1_010_000, cost=0.048)},
    )
    stats = {
        record.id: _day_events(
            ("2026-11-11T02:00:00+00:00", 1_000, 100, 0.010),
            ("2026-11-11T03:00:00+00:00", 30_000_000, 1_000_000, 0.045),
            ("2026-11-12T02:00:00+00:00", 31_000_000, 1_010_000, 0.048),
        )
    }
    _usage_target(monkeypatch, [record], total=1, stats=stats)

    result = CliRunner().invoke(main, ["usage", "--by", "day", "--since", "all", "--json"])

    payload = json.loads(result.output)
    assert payload["by"] == "day"
    assert {row["key"] for row in payload["groups"]} == {
        _local_day("2026-11-11T03:00:00+00:00"),
        _local_day("2026-11-12T02:00:00+00:00"),
    }
    assert payload["baseline"]["tokens"]["total"] == 1_100
    assert payload["events"] == {"scanned": 3, "total": 3}
    days = sum(row["tokens"]["total"] for row in payload["groups"])
    assert days + payload["baseline"]["tokens"]["total"] == payload["usage"]["tokens"]["total"]


def test_usage_by_day_dates_a_conversation_its_events_cannot_split(monkeypatch):
    """A flat record with no snapshots lands whole on its updated_at day, marked."""
    local = _usage_record("a" * 32, buckets={"default": _usage_bucket("m", 1_000, 100)})
    cloud = _usage_record("b" * 32, prompt=500, updated_at="2026-12-24T23:17:58Z")
    stats = {
        local.id: _day_events(
            ("2026-11-11T02:00:00+00:00", 500, 50, None),
            ("2026-11-12T02:00:00+00:00", 1_000, 100, None),
        )
    }
    _usage_target(monkeypatch, [local, cloud], total=2, stats=stats)

    # `--since all`: the dated record is older than the default window, and the
    # window is not what this test is about.
    result = CliRunner().invoke(main, ["usage", "--by", "day", "--since", "all"])

    assert result.exit_code == 0, result.output
    assert f"{_local_day('2026-12-24T23:17:58Z')}*" in result.output
    assert "placed whole on" in result.output


def test_usage_by_day_json_marks_a_dated_row(monkeypatch):
    record = _usage_record("b" * 32, prompt=500, updated_at="2026-12-24T23:17:58Z")
    _usage_target(monkeypatch, [record], total=1)

    result = CliRunner().invoke(main, ["usage", "--by", "day", "--since", "all", "--json"])

    payload = json.loads(result.output)
    groups = {row["key"]: row for row in payload["groups"]}
    assert groups[_local_day("2026-12-24T23:17:58Z")]["dated"] is True
    assert payload["dated"] == {"conversations": 1}
    assert payload["events"]["scanned"] == 0


def test_usage_by_day_stops_at_the_event_budget_and_says_so(monkeypatch):
    """A spent budget keeps the *newest* days and leaves the older ones to the baseline."""
    records = [
        _usage_record(ch * 32, buckets={"default": _usage_bucket("m", 2_000, 160)})
        for ch in ("a", "b", "c")
    ]
    # 80 consecutive days each, and the three ranges do not overlap, so a day row
    # can only come from one conversation and the cut is visible in the table.
    stamps = _stamps(240)
    ranges = {"a": stamps[:80], "b": stamps[80:160], "c": stamps[160:]}
    stats = {
        record.id: _day_events(
            *[
                (when, 25 * (index + 1), 2 * (index + 1), None)
                for index, when in enumerate(ranges[record.id[0]])
            ]
        )
        for record in records
    }
    _usage_target(monkeypatch, records, total=3, stats=stats)

    result = CliRunner().invoke(
        main, ["usage", "--by", "day", "--scan-events", "100", "--since", "all"]
    )

    assert result.exit_code == 0, result.output
    # 100 of 240 events read: "a" whole, "b" only its newest 20, "c" not reached.
    assert "showing 100 of 240 state events" in result.output
    assert "raise --scan-events for older days" in result.output
    assert "1 conversation not read at all" in result.output
    assert "over the event budget" in result.output
    # The days the cut kept: "b"'s newest day is in, its oldest is out.
    assert _local_day(ranges["b"][-1]) in result.output
    assert _local_day(ranges["b"][0]) not in result.output
    # "c" was never read, so it contributes no day at all.
    assert _local_day(ranges["c"][-1]) not in result.output


def test_usage_by_day_notes_a_record_that_disagrees_with_its_snapshots(monkeypatch):
    # The record claims more than its snapshots ever recorded, but there are two
    # snapshots, so the series still has a day to show.
    record = _usage_record(
        "a" * 32,
        buckets={"default": _usage_bucket("m", 5_000, 500)},
    )
    stats = {
        record.id: _day_events(
            ("2026-11-11T02:00:00+00:00", 1_000, 100, None),
            ("2026-11-12T02:00:00+00:00", 2_000, 200, None),
        )
    }
    _usage_target(monkeypatch, [record], total=1, stats=stats)

    result = CliRunner().invoke(main, ["usage", "--by", "day", "--since", "all"])

    assert result.exit_code == 0, result.output
    assert "the day rows cover" in result.output
    assert "a record can be ahead of, or behind, its snapshots" in result.output


def test_usage_by_day_asks_the_walk_for_the_newest_state_events(monkeypatch):
    """Both planes answer oldest-first unless asked, so the walk has to ask.

    A cut that keeps the *oldest* events drops the newest days, which is the
    reverse of what the truncation note tells the reader to expect.
    """
    record = _usage_record("a" * 32, buckets={"default": _usage_bucket("m", 2_000, 160)})
    rows = [
        (when, 25 * (index + 1), 2 * (index + 1), None) for index, when in enumerate(_stamps(240))
    ]
    seen = _usage_target(monkeypatch, [record], total=1, stats={record.id: _day_events(*rows)})

    result = CliRunner().invoke(main, ["usage", "--by", "day", "--since", "all"])

    assert result.exit_code == 0, result.output
    # 240 events at 100 a page: three requests, every one naming the same order.
    assert seen["orders"] == ["TIMESTAMP_DESC"] * 3


def test_usage_by_day_json_carries_a_day_s_cache_counters(monkeypatch):
    """A day row reports the cache it measured, not a structural zero."""
    record = _usage_record("a" * 32, prompt=11_000, completion=1_100, cache_read=9_000)
    stats = {
        record.id: _day_events(
            (_recent(2), 1_000, 100, None),
            (_recent(1), 11_000, 1_100, None, 9_000, 500),
        )
    }
    _usage_target(monkeypatch, [record], total=1, stats=stats)

    result = CliRunner().invoke(main, ["usage", "--by", "day", "--json"])

    payload = json.loads(result.output)
    group = {row["key"]: row for row in payload["groups"]}[_local_day(_recent(1))]
    assert group["tokens"]["cache_read"] == 9_000
    assert group["tokens"]["cache_write"] == 500
    assert group["tokens"]["total"] == 11_000
    assert group["cache_hit_rate"] == pytest.approx(0.9)
    # The window total and the day rows now agree about the cache: each carries
    # the counters it measured, and a rate computed from them.
    assert payload["usage"]["tokens"]["cache_read"] == 9_000
    assert payload["usage"]["cache_hit_rate"] == pytest.approx(9_000 / 11_000)


def test_usage_by_day_coverage_excludes_the_conversations_it_never_read(monkeypatch):
    """The coverage note is about the rows, so an unread conversation is not in it."""
    read = _usage_record("a" * 32, buckets={"default": _usage_bucket("m", 5_000, 500)})
    unread = _usage_record("b" * 32, buckets={"default": _usage_bucket("m", 100_000, 0)})
    rows = [
        (when, 25 * (index + 1), 2 * (index + 1), None)
        for index, when in enumerate(_stamps(120, start=_recent(3), step=timedelta(minutes=10)))
    ]
    _usage_target(
        monkeypatch,
        [read, unread],
        total=2,
        stats={read.id: _day_events(*rows)},
    )

    result = CliRunner().invoke(main, ["usage", "--by", "day", "--scan-events", "100"])

    assert result.exit_code == 0, result.output
    assert "1 conversation not read at all" in result.output
    # The rows plus the baseline are 3.24K; the record claims 5.5K. The unread
    # conversation's 100K belongs to neither side of the sentence.
    assert "the day rows cover 3.24K of the 5.5K the read conversations report" in result.output


def test_usage_by_day_names_the_window_above_the_table(monkeypatch):
    """`--by day` is the one view where the window is a date filter: name it."""
    record = _usage_record("a" * 32, buckets={"default": _usage_bucket("m", 2_000, 160)})
    stats = {record.id: _day_events((_recent(2), 1_000, 100, None), (_recent(1), 2_000, 160, None))}
    _usage_target(monkeypatch, [record], total=1, stats=stats)

    result = CliRunner().invoke(main, ["usage", "--by", "day"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "1 conversation · last 7d" in flat
    assert flat.index("last 7d") < flat.index("DAY")


def test_usage_by_day_hides_the_rows_outside_the_window(monkeypatch):
    """A day outside `--since` is not shown, and the table says it left one out."""
    record = _usage_record("a" * 32, buckets={"default": _usage_bucket("m", 3_000, 300)})
    old = _recent(100)
    stats = {
        record.id: _day_events(
            (_recent(101), 1_000, 100, None),
            (old, 1_500, 150, None),
            (_recent(2), 2_000, 200, None),
            (_recent(1), 3_000, 300, None),
        )
    }
    _usage_target(monkeypatch, [record], total=1, stats=stats)

    result = CliRunner().invoke(main, ["usage", "--by", "day"])
    assert result.exit_code == 0, result.output
    assert _local_day(old) not in result.output
    assert "1 day row outside the window (550 tok" in " ".join(result.output.split())

    payload = json.loads(CliRunner().invoke(main, ["usage", "--by", "day", "--json"]).output)
    assert payload["outside_window"]["days"] == 1
    assert payload["outside_window"]["tokens"]["total"] == 550
    assert _local_day(old) not in {row["key"] for row in payload["groups"]}

    # `--since all` asks for the whole history, so the row comes back.
    whole = CliRunner().invoke(main, ["usage", "--by", "day", "--since", "all"])
    assert _local_day(old) in whole.output
    assert "outside the window" not in whole.output


def test_usage_defaults_to_seven_days(monkeypatch):
    from datetime import datetime, timedelta, timezone

    seen = _usage_target(monkeypatch, [_usage_record("a" * 32)], total=1)

    result = CliRunner().invoke(main, ["usage", "--json"])

    payload = json.loads(result.output)
    assert payload["window"]["default"] is True
    since = datetime.fromisoformat(payload["window"]["since"])
    age = datetime.now(timezone.utc) - since
    assert timedelta(days=6) < age < timedelta(days=8)
    assert seen["filters"].since is not None


def test_usage_default_window_is_named_and_the_escape_hatch_hinted(monkeypatch):
    _usage_target(monkeypatch, [_usage_record("a" * 32)], total=1)

    result = CliRunner().invoke(main, ["usage"])

    assert "· last 7d" in result.output
    assert "--since all scans the whole host" in result.output


def test_usage_since_all_removes_the_lower_bound(monkeypatch):
    seen = _usage_target(monkeypatch, [_usage_record("a" * 32)], total=1)

    result = CliRunner().invoke(main, ["usage", "--since", "all", "--json"])

    payload = json.loads(result.output)
    assert payload["window"] == {"since": None, "until": None, "default": False}
    assert seen["filters"].since is None


def test_usage_since_all_with_an_until_is_bounded_above_only(monkeypatch):
    from datetime import datetime

    seen = _usage_target(monkeypatch, [_usage_record("a" * 32)], total=1)

    result = CliRunner().invoke(main, ["usage", "--since", "all", "--until", "7d", "--json"])

    payload = json.loads(result.output)
    assert payload["window"]["since"] is None
    assert payload["window"]["default"] is False
    assert seen["filters"].until is not None
    assert datetime.fromisoformat(payload["window"]["until"]).tzinfo is not None


def test_usage_until_all_is_a_usage_error(monkeypatch):
    _usage_target(monkeypatch, [_usage_record("a" * 32)], total=1)

    result = CliRunner().invoke(main, ["usage", "--until", "all"])

    assert result.exit_code == 2
    assert "no lower bound" in result.output


def test_conv_list_keeps_no_lower_bound_by_default(monkeypatch):
    seen = {}

    class FakeTarget(_FakeTargetBase):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find(self, filters, limit=20):
            seen["filters"] = filters
            return []

    _fake_target(monkeypatch, FakeTarget())

    plain = CliRunner().invoke(main, ["conv", "list"])
    all_time = CliRunner().invoke(main, ["conv", "list", "--since", "all"])

    assert plain.exit_code == 0, plain.output
    assert seen["filters"].since is None
    assert all_time.exit_code == 0, all_time.output
    assert seen["filters"].since is None


def test_usage_include_deleted_counts_them_and_says_so(monkeypatch):
    """A total that includes deleted rows must not look like the one `conv list` shows."""
    _usage_target(
        monkeypatch,
        [_usage_record("a" * 32, prompt=1000, cost=0.5)],
        total=1,
        kind="cloud",
        deleted=[_usage_record("b" * 32, prompt=500)],
    )

    result = CliRunner().invoke(main, ["usage", "--since", "all", "--include-deleted"])

    assert result.exit_code == 0, result.output
    assert "cloud · 2 conversations (including deleted) · all time" in result.output
    # The deleted conversation's 500 tokens are in the total, not just its count.
    assert "1.5K in" in result.output


def test_usage_without_the_flag_leaves_the_scope_line_alone(monkeypatch):
    _usage_target(monkeypatch, [_usage_record("a" * 32)], total=1, kind="cloud")

    result = CliRunner().invoke(main, ["usage", "--since", "all"])

    assert result.exit_code == 0, result.output
    assert "cloud · 1 conversation · all time" in result.output
    assert "including deleted" not in result.output


def test_usage_include_deleted_is_refused_on_the_agent_server(monkeypatch):
    """The agent server keeps no list of deleted rows, so the flag is a cloud flag."""
    _usage_target(monkeypatch, [_usage_record("a" * 32)], total=1)

    result = CliRunner().invoke(main, ["usage", "--include-deleted"])

    assert result.exit_code == 2, result.output
    assert "cloud flag" in result.output


def test_usage_include_deleted_json_records_the_source_and_drops_the_window_total(monkeypatch):
    _usage_target(
        monkeypatch,
        [_usage_record("a" * 32)],
        total=1,
        kind="cloud",
        deleted=[_usage_record("b" * 32)],
        rows=2,
    )

    result = CliRunner().invoke(main, ["--json", "usage", "--since", "all", "--include-deleted"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["include_deleted"] is True
    assert payload["deleted_source"] == {"rows": 2, "count": 1, "short": False}
    assert payload["scanned"] == 2
    # `/count` counts the rows the flag is not about, so there is no window total.
    assert payload["total"] is None


def test_usage_json_without_the_flag_has_no_deleted_source(monkeypatch):
    _usage_target(monkeypatch, [_usage_record("a" * 32)], total=1, kind="cloud")

    payload = json.loads(CliRunner().invoke(main, ["--json", "usage"]).output)

    assert payload["include_deleted"] is False
    assert payload["deleted_source"] is None


def test_usage_include_deleted_warns_when_the_org_list_is_short(monkeypatch):
    """The flag assumes the organization list is a superset; say so when it is not."""
    _usage_target(
        monkeypatch,
        [_usage_record("a" * 32)],
        total=5,
        kind="cloud",
        deleted=[],
        rows=1,
    )

    result = CliRunner().invoke(main, ["usage", "--since", "all", "--include-deleted"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "the organization list reported 1 conversation but this host counts 5" in flat
    assert "some may be missing from --include-deleted" in flat


def test_usage_include_deleted_compares_two_whole_list_counts(monkeypatch):
    """The guard must not compare a windowed count with an all-time list total.

    The organization list reports every row it holds, so the only comparable count
    is `/count` with no window. Here the window reaches 5 conversations while the
    host holds 20, and the list reported 15: a windowed count (5) would have made
    `15 < 5` false and hidden a genuinely short list.
    """

    class FakeTarget(_FakeTargetBase):
        SERVER_FILTERS = frozenset({"since", "until"})
        HAS_DELETED = True

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def find_with_deleted(self, filters, limit=100):
            return [_usage_record("a" * 32)], 15

        def count(self, filters):
            return 5 if (filters.since or filters.until) else 20

    _fake_target(monkeypatch, FakeTarget(), kind="cloud")

    result = CliRunner().invoke(main, ["usage", "--include-deleted"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "the organization list reported 15 conversations but this host counts 20" in flat


def test_usage_include_deleted_asks_for_the_count_without_a_window(monkeypatch):
    seen = _usage_target(monkeypatch, [_usage_record("a" * 32)], kind="cloud", deleted=[], rows=1)

    result = CliRunner().invoke(main, ["usage", "--include-deleted"])

    assert result.exit_code == 0, result.output
    counts = seen["counts"]
    assert counts, "the guard did not count the host"
    assert all(filters.since is None and filters.until is None for filters in counts)


def test_usage_include_deleted_refuses_an_archived_partition(monkeypatch):
    """The org list has no archived partition, so either flag would be a no-op."""
    _usage_target(monkeypatch, [_usage_record("a" * 32)], kind="cloud", deleted=[])

    for flag in ("--archived", "--active"):
        result = CliRunner().invoke(main, ["usage", "--include-deleted", flag])

        assert result.exit_code == 2, result.output
        flat = " ".join(result.output.split())
        assert "no archived partition" in flat
        assert "--archived/--active" in flat


def test_usage_include_deleted_names_the_flag_on_a_grouped_view(monkeypatch):
    """A grouped view has no summary line, so the scope goes above the table."""
    _usage_target(
        monkeypatch,
        [_usage_record("a" * 32)],
        kind="cloud",
        deleted=[_usage_record("b" * 32)],
    )

    result = CliRunner().invoke(main, ["usage", "--include-deleted", "--by", "model"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "conversations (including deleted)" in flat


def test_usage_include_deleted_names_the_flag_above_a_day_table(monkeypatch):
    """`--by day` is the one grouped view with its own table and no summary line."""
    record = _usage_record(
        "a" * 32,
        buckets={"default": _usage_bucket("m", 31_000_000, 1_010_000, cost=0.048)},
    )
    stats = {
        record.id: _day_events(
            ("2026-11-11T02:00:00+00:00", 1_000, 100, 0.010),
            ("2026-11-12T02:00:00+00:00", 31_000_000, 1_010_000, 0.048),
        )
    }
    _usage_target(
        monkeypatch,
        [record],
        kind="cloud",
        stats=stats,
        deleted=[_usage_record("b" * 32)],
    )

    result = CliRunner().invoke(
        main, ["usage", "--include-deleted", "--by", "day", "--since", "all"]
    )

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "2 conversations (including deleted)" in flat
    # The marker has to sit above the table it describes, not after it.
    assert flat.index("including deleted") < flat.index("DAY")
    assert _local_day("2026-11-12T02:00:00+00:00") in flat


def test_usage_help_names_the_deleted_source_and_the_role_it_needs():
    result = CliRunner().invoke(main, ["usage", "--help"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "--include-deleted" in flat
    assert "org admin or owner role" in flat


# -- budget ---------------------------------------------------------------
# The hosted plane sells credits and the Enterprise plane sets a monthly cap, so
# one command renders two shapes. What it must never do is print the gateway's
# own `team_max_budget` (a lifetime cap that climbs by `monthly_limit` every
# cycle) or, on cloud, the allocation (which is spend plus balance).

ME_PAYLOAD = {
    "enabled": True,
    "monthly_limit": 20.0,
    "is_disabled": False,
    "is_override": False,
    "limit_updated_at": None,
    "current_spend": 3.5,
    "cycle_start_at": "2027-01-01T00:00:00Z",
    "cycle_end_at": "2027-02-01T00:00:00Z",
    "spend_status": "live",
    "spend_observed_at": "2027-01-05T12:00:00Z",
    "org_monthly_limit": 50.0,
    "org_current_spend": 9.1,
    "limit_reached_instructions": None,
}

ORG_PAYLOAD = {
    "enabled": True,
    "monthly_limit": 50.0,
    "current_spend": 9.1,
    "current_spend_percentage": 18.2,
    "cycle_start_at": "2027-01-01T00:00:00Z",
    "cycle_end_at": "2027-02-01T00:00:00Z",
    "reset_day": 1,
    "spend_status": "live",
    "spend_observed_at": "2027-01-05T12:00:00Z",
    "unmapped_spend": 0.0,
    "unmapped_member_count": 0,
    "reconciliation_state": "healthy",
    "budget_policy_matches": True,
    "default_user_monthly_limit": 5.0,
    # The gateway's climbing lifetime cap: month three of a 200/month allowance.
    "team_max_budget": 999.0,
    "applied_team_max_budget": 999.0,
    "desired_team_max_budget": 50.0,
    "users": [],
    "users_total": 0,
    "users_page": 1,
    "users_per_page": 1,
}

FINANCIAL_PAYLOAD = {
    "items": [
        {
            "user_id": "u1",
            "email": "me@example.com",
            "account_type": "human",
            "lifetime_spend": 11.25652981993599,
            "current_budget": 8.73641583006401,
            "max_budget": 19.99294565,
        }
    ],
    "current_page": 1,
    "per_page": 5,
    "next_page_id": None,
    "spend_status": "live",
}


class _BudgetTarget(_FakeTargetBase):
    HAS_BUDGETS = True

    def __init__(
        self,
        *,
        budget=None,
        org=None,
        financial=None,
        credits=None,
        org_error=None,
    ):
        super().__init__()
        self._budget = {"enabled": False} if budget is None else budget
        self._org = org
        self._financial = FINANCIAL_PAYLOAD if financial is None else financial
        self._credits = credits
        self._org_error = org_error
        #: Every `member_financials` call, so a test can see the page size and how
        #: many times a page was asked for.
        self.member_calls: list[tuple[int, str | None, str | None]] = []
        #: Every `org_budget` call, so a test can see the page the org route got.
        self.org_calls: list[tuple[int, int]] = []

    def me(self):
        return {"id": "u1", "email": "me@example.com"}

    def my_budget(self):
        if isinstance(self._budget, Exception):
            raise self._budget
        return self._budget

    def org_budget(self, *, users_page=1, users_per_page=1):
        self.org_calls.append((users_page, users_per_page))
        if self._org_error is not None:
            raise self._org_error
        return self._org

    def member_financials(self, *, limit=10, page_id=None, email=None):
        self.member_calls.append((limit, page_id, email))
        if isinstance(self._financial, Exception):
            raise self._financial
        if isinstance(self._financial, list):
            return self._financial[int(page_id or 0)]
        return self._financial

    def credits(self):
        if isinstance(self._credits, Exception):
            raise self._credits
        return self._credits


def test_budget_cloud_block_prints_the_credits_and_no_spend(monkeypatch):
    _fake_target(monkeypatch, _BudgetTarget(credits=8.74))

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    # One line, unpadded, with no spend beside it: the spend is --json only.
    assert flat.startswith("cloud · LLM proxy credits $8.74 USD prepaid balance remaining")
    assert "lifetime spend" not in flat
    assert "11.25" not in flat


def test_budget_cloud_never_prints_the_allocation(monkeypatch):
    """`max_budget` is spend plus balance, so printing it would restate both."""
    _fake_target(monkeypatch, _BudgetTarget(credits=8.74))

    result = CliRunner().invoke(main, ["budget", "--users"])

    assert result.exit_code == 0, result.output
    assert "19.99" not in result.output
    assert "LIMIT" not in result.output
    assert "me@example.com" in result.output


def test_budget_cloud_user_rows_never_print_a_lifetime_spend(monkeypatch):
    """A member row shows what is left to spend, never what has been spent.

    The rule is only held if breaking it breaks this: the two lifetime figures are
    deliberately odd numbers, so any reappearance in the table fails on the digits.
    """
    rows = {
        "items": [
            {
                "user_id": "u1",
                "email": "me@example.com",
                "lifetime_spend": 11.2565,
                "current_budget": 8.7364,
            },
            {
                "user_id": "u2",
                "email": "other@example.com",
                "lifetime_spend": 4321.9876,
                "current_budget": 0.0,
            },
        ],
        "spend_status": "live",
        "next_page_id": None,
    }
    _fake_target(monkeypatch, _BudgetTarget(financial=rows, credits=8.74))

    result = CliRunner().invoke(main, ["budget", "--users"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "BALANCE" in flat
    assert "$8.74" in flat and "$0.00" in flat
    for figure in ("11.25", "11.2565", "4321", "4,321"):
        assert figure not in flat, figure
    assert "SPENT" not in flat


def test_budget_enterprise_user_rows_right_align_their_money(monkeypatch, right_aligned):
    """Spend, cap and what is left line up on the decimal; the address does not."""
    org = dict(ORG_PAYLOAD)
    org["users"] = [
        {
            "user_id": "u1",
            "user_email": "me@example.com",
            "current_spend": 4.0,
            "monthly_limit": 40.0,
            "effective_monthly_limit": 40.0,
        },
        {
            "user_id": "u2",
            "user_email": "other@example.com",
            "current_spend": 11.25,
            "monthly_limit": 5.0,
            "effective_monthly_limit": 5.0,
        },
    ]
    _fake_target(monkeypatch, _BudgetTarget(budget=ME_PAYLOAD, org=org))

    result = CliRunner().invoke(main, ["budget", "--users"])

    assert result.exit_code == 0, result.output
    right_aligned(result.output, ("SPENT", "LIMIT", "LEFT"))
    user = next(line for line in result.output.splitlines() if "me@example.com" in line)
    assert user[0] == "m"


def test_budget_credits_rows_right_align_the_balance(monkeypatch, right_aligned):
    _fake_target(monkeypatch, _BudgetTarget(credits=8.74))

    result = CliRunner().invoke(main, ["budget", "--users"])

    assert result.exit_code == 0, result.output
    right_aligned(result.output, ("BALANCE",))


def test_budget_user_rows_keep_their_money_at_a_narrow_width(monkeypatch, right_aligned):
    """A long address must cost the address, never a digit of the money.

    Right-justification puts a truncation's ellipsis exactly where the aligned
    digits belong, so the label has to give way instead.
    """
    org = dict(ORG_PAYLOAD)
    org["users"] = [
        {
            "user_id": "u1",
            "user_email": "a-very-long-member-address@corporation.example",
            "current_spend": 1234.56,
            "monthly_limit": 2000.0,
            "effective_monthly_limit": 2000.0,
        },
        {
            "user_id": "u2",
            "user_email": "other@example.com",
            "current_spend": 0.5,
            "monthly_limit": 2000.0,
            "effective_monthly_limit": 2000.0,
        },
    ]
    _fake_target(monkeypatch, _BudgetTarget(budget=ME_PAYLOAD, org=org))
    from rich.console import Console

    from oh import ui

    monkeypatch.setattr(ui, "console", Console(width=80, no_color=True))

    result = CliRunner().invoke(main, ["budget", "--users"])

    assert result.exit_code == 0, result.output
    # Every figure whole: no `$1,234.…` where the aligned digits should be.
    for figure in ("$1,234.56", "$2,000.00", "$765.44", "$0.50", "$1,999.50"):
        assert figure in result.output, figure
    for line in result.output.splitlines():
        if "$" in line:
            assert "…" not in line.split("$", 1)[1], line
    right_aligned(result.output, ("SPENT", "LIMIT", "LEFT"))


def test_budget_cloud_user_rows_keep_the_lifetime_spend_in_the_json(monkeypatch):
    rows = {
        "items": [
            {
                "user_id": "u1",
                "email": "me@example.com",
                "lifetime_spend": 11.2565,
                "current_budget": 8.7364,
            }
        ],
        "spend_status": "live",
        "next_page_id": None,
    }
    _fake_target(monkeypatch, _BudgetTarget(financial=rows, credits=8.74))

    result = CliRunner().invoke(main, ["budget", "--users", "--json"])

    assert result.exit_code == 0, result.output
    users = json.loads(result.output)["users"]
    assert users[0]["lifetime_spend"] == pytest.approx(11.2565)
    assert users[0]["credits"] == pytest.approx(8.7364)


def test_budget_enterprise_user_rows_still_show_the_cycle_spend(monkeypatch):
    """The cycle figure is the console's own member table, so it stays."""
    org = dict(ORG_PAYLOAD)
    org["users"] = [
        {
            "user_id": "u1",
            "user_email": "me@example.com",
            "current_spend": 3.5,
            "monthly_limit": 20.0,
            "effective_monthly_limit": 20.0,
            "is_disabled": False,
            "is_override": False,
        }
    ]
    _fake_target(monkeypatch, _BudgetTarget(budget=ME_PAYLOAD, org=org))

    result = CliRunner().invoke(main, ["budget", "--users"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "SPENT" in flat and "LIMIT" in flat
    assert "$3.50" in flat and "$20.00" in flat


def test_budget_cloud_says_why_the_balance_is_not_the_billing_routes(monkeypatch):
    from oh.targets import AuthRejected

    _fake_target(
        monkeypatch,
        _BudgetTarget(credits=AuthRejected("credential rejected: billing is disabled", 403)),
    )

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "$8.74 USD" in flat
    assert "the credits route is not readable here" in flat


def test_budget_enterprise_block_prints_the_cycle_the_cap_and_what_is_left(monkeypatch):
    _fake_target(monkeypatch, _BudgetTarget(budget=ME_PAYLOAD, org=ORG_PAYLOAD))

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert flat.startswith("cloud · budget · cycle 2027-01-01 00:00 → 2027-02-01 00:00")
    assert "resets on day 1" in flat
    assert "me spent $3.50 · limit $20.00 · left $16.50 · 18% of budget" in flat
    assert "org spent $9.10 · limit $50.00 · left $40.90 · 18% of budget" in flat
    # The gateway's climbing cap is in the payload and must not reach the screen.
    assert "999" not in result.output


def test_budget_enterprise_says_what_both_caps_leave_available(monkeypatch):
    _fake_target(monkeypatch, _BudgetTarget(budget=ME_PAYLOAD, org=ORG_PAYLOAD))

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    # My own cap binds here (16.50 against the organization's 40.90).
    assert "available $16.50 what you can still spend" in flat
    assert flat.index("org spent") < flat.index("available $16.50")


def test_budget_enterprise_available_takes_the_organizations_cap_when_it_is_tighter(
    monkeypatch,
):
    me = dict(ME_PAYLOAD, monthly_limit=100.0, current_spend=0.0)
    org = dict(ORG_PAYLOAD, monthly_limit=50.0, current_spend=45.0)
    _fake_target(monkeypatch, _BudgetTarget(budget=me, org=org))

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "me spent $0.00 · limit $100.00 · left $100.00" in flat
    assert "org spent $45.00 · limit $50.00 · left $5.00" in flat
    # Spend stops at the organization's cap, not at my own.
    assert "available $5.00" in flat


def test_budget_enterprise_available_is_omitted_when_a_side_is_unknown(monkeypatch):
    me = dict(ME_PAYLOAD, monthly_limit=None, org_monthly_limit=None)
    _fake_target(monkeypatch, _BudgetTarget(budget=me, org=None))

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    assert "available" not in result.output


def test_budget_enterprise_available_floors_an_over_cap_side_at_zero(monkeypatch):
    me = dict(ME_PAYLOAD, monthly_limit=5.0, current_spend=5.02)
    org = dict(ORG_PAYLOAD, monthly_limit=50.0, current_spend=9.1)
    _fake_target(monkeypatch, _BudgetTarget(budget=me, org=org))

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "over by $0.02" in flat
    # A negative remaining would otherwise become the smaller figure.
    assert "available $0.00" in flat


def test_budget_json_carries_available(monkeypatch):
    _fake_target(monkeypatch, _BudgetTarget(budget=ME_PAYLOAD, org=ORG_PAYLOAD))

    result = CliRunner().invoke(main, ["--json", "budget"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["available"] == 16.5


def test_budget_enterprise_over_cap_says_over_by_rather_than_a_negative_left(monkeypatch):
    me = dict(ME_PAYLOAD, monthly_limit=5.0, current_spend=5.02, org_monthly_limit=None)
    org = dict(ORG_PAYLOAD, monthly_limit=None, current_spend=None, users_total=0)
    _fake_target(monkeypatch, _BudgetTarget(budget=me, org=org))

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "spent $5.02 · limit $5.00 · over by $0.02" in flat
    assert "100.4% of budget, over cap" in flat
    assert "left -" not in flat


def test_budget_enterprise_prints_my_block_when_the_org_policy_is_refused(monkeypatch):
    from oh.targets import AuthRejected

    _fake_target(
        monkeypatch,
        _BudgetTarget(
            budget=ME_PAYLOAD,
            org_error=AuthRejected("credential rejected: needs edit_org_settings", 403),
        ),
    )

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "me spent $3.50 · limit $20.00 · left $16.50" in flat
    # The org totals travel on `budgets/me`, so the org line survives the refusal.
    assert "org spent $9.10 · limit $50.00" in flat
    assert "reset day, unmapped spend and reconciliation are not shown" in flat


def test_budget_enterprise_lists_members_with_their_effective_limit(monkeypatch):
    me = dict(ME_PAYLOAD, is_override=True, limit_updated_at="2027-01-03T09:00:00Z")
    org = dict(
        ORG_PAYLOAD,
        users=[
            {
                "user_id": "u1",
                "user_email": "me@example.com",
                "current_spend": 4.0,
                "monthly_limit": 5.0,
                "effective_monthly_limit": 40.0,
                "is_override": True,
            },
            {
                "user_id": "u2",
                "user_email": "other@example.com",
                "current_spend": 1.0,
                "monthly_limit": 5.0,
                "effective_monthly_limit": 5.0,
            },
        ],
        users_total=2,
    )
    _fake_target(monkeypatch, _BudgetTarget(budget=me, org=org))

    result = CliRunner().invoke(main, ["budget", "--users"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "USER SPENT LIMIT LEFT NOTE" in flat
    assert "me@example.com $4.00 $40.00 $36.00 override" in flat
    assert "other@example.com $1.00 $5.00 $4.00" in flat
    assert "your limit is a per-user override" in flat
    assert "not the organization default of $5.00" in flat


def test_budget_json_carries_the_cloud_facts_under_their_own_names(monkeypatch):
    _fake_target(monkeypatch, _BudgetTarget(credits=8.74))

    result = CliRunner().invoke(main, ["budget", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["view"] == "credits"
    assert payload["credits"]["lifetime_spend"] == pytest.approx(11.25652981993599)
    assert payload["credits"]["credits"] == pytest.approx(8.74)
    assert "limit" not in payload["credits"]
    assert payload["me"] is None


def test_budget_json_carries_the_personal_and_team_lifetime_spend(monkeypatch):
    team = {
        "items": [
            {
                "user_id": "u1",
                "email": "me@example.com",
                "lifetime_spend": 11.25652981993599,
                "current_budget": 8.73641583006401,
            },
            {"user_id": "u2", "email": "other@example.com", "lifetime_spend": 4.0},
            {"user_id": "u3", "email": "null@example.com", "lifetime_spend": None},
        ],
        "spend_status": "live",
    }
    _fake_target(monkeypatch, _BudgetTarget(financial=team, credits=8.74))

    result = CliRunner().invoke(main, ["budget", "--json"])

    assert result.exit_code == 0, result.output
    credits = json.loads(result.output)["credits"]
    assert credits["lifetime_spend"] == pytest.approx(11.25652981993599)
    # The team total adds the rows that reported a figure; a null row is not a zero.
    assert credits["team_lifetime_spend"] == pytest.approx(15.25652981993599)
    # Both stay out of the table.
    flat = " ".join(CliRunner().invoke(main, ["budget"]).output.split())
    assert "lifetime spend" not in flat
    assert "15.25" not in flat


def test_budget_cloud_team_spend_reads_every_page(monkeypatch):
    """A page is not the team: the total must not be the first page's sum."""

    class PagingTarget(_BudgetTarget):
        def __init__(self):
            super().__init__(credits=8.74)
            self.pages: list[str | None] = []

        def member_financials(self, *, limit=10, page_id=None, email=None):
            self.pages.append(page_id)
            if page_id is None:
                return {
                    "items": [{"user_id": "u1", "email": "me@example.com", "lifetime_spend": 2.0}],
                    "spend_status": "live",
                    "next_page_id": "1",
                }
            return {
                "items": [{"user_id": "u2", "email": "other@example.com", "lifetime_spend": 3.0}],
                "spend_status": "live",
                "next_page_id": None,
            }

    target = PagingTarget()
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(main, ["budget", "--json"])

    assert result.exit_code == 0, result.output
    credits = json.loads(result.output)["credits"]
    assert credits["lifetime_spend"] == pytest.approx(2.0)
    assert credits["team_lifetime_spend"] == pytest.approx(5.0)
    assert target.pages == [None, "1"]


def test_budget_cloud_users_reads_the_first_page_once(monkeypatch):
    """The table and the caller's own row come from one read of page one."""
    target = _BudgetTarget(credits=8.74)
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(main, ["budget", "--users"])

    assert result.exit_code == 0, result.output
    assert target.member_calls == [(100, None, None)]
    assert "me@example.com" in result.output


def test_budget_cloud_team_total_gives_up_after_ten_pages(monkeypatch):
    """Past the page cap the team total is unknown, and the caller's own figure is not.

    The personal row is on page one, which was read: losing it with the team would
    throw away a figure the proxy did report.
    """
    pages = [
        {
            "items": [
                {
                    "user_id": "u1" if index == 0 else f"u{index + 1}",
                    "email": "me@example.com" if index == 0 else f"other{index}@example.com",
                    "lifetime_spend": 2.0,
                }
            ],
            "spend_status": "live",
            "next_page_id": str(index + 1),
        }
        for index in range(12)
    ]
    target = _BudgetTarget(financial=pages, credits=8.74)
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(main, ["budget", "--json"])

    assert result.exit_code == 0, result.output
    credits = json.loads(result.output)["credits"]
    assert credits["lifetime_spend"] == pytest.approx(2.0)
    assert credits["team_lifetime_spend"] is None
    assert len(target.member_calls) == 10
    assert "more than 10 pages" in " ".join(result.output.split())


def test_budget_cloud_without_json_does_not_walk_the_member_list(monkeypatch):
    """The team total is `--json` only, so a table run must not pay for the walk."""
    pages = [
        {
            "items": [{"user_id": "u1", "email": "me@example.com", "lifetime_spend": 2.0}],
            "spend_status": "live",
            "next_page_id": "1",
        },
        {"items": [{"user_id": "u2", "lifetime_spend": 3.0}], "next_page_id": None},
    ]
    target = _BudgetTarget(financial=pages, credits=8.74)
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    assert [call[1] for call in target.member_calls] == [None]
    assert "5.00" not in result.output


def test_budget_cloud_team_spend_is_unknown_when_the_list_is_unreadable(monkeypatch):
    from oh.targets import AuthRejected

    _fake_target(
        monkeypatch,
        _BudgetTarget(financial=AuthRejected("needs an admin or owner role", 403), credits=8.74),
    )

    result = CliRunner().invoke(main, ["budget", "--json"])

    assert result.exit_code == 0, result.output
    credits = json.loads(result.output)["credits"]
    assert credits["lifetime_spend"] is None
    assert credits["team_lifetime_spend"] is None
    assert credits["credits"] == pytest.approx(8.74)


def test_budget_help_says_the_spend_figures_are_json_only():
    result = CliRunner().invoke(main, ["budget", "--help"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "`--json` only" in flat


def test_budget_json_reports_the_cycle_block_and_never_the_gateway_cap(monkeypatch):
    _fake_target(monkeypatch, _BudgetTarget(budget=ME_PAYLOAD, org=ORG_PAYLOAD))

    result = CliRunner().invoke(main, ["budget", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["view"] == "budget"
    assert payload["me"]["limit"] == pytest.approx(20.0)
    assert payload["me"]["left"] == pytest.approx(16.5)
    assert payload["org"]["reset_day"] == 1
    assert "team_max_budget" not in json.dumps(payload)


def test_budget_on_a_local_host_is_a_usage_error(monkeypatch):
    _fake_target(monkeypatch, _FakeTargetBase(), kind="local")

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 2, result.output
    flat = " ".join(result.output.split())
    assert "cloud concept" in flat
    assert "no budget route" in flat


def test_budget_help_says_there_is_no_conversation_list():
    result = CliRunner().invoke(main, ["budget", "--help"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "oh usage --by conversation --since mtd" in flat
    assert "no conversation list" in flat


def test_budget_says_when_the_spend_is_not_a_live_read(monkeypatch):
    me = dict(ME_PAYLOAD, spend_status="stale")
    _fake_target(monkeypatch, _BudgetTarget(budget=me, org=ORG_PAYLOAD))

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "the spend is stale — the LLM proxy last reported it at" in flat
    assert "2027-01-05 12:00" in flat


def test_budget_says_an_unreadable_spend_is_unknown_rather_than_zero(monkeypatch):
    me = dict(ME_PAYLOAD, spend_status="unavailable", current_spend=None)
    _fake_target(monkeypatch, _BudgetTarget(budget=me, org=ORG_PAYLOAD))

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "me spend unknown · limit $20.00" in flat
    # No `left` and no share: neither can be computed from an unknown spend.
    assert "0% of budget" not in flat
    assert "the spend could not be read from the LLM proxy" in flat


def test_budget_cloud_says_when_the_keys_own_row_is_missing(monkeypatch):
    other = {
        "items": [{"user_id": "u9", "email": "other@example.com", "lifetime_spend": 1.0}],
        "spend_status": "live",
    }
    _fake_target(monkeypatch, _BudgetTarget(financial=other, credits=8.74))

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "credits $8.74 USD" in flat
    assert "lifetime spend" not in flat
    assert "own row is not in the member financial list" in flat


def test_budget_fails_when_the_credential_itself_is_rejected(monkeypatch):
    """A dead key is exit 4, not a table of dashes a script would read as a budget."""
    from oh.targets import AuthRejected

    rejected = AuthRejected("credential rejected: invalid api key", 401)
    _fake_target(monkeypatch, _BudgetTarget(budget=rejected, credits=rejected))

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 4, result.output
    assert "invalid api key" in result.output


def test_budget_cloud_says_when_the_spend_read_is_stale(monkeypatch):
    """The credits view carries no observation time, so the status itself must be said."""
    stale = dict(FINANCIAL_PAYLOAD, spend_status="stale")
    _fake_target(monkeypatch, _BudgetTarget(financial=stale, credits=8.74))

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "credits $8.74 USD" in flat
    assert "the LLM proxy's spend read is stale, so the JSON spend figures can lag" in flat


def test_budget_cloud_says_when_the_spend_read_failed(monkeypatch):
    failed = dict(FINANCIAL_PAYLOAD, spend_status="unavailable")
    _fake_target(monkeypatch, _BudgetTarget(financial=failed, credits=8.74))

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "the LLM proxy's spend read failed, so the JSON spend figures are unknown" in flat


def test_budget_cloud_never_asks_the_member_route_for_a_page_it_refuses(monkeypatch):
    """`/members/financial` caps `limit` at 100, so 200 is read as 100 and said."""

    class Target(_BudgetTarget):
        def __init__(self):
            super().__init__(credits=8.74)
            self.limits = []

        def member_financials(self, *, limit=10, page_id=None, email=None):
            self.limits.append(limit)
            return super().member_financials(limit=limit, page_id=page_id, email=email)

    target = Target()
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(main, ["budget", "--users", "--limit", "200"])

    assert result.exit_code == 0, result.output
    assert target.limits and all(limit <= 100 for limit in target.limits)
    flat = " ".join(result.output.split())
    assert "returns at most 100 rows per page, so --limit 200 was read as 100" in flat


def test_budget_org_route_still_gets_the_full_page_size(monkeypatch):
    """`/budgets` takes `users_per_page` up to 1000, so the clamp must not reach it."""
    target = _BudgetTarget(budget=ME_PAYLOAD, org=ORG_PAYLOAD)
    _fake_target(monkeypatch, target)

    result = CliRunner().invoke(main, ["budget", "--users", "--limit", "200"])

    assert result.exit_code == 0, result.output
    assert target.org_calls == [(1, 200)]


def test_budget_cloud_prints_no_available_line(monkeypatch):
    """Credits are a balance, not a cap, so there is no second side to compare."""
    _fake_target(monkeypatch, _BudgetTarget(credits=8.74))

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    assert "available" not in " ".join(result.output.split())


def test_budget_enterprise_prints_no_available_line_when_one_cap_is_unknown(monkeypatch):
    me = dict(ME_PAYLOAD, org_monthly_limit=None, org_current_spend=None)
    org = dict(ORG_PAYLOAD, monthly_limit=None, current_spend=None)
    _fake_target(monkeypatch, _BudgetTarget(budget=me, org=org))

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    assert "available" not in " ".join(result.output.split())


def test_budget_enterprise_says_when_the_two_reads_disagree_about_freshness(monkeypatch):
    org = dict(ORG_PAYLOAD, spend_status="stale")
    _fake_target(monkeypatch, _BudgetTarget(budget=ME_PAYLOAD, org=org))

    result = CliRunner().invoke(main, ["budget"])

    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "which is stale where yours is live" in flat

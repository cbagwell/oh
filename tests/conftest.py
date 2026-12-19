import pytest

_ENV_VARS = (
    "OH_HOST",
    "OH_TOKEN",
    "OH_CONFIG_DIR",
    "OH_SESSION_API_KEY_PATH",
    "LOCAL_BACKEND_API_KEY",
    "AGENT_CANVAS_BACKEND",
    "XDG_CONFIG_HOME",
)


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch, tmp_path):
    """Keep the developer's shell (a real host, token or config dir) out of the tests."""
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    # Config and session-key lookups fall back to ~/.config and ~/.openhands, so
    # every test gets an empty HOME: a test that forgets to patch a loader fails
    # here instead of passing on the developer's machine and failing on CI.
    monkeypatch.setenv("HOME", str(tmp_path))

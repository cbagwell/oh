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


@pytest.fixture
def right_aligned():
    """Assert the named table columns end where their header words end.

    A left-aligned column leaves the space its short values do not use on the
    right; a right-aligned one leaves it on the left, so the cell's last
    character sits under the header's last character. Only the block of rows
    directly under the header is read, so a note below the table cannot satisfy
    the check by accident.
    """

    def check(output: str, heads: tuple[str, ...]) -> None:
        lines = output.splitlines()
        index = next(
            index for index, line in enumerate(lines) if all(head in line.split() for head in heads)
        )
        header = lines[index]
        rows: list[str] = []
        for line in lines[index + 1 :]:
            # A row is padded between columns, so it carries a run of spaces; the
            # summary count and its notes sit under the table unpadded.
            if not line.strip() or "  " not in line:
                break
            rows.append(line)
        assert rows, f"no rows under {header!r}"
        for head in heads:
            end = header.index(head) + len(head)
            # The cell ends where the header word ends, and nothing continues past
            # it: a left-aligned header would put `end` inside its column, where a
            # longer figure still has digits.
            offenders = [
                row
                for row in rows
                if len(row) < end or row[end - 1] == " " or (len(row) > end and row[end] != " ")
            ]
            assert not offenders, f"{head} is not right-aligned: {offenders}"

    return check

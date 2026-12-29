"""Regenerate `docs/conv-list-tree.svg`, the README image; every row is fabricated.

The picture is not a screen capture. It runs the real `conv list --tree` command
with a fake target in place of the network, records what it prints into a
`Console(record=True, width=100)`, and exports that as SVG — so the image cannot
drift from the command, and no real conversation id, title, workspace, model or
cost is in it.

Run from the repository root (`oh` must be importable, i.e. `uv sync` has run):

    uv run python docs/conv-list-screenshot.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from types import SimpleNamespace

from click.testing import CliRunner
from rich.console import Console

from oh import ui
from oh.cli import conv_read
from oh.config import Host
from oh.models import Conversation

#: The width the README image assumes; the column set follows `conv list`'s own
#: width gates, so this is what decides which columns are in the picture.
WIDTH = 100

#: rich's CONSOLE_SVG_FORMAT with two changes: an explicit pixel size on the root
#: element (an SVG with only a viewBox renders at 300px inside an `<img>`), and a
#: local-only font stack (a README must not fetch a font from a CDN).
SVG_FORMAT = """\
<svg class="rich-terminal" viewBox="0 0 {width} {height}" width="{width}" height="{height}" xmlns="http://www.w3.org/2000/svg">
    <!-- Generated with Rich https://www.textualize.io -->
    <style>

    @font-face {{
        font-family: "Fira Code";
        src: local("Fira Code"), local("FiraCode-Regular"), local("FiraCode-Retina");
        font-style: normal;
        font-weight: 400;
    }}
    @font-face {{
        font-family: "Fira Code";
        src: local("Fira Code Bold"), local("FiraCode-Bold");
        font-style: bold;
        font-weight: 700;
    }}

    .{unique_id}-matrix {{
        font-family: Fira Code, ui-monospace, SFMono-Regular, Menlo, Consolas,
                     "DejaVu Sans Mono", monospace;
        font-size: {char_height}px;
        line-height: {line_height}px;
        font-variant-east-asian: full-width;
    }}

    .{unique_id}-title {{
        font-size: 18px;
        font-weight: bold;
        font-family: arial;
    }}

    {styles}
    </style>

    <defs>
    <clipPath id="{unique_id}-clip-terminal">
      <rect x="0" y="0" width="{terminal_width}" height="{terminal_height}" />
    </clipPath>
    {lines}
    </defs>

    {chrome}
    <g transform="translate({terminal_x}, {terminal_y})"
       clip-path="url(#{unique_id}-clip-terminal)">
    {backgrounds}
    <g class="{unique_id}-matrix">
    {matrix}
    </g>
    </g>
</svg>
"""


def usage(prompt: int, completion: int, cache_read: int = 0) -> dict:
    """A cloud record's `metrics`, in the shape `usage_of` reads."""
    return {
        "metrics": {
            "accumulated_token_usage": {
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "cache_read_tokens": cache_read,
                "cache_write_tokens": 0,
            },
            "accumulated_cost": 0.0,
        }
    }


PARENT = "4f2a9c1e-7b3d-4c85-9a10-6d2e8f4b7c31"
CHILD = "b81c6d02-5e4a-4f19-8c73-2a0d9e5f1b64"

#: Invented. Newest first, as `conv list` returns them; the child sits under its
#: parent because that is where the parent's timestamp earned it.
CONVERSATIONS = [
    Conversation(
        id=PARENT,
        title="Add retry to the webhook sender",
        status="running",
        repo="acme/notifications",
        branch="main",
        model="anthropic/claude-sonnet-4-5",
        updated_at="2026-12-28T18:42:11Z",
        child_ids=[CHILD],
        raw=usage(152_300, 31_900, 96_000),
    ),
    Conversation(
        id=CHILD,
        title="Write tests for the retry backoff",
        status="finished",
        repo="acme/notifications",
        branch="main",
        model="anthropic/claude-sonnet-4-5",
        updated_at="2026-12-28T18:20:47Z",
        parent_id=PARENT,
        raw=usage(48_100, 13_300, 24_000),
    ),
    Conversation(
        id="2c7e5a91-0f4b-4d38-b6e2-93c15a7d8e02",
        title="Migrate the audit log to Postgres",
        status="finished",
        repo="acme/billing",
        branch="audit-postgres",
        model="openai/gpt-5.1",
        updated_at="2026-12-28T17:55:03Z",
        raw=usage(372_500, 40_400, 210_000),
    ),
    # No metrics: the TOKENS cell renders `-`, not `0`.
    Conversation(
        id="7a3f0d84-9c26-4b71-a5e8-1f6d2b93c470",
        title="Investigate flaky checkout test",
        status="error",
        repo="acme/storefront",
        branch="main",
        model="anthropic/claude-haiku-4-5",
        updated_at="2026-12-28T16:31:58Z",
        raw={},
    ),
    Conversation(
        id="e5b92c47-6a1d-4e83-9f70-4c8b2d1a6e35",
        title="Draft release notes for 0.5.0",
        status="paused",
        repo="acme/docs",
        branch="release-0.5",
        model="openai/gpt-5.1-mini",
        updated_at="2026-12-28T15:47:22Z",
        raw=usage(12_800, 3_100, 4_000),
    ),
    Conversation(
        id="1d8f4b60-2e97-4a5c-83b1-7f0e6d9c2a48",
        title="Refactor the sandbox client",
        status="idle",
        repo="acme/runner",
        branch="sandbox-client",
        model="anthropic/claude-sonnet-4-5",
        updated_at="2026-12-28T15:02:36Z",
        raw=usage(22_100, 5_400, 9_000),
    ),
    # Archived by the UI's tag, so `display_status` says `archived`.
    Conversation(
        id="c63a0e59-8d14-4b72-9a06-5e2f7c1b8d93",
        title="Backfill missing usage metrics",
        status="finished",
        repo="acme/analytics",
        branch="main",
        model="openai/gpt-5.1-mini",
        updated_at="2026-12-28T14:38:09Z",
        tags={"archived": "true"},
        raw=usage(7_200, 1_500, 2_000),
    ),
    # No execution status: the row falls back to the sandbox's, i.e. `stopped`.
    Conversation(
        id="3b7e1c95-4d28-4f60-8a13-9c5b0e7d2f46",
        title="Bump the SDK to 1.2.3",
        status=None,
        sandbox_status="paused",
        repo="acme/runner",
        branch="main",
        model="anthropic/claude-sonnet-4-5",
        updated_at="2026-12-28T14:11:41Z",
        raw=usage(1_180_000, 60_000, 720_000),
    ),
]


class FakeHost(Host):
    def __init__(self) -> None:
        super().__init__(name="cloud", kind="cloud", host="https://app.all-hands.dev")


class FakeTarget:
    """The slice of `Target` that `conv list` touches, over a fixed list."""

    HAS_REPOS = True
    HAS_SANDBOXES = True
    SERVER_FILTERS = frozenset({"title_contains", "tags", "since", "until", "repo"})
    COUNTS_SUB_CONVERSATIONS = True

    def __init__(self, items: list[Conversation]) -> None:
        self.items = items
        self.host = FakeHost()

    def __enter__(self) -> FakeTarget:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def find(self, filters, limit: int = 30) -> list[Conversation]:
        return self.items[:limit]

    def count(self, filters) -> int:
        return len(self.items)

    def resolve_id(self, value: str) -> str:
        return value


def render(title: str) -> str:
    """`conv list --tree`'s output over the fabricated list, as an SVG document."""
    recorder = Console(
        record=True,
        width=WIDTH,
        force_terminal=True,
        color_system="truecolor",
        theme=ui.THEME,
        highlight=False,
        soft_wrap=False,
    )
    ui.console = recorder
    ui.err_console = recorder

    def resolved(host_arg: str | None) -> SimpleNamespace:
        return SimpleNamespace(host=FakeHost())

    def target_for(host: Host, client: object = None) -> FakeTarget:
        return FakeTarget(CONVERSATIONS)

    # `conv list` resolves the host and opens a target itself; stand in for both
    # so the command runs its own path with nothing to talk to.
    conv_read.load_resolved = resolved
    conv_read.targets.target_for = target_for

    result = CliRunner().invoke(
        conv_read.conv_list, ["--limit", "8", "--tree"], obj={"json": False}
    )
    if result.exception:
        raise result.exception
    svg = recorder.export_svg(title=title, code_format=SVG_FORMAT)
    # rich's default unique_id hashes the content, so every edit would renumber
    # every class in the file; one fixed id keeps a diff readable.
    return _round_canvas(re.sub(r"terminal-\d+", "oh-terminal", svg))


def _round_canvas(svg: str) -> str:
    """Fractional pixel sizes are legal, but they make the canvas size fuzzy."""
    match = re.search(r'width="([\d.]+)" height="([\d.]+)"', svg)
    if match is None:
        return svg
    width, height = (round(float(value)) for value in match.groups())
    return svg[: match.start()] + f'width="{width}" height="{height}"' + svg[match.end() :]


def main(out: Path) -> None:
    out.write_text(render("oh conv list --tree"), encoding="utf-8")
    print(f"wrote {out} ({out.stat().st_size} bytes)")


if __name__ == "__main__":
    default = Path(__file__).with_name("conv-list-tree.svg")
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else default)

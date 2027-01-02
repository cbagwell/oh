"""Presentation helpers: gh-style, rich when attached to a terminal."""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from rich.console import Console
from rich.markup import escape as escape_markup
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

THEME = Theme(
    {
        "ok": "green",
        "warn": "yellow",
        "err": "red",
        "dim": "dim",
        "key": "cyan",
        "host": "bold",
    }
)

# gh's palette, applied to the same jobs: identifiers you retype are cyan, live
# work is green, work in flight is yellow, breakage is red, and anything settled
# recedes into grey. Timestamps use the same 256-colour grey (242) gh does.
ID_STYLE = "cyan"
META_STYLE = "grey42"
#: Data that is not what the reader probably assumes, e.g. an API key with no org
#: binding (it follows the account's current organization rather than being pinned).
ATTENTION_STYLE = "yellow"

STATUS_STYLES = {
    "running": "green",
    "starting": "yellow",
    "paused": "yellow",
    "stopped": "yellow",
    "waiting_for_confirmation": "yellow",
    "waiting": "yellow",
    "finished": "dim",
    "idle": "dim",
    "archived": "dim",
    "missing": "dim",
    "deleted": "dim",
    "error": "red",
    "stuck": "red",
    "failed": "red",
    # API keys (`oh key list`): a live credential, one that is not yet valid,
    # and one that no longer works and is worth deleting.
    "active": "green",
    "pending": "yellow",
    "expired": "red",
}


def status_style(status: str | None) -> str:
    """Style for a lifecycle status, matched case-insensitively; unknown -> unstyled."""
    return STATUS_STYLES.get((status or "").strip().lower(), "")


def health_style(health: str | None) -> str:
    """`auth list`'s HEALTH cell: ok is green, an error is red, a date is grey."""
    text = (health or "").strip()
    if text.startswith("error"):
        return "red"
    if text == "ok" or text.startswith("ok "):
        return "green"
    if text in ("never", ""):
        return "dim"
    return META_STYLE


def term_width() -> int:
    """Terminal width. `COLUMNS` wins; piped output is wide so nothing truncates."""
    env = os.environ.get("COLUMNS")
    if env and env.isdigit():
        return int(env)
    if not sys.stdout.isatty():
        return 200
    return shutil.get_terminal_size((80, 24)).columns


def terminal_width(stream=None) -> int | None:
    """Columns of the terminal this process is attached to, or None.

    `stdout` may be a pipe (a pager, a file), so ask the terminal itself:
    `stderr` first, which `oh … | less` leaves attached, then `/dev/tty`.
    """
    stream = stream if stream is not None else sys.stderr
    try:
        if stream.isatty():
            return os.get_terminal_size(stream.fileno()).columns
    except (OSError, ValueError):
        pass
    try:
        with open("/dev/tty", "rb") as tty:
            return os.get_terminal_size(tty.fileno()).columns
    except OSError:
        return None


def make_console(stderr: bool = False, *, width: int | None = None, force: bool = False) -> Console:
    env_force = os.environ.get("FORCE_COLOR") or os.environ.get("CLICOLOR_FORCE")
    no_color = os.environ.get("NO_COLOR") is not None
    return Console(
        theme=THEME,
        highlight=False,
        soft_wrap=False,
        width=width if width is not None else term_width(),
        stderr=stderr,
        # An explicit `-T` outranks NO_COLOR: no_colour still means
        # no colour, but the view is drawn for a terminal (width, footer) anyway.
        force_terminal=True if force or (env_force and not no_color) else None,
        no_color=no_color,
    )


console = make_console()
err_console = make_console(stderr=True)
#: Set by `force_terminal()`: stdout is drawn for a terminal even though it is a pipe.
FORCED_TERMINAL = False


def force_terminal() -> None:
    """Draw as if stdout were a terminal (`-T`/`--tty`).

    `oh conv logs … | less -R` pipes stdout, so rich would drop colour and
    `term_width()` would assume 200 columns — a view drawn for a terminal nobody
    is looking at. Measure the terminal the pager draws on instead.
    """
    global console, err_console, FORCED_TERMINAL
    width = terminal_width() or term_width()
    console = make_console(width=width, force=True)
    err_console = make_console(stderr=True, width=width, force=True)
    FORCED_TERMINAL = True


def escape(text: object) -> str:
    """Server-supplied text, safe to interpolate into a markup string."""
    return escape_markup(str(text))


@dataclass(frozen=True)
class Col:
    """A table column. `width` pins it; omit it for the flexible column.

    `justify="right"` is for a column of numbers, so their last digits line up:
    the header follows the column. Values are formatted as they were, never
    padded to a common precision, so `-` and `<$0.0001` keep their meaning and a
    decimal-comma locale still lines up.
    """

    header: str
    width: int | None = None
    justify: str = "left"


# A cell is plain text (escaped, so server markup is inert), `(text, style)`, or
# a prebuilt `Text` when the styling is not uniform (e.g. a highlighted match).
Cell = str | tuple[str, str] | Text


def _cell(value: Cell) -> str | Text:
    if isinstance(value, Text):
        return value
    if isinstance(value, tuple):
        text, style = value
        return Text(str(text), style=style)
    return escape_markup(str(value))


def cell(text: str, style: str = "", *, placeholder: str = "-") -> Cell:
    """A styled cell, except a bare placeholder, which recedes into grey.

    A cyan `-` reads like a value that happens to be a dash; grey says "nothing
    here" the way gh's empty cells do.
    """
    return (text, "dim" if text == placeholder else style)


def table(
    cols: Sequence[Col],
    rows: Iterable[Sequence[Cell]],
    width: int | None = None,
    *,
    stderr: bool = False,
) -> None:
    grid = Table(
        box=None,
        header_style="dim underline",
        pad_edge=False,
        padding=(0, 1),
        show_edge=False,
        expand=False,
    )
    for col in cols:
        grid.add_column(
            col.header,
            no_wrap=True,
            overflow="ellipsis",
            width=col.width,
            justify=col.justify,
        )
    for row in rows:
        grid.add_row(*[_cell(cell) for cell in row])

    sink = err_console if stderr else console
    if width and width > sink.width:
        # Explicit `--wide`: let the line be as long as the content needs and let
        # the terminal wrap, rather than ellipsising columns to fit.
        original = sink.width
        sink.width = width
        try:
            sink.print(grid)
        finally:
            sink.width = original
        return
    sink.print(grid)


def natural_width(cols: Sequence[Col], flexible: int) -> int:
    """Width needed to render `cols` with `flexible` characters in the wide column."""
    return sum(col.width or 0 for col in cols) + 2 * len(cols) + flexible


def budget(cols: Sequence[Col], minimum: int = 12) -> int:
    """Characters left for the flexible column once fixed widths and gutters are paid.

    `padding=(0, 1)` costs 2 characters per column, so the table fits exactly and
    rich never has to shrink (and therefore never ellipsises) a fixed column.
    """
    fixed = sum(col.width or 0 for col in cols) + 2 * len(cols)
    return max(minimum, console.width - fixed - 1)


def success(message: str) -> None:
    """A success line. `message` may use our theme tags; escape data with `escape`."""
    console.print(f"[ok]✓[/] {message}")


def failure(message: str) -> None:
    err_console.print(f"[err]✗[/] {message}")


def warn(message: str) -> None:
    err_console.print(f"[warn]![/] {message}")


def note(message: str) -> None:
    console.print(f"[dim]- {message}[/]")


def hint(message: str) -> None:
    """A follow-up line under a table, e.g. how to reach truncated rows."""
    console.print(f"[warn]{message}[/]")


def summary(message: str) -> None:
    """How many conversations a table holds, directly under it.

    No blank line, unlike `notes`: the count belongs to the rows, and a gap
    would make it read as commentary about something else. Highlighting off, so
    the figure is not the one word on the line that is not dim.
    """
    console.print(f"[dim]{message}[/]", highlight=False)


def notes(messages: Iterable[str | None]) -> None:
    """Follow-up notes under a table, as one block after a single blank line.

    A note that abuts the table reads as another row, so the blank line is what
    says it is commentary — the rule the money caveat already follows. One blank
    line covers the whole block, and a call with nothing to say prints nothing.
    """
    lines = [message for message in messages if message]
    if not lines:
        return
    console.print()
    for message in lines:
        hint(message)


def highlight(text: str, needle: str, *, base: str = "", match: str = "bold yellow") -> Text:
    """`text` with every case-insensitive occurrence of `needle` picked out.

    `base` styles the rest of the line; the match keeps its own style rather than
    inheriting `base`, so a dim snippet still shows a bright hit.
    """
    result = Text()
    if not needle:
        result.append(text, style=base)
        return result
    lowered, target = text.lower(), needle.lower()
    start = 0
    while True:
        index = lowered.find(target, start)
        if index < 0:
            result.append(text[start:], style=base)
            return result
        result.append(text[start:index], style=base)
        result.append(text[index : index + len(needle)], style=match)
        start = index + len(needle)


def masked(secret: str | None) -> str:
    if not secret:
        return "(none)"
    if len(secret) <= 10:
        return "****"
    return f"{secret[:4]}…{secret[-4:]}"

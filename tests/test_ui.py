import os
from io import StringIO

from rich.console import Console

from oh import ui


def _capture(monkeypatch, width: int) -> StringIO:
    out = StringIO()
    monkeypatch.setattr(
        ui, "console", Console(width=width, file=out, force_terminal=False, no_color=True)
    )
    return out


def test_id_column_survives_narrow_width(monkeypatch):
    out = _capture(monkeypatch, 40)
    cols = [ui.Col("ID", width=8), ui.Col("TITLE")]
    ui.table(cols, [["68c7d7ad", "t" * ui.budget(cols)]])

    rendered = out.getvalue()
    assert "68c7d7ad" in rendered
    assert "…" not in rendered.split("68c7d7ad")[1].split("\n")[0][:8]


def test_budget_accounts_for_padding(monkeypatch):
    _capture(monkeypatch, 80)
    cols = [ui.Col("ID", width=8), ui.Col("TITLE")]
    # 80 - (8 fixed) - (2 padding * 2 columns) - 1 slack
    assert ui.budget(cols) == 80 - 8 - 4 - 1


def test_budget_has_a_floor(monkeypatch):
    _capture(monkeypatch, 20)
    cols = [ui.Col("ID", width=8), ui.Col("TITLE")]
    assert ui.budget(cols) >= 12


def test_a_numeric_column_right_aligns_under_its_header(monkeypatch):
    """Numbers end where their header ends, and a short value pads on the left.

    The values are formatted as they were: alignment moves the text, it never
    pads a figure to a common precision.
    """
    out = _capture(monkeypatch, 40)
    ui.table(
        [ui.Col("NAME"), ui.Col("TOKENS", justify="right")],
        [["a", "1.2K"], ["bb", "123.45M"]],
    )

    header, *rows = out.getvalue().splitlines()
    # The column is the widest value's seven characters, so the six-character
    # header sits one character in from the edge and every number is flush with it.
    assert header == "NAME   TOKENS"
    assert rows == ["a        1.2K", "bb    123.45M"]


def test_a_numeric_column_is_as_wide_as_its_widest_value(monkeypatch):
    """Widest value wins; the header only sets a floor. Not a fixed guess."""
    narrow = _capture(monkeypatch, 40)
    ui.table([ui.Col("NAME"), ui.Col("TOKENS", justify="right")], [["a", "1K"]])
    wide = _capture(monkeypatch, 40)
    ui.table([ui.Col("NAME"), ui.Col("TOKENS", justify="right")], [["a", "123.45M"]])

    narrow_header = narrow.getvalue().splitlines()[0]
    wide_header = wide.getvalue().splitlines()[0]
    # "TOKENS" is six wide, so it holds the column at six until a value beats it.
    assert narrow_header == "NAME  TOKENS"
    assert wide_header == "NAME   TOKENS"
    assert len(wide_header) == len(narrow_header) + 1


def test_term_width_honours_columns_env(monkeypatch):
    monkeypatch.setenv("COLUMNS", "97")
    assert ui.term_width() == 97


class _Tty:
    """The least a stream needs to be measured as a terminal."""

    def __init__(self, columns: int) -> None:
        self.columns = columns

    def isatty(self) -> bool:
        return True

    def fileno(self) -> int:
        return 1


def test_terminal_width_measures_the_attached_terminal(monkeypatch):
    monkeypatch.setattr(ui.os, "get_terminal_size", lambda fd: os.terminal_size((123, 40)))
    assert ui.terminal_width(_Tty(123)) == 123


def test_force_terminal_draws_for_the_terminal_behind_a_pipe(monkeypatch, capsys):
    monkeypatch.setattr(ui, "console", ui.console)
    monkeypatch.setattr(ui, "err_console", ui.err_console)
    monkeypatch.setattr(ui, "FORCED_TERMINAL", False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(ui, "terminal_width", lambda: 99)

    ui.force_terminal()
    ui.table([ui.Col("STATUS", width=8)], [[("running", "green")]])

    assert ui.console.width == 99
    assert ui.console.is_terminal
    assert ui.FORCED_TERMINAL is True
    assert "\x1b[32mrunning" in capsys.readouterr().out


def test_force_terminal_without_a_terminal_keeps_the_columns_width(monkeypatch):
    monkeypatch.setattr(ui, "console", ui.console)
    monkeypatch.setattr(ui, "err_console", ui.err_console)
    monkeypatch.setattr(ui, "FORCED_TERMINAL", False)
    monkeypatch.setattr(ui, "terminal_width", lambda: None)
    monkeypatch.setenv("COLUMNS", "64")

    ui.force_terminal()

    assert ui.console.width == 64


def _forced(monkeypatch) -> StringIO:
    """A console that emits colour even though the test is not a terminal."""
    out = StringIO()
    monkeypatch.setattr(
        ui, "console", Console(width=120, file=out, force_terminal=True, no_color=False)
    )
    return out


def test_status_style_follows_the_lifecycle():
    assert ui.status_style("running") == "green"
    assert ui.status_style("RUNNING") == "green"
    assert ui.status_style("paused") == "yellow"
    assert ui.status_style("waiting_for_confirmation") == "yellow"
    assert ui.status_style("error") == "red"
    assert ui.status_style("stuck") == "red"
    assert ui.status_style("finished") == "dim"
    # A status this build has never heard of stays plain rather than guessing.
    assert ui.status_style("brand-new-state") == ""
    assert ui.status_style(None) == ""


def test_health_style_reads_auth_list_cells():
    assert ui.health_style("ok") == "green"
    assert ui.health_style("ok (v1.73.1)") == "green"
    assert ui.health_style("error: 401 Unauthorized") == "red"
    assert ui.health_style("never") == "dim"
    assert ui.health_style("2026-12-17T03:58:38Z") == ui.META_STYLE


def test_cell_dims_a_bare_placeholder():
    assert ui.cell("-", ui.ID_STYLE) == ("-", "dim")
    assert ui.cell("acme/api", ui.ID_STYLE) == ("acme/api", ui.ID_STYLE)


def test_styled_cells_colour_only_when_the_terminal_supports_it(monkeypatch):
    out = _forced(monkeypatch)
    ui.table([ui.Col("STATUS", width=8)], [[("running", "green")]])

    assert "\x1b[32mrunning" in out.getvalue()


def test_tuple_cells_are_literal_text(monkeypatch):
    out = _capture(monkeypatch, 60)
    ui.table([ui.Col("TITLE")], [[("[red]not markup[/]", "green")]])

    assert "[red]not markup[/]" in out.getvalue()


def test_highlight_picks_out_every_occurrence_and_keeps_the_base_out_of_it():
    text = ui.highlight("needle and NEEDLE", "needle", base="dim")

    assert text.plain == "needle and NEEDLE"
    assert [span.style for span in text.spans] == ["bold yellow", "dim", "bold yellow"]


def test_highlight_without_a_needle_is_the_plain_text():
    assert ui.highlight("nothing to see", "").plain == "nothing to see"
    assert ui.highlight("nothing to see", "").spans == []

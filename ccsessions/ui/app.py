from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable

from rich.console import Group
from rich.markdown import Markdown
from rich.markup import escape
from rich.padding import Padding
from rich.style import Style
from rich.text import Text
from rich.theme import Theme as RichTheme
from textual import events, work
from textual.app import App, ComposeResult
from textual.color import Color as TextualColor
from textual.binding import Binding
from textual.containers import Container, Horizontal, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.theme import Theme as TextualTheme
from textual.widgets import Button, DataTable, Footer, Header, Input, Static
from textual.worker import get_current_worker

from ..core.aliases import ProjectAliases
from ..core.cache import TokenCache
from ..core.discovery import discover_projects
from ..core.export import MARKDOWN, RAW, ExportError, export_session
from ..core.manage import (
    ManageError,
    archive_project,
    archive_session,
    delete_project,
    delete_session,
    restore_project,
    restore_session,
)
from ..core.models import Project, Session, TokenStats
from ..core.parser import read_conversation_tail
from ..core.resume import ResumeRequest, build_resume_command
from .. import __version__
from ..core.settings import load_settings, save_settings
from ..core.update import is_newer, latest_version, upgrade_command
from ..core.watch import LiveDoc, WatchError, gitignore_hint, has_live_doc, live_doc_path


# explicit pygments style for fenced code blocks (empty = follow the app
# theme); any name from `pygments.styles.get_all_styles()` works
CODE_THEME_OVERRIDE = os.environ.get("CCSESSIONS_CODE_THEME", "")

# explicit Textual theme (empty = last theme saved from the palette (p), or ansi-dark)
APP_THEME_OVERRIDE = os.environ.get("CCSESSIONS_THEME", "")


def _footer_key_render(self) -> Text:
    """Lowercase footer label with its key letter coloured, keys joined by
    " - " (quit - resume - ...).

    Keys absent from their label (/, ctrl+r ...) stay in
    front of it, as Textual draws them.
    """
    try:
        if not self.description:
            return _default_footer_key_render(self)
        key = self.key_display
        key_style = self.get_component_rich_style("footer-key--key")
        description_style = self.get_component_rich_style("footer-key--description")
        padding = self.get_component_styles("footer-key--description").padding
        description = self.description.lower()
        label = Text(
            " " * padding.left + description + " " * padding.right,
            style=description_style,
        )
        index = description.find(key.lower()) if len(key) == 1 else -1
        if index >= 0:
            start = padding.left + index
            label.stylize(key_style, start, start + 1)
        else:
            label = Text.assemble((key + " ", key_style), label)
        if (
            self.parent is not None
            and self.parent.children.index(self) > 0
            and not self.has_class("-command-palette")  # docked apart, on the right
        ):
            label = Text.assemble(("- ", description_style), label)
        label.stylize_before(self.rich_style)
        return label
    except Exception:  # a default footer beats a crash in a private API
        return _default_footer_key_render(self)


# Footer builds FooterKey itself with no hook, so the render is
# patched; recheck when upgrading Textual (written against 8.2.8).
# FooterKey lives in a private module: if it moves, keep Textual's footer
try:
    from textual.widgets._footer import FooterKey
except ImportError:
    pass
else:
    _default_footer_key_render = FooterKey.render
    FooterKey.render = _footer_key_render


def _eye_glyphs() -> tuple[str, str]:
    """Glyphs for the live-document column: (following, file only).

    Plain Unicode by default so the app looks right in any terminal;
    CCSESSIONS_NERD_FONT=1 switches to the Nerd Fonts eye, and either glyph
    can be overridden outright.
    """
    nerd = os.environ.get("CCSESSIONS_NERD_FONT", "").lower() not in ("", "0", "false", "no")
    on = os.environ.get("CCSESSIONS_EYE") or ("\U000f06d0" if nerd else "◉")
    off = os.environ.get("CCSESSIONS_EYE_OFF") or ("\U000f06d0" if nerd else "◌")
    return on, off


EYE_ON, EYE_OFF = _eye_glyphs()


def _auto_refresh_seconds() -> float:
    """Rescan interval in seconds; 0 disables auto-refresh."""
    try:
        value = float(os.environ.get("CCSESSIONS_REFRESH_SECONDS", "10"))
    except ValueError:
        return 10.0
    return max(0.0, value)

# Textual ships Nord but only in the dark. Its own colours are tuned for a
# dark page — #88C0D0 and #81A1C1 wash out on light paper — so the accents
# here are Nord's darker readings, the ones a light Nord terminal uses, and
# the three greys come from the palette's Snow Storm end.
NORD_LIGHT = TextualTheme(
    name="nord-light",
    primary="#5374B3",
    secondary="#287F92",
    accent="#986393",
    success="#4E8044",
    warning="#AE7500",
    error="#BE525A",
    foreground="#3B4252",
    background="#E5E9F0",
    surface="#ECEFF4",
    panel="#D8DEE9",
    boost="#D8DEE9",
    dark=False,
)

# app theme -> closest built-in pygments style for fenced code blocks
PYGMENTS_FOR_THEME = {
    "nord": "nord",
    "gruvbox": "gruvbox-dark",
    "dracula": "dracula",
    "monokai": "monokai",
    "tokyo-night": "one-dark",
    "catppuccin-mocha": "one-dark",
    "catppuccin-latte": "default",
    "solarized-light": "solarized-light",
    "textual-dark": "one-dark",
    "textual-light": "default",
    "nord-light": "default",
    "flexoki": "one-dark",
}


def code_theme_for(theme_name: str, dark: bool, override: str = "") -> str:
    """Pick a pygments style: explicit override wins, then a per-theme match,
    then a dark/light fallback."""
    if override:
        return override
    mapped = PYGMENTS_FOR_THEME.get(theme_name)
    if mapped:
        return mapped
    return "nord" if dark else "default"


def fmt_tokens(t: TokenStats) -> str:
    total = t.total
    if total >= 1_000_000:
        return f"{total / 1_000_000:.1f}M"
    if total >= 1_000:
        return f"{total / 1_000:.1f}k"
    return str(total)


def fmt_date(dt: datetime | None) -> str:
    if dt is None:
        return "-"
    try:
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return "-"


def number_color(warning: str | None) -> str:
    """Theme color for counts and totals, which are data rather than alarms.

    They have always been the warning yellow, but `warning` names a *role*:
    the light ANSI theme maps it to bright red, which turns every count into
    an alarm and, at contrast 2.84 against a light terminal background, is
    also the least legible color we draw. ANSI themes therefore keep the
    terminal's own yellow, which carries on light and dark backgrounds alike;
    RGB themes define a yellow of their own and are left alone.
    """
    if not warning or warning.startswith("ansi"):
        return "ansi_yellow"
    return warning


def rich_color(theme_color: str | None, fallback: str) -> str:
    """Translate a Textual theme color into a Rich-parsable style color.

    Theme colors are either hex strings (pass through) or "ansi_*" names,
    which Rich spells without the prefix (ansi_green -> green).
    """
    if not theme_color:
        return fallback
    if theme_color.startswith("ansi_"):
        return theme_color[len("ansi_"):]
    return theme_color


def stamp_label(local: datetime) -> str:
    """Time alone for today's entries, date and time for older ones.

    The preview scrolls to the newest entry, so a day separator at the top of
    the block is easy to miss — an entry from another day has to carry its
    own date to be readable where the eye actually lands.
    """
    if local.date() == datetime.now().astimezone().date():
        return f"{local:%H:%M}"
    return f"{local:%Y-%m-%d %H:%M}"


def short_path(path: str) -> str:
    home = str(Path.home())
    if path == home:
        return "~"
    if path.startswith(home + "/"):
        return "~/" + path[len(home) + 1 :]
    return path


@dataclass
class RangeSelection:
    """A lazygit-style range: from `anchor` to the cursor, both inclusive.

    Items are tracked by key (session id, project directory), not by row,
    so a rescan that reorders the list keeps the range on the same items.
    `sticky` comes from `v` and survives plain moves; a range started with
    Shift lasts until the cursor moves without it (`cursor` is where the
    last Shift move landed).
    """

    anchor: object
    sticky: bool
    cursor: object = None


def successor_key(old_keys: list, row: int, alive: set) -> object | None:
    """Where the cursor goes when the list is rebuilt.

    The item it was on if that survived, else the next survivor below it,
    else the nearest one above — so deleting a row (or a range ending at
    `row`) lands on the item after it instead of jumping to the top.
    """
    if not 0 <= row < len(old_keys):
        return None
    for key in old_keys[row:]:
        if key in alive:
            return key
    for key in reversed(old_keys[:row]):
        if key in alive:
            return key
    return None


def bullet_list(titles: list[str], limit: int = 5) -> str:
    lines = [f"  • {t[:50]}" for t in titles[:limit]]
    if len(titles) > limit:
        lines.append(f"  … and {len(titles) - limit} more")
    return "\n".join(lines)


def plural(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


class ConfirmScreen(ModalScreen[bool]):
    """Modal confirmation for destructive operations (y/n)."""

    DEFAULT_CSS = """
    ConfirmScreen {
        align: center middle;
    }

    #dialog {
        width: 70;
        height: auto;
        padding: 1 2;
        border: round $error;
        background: $surface;
    }

    #dialog-message {
        margin-bottom: 1;
    }

    #dialog-buttons {
        height: auto;
        align-horizontal: center;
    }

    #dialog-buttons Button {
        margin: 0 2;
    }
    """

    BINDINGS = [
        Binding("y", "confirm", "Yes"),
        Binding("n,escape", "cancel", "No"),
    ]

    def __init__(self, message: str) -> None:
        super().__init__()
        self._message = message

    def compose(self) -> ComposeResult:
        with Container(id="dialog"):
            yield Static(self._message, id="dialog-message", markup=False)
            with Horizontal(id="dialog-buttons"):
                yield Button("Yes (y)", variant="error", id="yes")
                yield Button("No (n)", id="no")

    def on_mount(self) -> None:
        self.query_one("#no", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


class FilterInput(Input):
    """Filter bar input; Escape clears the filter and hides the bar."""

    class Cancelled(Message):
        pass

    BINDINGS = [Binding("escape", "cancel", "Clear filter", show=False)]

    def action_cancel(self) -> None:
        self.post_message(self.Cancelled())


class RenameScreen(ModalScreen[str | None]):
    """Prompt for a project alias. Empty input restores the default name."""

    DEFAULT_CSS = """
    RenameScreen {
        align: center middle;
    }

    #rename-dialog {
        width: 70;
        height: auto;
        padding: 1 2;
        border: round $accent;
        background: $surface;
    }

    #rename-hint {
        color: $text-muted;
        margin-bottom: 1;
    }
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, default_name: str, current_alias: str) -> None:
        super().__init__()
        self._default_name = default_name
        self._current_alias = current_alias

    def compose(self) -> ComposeResult:
        with Container(id="rename-dialog"):
            yield Static(f"Alias for “{self._default_name}”", id="rename-title", markup=False)
            yield Static(
                "Enter = save · Escape = cancel · empty = restore default name",
                id="rename-hint",
            )
            yield Input(value=self._current_alias, placeholder=self._default_name)

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ExportScreen(ModalScreen[tuple[str, str] | None]):
    """Ask for a destination path and a format; returns (path, format)."""

    DEFAULT_CSS = """
    ExportScreen {
        align: center middle;
    }

    #export-dialog {
        width: 76;
        height: auto;
        padding: 1 2;
        border: round $accent;
        background: $surface;
    }

    #export-hint {
        color: $text-muted;
        margin-bottom: 1;
    }

    #export-buttons {
        height: auto;
        margin-top: 1;
        align-horizontal: center;
    }

    #export-buttons Button {
        margin: 0 2;
    }
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title: str) -> None:
        super().__init__()
        self._title = title

    def compose(self) -> ComposeResult:
        with Container(id="export-dialog"):
            yield Static(f"Export “{self._title}”", id="export-title", markup=False)
            yield Static(
                "Enter = export as Markdown · Tab → buttons to pick a format · Esc = cancel\n"
                "A directory (or “.”) gets an auto-generated filename",
                id="export-hint",
            )
            yield Input(value=".", placeholder="destination path", id="export-path")
            with Horizontal(id="export-buttons"):
                yield Button("Markdown", variant="primary", id="fmt-md")
                yield Button("Raw JSONL", id="fmt-raw")

    def on_mount(self) -> None:
        self.query_one("#export-path", Input).focus()

    @property
    def _path(self) -> str:
        return self.query_one("#export-path", Input).value

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.dismiss((self._path, MARKDOWN))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss((self._path, RAW if event.button.id == "fmt-raw" else MARKDOWN))

    def action_cancel(self) -> None:
        self.dismiss(None)


class FitTable(DataTable):
    """The column keyed "fit" takes the width the other columns leave, elided."""

    FIT_MIN = 15  # below this the table scrolls sideways rather than show a stub

    # hooks DataTable's private sizing pass (Textual 8.x); recheck on upgrade
    def _update_dimensions(self, new_rows: Iterable) -> None:
        super()._update_dimensions(new_rows)  # measures the other columns first
        fit = self.columns.get("fit")
        if fit is None:
            return
        others = sum(c.get_render_width(self) for k, c in self.columns.items() if k != "fit")
        # reserve the vertical scrollbar only when the rows overflow (row height 1)
        # self.size is the content box already: border/padding are excluded
        bar = self.styles.scrollbar_size_vertical
        if self.row_count <= self.size.height - self.header_height:
            bar = 0
        room = self.size.width - bar
        width = max(self.FIT_MIN, room - others - 2 * self.cell_padding)
        if fit.auto_width or fit.width != width:
            fit.auto_width, fit.width = False, width
            self._clear_caches()
            # recompute virtual_size now: a deferred rerun waits for an idle that
            # may never come after the last resize, leaving a stale h-scrollbar
            super()._update_dimensions(())

    def on_resize(self, _: events.Resize) -> None:
        self._require_update_dimensions = True


class RangeTable(FitTable):
    """DataTable that can paint a contiguous range of rows as selected.

    The range is drawn as a row style, under the cells, so their own colours
    (live dot, eye, counts) survive and the cursor bar still shows on top.
    """

    COMPONENT_CLASSES = DataTable.COMPONENT_CLASSES | {"datatable--selected"}

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._selected_rows: frozenset[int] = frozenset()

    def set_selected_rows(self, rows: range | frozenset[int]) -> None:
        rows = frozenset(rows)
        if rows == self._selected_rows:
            return
        self._selected_rows = rows
        # rendered rows are cached without the row style in their key
        self._clear_caches()
        self.refresh()

    def _get_row_style(self, row_index: int, base_style: Style) -> Style:
        # private DataTable hook (Textual 8.2.8): recheck when upgrading
        style = super()._get_row_style(row_index, base_style)
        if row_index in self._selected_rows:
            style += self.get_component_styles("datatable--selected").rich_style
        return style


class CCSessionsApp(App):
    """Four panes (projects / sessions / details / conversation) + resume."""

    COMMAND_PALETTE_BINDING = "p"

    # terminal width at which the layout switches to the "wide" variant
    WIDE_BREAKPOINT = 140

    CSS = """
    Screen {
        background: $surface;
    }

    #main {
        height: 1fr;
    }

    /* each pane is a separate tile with a rounded border and in-border title */
    #projects-table, #sessions-table, #info-scroll, #conv-scroll {
        border: round $primary;
        border-title-color: $text-muted;
    }

    /* pane holding focus — class toggled in _highlight_focused_pane();
       ids plus the class, or the id rule above wins and it never shows */
    #projects-table.active, #sessions-table.active,
    #info-scroll.active, #conv-scroll.active {
        border: round $accent;
        border-title-color: $accent;
        border-title-style: bold;
    }

    /* #group = Projects + #sub(Sessions, Details); Conversation stays separate.
       Wide terminal: #group forms the left column (P/S/D stacked),
       Conversation takes the whole right half. */
    Screen.-wide #main { layout: horizontal; }
    Screen.-wide #group { layout: vertical; width: 50%; height: 100%; }
    Screen.-wide #projects-table { height: 40%; width: 100%; }
    Screen.-wide #sub { layout: vertical; height: 1fr; width: 100%; }
    Screen.-wide #sessions-table { height: 40%; width: 100%; }
    Screen.-wide #info-scroll { height: 1fr; width: 100%; }
    Screen.-wide #conv-scroll { width: 1fr; height: 100%; }

    /* Narrow terminal (half screen): #group forms the top half
       (Projects on the left, Sessions above Details on the right),
       Conversation takes the full-width bottom half. */
    Screen.-narrow #main { layout: vertical; }
    Screen.-narrow #group { layout: horizontal; height: 50%; width: 100%; }
    Screen.-narrow #projects-table { width: 40%; height: 100%; }
    Screen.-narrow #sub { layout: vertical; width: 1fr; height: 100%; }
    Screen.-narrow #sessions-table { height: 50%; width: 100%; }
    Screen.-narrow #info-scroll { height: 1fr; width: 100%; }
    Screen.-narrow #conv-scroll { width: 100%; height: 1fr; }

    /* Cursor bar stays neutral so per-cell colors (live dot, eye) survive on
       the highlighted row — with an accent bar, a green eye on green would
       vanish. Focus is signalled by the brighter bar plus the pane border. */
    DataTable > .datatable--cursor {
        background: $panel;
        color: $text;
    }

    /* The selected row goes uniform (cell colours cannot survive a solid bar
       in a 16-colour palette — measured), and grey carries light text far
       better than the accent colour does: contrast 5.46 versus 1.51. */
    DataTable:focus > .datatable--cursor {
        background: ansi_bright_black;
        color: $text;
        text-style: bold;
    }

    /* A themed light palette can mix its own colours, so the bar is a wash of
       the accent over the page — a selection, not a hole in it. 30% lands at
       1.41 against the page, next to the 1.49 a macOS selection has; the panel
       tone alone would be 1.11, which is barely there, and the grey the ANSI
       themes are stuck with is 6.06. */
    Screen:light DataTable:focus > .datatable--cursor {
        background: $primary 30%;
        color: $text;
    }

    /* Terminal palettes have nothing lighter than a light background: all
       sixteen slots must stay legible on light paper. There is no soft tone to
       reach for, so these keep the grey, which at least carries its text. */
    Screen:ansi:light DataTable:focus > .datatable--cursor {
        background: ansi_bright_black;
    }

    /* Light themes get thin bars — on a light page a two-cell bar is a stripe. */
    Screen:light DataTable,
    Screen:light #info-scroll,
    Screen:light #conv-scroll {
        scrollbar-size-vertical: 1;
    }

    /* Zebra striping is a hint on a dark page and a set of bands on a light
       one: measured off a render, the rows alternate #E3E6EB and #F1F2F5,
       which the eye reads as stripes across the panel. Light themes get one
       even surface instead — the same $surface the Details and Conversation
       panes sit on, so the four panes read as one sheet rather than two
       darker rectangles beside two lighter ones. */
    Screen:light DataTable,
    Screen:light DataTable > .datatable--odd-row,
    Screen:light DataTable > .datatable--even-row {
        background: $surface;
    }

    /* Textual tints a focused widget with 5% of the foreground. On a dark page
       that is a hint; on a light one it greys the whole pane — measured, the
       focused table renders #DCE0E8 where the unfocused one renders #E5E9F0.
       The border and the cursor bar already say which pane has focus. */
    Screen:light DataTable:focus,
    Screen:light #info-scroll:focus,
    Screen:light #conv-scroll:focus {
        background-tint: transparent;
    }

    /* The themed thumb lands at 1.86 against the page and all but vanishes;
       the ANSI blue it replaced was 2.84 and shouted. 70% of the accent sits
       between them at 2.42 — visible at a glance, quiet up close. */
    Screen:light DataTable,
    Screen:light #info-scroll,
    Screen:light #conv-scroll {
        scrollbar-color: $primary 70%;
        scrollbar-color-hover: $primary 85%;
        scrollbar-color-active: $primary;
    }

    /* Textual paints the trough with ansi_white and the thumb with
       ansi_bright_blue, both chosen for a dark page. On a light terminal the
       trough comes out darker than the page it runs down, so it goes away
       entirely, and the thumb drops to the quietest slot there is. */
    Screen:ansi:light DataTable,
    Screen:ansi:light #info-scroll,
    Screen:ansi:light #conv-scroll {
        scrollbar-background: transparent;
        scrollbar-background-hover: transparent;
        scrollbar-background-active: transparent;
        scrollbar-corner-color: transparent;
        scrollbar-color: ansi_bright_white;
        scrollbar-color-hover: ansi_bright_white;
        scrollbar-color-active: ansi_white;
    }

    /* Rows in a range selection (v, Shift+arrows). The accent rather than
       the primary: light themes already draw the cursor bar in $primary. */
    DataTable > .datatable--selected {
        background: $accent 25%;
    }

    /* Terminal palettes cannot blend, so the range takes a solid slot. */
    Screen:ansi DataTable > .datatable--selected {
        background: ansi_blue;
    }

    /* column labels are chrome, not data — cyan/nord8 reads lighter than the
       pane-title blue, so headers stay distinct from the focus indicators.
       The underline spans the cell padding too, so it reads as a rule under
       the whole header row instead of a separate ---- line. */
    DataTable > .datatable--header {
        background: $boost;
        color: $secondary;
        text-style: bold underline;
    }

    /* $boost lifts the header off a dark page but resolves to nothing in a
       themed light palette, which would leave the header flush with the rows.
       The page tone stands a shade back from $surface instead, so the header
       separates from the data the way $boost does in the dark. */
    Screen:light DataTable > .datatable--header {
        background: $background;
    }

    #preview-content, #conversation-content {
        padding: 0 1;
        height: auto;
    }

    #filter-input {
        display: none;
        height: 1;
        border: none;
        padding: 0 1;
        background: $boost;
    }

    #status {
        height: 1;
        background: $boost;
        color: $text-muted;
        padding: 0 1 0 0;  /* left edge in line with the footer keys */
    }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("r", "resume", "Resume"),
        Binding("c", "copy_resume", "Copy command"),
        Binding("a", "archive", "Archive"),
        Binding("a", "restore", "Restore"),
        Binding("d", "delete", "Delete"),
        Binding("n", "rename", "Rename"),
        Binding("e", "export", "Export"),
        Binding("l", "watch", "Live doc"),
        Binding("w", "watch", "Live doc", show=False),  # former key
        Binding("/", "filter", "Filter"),
        Binding("ctrl+r", "refresh", "Refresh", show=False),
        # Textual's usual palette key, beside COMMAND_PALETTE_BINDING
        Binding("ctrl+p", "command_palette", "Palette", show=False),
        Binding("tab", "focus_next", "Next pane", show=False),
        Binding("shift+tab", "focus_previous", "Previous pane", show=False),
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        # range selection, as in lazygit
        Binding("v", "toggle_range", "Range select", show=False),
        Binding("shift+down,J", "extend_down", "Extend selection down", show=False),
        Binding("shift+up,K", "extend_up", "Extend selection up", show=False),
        Binding("escape", "clear_range", "Clear selection", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.projects: list[Project] = []
        self._cache = TokenCache()
        self._aliases = ProjectAliases()
        self._project_filter = ""
        self._session_filter = ""
        self._filter_target = "projects"
        self._preview_key: tuple[str, object] | None = None
        # live documents kept up to date while this app runs, by session id
        self._watches: dict[str, LiveDoc] = {}
        # snapshots of the currently displayed (filtered) rows
        self._vprojects: list[Project] = []
        self._vsessions: list[Session] = []
        # range selections, by table id
        self._ranges: dict[str, RangeSelection] = {}

    def compose(self) -> ComposeResult:
        yield Header()
        with Container(id="main"):
            with Container(id="group"):
                yield RangeTable(
                    id="projects-table",
                    cursor_type="row",
                    zebra_stripes=True,
                )
                with Container(id="sub"):
                    yield RangeTable(
                        id="sessions-table",
                        cursor_type="row",
                        zebra_stripes=True,
                    )
                    with VerticalScroll(id="info-scroll"):
                        yield Static("", id="preview-content", markup=True)
            with VerticalScroll(id="conv-scroll"):
                yield Static("", id="conversation-content", markup=False)
        yield FilterInput(id="filter-input")
        # markup off: these carry session titles and paths, never markup,
        # so square brackets in a name must survive instead of being parsed
        yield Static("", id="status", markup=False)
        yield Footer()

    def on_resize(self, event: events.Resize) -> None:
        wide = event.size.width >= self.WIDE_BREAKPOINT
        self.screen.set_class(wide, "-wide")
        self.screen.set_class(not wide, "-narrow")

    def on_mount(self) -> None:
        self.title = "Claude Code Sessions"
        self.sub_title = f"v{__version__}"  # replaced if a newer release exists
        self.register_theme(NORD_LIGHT)
        # precedence: env var > theme saved from a previous run > default
        requested = APP_THEME_OVERRIDE or load_settings().get("theme") or "ansi-dark"
        try:
            self.theme = requested
        except Exception:
            self.theme = "ansi-dark"  # unknown theme name — fall back
        self._apply_markdown_styles()
        ptable = self.query_one("#projects-table", DataTable)
        # live marker sits in the name cell: one space instead of two paddings
        ptable.add_column("  Project", key="fit")
        ptable.add_columns("Sessions", "Tokens")
        ptable.border_title = "Projects"
        stable = self.query_one("#sessions-table", DataTable)
        stable.add_column("  ")  # status marker + watch eye share one cell
        stable.add_column("Title", key="fit")
        stable.add_columns("Msgs", "Tokens", "Modified")
        stable.border_title = "Sessions"
        self.query_one("#info-scroll").border_title = "Details"
        self.query_one("#conv-scroll").border_title = "Conversation"
        self.action_refresh()
        ptable.focus()
        if load_settings().get("check_updates", False):
            self._check_update()
        self.watch(self.screen, "focused", self._highlight_focused_pane)
        interval = _auto_refresh_seconds()
        if interval:
            self.set_interval(interval, self._tick_refresh)
        # live documents need a tighter loop than the session list
        self.set_interval(2.0, self._tick_watches)
        # re-render the details pane when the theme changes (palette, p)
        self.watch(self, "theme", self._on_theme_changed, init=False)

    def _apply_markdown_styles(self) -> None:
        """Pin Rich markdown styles (bullets, inline code) to the theme palette.

        Rich's defaults use ANSI-named colors resolved through app.console,
        which Textual maps differently per theme — pinning explicit palette
        colors keeps them deterministic across theme switches.
        """
        pal = self._palette()
        if getattr(self, "_md_styles_pushed", False):
            self.console.pop_theme()
        self.console.push_theme(
            RichTheme(
                {
                    "markdown.code": f"bold {pal['secondary']}",
                    "markdown.item.bullet": f"bold {pal['number']}",
                    "markdown.item.number": f"bold {pal['number']}",
                }
            )
        )
        self._md_styles_pushed = True

    def _on_theme_changed(self) -> None:
        # remember the choice (palette, p) for the next run
        settings = load_settings()
        settings["theme"] = self.theme
        save_settings(settings)
        self._apply_markdown_styles()
        # DataTable caches rendered rows, so a theme switch leaves stale
        # colors behind — rebuild both tables, keeping the cursor in place
        ptable = self.query_one("#projects-table", DataTable)
        stable = self.query_one("#sessions-table", DataTable)
        prow, srow = ptable.cursor_row, stable.cursor_row
        self._refresh_projects_table()
        if 0 <= prow < ptable.row_count:
            ptable.move_cursor(row=prow)
        if 0 <= srow < stable.row_count:
            stable.move_cursor(row=srow)
        self._update_preview(self._current_session(), force=True)

    def action_refresh(self) -> None:
        self._set_status("Scanning...")
        self._scan()

    def _tick_refresh(self) -> None:
        """Periodic rescan — silent, and paused while a dialog or filter is in use."""
        if len(self.screen_stack) > 1:  # a modal is open
            return
        if isinstance(self.focused, Input):  # typing in the filter bar
            return
        # a thread cannot be stopped, so `exclusive` alone would stack slow scans
        if any(w.group == "scan" and w.is_running for w in self.workers):
            return
        self._scan()

    @work(thread=True, group="update")
    def _check_update(self) -> None:
        latest = latest_version()
        if latest and is_newer(latest, __version__):
            self.call_from_thread(
                setattr, self, "sub_title", f"v{latest} available — {upgrade_command()}"
            )

    @work(thread=True, exclusive=True, group="scan")
    def _scan(self) -> None:
        """Disk scan off the UI thread — the interface stays responsive."""
        started = time.monotonic()
        projects = discover_projects(cache=self._cache)
        # superseded by a newer scan: applying this one could undo a fresher result,
        # and saving would race the newer scan on the cache's .tmp file
        if get_current_worker().is_cancelled:
            return
        self._aliases.apply(projects)
        self._cache.prune({str(s.jsonl_path) for p in projects for s in p.sessions})
        self._cache.save()
        elapsed = time.monotonic() - started
        self.call_from_thread(self._apply_projects, projects, elapsed)

    def _apply_projects(self, projects: list[Project], elapsed: float) -> None:
        self.projects = projects
        self._refresh_projects_table()
        all_sessions = [s for p in self.projects for s in p.sessions]
        live_count = sum(1 for s in all_sessions if s.is_live)
        active = sum(1 for s in all_sessions if not (s.is_archived or s.is_missing))
        archived = sum(1 for s in all_sessions if s.is_archived)
        missing = sum(1 for s in all_sessions if s.is_missing)
        extras = []
        if archived:
            extras.append(f"+{archived} archived")
        if missing:
            extras.append(f"+{missing} no file")
        proj_archived = sum(1 for p in self.projects if p.is_archived)
        proj_label = f"{len(self.projects) - proj_archived} projects" + (
            f" (+{proj_archived} archived)" if proj_archived else ""
        )
        self._set_status(
            f"{proj_label} - {active} sessions"
            + (f" ({', '.join(extras)})" if extras else "")
            + f" - {live_count} live"
            + f" - scan {elapsed:.1f}s"
        )

    def _muted_hex(self) -> str | None:
        """Theme-matched muted gray (foreground blended toward background).

        None for ANSI themes, where blending is impossible — callers fall
        back to the terminal's bright_black.
        """
        th = self.current_theme
        fg, bg = th.foreground, th.background
        if not fg or not bg or fg.startswith("ansi") or bg.startswith("ansi"):
            return None
        try:
            return TextualColor.parse(fg).blend(TextualColor.parse(bg), 0.55).hex
        except Exception:
            return None

    def _palette(self) -> dict[str, str]:
        """Rich-safe colors from the active theme for table/conversation content."""
        th = self.current_theme
        return {
            "success": rich_color(th.success, "green"),
            "warning": rich_color(th.warning, "yellow"),
            "number": rich_color(number_color(th.warning), "yellow"),
            "error": rich_color(th.error, "red"),
            "primary": rich_color(th.primary, "cyan"),
            "secondary": rich_color(th.secondary, "magenta"),
            "accent": rich_color(th.accent, "blue"),
            "text": rich_color(th.foreground, "white"),
            "muted": self._muted_hex() or "bright_black",
        }

    def _visible_projects(self) -> list[Project]:
        q = self._project_filter.lower()
        if not q:
            return self.projects
        return [
            p
            for p in self.projects
            if q in p.display_name.lower()
            or q in p.project_path.lower()
            or q in p.alias.lower()
        ]

    def _visible_sessions_of(self, project: Project) -> list[Session]:
        q = self._session_filter.lower()
        if not q:
            return project.sessions
        return [
            s
            for s in project.sessions
            if q in s.display_title.lower()
            or q in s.first_prompt.lower()
            or q in s.session_id.lower()
        ]

    def _update_filter_titles(self) -> None:
        ptable = self.query_one("#projects-table", DataTable)
        stable = self.query_one("#sessions-table", DataTable)
        for table, name, query in (
            (ptable, "Projects", self._project_filter),
            (stable, "Sessions", self._session_filter),
        ):
            title = f"{name} · /{query}" if query else name
            rows = self._range_rows(table)
            if rows is not None:
                title += f" · {len(rows)} selected"
            table.border_title = title

    def _refresh_projects_table(self) -> None:
        table = self.query_one("#projects-table", DataTable)
        pal = self._palette()
        self._update_filter_titles()
        # encoded_dir, not project_path: a Claude worktree's sessions carry the
        # main checkout's cwd, so two projects can share the same path
        old_dirs = [p.encoded_dir for p in self._vprojects]
        prev_row, scroll_y = table.cursor_row, table.scroll_y
        table.clear()
        self._vprojects = self._visible_projects()
        # the project under the cursor, or its neighbour if it is gone (deleted)
        target_dir = successor_key(
            old_dirs, prev_row, {p.encoded_dir for p in self._vprojects}
        )
        for p in self._vprojects:
            active = [s for s in p.sessions if not (s.is_archived or s.is_missing)]
            archived = [s for s in p.sessions if s.is_archived or s.is_missing]
            all_archived = not active
            if p.is_archived:
                live = Text("▪", style=pal["error"])
            elif p.has_live:
                live = Text("●", style=pal["success"])
            else:
                live = Text(" ")
            name_style = f"{pal['muted']} italic" if all_archived else f"bold {pal['primary']}"
            name = Text.assemble(
                live,
                " ",
                (p.display_name, name_style),
                no_wrap=True,
                overflow="ellipsis",
            )
            sess_label = (
                f"{len(active)}"
                if not archived
                else f"{len(active)}+{len(archived)}"
            )
            count = Text(sess_label, style=pal["number"], justify="right")
            tok_style = pal["muted"] if all_archived else pal["secondary"]
            tokens = Text(fmt_tokens(p.total_tokens), style=tok_style, justify="right")
            table.add_row(name, count, tokens)
        if table.row_count:
            row = 0
            if target_dir is not None:
                for i, p in enumerate(self._vprojects):
                    if p.encoded_dir == target_dir:
                        row = i
                        break
            table.move_cursor(row=row)
            if target_dir is not None:
                self._keep_scroll(table, scroll_y, moved=row != prev_row)
            self._sync_range(table)
            self._show_sessions_for(row)
        else:
            self._sync_range(table)
            self._update_sessions_table([])
            self._update_preview(None)

    def _show_sessions_for(self, project_idx: int) -> None:
        if 0 <= project_idx < len(self._vprojects):
            sessions = self._visible_sessions_of(self._vprojects[project_idx])
            self._update_sessions_table(sessions)
            # the table may have restored a previous selection — follow it
            stable = self.query_one("#sessions-table", DataTable)
            row = stable.cursor_row if 0 <= stable.cursor_row < len(sessions) else 0
            self._update_preview(sessions[row] if sessions else None)
        else:
            self._update_sessions_table([])
            self._update_preview(None)

    def _watch_state(self, session: Session) -> str:
        """'live' (updating now), 'idle' (following, session stopped),
        'stale' (file on disk, nobody updating) or '' (no document)."""
        if session.session_id in self._watches:
            return "live" if session.is_live else "idle"
        return "stale" if has_live_doc(session) else ""

    def _watch_eye(self, session: Session, pal: dict[str, str]) -> Text:
        state = self._watch_state(session)
        if state == "live":
            return Text(EYE_ON, style=pal["success"])
        if state == "idle":
            return Text(EYE_ON, style=pal["number"])
        if state == "stale":
            # blue rather than grey: a muted glyph vanishes into the cursor bar
            return Text(EYE_OFF, style=pal["primary"])
        return Text(" ")

    def _update_sessions_table(self, sessions: list[Session]) -> None:
        table = self.query_one("#sessions-table", DataTable)
        pal = self._palette()
        # remember what was selected so a rebuild (refresh, filter) keeps it
        old_sids = [s.session_id for s in self._vsessions]
        prev_row, scroll_y = table.cursor_row, table.scroll_y
        table.clear()
        self._vsessions = sessions
        # the session under the cursor, or its neighbour if it is gone (deleted);
        # after a switch of project no old id survives and the cursor starts on top
        target_sid = successor_key(old_sids, prev_row, {s.session_id for s in sessions})
        for s in sessions:
            if s.is_missing:
                marker = Text("✕", style=pal["muted"])
            elif s.is_archived:
                marker = Text("▪", style=pal["error"])
            elif s.is_live:
                marker = Text("●", style=pal["success"])
            else:
                marker = Text(" ")
            inactive = s.is_missing or s.is_archived
            desc_raw = s.display_title.replace("\n", " ").strip() or s.session_id
            if inactive:
                desc_style = pal["muted"]
            elif s.is_sidechain:
                desc_style = f"{pal['muted']} italic"
            elif s.is_live:
                desc_style = f"bold {pal['text']}"
            else:
                desc_style = pal["text"]
            desc = Text(desc_raw, style=desc_style, no_wrap=True, overflow="ellipsis")
            count_style = pal["muted"] if inactive else pal["number"]
            count = Text(str(s.message_count), style=count_style, justify="right")
            tok_style = pal["muted"] if inactive else pal["secondary"]
            tok_text = "-" if s.is_missing else fmt_tokens(s.tokens)
            tokens = Text(tok_text, style=tok_style, justify="right")
            modified = Text(fmt_date(s.modified), style=pal["muted"])
            icons = Text.assemble(marker, self._watch_eye(s, pal))
            table.add_row(icons, desc, count, tokens, modified)
        if target_sid is not None:
            for row, s in enumerate(sessions):
                if s.session_id == target_sid:
                    table.move_cursor(row=row)
                    self._keep_scroll(table, scroll_y, moved=row != prev_row)
                    break
        self._sync_range(table)

    def _keep_scroll(self, table: DataTable, scroll_y: float, moved: bool) -> None:
        """clear() snaps a table back to the top: put the view back where the
        user left it, so a rebuild (auto-refresh) never scrolls the list."""

        def restore() -> None:
            table.scroll_to(y=scroll_y, animate=False, immediate=True)
            if moved:  # the selection was re-sorted: bring it into view
                table.move_cursor(row=table.cursor_row)

        # now, so no frame paints at the top, and again once Textual has run its
        # queued scroll-to-cursor
        table.scroll_to(y=scroll_y, animate=False, immediate=True)
        table.call_after_refresh(restore)

    def _update_preview(self, session: Session | None, force: bool = False) -> None:
        # skip re-rendering (and re-reading the transcript) when nothing changed,
        # so auto-refresh never scrolls the conversation pane under your hands
        key = (session.session_id, session.modified) if session else None
        if not force and key == self._preview_key:
            return
        self._preview_key = key

        self._update_conversation(session)
        widget = self.query_one("#preview-content", Static)
        if session is None:
            widget.update("[dim]No session selected[/dim]")
            return

        # colors follow the active Textual theme instead of being hardcoded;
        # plain names (red, cyan…) in Textual markup would be vivid web colors
        th = self.current_theme
        c_success = th.success or "ansi_green"
        c_warning = th.warning or "ansi_yellow"
        c_number = number_color(th.warning)
        c_error = th.error or "ansi_red"
        c_primary = th.primary or "ansi_cyan"
        c_secondary = th.secondary or "ansi_magenta"
        c_accent = th.accent or "ansi_blue"
        c_text = th.foreground or "ansi_default"
        c_muted = self._muted_hex() or "ansi_bright_black"

        if session.is_missing:
            state = f"[{c_muted}]✕ JSONL file not on this machine — cannot resume[/]"
        elif session.is_archived:
            state = f"[{c_error}]▪ archived (a = restore)[/]"
        elif session.is_live:
            state = f"[{c_success}]● live[/]"
        else:
            # a stopped session is a neutral state, not something to warn about
            state = f"[{c_muted}]○ inactive[/]"
        sidechain = f"  [{c_muted}](sidechain)[/]" if session.is_sidechain else ""
        branch = (
            f"  [{c_secondary}]⎇ {escape(session.git_branch)}[/]"
            if session.git_branch
            else ""
        )

        # title line only when the session actually has a summary
        title_line = (
            f"[bold {c_primary}]{escape(session.summary)}[/]\n" if session.summary else ""
        )
        first_prompt = session.first_prompt.strip()
        if not first_prompt:
            first_prompt = "(none)"
        # truncate very long first prompt for preview
        if len(first_prompt) > 600:
            first_prompt = first_prompt[:597] + "..."

        cwd_exists = bool(session.project_path) and Path(session.project_path).is_dir()
        if session.is_archived or session.is_missing:
            resume_line = ""
        else:
            cmd = build_resume_command(
                ResumeRequest(session_id=session.session_id, cwd=session.project_path)
            )
            warn = (
                f"\n[{c_warning}]⚠ project directory no longer exists — no cd[/]"
                if not cwd_exists
                else ""
            )
            resume_line = (
                f"\n[bold]Resume command[/bold] [{c_muted}](c = copy to clipboard)[/]"
                f"{warn}\n"
                f"[{c_primary}]{escape(cmd)}[/]\n"
            )

        watch_state = self._watch_state(session)
        if watch_state:
            label = {
                "live": f"[{c_success}]◉ updating[/]",
                "idle": f"[{c_number}]◉ following (session stopped)[/]",
                "stale": f"[{c_muted}]◌ file only — not updating[/]",
            }[watch_state]
            watch_line = (
                f"\n[bold]Live document[/bold] [{c_muted}](l = toggle)[/]\n"
                f"{label}\n"
                f"[{c_primary}]{escape(str(live_doc_path(session)))}[/]\n"
            )
        else:
            watch_line = ""

        t = session.tokens
        text = (
            f"{title_line}"
            f"{state}{sidechain}{branch}\n\n"
            f"[{c_muted}]ID:[/]  [{c_text}]{session.session_id}[/]\n"
            f"[{c_muted}]CWD:[/] [{c_text}]{escape(short_path(session.project_path))}[/]"
            f"{'' if cwd_exists else f' [{c_warning}](does not exist)[/]'}\n"
            f"[{c_muted}]Created:[/]  [{c_text}]{fmt_date(session.created)}[/]\n"
            f"[{c_muted}]Modified:[/] [{c_text}]{fmt_date(session.modified)}[/]\n"
            f"[{c_muted}]Messages:[/] [{c_number}]{session.message_count}[/]\n"
            f"\n"
            f"[bold]Tokens[/bold]\n"
            f"  [{c_success}]input:[/]       [{c_text}]{t.input:>12,}[/]\n"
            f"  [{c_secondary}]output:[/]      [{c_text}]{t.output:>12,}[/]\n"
            f"  [{c_primary}]cache read:[/]  [{c_text}]{t.cache_read:>12,}[/]\n"
            f"  [{c_accent}]cache write:[/] [{c_text}]{t.cache_write:>12,}[/]\n"
            f"  [bold]Σ total:[/]     [bold {c_number}]{t.total:>12,}[/]\n"
            f"{resume_line}"
            f"{watch_line}"
            f"\n"
            f"[bold]First prompt[/bold]\n"
            f"[{c_text}]{escape(first_prompt)}[/]"
        )
        widget.update(text)

    def _update_conversation(self, session: Session | None) -> None:
        widget = self.query_one("#conversation-content", Static)
        scroll = self.query_one("#conv-scroll", VerticalScroll)
        if session is None:
            widget.update(Text("No session selected", style="dim"))
            return
        if session.is_missing:
            widget.update(
                Text(
                    "✕ JSONL file not on this machine — conversation preview unavailable",
                    style=self._palette()["muted"],
                )
            )
            return
        entries = read_conversation_tail(session.jsonl_path)
        if not entries:
            widget.update(Text("(empty conversation)", style="dim"))
            return
        pal = self._palette()
        parts: list[Text | Padding] = []
        prev_day = None
        for role, text, ts in entries:
            local = ts.astimezone() if ts is not None else None
            if local is not None and local.date() != prev_day:
                # sessions are often resumed days later — mark where each day starts
                if prev_day is not None:
                    parts.append(Text(""))
                parts.append(Text(f"── {local:%Y-%m-%d} ──", style=pal["accent"]))
                prev_day = local.date()
            stamp = f"  {stamp_label(local)}" if local is not None else ""
            if role == "tool":
                parts.append(Text(f"  ⚙ {text}", style=pal["muted"]))
                continue
            if role == "command":
                parts.append(Text(f"  ⌘ {text}", style=f"bold {pal['muted']}"))
                continue
            if role == "command-output":
                if len(text) > 400:
                    text = text[:397] + "..."
                parts.append(Padding(Text(text, style=pal["muted"]), (0, 0, 1, 4)))
                continue
            if len(text) > 1500:
                text = text[:1497] + "..."
            if role == "user":
                # user prompts as plain text — markdown silently drops raw
                # tags/pseudo-HTML, and fidelity matters more here
                parts.append(
                    Text.assemble(("▌ You", f"bold {pal['primary']}"), (stamp, pal["primary"]))
                )
                parts.append(Padding(Text(text, style=pal["text"]), (0, 0, 1, 2)))
            else:
                code_theme = code_theme_for(
                    self.theme or "", self.current_theme.dark, CODE_THEME_OVERRIDE
                )
                parts.append(
                    Text.assemble(("▌ Claude", f"bold {pal['success']}"), (stamp, pal["success"]))
                )
                parts.append(Padding(Markdown(text, code_theme=code_theme), (0, 0, 1, 2)))
        widget.update(Group(*parts))
        # show the end of the conversation — that's where the freshest context is
        self.call_after_refresh(scroll.scroll_end, animate=False)

    def _highlight_focused_pane(self) -> None:
        focused = self.focused
        for widget_id in ("#projects-table", "#sessions-table", "#info-scroll", "#conv-scroll"):
            widget = self.query_one(widget_id)
            widget.set_class(widget is focused, "active")
        self.refresh_bindings()

    def _set_status(self, msg: str) -> None:
        try:
            self.query_one("#status", Static).update(msg)
        except Exception:
            pass

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        # read the table's live cursor instead of the event payload: clear() and
        # move_cursor() queue events that arrive with an already-stale row
        table = event.data_table
        sel = self._ranges.get(table.id or "")
        if sel is not None and not sel.sticky and self._cursor_key(table) != sel.cursor:
            del self._ranges[table.id or ""]  # moved without Shift, as in lazygit
        self._sync_range(table)
        if table.id == "projects-table":
            self._show_sessions_for(table.cursor_row)
        elif table.id == "sessions-table":
            if 0 <= table.cursor_row < len(self._vsessions):
                self._update_preview(self._vsessions[table.cursor_row])
        # the footer label of `a` (Archive/Restore) depends on the selection
        self.refresh_bindings()

    def action_cursor_down(self) -> None:
        focused = self.focused
        if isinstance(focused, DataTable):
            focused.action_cursor_down()
        elif isinstance(focused, VerticalScroll):
            focused.scroll_down(animate=False)

    def action_cursor_up(self) -> None:
        focused = self.focused
        if isinstance(focused, DataTable):
            focused.action_cursor_up()
        elif isinstance(focused, VerticalScroll):
            focused.scroll_up(animate=False)

    # --- range selection -------------------------------------------------

    def _items_of(self, table: DataTable) -> list:
        return self._vprojects if table.id == "projects-table" else self._vsessions

    @staticmethod
    def _key_of(item: Project | Session) -> object:
        return item.encoded_dir if isinstance(item, Project) else item.session_id

    def _cursor_key(self, table: DataTable) -> object | None:
        items = self._items_of(table)
        if 0 <= table.cursor_row < len(items):
            return self._key_of(items[table.cursor_row])
        return None

    def _range_rows(self, table: DataTable) -> range | None:
        sel = self._ranges.get(table.id or "")
        if sel is None:
            return None
        items = self._items_of(table)
        if not 0 <= table.cursor_row < len(items):
            return None
        for i, item in enumerate(items):
            if self._key_of(item) == sel.anchor:
                lo, hi = sorted((i, table.cursor_row))
                return range(lo, hi + 1)
        return None

    def _sync_range(self, table: DataTable) -> None:
        """Repaint the range; drop it when its anchor left the list."""
        if self._range_rows(table) is None:
            self._ranges.pop(table.id or "", None)
        rows = self._range_rows(table)
        if isinstance(table, RangeTable):
            table.set_selected_rows(rows or frozenset())
        self._update_filter_titles()

    def _range_table(self) -> DataTable | None:
        focused = self.focused
        if isinstance(focused, DataTable) and focused.id in ("projects-table", "sessions-table"):
            return focused
        return None

    def action_toggle_range(self) -> None:
        table = self._range_table()
        if table is None or not 0 <= table.cursor_row < len(self._items_of(table)):
            return
        sel = self._ranges.get(table.id or "")
        if sel is not None and sel.sticky:
            del self._ranges[table.id or ""]
        elif sel is not None:
            sel.sticky = True  # a Shift range made sticky
        else:
            self._ranges[table.id or ""] = RangeSelection(self._cursor_key(table), sticky=True)
        self._sync_range(table)

    def _extend(self, step: int) -> None:
        table = self._range_table()
        if table is None or not 0 <= table.cursor_row < len(self._items_of(table)):
            return
        sel = self._ranges.get(table.id or "")
        if sel is None:
            sel = RangeSelection(self._cursor_key(table), sticky=False)
            self._ranges[table.id or ""] = sel
        if step > 0:
            table.action_cursor_down()
        else:
            table.action_cursor_up()
        sel.cursor = self._cursor_key(table)
        self._sync_range(table)

    def action_extend_down(self) -> None:
        self._extend(1)

    def action_extend_up(self) -> None:
        self._extend(-1)

    def action_clear_range(self) -> None:
        table = self._range_table()
        if table is not None and self._ranges.pop(table.id or "", None) is not None:
            self._sync_range(table)

    def _clear_ranges(self) -> None:
        self._ranges.clear()
        for table_id in ("#projects-table", "#sessions-table"):
            self._sync_range(self.query_one(table_id, DataTable))

    def _range_items(self, table_id: str) -> list | None:
        """The items of a range of two or more in that table, else None."""
        table = self.query_one(table_id, DataTable)
        rows = self._range_rows(table)
        if rows is None or len(rows) < 2:
            return None
        items = self._items_of(table)
        return [items[i] for i in rows]

    def _bulk(self, items: list, op, noun: str, verb: str, skipped: str = "") -> None:
        """Run `op` on each item, then report and rescan."""
        done, errors = 0, []
        for item in items:
            try:
                op(item)
                done += 1
            except ManageError as e:
                errors.append(str(e))
        msg = f"{plural(done, noun)} {verb}"
        if skipped:
            msg += f" ({skipped})"
        if errors:
            msg += f" - {len(errors)} failed: {errors[0]}"
            self.bell()
        self._set_status(msg)
        self._clear_ranges()
        self.action_refresh()

    def _current_project(self) -> Project | None:
        ptable = self.query_one("#projects-table", DataTable)
        if 0 <= ptable.cursor_row < len(self._vprojects):
            return self._vprojects[ptable.cursor_row]
        return None

    def _current_session(self) -> Session | None:
        stable = self.query_one("#sessions-table", DataTable)
        if 0 <= stable.cursor_row < len(self._vsessions):
            return self._vsessions[stable.cursor_row]
        return None

    def _selected_session(self) -> Session | None:
        s = self._current_session()
        if s is None:
            return None
        if s.is_missing:
            self._set_status("Cannot resume — JSONL file not on this machine")
            self.bell()
            return None
        if s.is_archived:
            p = self._current_project()
            if p is not None and p.is_archived:
                self._set_status(
                    "Project is archived — restore the whole project (a on Projects pane)"
                )
            else:
                self._set_status("Session is archived — restore it first (a)")
            self.bell()
            return None
        return s

    def action_resume(self) -> None:
        s = self._selected_session()
        if s is not None:
            self.exit(ResumeRequest(session_id=s.session_id, cwd=s.project_path))

    def action_copy_resume(self) -> None:
        s = self._selected_session()
        if s is None:
            return
        cmd = build_resume_command(ResumeRequest(session_id=s.session_id, cwd=s.project_path))
        self.copy_to_clipboard(cmd)
        self._set_status(f"Copied to clipboard: {cmd}")

    def _focus_on_projects(self) -> bool:
        focused = self.focused
        return focused is not None and focused.id == "projects-table"

    def action_filter(self) -> None:
        self._filter_target = "projects" if self._focus_on_projects() else "sessions"
        inp = self.query_one("#filter-input", FilterInput)
        inp.value = (
            self._project_filter
            if self._filter_target == "projects"
            else self._session_filter
        )
        inp.placeholder = f"Filter {self._filter_target}…  (Enter = apply, Esc = clear)"
        inp.display = True
        inp.focus()

    def _apply_filter_change(self, value: str) -> None:
        ptable = self.query_one("#projects-table", DataTable)
        if self._filter_target == "projects":
            self._project_filter = value
            self._refresh_projects_table()
        else:
            self._session_filter = value
            self._update_filter_titles()
            self._show_sessions_for(ptable.cursor_row)

    def _focus_after_filter(self) -> None:
        target = "#projects-table" if self._filter_target == "projects" else "#sessions-table"
        self.query_one(target, DataTable).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "filter-input":
            self._apply_filter_change(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "filter-input":
            return
        event.input.display = False
        self._focus_after_filter()

    def on_filter_input_cancelled(self, event: FilterInput.Cancelled) -> None:
        inp = self.query_one("#filter-input", FilterInput)
        inp.value = ""  # triggers Input.Changed, which clears the filter
        inp.display = False
        self._focus_after_filter()

    def action_watch(self) -> None:
        """Toggle the live Markdown document for the selected session."""
        s = self._current_session()
        if s is None:
            return
        if s.session_id in self._watches:
            path = self._watches.pop(s.session_id).out_path
            self._set_status(f"Live doc stopped (file kept): {path}")
            self._refresh_watch_ui()
            return
        if s.is_missing:
            self._set_status("Cannot follow — transcript not on this machine")
            self.bell()
            return
        try:
            doc = LiveDoc(s)
            doc.poll(s, force=True)
        except WatchError as e:
            self._set_status(f"Live doc failed: {e}")
            self.bell()
            return
        self._watches[s.session_id] = doc
        hint = gitignore_hint(s)
        self._set_status(f"Live doc → {doc.out_path}" + (f" - {hint}" if hint else ""))
        self._refresh_watch_ui()

    def _refresh_watch_ui(self) -> None:
        """Redraw the eye column and the details pane after a watch toggle."""
        self._refresh_projects_table()
        self._update_preview(self._current_session(), force=True)

    def _tick_watches(self) -> None:
        """Refresh live documents; runs often, but only reads appended bytes."""
        if not self._watches:
            return
        sessions = {s.session_id: s for p in self.projects for s in p.sessions}
        for sid, doc in list(self._watches.items()):
            session = sessions.get(sid)
            if session is None:
                continue
            try:
                doc.poll(session)
            except WatchError as e:
                self._watches.pop(sid, None)
                self._set_status(f"Live doc stopped: {e}")

    def action_export(self) -> None:
        s = self._current_session()
        if s is None:
            return
        if s.is_missing:
            self._set_status("Cannot export — transcript not on this machine")
            self.bell()
            return

        def on_export(result: tuple[str, str] | None) -> None:
            if result is None:
                return
            path_str, fmt = result
            try:
                dest = export_session(s, path_str, fmt)
            except ExportError as e:
                self._set_status(f"Export failed: {e}")
                self.bell()
                return
            size = dest.stat().st_size / 1024
            self._set_status(f"Exported ({fmt}, {size:.0f} kB): {dest}")

        self.push_screen(ExportScreen(s.display_title[:50]), on_export)

    def action_rename(self) -> None:
        p = self._current_project()
        if p is None:
            return

        def on_rename(result: str | None) -> None:
            if result is None:
                return
            alias = result.strip()
            if alias:
                self._aliases.set(p, alias)
                msg = f"Alias set: {alias}"
            else:
                self._aliases.remove(p)
                msg = f"Alias removed — default name “{p.default_name}” restored"
            self._aliases.save()
            p.alias = alias
            self._refresh_projects_table()  # keeps the cursor on the same project
            self._set_status(msg)

        self.push_screen(RenameScreen(p.default_name, p.alias), on_rename)

    def _target_is_archived(self) -> bool:
        """Is the item `a` would act on (project or session) archived?"""
        if self._focus_on_projects():
            p = self._current_project()
            return p is not None and p.is_archived
        p = self._current_project()
        if p is not None and p.is_archived:
            return True
        s = self._current_session()
        return s is not None and s.is_archived

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        # `a` is bound twice; exactly one of archive/restore is active,
        # so the footer label follows the selected item
        if action == "archive":
            return not self._target_is_archived()
        if action == "restore":
            return self._target_is_archived()
        return True

    def action_archive(self) -> None:
        if self._focus_on_projects():
            projects = self._range_items("#projects-table")
            if projects is not None:
                ok = [p for p in projects if not (p.is_archived or p.has_live)]
                live = sum(1 for p in projects if p.has_live)
                if not ok:
                    self._set_status("Nothing to archive in the selection")
                    self.bell()
                    return
                skipped = f"{live} with a live session skipped" if live else ""
                self._bulk(ok, archive_project, "project", "archived", skipped)
                return
            p = self._current_project()
            if p is None:
                return
            if p.has_live:
                self._set_status("Project has a live session — not archiving")
                self.bell()
                return
            try:
                dest = archive_project(p)
            except ManageError as e:
                self._set_status(f"Archive failed: {e}")
                self.bell()
                return
            self._set_status(f"Project “{p.display_name}” moved to {dest.parent}")
            self.action_refresh()
            return
        sessions = self._range_items("#sessions-table")
        if sessions is not None:
            ok = [s for s in sessions if not (s.is_archived or s.is_missing or s.is_live)]
            live = sum(1 for s in sessions if s.is_live)
            if not ok:
                self._set_status("Nothing to archive in the selection")
                self.bell()
                return
            skipped = f"{live} live skipped" if live else ""
            self._bulk(ok, archive_session, "session", "archived (a = restore)", skipped)
            return
        s = self._current_session()
        if s is None:
            return
        if s.is_missing:
            self._set_status("File not on this machine — nothing to archive")
            self.bell()
            return
        if s.is_live:
            self._set_status("Session is live — not archiving")
            self.bell()
            return
        try:
            archive_session(s)
        except ManageError as e:
            self._set_status(f"Error: {e}")
            self.bell()
            return
        self._set_status(f"Session archived (a = restore): {s.display_title[:40]}")
        self.action_refresh()

    def action_restore(self) -> None:
        if self._focus_on_projects():
            projects = self._range_items("#projects-table")
            if projects is not None:
                ok = [p for p in projects if p.is_archived]
                self._bulk(ok, restore_project, "project", "restored from archive")
                return
            p = self._current_project()
            if p is None:
                return
            try:
                restore_project(p)
            except ManageError as e:
                self._set_status(f"Restore failed: {e}")
                self.bell()
                return
            self._set_status(f"Project “{p.display_name}” restored from archive")
            self.action_refresh()
            return
        p = self._current_project()
        if p is not None and p.is_archived:
            self._set_status(
                "Project is archived — restore the whole project (a on Projects pane)"
            )
            self.bell()
            return
        sessions = self._range_items("#sessions-table")
        if sessions is not None:
            ok = [s for s in sessions if s.is_archived]
            self._bulk(ok, restore_session, "session", "restored from archive")
            return
        s = self._current_session()
        if s is None:
            return
        try:
            restore_session(s)
        except ManageError as e:
            self._set_status(f"Restore failed: {e}")
            self.bell()
            return
        self._set_status(f"Session restored from archive: {s.display_title[:40]}")
        self.action_refresh()

    def action_delete(self) -> None:
        if self._focus_on_projects():
            projects = self._range_items("#projects-table")
            if projects is not None:
                self._delete_projects(projects)
                return
            p = self._current_project()
            if p is None:
                return
            if p.has_live:
                self._set_status("Project has a live session — not deleting")
                self.bell()
                return
            msg = (
                f"PERMANENTLY delete project “{p.display_name}”\n"
                f"({len(p.sessions)} sessions, {fmt_tokens(p.total_tokens)} tokens)?\n\n"
                f"If ~/.claude is synced between machines,\n"
                f"the deletion will propagate to all of them."
            )

            def on_project_confirm(ok: bool | None) -> None:
                if not ok:
                    return
                try:
                    delete_project(p)
                except ManageError as e:
                    self._set_status(f"Delete failed: {e}")
                    self.bell()
                    return
                self._set_status(f"Project “{p.display_name}” deleted")
                self.action_refresh()

            self.push_screen(ConfirmScreen(msg), on_project_confirm)
            return

        sessions = self._range_items("#sessions-table")
        if sessions is not None:
            self._delete_sessions(sessions)
            return
        s = self._current_session()
        if s is None:
            return
        if s.is_live:
            self._set_status("Session is live — not deleting")
            self.bell()
            return
        what = (
            "the index entry (the file lives on another machine — it stays there)"
            if s.is_missing
            else "the transcript and the index entry"
        )
        msg = (
            f"Delete session “{s.display_title[:50]}”?\n"
            f"This will remove {what}.\n\n"
            f"If ~/.claude is synced between machines, the change propagates."
        )

        def on_session_confirm(ok: bool | None) -> None:
            if not ok:
                return
            try:
                delete_session(s)
            except ManageError as e:
                self._set_status(f"Delete failed: {e}")
                self.bell()
                return
            self._set_status(f"Session deleted: {s.display_title[:40]}")
            self.action_refresh()

        self.push_screen(ConfirmScreen(msg), on_session_confirm)

    def _delete_projects(self, projects: list[Project]) -> None:
        ok = [p for p in projects if not p.has_live]
        live = len(projects) - len(ok)
        if not ok:
            self._set_status("Every selected project has a live session — not deleting")
            self.bell()
            return
        sessions = sum(len(p.sessions) for p in ok)
        msg = (
            f"PERMANENTLY delete {plural(len(ok), 'project')}"
            f" ({plural(sessions, 'session')})?\n"
            f"{bullet_list([p.display_name for p in ok])}\n"
            + (f"{live} with a live session will be skipped.\n" if live else "")
            + "\nIf ~/.claude is synced between machines,\n"
            "the deletion will propagate to all of them."
        )
        skipped = f"{live} with a live session skipped" if live else ""

        def on_confirm(confirmed: bool | None) -> None:
            if confirmed:
                self._bulk(ok, delete_project, "project", "deleted", skipped)

        self.push_screen(ConfirmScreen(msg), on_confirm)

    def _delete_sessions(self, sessions: list[Session]) -> None:
        ok = [s for s in sessions if not s.is_live]
        live = len(sessions) - len(ok)
        if not ok:
            self._set_status("Every selected session is live — not deleting")
            self.bell()
            return
        msg = (
            f"Delete {plural(len(ok), 'session')}?\n"
            f"{bullet_list([s.display_title.replace(chr(10), ' ') for s in ok])}\n"
            + (f"{live} live will be skipped.\n" if live else "")
            + "\nThis removes their transcripts and index entries.\n"
            "If ~/.claude is synced between machines, the change propagates."
        )
        skipped = f"{live} live skipped" if live else ""

        def on_confirm(confirmed: bool | None) -> None:
            if confirmed:
                self._bulk(ok, delete_session, "session", "deleted", skipped)

        self.push_screen(ConfirmScreen(msg), on_confirm)

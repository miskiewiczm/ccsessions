# ccsessions

A fast terminal UI for browsing, previewing, resuming and managing
[Claude Code](https://claude.com/claude-code) terminal sessions.

![ccsessions in a fullscreen terminal — wide layout with a full-height conversation pane](https://raw.githubusercontent.com/miskiewiczm/ccsessions/main/assets/ccsessions_fullscreen.png)

## Features

- **Project & session browser** — every Claude Code project on your machine,
  newest first, with live-session indicators (●), message counts and token
  usage (input / output / cache read / cache write)
- **Conversation preview** — the tail of any session rendered with roles,
  Markdown (for Claude's replies), tool calls (⚙) and slash commands (⌘),
  without opening Claude Code
- **One-key resume** — `r` replaces the TUI with `claude --resume <id>` in the
  session's working directory; `c` copies a ready
  `cd <dir> && claude --resume <id>` command to the clipboard (OSC 52)
- **Archive & delete** — move sessions out of `claude --resume` (reversibly)
  or delete them for good, per session or per project, with confirmation
  dialogs, one at a time or a selected range at once; sessions whose transcript lives on another synced machine are
  detected and marked (✕)
- **Responsive layout** — wide terminals get a side-by-side layout with a
  full-height conversation pane; narrow (half-screen) terminals get a stacked
  layout with a full-width conversation pane:

  <img src="https://raw.githubusercontent.com/miskiewiczm/ccsessions/main/assets/ccsessions_halfscreen.png" alt="ccsessions in a half-screen terminal — stacked layout with a full-width conversation pane" width="70%">
- **Export** — write a whole session to Markdown (YAML front matter with
  session metadata, then the conversation — ready for Quarto/Pandoc) or copy
  the raw JSONL transcript verbatim; existing files are never overwritten
- **Live document** — `l` keeps `_session_<id>.md` in the project directory in
  sync with a running session, so an external renderer (`quarto preview`,
  VS Code, Marked, Obsidian) can display the conversation **with LaTeX
  rendered** while you work in the terminal. Only appended bytes are read, so
  following a 300 MB transcript costs nothing
- **Fast** — token stats are cached per transcript (invalidated by
  mtime + size), scanning runs off the UI thread, and conversation previews
  read only the tail of multi-megabyte files

## Requirements

- Python ≥ 3.10
- [Claude Code](https://claude.com/claude-code) installed (`claude` on PATH —
  needed only for resuming)
- macOS or Linux (Windows untested)

## Installation

```bash
pipx install ccsessions-tui        # or: uv tool install ccsessions-tui
```

Both install the `ccsessions` command.

Or from a clone:

```bash
git clone https://github.com/miskiewiczm/ccsessions
pip install -e ccsessions
```

## Usage

```bash
ccsessions
```

| Key | Action |
| --- | --- |
| `j` / `k` / arrows | Move within the focused pane |
| `Tab` / `Shift+Tab` | Switch panes |
| `r` | Resume the selected session (in place) |
| `c` | Copy the resume command to the clipboard |
| `v` | Start / end a range selection (as in lazygit); moving extends it |
| `Shift+↑/↓` / `K` / `J` | Extend a range; a plain move ends it |
| `Esc` | Clear the range selection |
| `a` | Archive ↔ restore session · archive ↔ restore project |
| `d` | Delete session / project (with confirmation) |
| `n` | Rename project (set a display alias) |
| `e` | Export the session (Markdown or raw JSONL) |
| `l` | Follow the session in a live Markdown document (`w` also works) |
| `/` | Filter the focused list (projects or sessions) |
| `Ctrl+R` | Rescan `~/.claude` now (a rescan also runs automatically) |
| `q` | Quit |

`a` and `d` act on the **session** when the Sessions pane is focused and on
the whole **project** when the Projects pane is focused.

### Live documents

`l` toggles a live Markdown document for the selected session, written to
`_session_<session-id>.md` in that session's project directory and updated
every couple of seconds while ccsessions runs. Point any live-reloading
Markdown renderer at it — `quarto preview _session_<id>.md` renders LaTeX
with KaTeX, which is the point: formulas Claude writes in the terminal
become readable.

> **If the project is itself a Quarto project**, `quarto preview` serves the
> project's output directory and cannot reach a document sitting next to it
> (you get a 404 and a `/../` in the URL). Set `CCSESSIONS_LIVE_DIR` to a
> plain directory — e.g. `export CCSESSIONS_LIVE_DIR=~/live` — and live
> documents are written there instead.

The eye column shows the state: **◉ green** — following a running session,
**◉ yellow** — following, but the session is not running, **◌ grey** — the
file exists but nothing is updating it (from an earlier run or another
machine). With a Nerd Font in your terminal, set `CCSESSIONS_NERD_FONT=1`
for a proper eye glyph (or set `CCSESSIONS_EYE` / `CCSESSIONS_EYE_OFF` to
any characters you like). Quitting ccsessions stops all updates and leaves the files in
place; there are no background processes to track down. Add
`_session_*.md` to `.gitignore` in git repositories.

Project names default to the last component of the project's working
directory. `n` sets a purely cosmetic alias (stored in
`~/.config/ccsessions/aliases.json` — nothing under `~/.claude` is touched);
submitting an empty alias removes the entry and restores the default name.

Claude worktrees show up as projects of their own, labelled
`repo ⎇ worktree`: Claude Code gives each worktree a directory under
`~/.claude/projects`, but the sessions inside report the main checkout's
working directory, so the path alone cannot tell them apart. Aliases are keyed
by that directory, so naming one of them leaves the other rows alone.

### Configuration

- **Update check** — on launch ccsessions asks PyPI for the latest release
  and, when it is newer, shows it with the upgrade command in the header.
  Nothing is installed for you; offline, nothing is shown. Off by default:
  enable it with `"check_updates": true` in `~/.config/ccsessions/settings.json`.
  `ccsessions --version` prints the installed version.
- **Theme** — switch at runtime with `p` (or Ctrl+P) → "Change theme"; the choice is
  remembered across runs (`~/.config/ccsessions/settings.json`). The
  `CCSESSIONS_THEME` env var overrides it. The default `ansi-dark` follows
  your terminal's palette and keeps terminal transparency; RGB themes
  (`nord`, `nord-light`, `gruvbox`, `tokyo-night`, `dracula`, …) paint opaque
  backgrounds. On a light terminal prefer a light RGB theme over `ansi-light`:
  a terminal palette has no colour lighter than its own background, so the
  row cursor and scrollbars can only be drawn darker than the page.

  <img src="https://raw.githubusercontent.com/miskiewiczm/ccsessions/main/assets/ccsessions_light_fullscreen.png" alt="ccsessions with the nord-light theme in a fullscreen terminal" width="70%">

  <img src="https://raw.githubusercontent.com/miskiewiczm/ccsessions/main/assets/ccsessions_light_narrow.png" alt="ccsessions with the nord-light theme in a half-screen terminal" width="45%">
- **Code blocks** — fenced code follows the app theme with a matching
  pygments style. Set `CCSESSIONS_CODE_THEME` to pin a specific one
  (any name from `pygments.styles.get_all_styles()`).
- `CLAUDE_CONFIG_DIR` — the same variable Claude Code uses; when set, sessions are
  read from (and resumed with) that directory instead of `~/.claude`
- `CCSESSIONS_LIVE_DIR` — where live documents (`l`) are written; defaults to
  the session's own project directory. Point it at a plain directory when your
  projects are Quarto projects.
- `CCSESSIONS_REFRESH_SECONDS` — auto-refresh interval (default `10`, `0`
  disables it). Rescans keep your selection and never scroll the
  conversation pane; they pause while a dialog or the filter bar is open.
- `~/.config/ccsessions/aliases.json` — project display aliases, managed
  with the `n` key.

## How it works

ccsessions reads the data Claude Code already keeps on disk:

- `~/.claude/projects/<encoded-path>/*.jsonl` — session transcripts
- `~/.claude/projects/<encoded-path>/sessions-index.json` — session metadata
  (summaries, first prompts, message counts)
- `~/.claude/sessions/*.json` — live-session records (PID liveness is checked
  with signal 0)

Archiving a session moves its transcript into an `archived/` subdirectory of
the project folder (invisible to `claude --resume`, fully restorable).
Archiving a project moves the whole folder to `~/.claude/projects-archive/`;
archived projects stay listed (dimmed, ▪) after the active ones and can be
restored with `a`. Deleting removes the transcript and its index entry.
Token-stats caching lives in `~/.cache/ccsessions/`.

> **Note:** Claude Code automatically deletes transcripts older than its
> `cleanupPeriodDays` setting (30 days by default). If you rely on your
> session history, raise that value in `~/.claude/settings.json`.

## Privacy

Everything happens locally: ccsessions only reads files under `~/.claude/`
and writes its cache under `~/.cache/ccsessions/`. It makes no network
requests and sends nothing anywhere.

## Development

```bash
pip install -e . --group dev
pytest
```

## License

[MIT](LICENSE)

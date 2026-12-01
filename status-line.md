# status-line.py

A configurable status line for [Claude Code](https://claude.com/claude-code).
It shows things like the session name, folder, git branch, context use, model,
prompt cache, plan limits and cost, spread over up to three rows. What appears,
where, and in what order is set in a JSON file, either by hand or with a
full-screen configurator. You never need to edit the script to change the layout.

```text
🏷️ demo session | 📁 ~/src/app | 🌿 feature/login | ± ✓ | 🔀 #1234 ✓
🧠 ███░░░░░░░ 31% 62k/200k | 🤖 Opus high | 🔥 42m hit 91% miss 2 (tools_changed) | 📊 5h 24% ↻1h12m 7d 41% ↻4d | 💰 $1.23 | ✏️ +156/-23
INSERT 💭 | 🕒 11:24
```

(Shown without colors. Every section above has been turned on, so this is busier
than the default.)

## Contents

- [Requirements](#requirements)
- [Installing](#installing)
- [Command line](#command-line)
- [The config file](#the-config-file)
- [Options every section has](#options-every-section-has)
- [Sections](#sections)
- [Fitting the terminal width](#fitting-the-terminal-width)
- [The configurator](#the-configurator)
- [When something is wrong](#when-something-is-wrong)
- [How it works](#how-it-works)
- [Adding a section](#adding-a-section)

## Requirements

- **Python 3.15 or newer**, reachable as `python3.15` on your `PATH`. The script
  uses features new in 3.15, including `lazy import`, the built-in
  `frozendict` and `unicodedata.iter_graphemes`, so older versions will not run it.
  It needs only the standard library.
- **Claude Code**, which runs the script and feeds it the session data.
- **git** on the `PATH` for the `branch`, `git_status` and worktree display in
  `cwd`. Without it those sections show nothing (or `--` for `branch`).
- A terminal font with emoji, since most sections start with one. You can change
  or remove every icon.
- macOS or Linux. The configurator uses POSIX terminal control (`termios`), so it
  does not run on Windows. The status line itself might, but it is untested.

## Installing

1. Put the script somewhere permanent and make it executable. Linking it from a
   clone means `git pull` updates it:

   ```sh
   git clone https://github.com/KnightOfNight/CC-Helpers.git ~/src/CC-Helpers
   ln -s ~/src/CC-Helpers/status-line.py ~/.claude/status-line.py
   ```

2. Point Claude Code at it in `~/.claude/settings.json`:

   ```json
   "statusLine": {
     "type": "command",
     "command": "~/.claude/status-line.py",
     "refreshInterval": 3
   }
   ```

   Claude Code reruns the script after each event, such as a new message.
   `refreshInterval` (in seconds) also reruns it on a timer, which keeps the
   countdowns (cache, limit resets) and the clock current while nothing else is
   happening. If you set `"padding"` here, set the same `padding` in the config
   file so line fitting allows for it.

3. Check it, then pick your layout:

   ```sh
   ~/.claude/status-line.py --demo        # draws the status line with sample data
   ~/.claude/status-line.py --configure   # pick sections, order and options
   ```

Without a config file the script uses a built-in one-row layout:
session name, folder, branch, plan limits, cost, context and model.

## Command line

Claude Code runs the script with no arguments and the session data on stdin.
Run that way from a terminal, where no data comes, it prints a hint and exits
with status 2 instead of waiting. The options are for you:

| option | what it does |
|---|---|
| `--configure` | full-screen editor with a live preview; see [The configurator](#the-configurator) |
| `--demo` | draws the status line using built-in sample data instead of stdin |
| `--check` | checks the config file; prints each problem and exits 1, or prints `ok` and exits 0 |
| `--list-sections` | every section, what it shows, and each option with its default |
| `--default-config` | prints the built-in layout as JSON, a starting point for your own file |
| `-c FILE`, `--config FILE` | use `FILE` instead of `~/.claude/status-line.json` (with `--configure`, `--check`, `--demo` or no option) |
| `-h`, `--help` | short help |

`--demo` only fits the width when `COLUMNS` is in its environment, which most
shells don't do for you. To see how a narrow terminal would cut it down, use `COLUMNS=80 ~/.claude/status-line.py --demo`.

To test with real data, save what Claude Code sends and feed it back:

```sh
COLUMNS=120 ~/.claude/status-line.py < saved-session.json
```

## The config file

The config lives at `~/.claude/status-line.json`. If that file is missing, the
built-in layout is used. If it is unreadable or not valid JSON, the built-in
layout is used and the status line starts with `⚠ config`. Run `--check` to see why.

A small example:

```json
{
  "_comment": "Anything starting with _ is ignored.",
  "separator": " | ",
  "separator_color": "dim",
  "padding": 0,
  "fit": true,
  "colors": {"orange": "38;5;208"},
  "lines": [
    [
      {"section": "session_name", "priority": 10},
      {"section": "cwd", "priority": 9},
      "branch",
      {"section": "context", "bar": 10, "priority": 8},
      {"section": "model", "color": "orange"}
    ],
    [
      {"section": "rate_limits", "resets": true},
      "cost",
      {"section": "clock", "enabled": false}
    ]
  ]
}
```

### Top-level keys

| key | default | meaning |
|---|---|---|
| `lines` | one row (see `--default-config`) | up to 3 rows; each row is a list of items |
| `separator` | `" \| "` | text between sections |
| `separator_color` | `"dim"` | color of the separator |
| `fit` | `true` | make each row fit the terminal width; see [Fitting](#fitting-the-terminal-width) |
| `padding` | `0` | keep equal to `statusLine.padding` in `settings.json`; fitting subtracts it on both sides |
| `colors` | `{}` | your own color names, each mapped to an SGR code such as `"38;5;208"` |

A top-level key with a bad value falls back to its default and shows `⚠ config`.
Unknown top-level keys are ignored, and `--check` lists them.

### Items

Each row in `lines` is a list of items, shown left to right. An item is either:

- a section name, such as `"branch"`, to use the section with its defaults, or
- an object, `{"section": "branch", ...options}`, to change some of its options.

Any section can go on any row, in any order. A section can even appear twice,
for example `clock` with two different formats. Rows past the third are ignored,
and an empty row is skipped.

Add `"enabled": false` to an item to hide it while keeping it, with its options,
in the file. The configurator saves unchecked sections this way.

Keys starting with `_` are ignored in any object: at the top level, in items,
and in option maps such as `labels`. So `"_comment"` or `"_note": "..."` can
document the file. An entry in a row must still be a section, though; an object
holding only a comment shows `⚠ item?`.

### Colors

A color is one of these names, a name you add under `colors`, or a raw SGR code
such as `"1;35"` or `"38;5;208"`:

| name | code | name | code |
|---|---|---|---|
| `none` | (no color) | `blue` | `34` |
| `bold` | `1` | `magenta` | `35` |
| `dim` | `90` (grey) | `cyan` | `36` |
| `red` | `31` | `white` | `37` |
| `green` | `32` | `yellow` | `33` |

`""` means no color wherever a color is accepted. An item's `color` option also
accepts `null`. An unknown color name shows no color, and `--check` reports it.

## Options every section has

| option | default | meaning |
|---|---|---|
| `icon` | per section | text in front of the value; `""` or `null` for none |
| `color` | per section | color of the whole section |
| `empty` | `null` for most | text shown when the section has nothing to say; `null` hides the section |
| `priority` | `1` | 1 to 10; when a row is too wide, lower numbers are dropped first |
| `max_width` | `0` | always shorten the value to this many columns with `…`, not counting the icon (0 = no limit) |
| `trim` | `"end"` | which end `…` cuts: `"end"` or `"start"` (`cwd` uses `"start"` so the end of the path stays) |
| `shrink` | `false` | when the row is too wide, allow shortening this section instead of dropping others (on for `cwd` and `session_name`) |
| `min_width` | `20` | with `shrink` on, the fewest columns of the value that fitting leaves, not counting the icon (values below 2 act as 2) |

An option with the wrong type, such as `"bar": "10"`, is ignored in favor of the
default, and `--check` reports it.

## Sections

Each section shows nothing when its data is missing, unless it has an `empty`
text. The "reads" line lists the fields of Claude Code's status line JSON each
one uses.

### `session_name` 🏷️

The session's name, from `--name` or `/rename`, otherwise the title Claude Code
generates. Shows `--` until there is one.
Reads `session_name`. Defaults: `empty: "--"`, `shrink: true`.

### `clock` 🕒

The local time.

| option | default | meaning |
|---|---|---|
| `format` | `null` | a [strftime](https://docs.python.org/3/library/datetime.html#strftime-and-strptime-format-codes) format such as `"%H:%M"`; `null` gives ISO 8601 with the UTC offset (`2026-12-01T11:24:05-08:00`) |

### `cwd` 📁

The working directory, with `~` for your home folder: `📁 ~/src/app`.
In a linked git worktree the icon becomes 🌳 and, by default, only the
worktree's name (plus any subfolder) is shown: `🌳 fresh-setup-2/src`.
Reads `workspace.current_dir` (or `cwd`). The worktree's name comes from
`workspace.git_worktree`, or from `worktree.name` when that is the same worktree,
otherwise from its folder's name. Defaults: `color: "cyan"`,
`trim: "start"`, `shrink: true`.

| option | default | meaning |
|---|---|---|
| `worktree_icon` | `"🌳"` | icon used inside a linked worktree |
| `worktree_name` | `true` | inside a linked worktree, show its name instead of the full path |
| `worktree_relative` | `false` | with `worktree_name` off, leave out the main checkout's folder when the worktree is inside it |

For a worktree at `~/src/app/.claude/worktrees/fresh-setup-2`:

| `worktree_name` | `worktree_relative` | shows |
|---|---|---|
| `true` | any | `🌳 fresh-setup-2` |
| `false` | `false` | `🌳 ~/src/app/.claude/worktrees/fresh-setup-2` |
| `false` | `true` | `🌳 .claude/worktrees/fresh-setup-2` |

A worktree outside the main checkout always shows its full path when
`worktree_name` is off.

### `branch` 🌿

The current git branch, or the short commit hash when no branch is checked out
(detached HEAD). Shows `--` outside a git repository.
The branch comes from the folder in `workspace.current_dir`, read fresh on
every refresh. Defaults: `color: "dim"`, `empty: "--"`.

> If the branch looks wrong, check which folder Claude Code reports. A session
> started in the main checkout stays there even after a worktree is created,
> until the session switches into the worktree.

### `git_status` ±

Counts from `git status`, each with a symbol: `↑2 ↓1 +3 ~5 ?1 !1` for commits
ahead and behind the upstream, staged files, modified files, untracked files
and conflicts. Only non-zero counts appear. Shows `✓` when nothing has changed.
This runs `git status`, which can take a moment in very large repositories.

| option | default | meaning |
|---|---|---|
| `untracked` | `true` | count untracked files; turning it off makes `git status` faster |
| `clean` | `"✓"` | text when nothing has changed (`""` hides the section instead) |
| `symbols` | `{"ahead": "↑", "behind": "↓", "staged": "+", "modified": "~", "untracked": "?", "conflicts": "!"}` | symbol for each count; set only the ones you want to change |

### `pr` 🔀

The pull request (or GitLab merge request) for the branch, and its review state:
`🔀 #1234 ✓`. Merge requests show as `!1234`.
Reads `pr.number`, `pr.kind`, `pr.review_state` and `pr.url`.

| option | default | meaning |
|---|---|---|
| `link` | `true` | make the number a clickable link to the PR (OSC 8; needs a terminal that supports it) |
| `states` | `{"approved": "✓", "changes_requested": "✗", "pending": "⋯", "draft": "draft"}` | label per review state; a state without a label is shown by name |
| `state_colors` | `{"approved": "green", "changes_requested": "red"}` | color per review state |

### `rate_limits` 📊

How much of your plan's usage limits you have used: `📊 5h 24% 7d 41%`.
Claude Code only sends this for claude.ai subscription plans, not API billing.
Reads `rate_limits.<window>.used_percentage` and `resets_at`. If a window's reset
time has already passed, it shows 0%.

| option | default | meaning |
|---|---|---|
| `windows` | `["five_hour", "seven_day"]` | which limits to show, in order; any of `five_hour`, `seven_day`, `spend_limit` |
| `labels` | `{"five_hour": "5h", "seven_day": "7d", "spend_limit": "spend"}` | label per limit |
| `resets` | `false` | add the time until each limit resets: `5h 24% ↻1h12m` |

### `cost` 💰

The session's estimated cost in US dollars: `💰 $1.23`. Claude Code estimates
it from list prices, so it is not a bill. Reads `cost.total_cost_usd`.

| option | default | meaning |
|---|---|---|
| `decimals` | `2` | digits after the decimal point (0 to 10) |

### `context` 🧠

How full the context window is: `🧠 31%`. Shows `--%` before the first reply.
Reads `context_window.used_percentage`, plus `context_window.current_usage`
and `context_window_size` for `tokens`.

| option | default | meaning |
|---|---|---|
| `bar` | `0` | width of a progress bar in front of the number (0 = none, up to 100): `███░░░░░░░ 31%` |
| `tokens` | `false` | add tokens used out of the window size: `31% 62k/200k` |

### `cache` 🔥

The prompt cache: how long until the cached conversation expires, such as
`🔥 42m`. Once it has expired it shows `🧊 cold` in yellow, which means the next
message will cost more to process. Hidden until Claude Code has seen caching
in the session. Reads `prompt_cache.*`.

| option | default | meaning |
|---|---|---|
| `hit_ratio` | `false` | add the share of input read from the cache: `hit 91%` |
| `misses` | `false` | add the number of cache misses and the last miss's cause: `miss 2 (tools_changed)` |
| `cold_icon` | `"🧊"` | icon when the cache is cold |
| `cold_color` | `"yellow"` | color when the cache is cold |

### `lines` ✏️

Lines added and removed this session: `✏️ +156/-23`. Hidden while both are zero.
Reads `cost.total_lines_added` and `cost.total_lines_removed`.

### `model` 🤖

The model's name, and the effort level when the model has one: `🤖 Opus high`.
Shows `--` when Claude Code sends no model name.
Reads `model.display_name` and `effort.level`. Defaults: `empty: "--"`.

| option | default | meaning |
|---|---|---|
| `effort` | `true` | add the effort level |

### `flags`

Mode indicators, in the order given by `show`. Has no icon.

| indicator | shown when | looks like |
|---|---|---|
| `vim` | vim mode is on | the mode, such as `INSERT` |
| `fast` | fast mode is on | `⚡` |
| `thinking` | extended thinking is on | `💭` |
| `agent` | the session runs as an agent (`--agent`) | `@name` |
| `output_style` | a non-default output style is set | `✒ Explanatory` |

| option | default | meaning |
|---|---|---|
| `show` | all five, in the order above | which indicators to show, in order |
| `labels` | `{"fast": "⚡", "thinking": "💭"}` | symbols for fast mode and thinking |

If you show `vim` here, you can hide Claude Code's own vim indicator with
`"hideVimModeIndicator": true` in `settings.json`.

## Fitting the terminal width

Claude Code cuts a row that is wider than the terminal and ends it with `…`.
With `fit` on (the default), the script makes each row fit before that
happens, so you choose what goes. The space available is the terminal width
(`COLUMNS`, which Claude Code passes in), minus 4 columns Claude Code needs,
minus `padding` on each side.

While a row is too wide:

1. If shortening the sections that have `shrink` on, each to no less than its
   `min_width` (20 columns of text by default, plus the icon), would make the
   row fit, shorten them with `…` and stop. The widest
   is shortened first; when several are equally wide they are shortened evenly.
   Only as much is cut as the row needs.
2. Otherwise drop the section with the lowest `priority`. Among sections with
   the same priority, the rightmost goes first. Then start again at step 1.

So a `shrink` section gives up columns before anything is dropped, and a
section is dropped only when shortening can't make enough room. A row with a
single section left is shortened as much as needed.

A long session name and folder (both have `shrink` on by default) at 140, 100,
75 and 55 columns, with priorities 10, 10, 9, 8 and 7 from left to right:

```text
🏷️ refactor authentication middleware for the billing service | 📁 ~/work/customer-portal/src/handlers | 🌿 main | 🧠 40% | 🤖 Opus
🏷️ refactor authentication midd… | 📁 …customer-portal/src/handlers | 🌿 main | 🧠 40% | 🤖 Opus
🏷️ refactor authenticati… | 📁 …-portal/src/handlers | 🌿 main | 🧠 40%
🏷️ refactor authenticat… | 📁 …-portal/src/handlers
```

The default layout at three widths:

```text
🏷️ demo session | 📁 ~/src/app | 🌿 feature/login | 📊 5h 24% 7d 41% | 💰 $1.23 | 🧠 31% | 🤖 Opus high
📁 ~/src/app | 🌿 feature/login | 📊 5h 24% 7d 41% | 🧠 31%
📁 ~/src/app | 🌿 feature/login | 🧠 31%
```

Tips:

- Give the sections you always want the highest priorities (10, 9, ...). Equal
  priorities are fine; position breaks the tie.
- Lower `min_width` to let a section shrink further before others are dropped,
  or raise it to keep more of it visible. With `min_width: 8`, the example above
  keeps `🤖 Opus` down to 75 columns: `🏷️ refactor authent… | 📁 …al/src/handlers`.
- `max_width` is a separate, fixed limit. It applies even when there is room,
  which helps keep a long session name from crowding the row.
- Rows are fitted separately, so moving low-priority sections to a second row
  keeps them visible on narrow terminals.
- With `fit` off, rows are left as they are and Claude Code does the cutting.

## The configurator

```sh
~/.claude/status-line.py --configure
```

This opens a full-screen editor. The top of the screen shows the status line as
your current choices would draw it at the terminal's width, using sample data.
Below that, `Selected:` shows the highlighted section on its own, and the first
problem `--check` would report, if any. The list below has a header for each
of the three lines, the sections on each line in order, and a checkbox showing
whether each is shown. Sections your file doesn't use yet are listed unchecked
at the end of the last line in use. Each section shows its priority and any options you
changed.

### Keys

On a section:

| key | action |
|---|---|
| `↑` `↓` or `k` `j` | select |
| `PgUp` `PgDn`, `g` `G`, `Home` `End` | jump |
| `space`, `Enter` or `x` | show or hide the section |
| `+` `-` (also `=` `_`) | raise or lower its priority |
| `J` `K` (capitals) | move it down or up; past the end of a line it moves to the next or previous line |
| `1` `2` `3` | move it to the end of that line (even the line it is on), and show it |
| `→`, `l` or `o` | open its options |
| `d` | switch the sample data: busy session, new session, API billing with a cold cache |
| `w` | save now and keep editing |
| `q` or `Esc` | quit; if anything changed since the last save you are asked whether to save |

In an open options panel:

| key | action |
|---|---|
| `↑` `↓` | select an option |
| `space` | turn an on/off option on or off, or move to the next value (colors, `trim`); for lists such as `windows`, each entry has its own checkbox |
| `+` `-` | change a number, or step through values backwards and forwards |
| `←`, `h` | close the panel |
| `w`, `q` | save, quit (as above) |

Text options (icons, `empty`, `format`, labels, symbols) are listed at the
bottom of the panel but can only be changed in the file.

### Saving

`w` saves at any time without leaving the configurator. When you quit with
unsaved changes, `y` saves, `n` quits without saving, and any other key goes
back to editing. Ctrl-C quits without saving whatever changed since the last `w`.

Saving writes the whole file in one step and keeps the old one next to it with
`.bak` added, such as `status-line.json.bak`. Each save replaces the `.bak`, so
after several `w` saves it holds the version before the latest one. If the config is a symlink, for
example into a dotfiles repo, the file it points to is updated and the `.bak`
goes next to that file. The file keeps its permissions, and
top-level keys you added by hand, such as `_comment`, are kept. An option set to
its default value is left out of the file. A section you uncheck stays in the
file with `"enabled": false`.

Older files with features the configurator no longer supports are converted
when opened, and the title bar says so. Save to keep the conversion.

## When something is wrong

The status line never goes blank because of a mistake. It marks the problem
instead:

| you see | meaning |
|---|---|
| `⚠ config` at the start of the first row | the file is unreadable or has a bad top-level value; the defaults are used for that part. Run `--check` |
| `⚠ name?` | an unknown section name |
| `⚠ item?` | an item that is neither a name nor `{"section": ...}` |
| `⚠ <section>` in yellow | that section crashed; the error goes to stderr |
| `⚠ status-line` alone | the whole script crashed; run it by hand with `--demo` to see the error |

Warnings have a higher priority than any section, so fitting drops every section before a warning.

`--check` reports more than invalid JSON:

- unknown top-level keys, sections and options
- options of the wrong type, and priorities outside 1 to 10
- unknown colors, negative numbers, and values above the caps
- list entries that aren't allowed, such as an unknown `windows` entry
- more than three lines

If Claude Code shows no status line at all, check that the script is executable,
that `python3.15` is on the `PATH` Claude Code sees, and that the `command` in
`settings.json` points to the right file.

## How it works

- Claude Code pipes a JSON description of the session to the script's stdin.
  The script reads it once, builds each row, and prints one line per row.
- Each section is a small function that reads what it needs from that JSON.
  Git information is looked up only when a section needs it, at most once per
  run, with a 2-second timeout so a slow repository can't freeze the status line.
- Python 3.15 lazy imports keep a normal refresh fast. Modules needed only for
  `--check`, `--configure` and the other options are never loaded.
- Text from the session (names, paths, labels) is cleaned of control characters
  before it reaches the terminal. Widths are measured per character cluster, with
  emoji counted as two columns, as Claude Code counts them.

## Adding a section

A section is a function decorated with `@section`. Put it with the other
sections, after `flags` and before the line of dashes marked `rendering`; a section
defined below the `if __name__ == "__main__":` block at the end never gets
registered. Keyword arguments to the decorator become its options and their
defaults. The configurator,
`--list-sections` and `--check` pick them up automatically.

```python
@section("session_id", icon="🆔", color="dim", length=8,
         docs={"length": "characters of the id to show"})
def session_id(ctx: Ctx, opt: Opts) -> Result:
    """The start of the session id."""
    sid = ctx.text("session_id")
    return sid[:int(opt["length"])] if sid else None
```

- The docstring is the section's description; its first sentence appears in the
  configurator.
- Return a string, `None` for "nothing to show", or a `Part(text, icon=...,
  color=..., link=...)` to override the icon or color for this run or to make
  the text a link.
- `ctx.get("a.b.c")` reads any value by dotted path; `ctx.text()` and
  `ctx.num()` return it only when it is a non-empty string or a number.
  `ctx.cwd`, `ctx.git` and `ctx.git_status(untracked=...)` give the folder and
  git information, computed on first use.
- For a list-valued option, pass `choices={"option": ("a", "b")}` so `--check`
  and the configurator know the allowed entries.
- Sections appear in `--list-sections` and the configurator in the order they
  are defined in the file.

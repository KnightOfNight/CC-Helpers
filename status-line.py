#!/usr/bin/env python3.15
"""status-line: a modular, config-driven Claude Code status line.

Claude Code pipes a JSON description of the session to stdin on every refresh;
this prints one row per configured line.  The layout lives in
~/.claude/status-line.json, so changing what is shown never needs a code
change.  A new *kind* of section is one function decorated with @section.

    status-line.py --list-sections   every section, what it shows, its options
    status-line.py --check           validate the config file
    status-line.py --demo            render the config against sample data
    status-line.py --configure       pick and order items with a live preview
"""

import os
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path

# Only what a normal refresh touches gets loaded; the rest stays unimported.
lazy import argparse
lazy import contextlib
lazy import io
lazy import json
lazy import math
lazy import re
lazy import select
lazy import shutil
lazy import subprocess
lazy import termios
lazy import traceback
lazy import tty
lazy import unicodedata
lazy from datetime import datetime
lazy from typing import Any

CONFIG_PATH = Path.home() / ".claude" / "status-line.json"
GIT_TIMEOUT = 2.0  # seconds; a hung git must not freeze the status line
MAX_DECIMALS, MAX_BAR = 10, 100  # caps on options that size a string
RESET = "\033[0m"

DEFAULT_COLORS = {
    "none": "", "bold": "1", "dim": "90", "red": "31", "green": "32",
    "yellow": "33", "blue": "34", "magenta": "35", "cyan": "36", "white": "37",
}

# Used when the config file is missing or unreadable.
DEFAULT_CONFIG = {
    "separator": " | ",
    "separator_color": "dim",
    "padding": 0,
    "fit": True,
    "colors": {},
    "lines": [[
        {"section": "session_name", "priority": 3},
        {"section": "cwd", "priority": 9},
        {"section": "branch", "priority": 8},
        {"section": "rate_limits", "priority": 6},
        {"section": "cost", "priority": 4},
        {"section": "context", "priority": 7},
        {"section": "model", "priority": 5},
    ]],
}
GLOBAL_KEYS = frozenset(DEFAULT_CONFIG)
MAX_LINES = 3  # rows the status line may have


# ---------------------------------------------------------------- data model

@dataclass(slots=True, frozen=True)
class Part:
    """What a section returns when a plain string is not enough."""
    text: str
    icon: str | None = None   # replaces the section's icon
    color: str | None = None  # replaces the section's color
    link: str | None = None   # makes the text an OSC 8 hyperlink to this URL


type Result = Part | str | None
type Opts = Mapping[str, Any]


@dataclass(slots=True, frozen=True)
class GitRepo:
    git_dir: str
    common_dir: str
    toplevel: str | None  # None inside .git or a bare repository
    branch: str | None    # branch name, or a short hash when detached

    @property
    def linked_worktree(self) -> bool:
        return self.git_dir != self.common_dir


@dataclass(slots=True, frozen=True)
class GitStatus:
    ahead: int = 0
    behind: int = 0
    staged: int = 0
    modified: int = 0
    untracked: int = 0
    conflicts: int = 0


class Ctx:
    """The stdin JSON, parsed once, plus extras that sections compute lazily and share."""

    def __init__(self, data: object, *, now: float | None = None,
                 env: Mapping[str, str] = os.environ) -> None:
        self.data = data if isinstance(data, Mapping) else {}
        self.now = time.time() if now is None else now
        self.env = env
        self._status: dict[bool, GitStatus | None] = {}

    def get(self, path: str, default: Any = None) -> Any:
        """Value at a dotted path such as "rate_limits.five_hour.used_percentage"."""
        node: Any = self.data
        for key in path.split("."):
            if not isinstance(node, Mapping) or (node := node.get(key)) is None:
                return default
        return node

    def text(self, path: str) -> str | None:
        """Non-empty string at `path`, else None."""
        value = self.get(path)
        return value if isinstance(value, str) and value else None

    def num(self, path: str) -> float | None:
        """Number at `path`, else None (booleans are not numbers here)."""
        value = self.get(path)
        return float(value) if is_number(value) else None

    @cached_property
    def home(self) -> str:
        return self.env.get("HOME") or os.path.expanduser("~")

    @cached_property
    def cwd(self) -> str:
        return self.text("workspace.current_dir") or self.text("cwd") or os.getcwd()

    @cached_property
    def git(self) -> GitRepo | None:
        out = run_git(self.cwd, "rev-parse", "--path-format=absolute",
                      "--git-dir", "--git-common-dir", "--show-toplevel")
        # rev-parse prints what it can before failing, so inside .git the
        # first two lines still arrive even though --show-toplevel errors.
        lines = out.stdout.splitlines() if out else []
        if len(lines) < 2:
            return None
        return GitRepo(lines[0], lines[1], lines[2] if len(lines) > 2 else None,
                       read_branch(self.cwd, lines[0]))

    def git_status(self, *, untracked: bool) -> GitStatus | None:
        if untracked not in self._status:
            self._status[untracked] = read_status(self, untracked)
        return self._status[untracked]


# ----------------------------------------------------------------- git

def run_git(cwd: str, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(["git", "-C", cwd, "--no-optional-locks", *args],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=GIT_TIMEOUT)
    except (OSError, ValueError, subprocess.SubprocessError):  # ValueError: NUL/surrogate in cwd
        return None


def git_line(cwd: str, *args: str) -> str | None:
    out = run_git(cwd, *args)
    return out.stdout.strip() or None if out and out.returncode == 0 else None


def read_branch(cwd: str, git_dir: str) -> str | None:
    # Reading HEAD directly costs no process and handles unborn branches.
    try:
        head = Path(git_dir, "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        head = ""
    ref = head.removeprefix("ref: refs/heads/")
    if ref != head and ref != ".invalid":  # ".invalid" is the reftable placeholder
        return ref
    short = ("rev-parse", "--short", "HEAD")  # git picks the unique abbreviation length
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):  # detached
        return git_line(cwd, *short)
    return git_line(cwd, "symbolic-ref", "--short", "-q", "HEAD") or git_line(cwd, *short)


def read_status(ctx: Ctx, untracked: bool) -> GitStatus | None:
    if not ctx.git or not ctx.git.toplevel:
        return None
    out = run_git(ctx.cwd, "status", "--porcelain=v2", "--branch",
                  f"--untracked-files={'normal' if untracked else 'no'}")
    if not out or out.returncode != 0:
        return None
    n = dict(ahead=0, behind=0, staged=0, modified=0, untracked=0, conflicts=0)
    for line in out.stdout.splitlines():
        match line[:2]:
            case "# " if line.startswith("# branch.ab "):
                ahead, behind = line.split()[2:4]
                n["ahead"], n["behind"] = int(ahead), -int(behind)
            case "1 " | "2 ":
                n["staged"] += line[2] != "."
                n["modified"] += line[3] != "."
            case "u ":
                n["conflicts"] += 1
            case "? ":
                n["untracked"] += 1
    return GitStatus(**n)


# ---------------------------------------------------------- section registry

MAX_PRIORITY = 10  # priorities run 1 (dropped first) to MAX_PRIORITY (kept longest)
COMMON_DEFAULTS = {"icon": "", "color": "", "empty": None, "priority": 1, "max_width": 0, "trim": "end",
                   "shrink": False, "min_width": 20}
NULLABLE = frozenset({"icon", "color", "empty", "format"})  # null means "none" for these
COMMON_HELP = {
    "icon": "symbol in front of the value",
    "color": "text color",
    "empty": "shown when there is nothing to show (null hides the section)",
    "priority": f"1-{MAX_PRIORITY}; when the row is too wide, lower numbers are dropped first",
    "max_width": "always cut the value (not the icon) to this many columns (0 = no limit)",
    "trim": "which end gets cut: end or start",
    "shrink": "may be shortened with … rather than dropping other sections",
    "min_width": "with shrink on, fitting leaves at least this many columns of the value (not the icon)",
}
ITEM_KEYS = frozenset({"section", "enabled"})


@dataclass(slots=True, frozen=True)
class Section:
    name: str
    fn: Callable[[Ctx, Opts], Result]
    defaults: frozendict
    choices: frozendict  # option -> allowed entries for list-valued options
    docs: frozendict     # option -> one-line help (common options fall back to COMMON_HELP)

    @property
    def doc(self) -> str:
        return " ".join((self.fn.__doc__ or "").split())


SECTIONS: dict[str, Section] = {}


def section(name: str, *, choices: Mapping[str, tuple[str, ...]] = {},
            docs: Mapping[str, str] = {}, **defaults: Any) -> Callable:
    """Register `fn` as section `name`. Every keyword becomes a config option.

    `choices` lists the allowed entries of list-valued options (for --check and
    --configure); `docs` gives each section-specific option a one-line help.
    The common options every section has are described in COMMON_HELP.
    """
    def register(fn: Callable[[Ctx, Opts], Result]) -> Callable[[Ctx, Opts], Result]:
        SECTIONS[name] = Section(name, fn, frozendict(COMMON_DEFAULTS | defaults),
                                 frozendict(choices), frozendict(COMMON_HELP | docs))
        return fn
    return register


def is_number(v: object) -> bool:
    """A finite int or float (JSON booleans, NaN and Infinity don't count)."""
    return isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)


def fits(key: str, value: object, default: object) -> bool:
    """Whether `value` is an acceptable type for an option whose default is `default`."""
    if value is None:
        return default is None or key in NULLABLE
    if default is None:
        return isinstance(value, str)  # every null-default option is text (empty, format)
    if is_number(default):
        return is_number(value)
    return type(value) is type(default) or key in NULLABLE and isinstance(value, str)


def merge_opts(defaults: Mapping[str, Any], overrides: Mapping[str, Any]) -> frozendict:
    """Defaults with overrides on top; a wrongly typed override keeps the default (--check reports it)."""
    merged = dict(defaults)
    for key, value in overrides.items():
        if key.startswith("_") or key in ITEM_KEYS or not fits(key, value, base := defaults.get(key)):
            continue
        if isinstance(base, Mapping):  # labels, symbols, ...: merge entries, text values only
            value = base | {k: v for k, v in value.items() if isinstance(v, str)}
        merged[key] = value
    return frozendict(merged)


# ------------------------------------------------------------------ helpers

def fmt_duration(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    m = s // 60
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h{m}m" if m else f"{h}h"
    d, h = divmod(h, 24)
    return f"{d}d{h}h" if h else f"{d}d"


def fmt_tokens(n: float) -> str:
    if n < 1_000:
        return f"{n:.0f}"
    if n < 1_000_000:
        return f"{n / 1_000:.0f}k"
    return f"{n / 1_000_000:.1f}".removesuffix(".0") + "M"


def bar(pct: float, width: int) -> str:
    filled = round(min(max(pct, 0), 100) / 100 * width)
    return "█" * filled + "░" * (width - filled)


def tildify(path: str, home: str) -> str:
    if path == home:
        return "~"
    return "~" + path[len(home):] if path.startswith(home + "/") else path


def subpath(path: str, top: str) -> str:
    """`path` relative to `top` with a leading slash, "" at or outside `top`."""
    for p in (path, os.path.realpath(path)):  # git reports resolved paths (/tmp -> /private/tmp)
        if p == top:
            return ""
        if p.startswith(top + "/"):
            return p[len(top):]
    return ""


# ----------------------------------------------------------------- sections
# Each returns a str, a Part, or None for "nothing to show".  The order here
# is the order --list-sections prints.

@section("session_name", icon="🏷️", empty="--", shrink=True)
def session_name(ctx: Ctx, opt: Opts) -> Result:
    """Name from --name or /rename, else the AI-generated title; absent until one exists."""
    return ctx.text("session_name")


@section("clock", icon="🕒", format=None,
         docs={"format": "strftime format; null means ISO 8601 with UTC offset"})
def clock(ctx: Ctx, opt: Opts) -> Result:
    """Local time. `format` is a strftime string; null means ISO 8601 with UTC offset."""
    now = datetime.fromtimestamp(ctx.now).astimezone()
    return now.strftime(opt["format"]) if opt["format"] else now.isoformat(timespec="seconds")


@section("cwd", icon="📁", color="cyan", trim="start", shrink=True, worktree_icon="🌳",
         worktree_name=True, worktree_relative=False,
         docs={"worktree_icon": "symbol used inside a linked git worktree",
               "worktree_name": "inside a linked git worktree, show its name instead of the full path",
               "worktree_relative": "with worktree_name off, leave out the main checkout's folder when the "
                                    "worktree is inside it (~/src/app/.claude/worktrees/x shows as .claude/worktrees/x)"})
def cwd(ctx: Ctx, opt: Opts) -> Result:
    """Working directory with ~ for $HOME; inside a linked git worktree, the worktree name plus any subdirectory (or the path with `worktree_name: false`, optionally from the main checkout with `worktree_relative`)."""
    repo = ctx.git
    if repo and repo.linked_worktree and repo.toplevel:
        if not opt["worktree_name"]:
            # the main checkout is the folder holding the shared .git directory
            main = os.path.dirname(repo.common_dir) if os.path.basename(repo.common_dir) == ".git" else None
            inside = subpath(ctx.cwd, main).removeprefix("/") if opt["worktree_relative"] and main else ""
            return Part(inside or tildify(ctx.cwd, ctx.home), icon=opt["worktree_icon"])
        # worktree.* describes the session's --worktree, which may not be where the folder is now
        session_wt = ctx.text("worktree.path")
        same = session_wt is not None and os.path.realpath(session_wt) == os.path.realpath(repo.toplevel)
        name = (ctx.text("workspace.git_worktree") or (ctx.text("worktree.name") if same else None)
                or os.path.basename(repo.toplevel))
        return Part(name + subpath(ctx.cwd, repo.toplevel), icon=opt["worktree_icon"])
    return tildify(ctx.cwd, ctx.home)


@section("branch", icon="🌿", color="dim", empty="--")
def branch(ctx: Ctx, opt: Opts) -> Result:
    """Current git branch, or the short commit hash when HEAD is detached."""
    return ctx.git.branch if ctx.git else None


@section("git_status", icon="±", color="dim", untracked=True, clean="✓",
         docs={"untracked": "count untracked files (slower in very large repos)",
               "clean": "shown when nothing is changed", "symbols": "marker for each count"},
         symbols={"ahead": "↑", "behind": "↓", "staged": "+", "modified": "~",
                  "untracked": "?", "conflicts": "!"})
def git_status(ctx: Ctx, opt: Opts) -> Result:
    """Commits ahead/behind upstream and staged/modified/untracked/conflicted file counts; `clean` when there are none. Runs `git status`, so it costs more in very large repos (`untracked: false` helps)."""
    st = ctx.git_status(untracked=bool(opt["untracked"]))
    if st is None:
        return None
    sym = opt["symbols"]
    counts = [f"{sym.get(k, k)}{getattr(st, k)}"
              for k in ("ahead", "behind", "staged", "modified", "untracked", "conflicts")
              if getattr(st, k)]
    return " ".join(counts) or opt["clean"] or None


@section("pr", icon="🔀", color="dim", link=True,
         docs={"link": "make it a clickable link to the PR", "states": "label per review state",
               "state_colors": "color per review state"},
         states={"approved": "✓", "changes_requested": "✗", "pending": "⋯", "draft": "draft"},
         state_colors={"approved": "green", "changes_requested": "red"})
def pr(ctx: Ctx, opt: Opts) -> Result:
    """Open PR (or GitLab MR) for the branch with its review state. `link` makes it a clickable OSC 8 hyperlink."""
    number = ctx.num("pr.number")
    if number is None:
        return None
    text = f"{'!' if ctx.text('pr.kind') == 'mr' else '#'}{number:.0f}"
    state = ctx.text("pr.review_state")
    if state and (label := opt["states"].get(state, state)):
        text += f" {label}"
    return Part(text, color=opt["state_colors"].get(state) or None,
                link=ctx.text("pr.url") if opt["link"] else None)


@section("rate_limits", icon="📊", color="dim", resets=False,
         docs={"resets": "add the time until each limit resets", "windows": "which limits to show",
               "labels": "label per limit"},
         choices={"windows": ("five_hour", "seven_day", "spend_limit")},
         windows=["five_hour", "seven_day"],
         labels={"five_hour": "5h", "seven_day": "7d", "spend_limit": "spend"})
def rate_limits(ctx: Ctx, opt: Opts) -> Result:
    """Plan usage per rate-limit window (claude.ai plans only). `resets` adds the time until each window resets."""
    out = []
    for key in opt["windows"]:
        pct = ctx.num(f"rate_limits.{key}.used_percentage")
        if pct is None:
            continue
        resets = ctx.num(f"rate_limits.{key}.resets_at")
        if resets is not None and resets <= ctx.now:  # window rolled over since Claude Code sent this
            pct, resets = 0.0, None
        item = f"{opt['labels'].get(key, key)} {pct:.0f}%"
        if opt["resets"] and resets is not None:
            item += f" ↻{fmt_duration(resets - ctx.now)}"
        out.append(item)
    return " ".join(out) or None


@section("cost", icon="💰", color="dim", decimals=2,
         docs={"decimals": "digits after the decimal point"})
def cost(ctx: Ctx, opt: Opts) -> Result:
    """Estimated session cost in USD (a client-side list-price estimate, not a bill)."""
    usd = ctx.num("cost.total_cost_usd")
    return None if usd is None else f"${usd:.{min(max(int(opt['decimals']), 0), MAX_DECIMALS)}f}"


@section("context", icon="🧠", color="dim", empty="--%", tokens=False, bar=0,
         docs={"tokens": "add tokens used / window size, such as 62k/200k",
               "bar": "progress bar width (0 = no bar)"})
def context(ctx: Ctx, opt: Opts) -> Result:
    """Context window fullness. `bar` is a progress-bar width (0 = none); `tokens` adds used/size such as 62k/200k."""
    pct = ctx.num("context_window.used_percentage")
    if pct is None:  # null until the first API response
        return None
    parts = [bar(pct, min(int(opt["bar"]), MAX_BAR))] if opt["bar"] >= 1 else []
    parts.append(f"{pct:.0f}%")
    if opt["tokens"]:
        used = sum(ctx.num(f"context_window.current_usage.{k}") or 0 for k in
                   ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        size = ctx.num("context_window.context_window_size")
        if used and size:
            parts.append(f"{fmt_tokens(used)}/{fmt_tokens(size)}")
    return " ".join(parts)


@section("cache", icon="🔥", color="dim", cold_icon="🧊", cold_color="yellow",
         docs={"hit_ratio": "add the share of input read from cache",
               "misses": "add the miss count and the last miss's cause",
               "cold_icon": "symbol when the cache is cold", "cold_color": "color when the cache is cold"},
         hit_ratio=False, misses=False)
def cache(ctx: Ctx, opt: Opts) -> Result:
    """Prompt cache: time until the cached prefix goes cold, or "cold". `hit_ratio` and `misses` (with the last miss's cause) are optional extras."""
    if not ctx.get("prompt_cache.caching_observed"):
        return None
    expires = ctx.num("prompt_cache.expires_at")
    warm = ctx.get("prompt_cache.warm") is True and expires is not None and expires > ctx.now
    parts = [fmt_duration(expires - ctx.now) if warm else "cold"]
    if opt["hit_ratio"] and (ratio := ctx.num("prompt_cache.hit_ratio")) is not None:
        parts.append(f"hit {ratio * 100:.0f}%")
    if opt["misses"] and (misses := ctx.num("prompt_cache.misses")):
        causes = ctx.get("prompt_cache.last_miss_cause.causes")
        why = f" ({','.join(map(str, causes))})" if isinstance(causes, list) and causes else ""
        parts.append(f"miss {misses:.0f}{why}")
    text = " ".join(parts)
    return Part(text) if warm else Part(text, icon=opt["cold_icon"] or "", color=opt["cold_color"])


@section("lines", icon="✏️", color="dim")
def lines_changed(ctx: Ctx, opt: Opts) -> Result:
    """Lines added/removed this session, such as +156/-23; hidden while both are zero."""
    added = ctx.num("cost.total_lines_added") or 0
    removed = ctx.num("cost.total_lines_removed") or 0
    return f"+{added:.0f}/-{removed:.0f}" if added or removed else None


@section("model", icon="🤖", color="dim", empty="--", effort=True,
         docs={"effort": "add the effort level (low … max)"})
def model(ctx: Ctx, opt: Opts) -> Result:
    """Model display name, plus the effort level when `effort` is on and the model supports it."""
    if (name := ctx.text("model.display_name")) is None:
        return None
    level = ctx.text("effort.level") if opt["effort"] else None
    return f"{name} {level}" if level else name


@section("flags", color="dim", show=["vim", "fast", "thinking", "agent", "output_style"],
         docs={"show": "which indicators to show", "labels": "symbols for fast mode and thinking"},
         choices={"show": ("vim", "fast", "thinking", "agent", "output_style")},
         labels={"fast": "⚡", "thinking": "💭"})
def flags(ctx: Ctx, opt: Opts) -> Result:
    """Mode indicators, in `show` order: vim mode, fast mode, extended thinking, --agent name, non-default output style. Showing vim here pairs with "hideVimModeIndicator": true in settings."""
    labels = opt["labels"]
    style = ctx.text("output_style.name")
    agent = ctx.text("agent.name")
    found = {
        "vim": ctx.text("vim.mode"),
        "fast": labels.get("fast", "fast") if ctx.get("fast_mode") is True else None,
        "thinking": labels.get("thinking", "thinking") if ctx.get("thinking.enabled") is True else None,
        "agent": f"@{agent}" if agent else None,
        "output_style": f"✒ {style}" if style and style != "default" else None,
    }
    return " ".join(f for key in opt["show"] if (f := found.get(key))) or None


# ---------------------------------------------------------------- rendering

SGR_CODE = r"[0-9;]+"


def clean(s: str) -> str:
    """Make untrusted text safe for one terminal row.

    Control characters (escapes, newlines) are dropped; lone surrogates, which
    can't be encoded and would abort the whole write, become U+FFFD.
    """
    if s.isprintable():
        return s
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", "", re.sub(r"[\ud800-\udfff]", "\ufffd", s))


def cluster_width(g: str) -> int:
    """Columns for one grapheme cluster; emoji count as two, as Claude Code does."""
    if g.isascii():
        return len(g)
    if "\ufe0f" in g or any(unicodedata.east_asian_width(c) in "WF"
                            or "\U0001F1E6" <= c <= "\U0001F1FF" for c in g):  # flags
        return 2
    return 0 if all(unicodedata.category(c) in ("Mn", "Me", "Cf") for c in g) else 1


def display_width(s: str) -> int:
    if s.isascii():
        return len(s)
    return sum(cluster_width(str(g)) for g in unicodedata.iter_graphemes(s))


def truncate(s: str, width: int, *, at_start: bool = False) -> str:
    """`s` cut to `width` columns with "…" at the end (or start), never splitting a grapheme."""
    if display_width(s) <= width:
        return s
    if width < 1:
        return ""
    clusters = [str(g) for g in unicodedata.iter_graphemes(s)]
    if at_start:
        clusters.reverse()
    kept, used = [], 1  # 1 for the ellipsis
    for g in clusters:
        if (used := used + cluster_width(g)) > width:
            break
        kept.append(g)
    if at_start:
        return "…" + "".join(reversed(kept))
    return "".join(kept) + "…"


@dataclass(slots=True, frozen=True)
class Theme:
    colors: Mapping[str, str]
    separator: str
    separator_color: str

    def sgr(self, color: object) -> str:
        if not isinstance(color, str) or not color:
            return ""
        code = self.colors.get(color, color)
        return f"\033[{code}m" if isinstance(code, str) and re.fullmatch(SGR_CODE, code) else ""

    def paint(self, text: str, color: object) -> str:
        return f"{start}{text}{RESET}" if (start := self.sgr(color)) else text


@dataclass(slots=True)
class Piece:
    """One rendered section, kept in parts so it can still be shortened."""
    icon: str
    text: str
    link: str | None
    color: object
    priority: float
    trim_start: bool
    shrinkable: bool
    min_width: int = 2  # columns of text fitting must leave when shrinking
    full: str = ""  # the text before any shortening

    def __post_init__(self) -> None:
        self.full = self.full or self.text

    @property
    def plain(self) -> str:
        return f"{self.icon} {self.text}" if self.icon and self.text else self.icon or self.text

    @property
    def width(self) -> int:
        return display_width(self.plain)

    def shrink(self, width: int) -> None:
        """Cut the text so the whole piece fits `width` columns, if the icon leaves room."""
        if self.width <= width or not self.text:
            return
        room = width - (display_width(self.icon) + 1 if self.icon else 0)
        if room >= 2:  # anything shorter is just "…"
            self.text = truncate(self.full, room, at_start=self.trim_start)

    def render(self, theme: Theme) -> str:
        text = self.text
        if self.link and text:
            text = f"\033]8;;{self.link}\033\\{text}\033]8;;\033\\"
        return theme.paint(f"{self.icon} {text}" if self.icon and text else self.icon or text, self.color)


def level_out(pieces: list[Piece], over: int, floor: Callable[[Piece], int]) -> None:
    """Shorten shrinkable pieces by `over` columns in all, widest first.

    Finds the highest level L such that cutting every piece wider than L down
    to L (but none below its floor) saves enough; pieces cut to exactly L
    get back the columns that weren't needed, left to right.
    """
    tall = [(p, p.width, floor(p)) for p in pieces if floor(p) < p.width]
    if not tall:
        return

    def target(width: int, low: int, level: int) -> int:
        return max(min(width, level), low)

    def saved(level: int) -> int:
        return sum(w - target(w, low, level) for _, w, low in tall)

    lo, hi = 0, max(w for _, w, _ in tall)  # saved(hi) == 0; find the largest level saving enough
    if saved(lo) < over:
        level = lo  # can't save enough: everything to its floor
    else:
        while hi - lo > 1:
            mid = (lo + hi) // 2
            lo, hi = (mid, hi) if saved(mid) >= over else (lo, mid)
        level = lo
    spare = max(saved(level) - over, 0)
    for p, w, low in tall:
        cut = target(w, low, level)
        if spare and cut == level < w:
            cut, spare = cut + 1, spare - 1
        p.shrink(cut)


class Line:
    """One status row: add sections with add(), then render()."""

    def __init__(self, ctx: Ctx, theme: Theme) -> None:
        self.ctx, self.theme = ctx, theme
        self.pieces: list[Piece] = []

    def add(self, name: str, /, **overrides: Any) -> Line:
        """Append section `name`, with `overrides` on top of its default options."""
        if (sec := SECTIONS.get(name)) is None:
            return self.warn(f"{name}?")
        opts = merge_opts(sec.defaults, overrides)
        try:
            result = sec.fn(self.ctx, opts)
        except Exception:
            print(f"status-line: section {sec.name!r} failed", file=sys.stderr)
            traceback.print_exc()
            return self.warn(sec.name)  # one broken section shows its own ⚠, never blanks the row
        if result is None and opts["empty"] is not None:
            result = opts["empty"]
        return self._push(result, opts)

    def warn(self, text: str, *, priority: float = MAX_PRIORITY + 1) -> Line:  # outlasts every section
        return self._push(Part(text, icon="⚠", color="yellow"), COMMON_DEFAULTS | {"priority": priority})

    def _push(self, result: Result, opts: Opts) -> Line:
        if result is None:
            return self
        part = Part(str(result)) if not isinstance(result, Part) else result
        icon = opts["icon"] if part.icon is None else part.icon
        piece = Piece(icon=clean(str(icon)) if icon else "",
                      text=clean(str(part.text)),
                      link=clean(part.link) if part.link else None,
                      color=opts["color"] if part.color is None else part.color,
                      priority=opts["priority"],
                      trim_start=opts["trim"] == "start",
                      shrinkable=opts["shrink"],
                      min_width=max(int(opts["min_width"]), 2))  # 2 is "x…"; less is just "…"
        if not piece.plain:
            return self
        if opts["max_width"] >= 1:  # limits the value; the icon comes on top
            piece.text = truncate(piece.full, int(opts["max_width"]), at_start=piece.trim_start)
        self.pieces.append(piece)
        return self

    def fit(self, budget: int) -> list[Piece]:
        """The pieces that fit in `budget` columns, shortened where allowed.

        Sections with `shrink` are shortened before anything is dropped, the
        widest first and evenly between equals, but each keeps at least its
        `min_width` columns of text.  Only when that can't make the row fit is the lowest
        priority piece dropped (rightmost first among equals), and the fitting
        starts over.  A lone piece is shortened as far as needed.
        """
        sep = display_width(self.theme.separator)

        def total(pieces: list[Piece], width: Callable[[Piece], int] = lambda p: p.width) -> int:
            return sum(map(width, pieces)) + sep * max(len(pieces) - 1, 0)

        def floor(p: Piece) -> int:
            """The narrowest fitting may make `p`: its icon plus `min_width` columns of text."""
            if not (p.shrinkable and p.text):
                return p.width
            return min(p.width, (display_width(p.icon) + 1 if p.icon else 0) + p.min_width)

        def drop_lowest(pieces: list[Piece]) -> None:
            del pieces[min(reversed(range(len(pieces))), key=lambda i: pieces[i].priority)]

        kept = list(self.pieces)
        while True:
            while len(kept) > 1 and total(kept) > budget and total(kept, floor) > budget:
                drop_lowest(kept)
            trial = [replace(p) for p in kept]  # shortening changes pieces; keep the originals
            if len(trial) <= 1:
                if trial:
                    trial[0].shrink(budget)
                return trial
            if (over := total(trial) - budget) > 0:
                level_out(trial, over, floor)
            if total(trial) <= budget:
                return trial
            drop_lowest(kept)  # shortening fell short (wide characters); try with one fewer

    def render(self, budget: int | None = None) -> str:
        """Join the pieces, fitting them into `budget` columns when given."""
        pieces = self.fit(budget) if budget is not None else self.pieces
        sep = self.theme.paint(self.theme.separator, self.theme.separator_color)
        return sep.join(p.render(self.theme) for p in pieces)


# ------------------------------------------------------------------- config

OPTIONS_HELP = """\
Every section also takes these options:
  icon       text in front of the value; "" or null for none
  color      a color name ({colors}) or a raw SGR code such as "38;5;208";
             add your own names under the top-level "colors"
  empty      shown when the section has nothing to say; null hides the section
  priority   1-{max_priority}; when a row is wider than the terminal and "fit" is on,
             the lowest priority is dropped first (rightmost first among equals)
  max_width  always shorten the value (not counting the icon) to this many
             columns with "…" (0 = no limit)
  trim       which end gets cut, "end" or "start"
  shrink     true lets fitting shorten this section before dropping others when
             the row is too wide; on for cwd and session_name
  min_width  with shrink on, the fewest columns of the value (not counting the
             icon) fitting leaves; default 20, at least 2

"lines" holds up to {max_lines} rows; any section can go on any row, in any order.
Items in a row are one of:
  "name"                              a section with its defaults
  {{"section": "name", ...options}}     a section with options changed

Top-level keys (see --default-config): separator, separator_color, colors,
fit, padding (keep equal to statusLine.padding in settings.json), lines.
Any item can have "enabled": false to keep it (and its options) in the file
without showing it; --configure writes unchecked items this way.
Keys starting with "_" are ignored in any object, so "_comment" works as a comment."""


def global_problem(key: str, value: object) -> str | None:
    """Why `value` can't be used for top-level `key`, or None if it can."""
    match key:
        case "separator" | "separator_color" if not isinstance(value, str):
            return "must be a string"
        case "padding" if not (is_number(value) and value == int(value) and value >= 0):
            return "must be a whole number >= 0"
        case "fit" if not isinstance(value, bool):
            return "must be true or false"
        case "colors" if not (isinstance(value, dict) and all(
                isinstance(v, str) and re.fullmatch(r"[0-9;]*", v)
                for k, v in value.items() if not k.startswith("_"))):
            return 'must map names to SGR codes, such as {"orange": "38;5;208"}'
        case "lines" if not (isinstance(value, list) and all(isinstance(r, list) for r in value)):
            return "must be a list of rows, each a list of items"
    return None


def load_config(path: Path, *, explicit: bool = False) -> tuple[dict[str, Any], list[str]]:
    """The config merged over the defaults, and the problems that forced a default."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return dict(DEFAULT_CONFIG), [f"{path}: not found"] if explicit else []
    except (OSError, ValueError) as e:
        return dict(DEFAULT_CONFIG), [f"{path}: {e}"]
    return parse_config(raw, path)


def parse_config(raw: object, path: Path) -> tuple[dict[str, Any], list[str]]:
    """`raw` (a parsed config file) merged over the defaults, and the problems found."""
    if not isinstance(raw, dict):
        return dict(DEFAULT_CONFIG), [f"{path}: the top level must be an object"]
    cfg, problems = dict(DEFAULT_CONFIG), []
    for key, value in raw.items():
        if key not in GLOBAL_KEYS:
            continue  # --check reports unknown keys
        if why := global_problem(key, value):
            problems.append(f'{path}: "{key}" {why}; using the default')
        else:
            cfg[key] = value
    return cfg, problems


def check_config(cfg: Mapping[str, Any], raw: Mapping[str, Any]) -> Iterator[str]:
    """Problems --check reports beyond the ones load_config already found."""
    for key in raw:
        if key not in GLOBAL_KEYS and not key.startswith("_"):
            yield f"unknown top-level key {key!r}"
    colors = DEFAULT_COLORS | {k: v for k, v in cfg["colors"].items() if not k.startswith("_")}

    def bad_color(value: object) -> bool:
        return isinstance(value, str) and value != "" and value not in colors \
            and not re.fullmatch(SGR_CODE, value)

    if bad_color(cfg["separator_color"]):
        yield f"separator_color: unknown color {cfg['separator_color']!r}"

    def check_opts(where: str, item: Mapping[str, Any], sec: Section | None) -> Iterator[str]:
        defaults = sec.defaults if sec else COMMON_DEFAULTS
        for key, value in item.items():
            if key.startswith("_") or key in ITEM_KEYS:
                continue
            if key not in defaults:
                yield f"{where}: unknown option {key!r} (known: {', '.join(sorted(defaults))})"
                continue
            want = defaults[key]
            if not fits(key, value, want):
                kind = "text" if want is None else type(want).__name__
                yield f"{where}: option {key!r} should be {kind}, got {json.dumps(value)}"
            elif key == "trim" and value not in ("start", "end"):
                yield f'{where}: trim must be "start" or "end"'
            elif key == "priority" and is_number(value) and not 1 <= value <= MAX_PRIORITY:
                yield f"{where}: priority must be 1 to {MAX_PRIORITY}"
            elif is_number(value) and key != "priority" and value < 0:
                yield f"{where}: option {key!r} must be >= 0"
            elif (cap := {"decimals": MAX_DECIMALS, "bar": MAX_BAR}.get(key)) and value > cap:
                yield f"{where}: option {key!r} is capped at {cap}"
            elif key.endswith("color") and bad_color(value):
                yield f"{where}: unknown color {value!r} (add it under \"colors\" or use an SGR code such as \"38;5;208\")"
            elif isinstance(value, Mapping):
                for k, v in value.items():
                    if isinstance(k, str) and k.startswith("_"):
                        continue
                    if not isinstance(v, str):
                        yield f"{where}: {key}.{k} should be text, got {json.dumps(v)}"
                    elif key.endswith("colors") and bad_color(v):
                        yield f"{where}: {key}.{k}: unknown color {v!r}"
            elif (allowed := sec and sec.choices.get(key)) and isinstance(value, list):
                for entry in value:
                    if entry not in allowed:
                        yield f"{where}: {key} entry {entry!r} is not one of {', '.join(allowed)}"

    def check_section(where: str, item: object) -> Iterator[str]:
        if isinstance(item, dict) and not isinstance(item.get("enabled", True), bool):
            yield f'{where}: "enabled" must be true or false'
        if isinstance(item, dict) and "first" in item:
            yield (f'{where}: "first" groups are no longer supported; list the sections '
                   "separately (--configure converts them)")
            return
        name = item if isinstance(item, str) else item.get("section") if isinstance(item, dict) else None
        if not isinstance(name, str):
            yield f'{where}: expected a section name or {{"section": ...}}'
        elif name not in SECTIONS:
            yield f"{where}: unknown section {name!r} (see --list-sections)"
        elif isinstance(item, dict):
            yield from check_opts(f"{where} ({name})", item, SECTIONS[name])

    if len(cfg["lines"]) > MAX_LINES:
        yield f"only {MAX_LINES} lines are shown; line {MAX_LINES + 1} and later are ignored"
    for li, row in enumerate(cfg["lines"], 1):
        for ii, item in enumerate(row, 1):
            yield from check_section(f"line {li} item {ii}", item)


def is_disabled(item: object) -> bool:
    """`"enabled": false` keeps an item (and its options) in the file without showing it."""
    return isinstance(item, Mapping) and item.get("enabled") is False


def add_item(line: Line, item: Any) -> None:
    if is_disabled(item):
        return
    match item:
        case str():
            line.add(item)
        case {"section": str(name), **opts}:
            line.add(name, **opts)
        case _:
            line.warn("item?")


def item_name(item: object) -> str:
    match item:
        case str():
            return item
        case {"section": str(name)}:
            return name
    return "item?"


def build(cfg: Mapping[str, Any], ctx: Ctx, problems: Sequence[str] = ()) -> str:
    theme = Theme(DEFAULT_COLORS | cfg["colors"], cfg["separator"], cfg["separator_color"])
    budget = None
    if cfg["fit"] and (cols := ctx.env.get("COLUMNS", "")).isdigit():
        # Claude Code cuts wider rows with "…"; its docs ask for 4 spare columns plus padding.
        budget = int(cols) - 4 - 2 * int(cfg["padding"])
    rows = []
    for i, spec in enumerate(cfg["lines"][:MAX_LINES]):
        line = Line(ctx, theme)
        if i == 0 and problems:
            line.warn("config")
        for item in spec:
            try:  # one broken item shows its own ⚠, never blanks the row
                add_item(line, item)
            except Exception:
                traceback.print_exc()
                line.warn(item_name(item))
        if row := line.render(budget):
            rows.append(row)
    return "\n".join(rows)


# --------------------------------------------------------------------- cli

def demo_data(now: float) -> dict[str, Any]:
    """Sample input shaped like the documented schema, with times relative to now."""
    cwd = os.getcwd()
    return {
        "cwd": cwd, "session_id": "demo", "session_name": "demo session",
        "model": {"id": "claude-opus-5-5", "display_name": "Opus"},
        "workspace": {"current_dir": cwd, "project_dir": cwd, "added_dirs": []},
        "version": "2.1.300", "output_style": {"name": "default"},
        "cost": {"total_cost_usd": 1.2345, "total_duration_ms": 2_700_000,
                 "total_api_duration_ms": 600_000, "total_lines_added": 156,
                 "total_lines_removed": 23},
        "context_window": {"total_input_tokens": 62_000, "total_output_tokens": 1_200,
                           "context_window_size": 200_000, "used_percentage": 31,
                           "remaining_percentage": 69,
                           "current_usage": {"input_tokens": 2_000, "output_tokens": 1_200,
                                             "cache_creation_input_tokens": 5_000,
                                             "cache_read_input_tokens": 55_000}},
        "exceeds_200k_tokens": False,
        "prompt_cache": {"warm": True, "caching_observed": True, "ttl": "1h",
                         "expires_at": now + 42 * 60, "requests": 14, "misses": 2,
                         "expected_rebuilds": 1, "hit_ratio": 0.91,
                         "last_miss_cause": {"causes": ["tools_changed"]}},
        "fast_mode": False, "effort": {"level": "high"}, "thinking": {"enabled": True},
        "rate_limits": {"five_hour": {"used_percentage": 23.5, "resets_at": now + 72 * 60},
                        "seven_day": {"used_percentage": 41.2, "resets_at": now + 4 * 86400}},
        "vim": {"mode": "INSERT"},
        "pr": {"number": 1234, "url": "https://github.com/example/repo/pull/1234",
               "review_state": "approved"},
    }


def read_stdin() -> object:
    try:
        return json.loads(sys.stdin.buffer.read().decode("utf-8", "replace") or "{}")
    except ValueError:
        return {}


def list_sections() -> None:
    width = max(len(k) for sec in SECTIONS.values() for k in sec.defaults if k not in COMMON_DEFAULTS)
    for sec in SECTIONS.values():
        print(f"{sec.name}\n  {sec.doc}")
        for key, value in sec.defaults.items():
            if key not in COMMON_DEFAULTS:
                allowed = f" (any of: {', '.join(sec.choices[key])})" if key in sec.choices else ""
                print(f"  {key:<{width}} {json.dumps(value, ensure_ascii=False)}  {sec.docs.get(key, '')}{allowed}")
        common = {k: sec.defaults[k] for k in COMMON_DEFAULTS}
        print(f"  {'common:':<{width}} {json.dumps(common, ensure_ascii=False)}\n")
    print(OPTIONS_HELP.format(colors=", ".join(DEFAULT_COLORS), max_lines=MAX_LINES,
                              max_priority=MAX_PRIORITY))


# ------------------------------------------------------------- configurator
# --configure: a full-screen checklist of every item with a live preview.
# Plain ANSI on the alternate screen (not curses), so the preview is printed
# with exactly the escapes Claude Code would receive.

def fresh_data(now: float) -> dict[str, Any]:
    """A session before its first response: most values are still missing."""
    cwd = os.getcwd()
    return {
        "cwd": cwd, "session_id": "demo",
        "workspace": {"current_dir": cwd, "project_dir": cwd, "added_dirs": []},
        "model": {"id": "claude-opus-5-5", "display_name": "Opus"}, "version": "2.1.300",
        "output_style": {"name": "default"}, "effort": {"level": "high"},
        "cost": {"total_cost_usd": 0, "total_duration_ms": 0, "total_api_duration_ms": 0,
                 "total_lines_added": 0, "total_lines_removed": 0},
        "context_window": {"total_input_tokens": 0, "total_output_tokens": 0,
                           "context_window_size": 200_000, "used_percentage": None,
                           "remaining_percentage": None, "current_usage": None},
        "exceeds_200k_tokens": False, "fast_mode": False, "thinking": {"enabled": True},
    }


def api_data(now: float) -> dict[str, Any]:
    """Mid-session on API billing: no plan rate limits (so cost shows), cache gone cold."""
    data = demo_data(now)
    del data["rate_limits"]
    data["prompt_cache"] |= {"warm": False, "expires_at": None}
    return data


SCENARIOS = (("busy session", demo_data), ("new session", fresh_data),
             ("API billing, cold cache", api_data))

INVERSE, BOLD, GREY, CYAN, YELLOW = "\033[7m", "\033[1m", "\033[90m", "\033[36m", "\033[33m"
KEYS = {
    "\x1b[A": "up", "\x1bOA": "up", "k": "up",
    "\x1b[B": "down", "\x1bOB": "down", "j": "down",
    "\x1b[C": "open", "\x1bOC": "open", "l": "open", "o": "open",
    "\x1b[D": "close", "\x1bOD": "close", "h": "close",
    "\x1b[1;2A": "move_up", "K": "move_up",
    "\x1b[1;2B": "move_down", "J": "move_down",
    "\x1b[5~": "page_up", "\x1b[6~": "page_down",
    "\x1b[H": "home", "\x1bOH": "home", "g": "home",
    "\x1b[F": "end", "\x1bOF": "end", "G": "end",
    " ": "toggle", "\r": "toggle", "\n": "toggle", "x": "toggle",
    "+": "more", "=": "more", "-": "less", "_": "less",
    **{str(n): f"line{n}" for n in range(1, MAX_LINES + 1)},
    "d": "data", "w": "write", "q": "quit", "\x1b": "quit",
}
LINE_ACTIONS = tuple(f"line{n}" for n in range(1, MAX_LINES + 1))
LINE_KEYS = "/".join(map(str, range(1, MAX_LINES + 1)))
HELP_SECTION = (f"↑↓ select · space show/hide · +/- priority · → options · w save · q quit · "
                f"J/K move · {LINE_KEYS} line · d data")
HELP_OPTION = "↑↓ select · space on/off or change · +/- number · ← close · w save · q quit"
# Numeric options the configurator can change: (lowest, highest, step).
NUMBER_RANGES = {"priority": (1, MAX_PRIORITY, 1), "bar": (0, MAX_BAR, 1),
                 "decimals": (0, MAX_DECIMALS, 1), "max_width": (0, 200, 5),
                 "min_width": (2, 200, 1)}

type Slot = tuple[int, int | None, int | None]  # (line, index in line, option row); None index = header


@dataclass(slots=True)
class Entry:
    """One checkbox: a section, or an item this version doesn't understand (kept verbatim)."""
    spec: Any  # {"section": name, ...options} without "enabled", or the raw item
    enabled: bool = True

    @classmethod
    def of(cls, item: object) -> list[Entry]:
        """Entries for a config item; an old "first" group becomes its sections, one each."""
        match item:
            case str():
                return [cls({"section": item})]
            case {"section": str()}:
                return [cls({k: v for k, v in item.items() if k != "enabled"}, not is_disabled(item))]
            case {"first": list(children)}:
                group_priority = item.get("priority")
                entries = [e for child in children for e in cls.of(child)]
                for e in entries:
                    if e.known and group_priority is not None:
                        e.spec.setdefault("priority", group_priority)
                    if not is_disabled(item):
                        continue
                    if e.known:
                        e.enabled = False
                    elif isinstance(e.spec, dict):  # keep it in the file, still hidden at runtime
                        e.spec = e.spec | {"enabled": False}
                return entries
        return [cls(item)]

    @property
    def known(self) -> bool:
        return isinstance(self.spec, dict) and isinstance(self.spec.get("section"), str)

    @property
    def name(self) -> str:
        return self.spec["section"] if self.known else "?"

    def item(self) -> Any:
        """Back to config form; an enabled section without options is just its name."""
        if not self.known:
            return self.spec
        item = dict(self.spec)
        if not self.enabled:
            item["enabled"] = False
        return item["section"] if item.keys() == {"section"} else item


def describe(entry: Entry) -> tuple[str, str]:
    """(what the item is, its non-default options other than priority) for the list."""
    if not entry.known:
        return "not understood; hide it to drop it", json.dumps(entry.spec, ensure_ascii=False)
    if sec := SECTIONS.get(entry.name):
        about, defaults = sec.doc.split(". ")[0].removesuffix("."), sec.defaults
    else:
        about, defaults = "unknown section", {}
    opts = " ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in entry.spec.items()
                    if k not in ITEM_KEYS and k != "priority" and not k.startswith("_")
                    and v != defaults.get(k))
    return about, opts


@dataclass(slots=True, frozen=True)
class OptRow:
    """One row of a section's options panel."""
    key: str
    kind: str                 # "bool", "number", "choice", "cycle", or "text" (read-only note)
    choice: str | None = None  # the list entry a "choice" row turns on and off


def option_rows(entry: Entry) -> list[OptRow]:
    """The options panel for a section: everything changeable without typing."""
    if not entry.known or (sec := SECTIONS.get(entry.name)) is None:
        return []
    own = [k for k in sec.defaults if k not in COMMON_DEFAULTS]
    rows, text = [], []
    for key in ["priority", *own, "shrink", "min_width", "max_width", "trim", "color", "icon", "empty"]:
        default = sec.defaults[key]
        if key in sec.choices:
            rows += [OptRow(key, "choice", c) for c in sec.choices[key]]
        elif isinstance(default, bool):
            rows.append(OptRow(key, "bool"))
        elif is_number(default):
            rows.append(OptRow(key, "number"))
        elif key == "trim" or key.endswith("color"):
            rows.append(OptRow(key, "cycle"))
        else:
            text.append(key)
    if text:
        rows.append(OptRow(", ".join(text), "text"))
    return rows


def styled(width: int, *parts: tuple[str, str], base: str = "") -> str:
    """Styled segments cut to `width` columns and padded out, as one screen line."""
    out, used = [], 0
    for text, style in parts:
        if used >= width:
            break
        text = truncate(text, width - used)
        used += display_width(text)
        out.append(f"{base}{style}{text}{RESET}")
    return "".join(out) + (f"{base}{' ' * (width - used)}{RESET}" if base else "")


def format_config(cfg: Mapping[str, Any]) -> str:
    """JSON laid out like the hand-written file: one line per item."""
    def dump(value: object) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(", ", ": "))

    def row(items: list[Any]) -> str:
        if not items:
            return "    []"
        return "    [\n" + ",\n".join(f"      {dump(item)}" for item in items) + "\n    ]"

    parts = []
    for key, value in cfg.items():
        if key == "lines" and value:
            parts.append('  "lines": [\n' + ",\n".join(map(row, value)) + "\n  ]")
        else:
            parts.append(f"  {dump(key)}: {dump(value)}")
    return "{\n" + ",\n".join(parts) + "\n}\n"


class Configurator:
    def __init__(self, path: Path) -> None:
        self.path, notes = path, []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = None
            notes.append("new file")
        except (OSError, ValueError) as e:
            raw = None
            notes.append(f"couldn't read it ({e}); starting from the default")
        if not isinstance(raw, dict):
            raw = dict(DEFAULT_CONFIG)
        lines = raw.get("lines")
        if not isinstance(lines, list) or not all(isinstance(r, list) for r in lines):
            lines = DEFAULT_CONFIG["lines"]
            notes.append('"lines" was unusable; starting from the default')
        self.top = {k: v for k, v in raw.items() if k != "lines"}  # kept as written, _comment included
        self.rows = [[e for item in row for e in Entry.of(item)] for row in lines[:MAX_LINES]]
        for row in lines[MAX_LINES:]:  # only MAX_LINES are shown, so extras join the last line
            self.rows[-1] += [e for item in row for e in Entry.of(item)]
        self.rows += [[] for _ in range(MAX_LINES - len(self.rows))]
        # Sections not in the config yet start hidden, after the last line in use.
        used = {e.name for row in self.rows for e in row if e.known}
        last = max((r for r, row in enumerate(self.rows) if row), default=0)
        self.rows[last] += [Entry({"section": n}, enabled=False) for n in SECTIONS if n not in used]
        had_groups = any(isinstance(i, dict) and "first" in i for row in lines for i in row)
        self.converted = had_groups or len(lines) > MAX_LINES
        changes = [*(["grouped sections split apart"] if had_groups else []),
                   *([f"lines past {MAX_LINES} moved to line {MAX_LINES}"] if len(lines) > MAX_LINES else [])]
        if changes:
            notes.append(f"{', '.join(changes)}; save to keep")
        self.note = "; ".join(notes)
        self.initial = self.config()
        self.open: Entry | None = None  # the section whose options are showing
        self.sel: Slot = (last, 0, None)
        self.select(-len(self.slots()))
        self.scenario, self.scroll, self.prompt, self.message = 0, 0, False, ""
        self.writes = 0  # saves made with w

    # ---- model

    def config(self) -> dict[str, Any]:
        lines = [[e.item() for e in row if e.known or e.enabled] for row in self.rows]
        while lines and not lines[-1]:  # empty lines in the middle stay, to keep positions
            lines.pop()
        return self.top | {"lines": lines}

    @property
    def dirty(self) -> bool:
        return self.converted or self.config() != self.initial

    def view(self) -> list[Slot]:
        """Screen order of the list: each line's header, its sections, the open options panel."""
        out: list[Slot] = []
        for r, row in enumerate(self.rows):
            out.append((r, None, None))
            for i, e in enumerate(row):
                out.append((r, i, None))
                if e is self.open:
                    out += [(r, i, k) for k in range(len(option_rows(e)))]
        return out

    def slots(self) -> list[Slot]:
        """Selectable rows: sections and changeable options."""
        return [s for s in self.view()
                if s[1] is not None and (s[2] is None or self.option(s).kind != "text")]

    def entry(self, slot: Slot) -> Entry:
        r, i, _ = slot
        return self.rows[r][i]

    def option(self, slot: Slot) -> OptRow:
        return option_rows(self.entry(slot))[slot[2]]

    def select(self, delta: int) -> None:
        if slots := self.slots():
            at = slots.index(self.sel) if self.sel in slots else 0
            self.sel = slots[min(max(at + delta, 0), len(slots) - 1)]

    def find(self, e: Entry) -> Slot:
        return next((r, i, None) for r, row in enumerate(self.rows) for i, x in enumerate(row) if x is e)

    def move(self, delta: int) -> None:
        """Move the selected section one place; past either end of a line it changes line."""
        e = self.entry(self.sel)
        r, i, _ = self.sel
        row, j = self.rows[r], i + delta
        if 0 <= j < len(row):
            row[i], row[j] = row[j], row[i]
        elif delta > 0 and r + 1 < len(self.rows):
            self.rows[r + 1].insert(0, row.pop(i))
        elif delta < 0 and r > 0:
            self.rows[r - 1].append(row.pop(i))
        self.sel = self.find(e)

    def put_on_line(self, target: int) -> None:
        """Send the selected section to the end of line `target` (0-based) and show it."""
        e = self.entry(self.sel)
        r, i, _ = self.sel
        self.rows[target].append(self.rows[r].pop(i))
        e.enabled = True
        self.sel = self.find(e)
        self.message = f"{e.name} is on line {target + 1}."

    # ---- options

    def value(self, e: Entry, key: str) -> Any:
        """The option's effective value; a wrongly typed one counts as the default, as at runtime."""
        default = SECTIONS[e.name].defaults[key]
        current = e.spec.get(key, default)
        return current if fits(key, current, default) else default

    def set_value(self, e: Entry, key: str, value: Any) -> None:
        """Store an option; a value equal to the section's default is left out of the file."""
        default = SECTIONS[e.name].defaults[key]
        same = value == default or key.endswith("color") and {value, default} <= {"", "none"}
        if same:
            e.spec.pop(key, None)
        else:
            e.spec[key] = value

    def colors(self) -> list[str]:
        custom = self.top.get("colors")
        custom = {k: v for k, v in custom.items() if not k.startswith("_")} if isinstance(custom, dict) else {}
        return list(DEFAULT_COLORS | custom)

    def change(self, slot: Slot, delta: int) -> None:
        """Space on an option row (delta 0), or +/- (delta ±1)."""
        e, opt = self.entry(slot), self.option(slot)
        current = self.value(e, opt.key)
        match opt.kind:
            case "bool" if delta == 0:
                self.set_value(e, opt.key, not current)
            case "choice" if delta == 0:
                chosen = list(current) if isinstance(current, list) else []
                if opt.choice in chosen:
                    chosen.remove(opt.choice)
                else:  # declared order first, then anything else the file had
                    declared = SECTIONS[e.name].choices[opt.key]
                    chosen = ([c for c in declared if c in chosen or c == opt.choice]
                              + [c for c in chosen if c not in declared])
                self.set_value(e, opt.key, chosen)
            case "number":
                self.adjust(e, opt.key, delta or 1)
            case "cycle":
                values = ["end", "start"] if opt.key == "trim" else self.colors()
                now = "none" if current in ("", None) and opt.key != "trim" else current
                at = values.index(now) if now in values else -1
                self.set_value(e, opt.key, values[(at + (delta or 1)) % len(values)])

    def adjust(self, e: Entry, key: str, delta: int) -> None:
        """Step a number; a value already outside the range still moves the way pressed."""
        low, high, step = NUMBER_RANGES.get(key, (0, 999, 1))
        current = self.value(e, key)
        new = current + delta * step
        new = max(new, min(low, current)) if delta < 0 else min(new, max(high, current))
        self.set_value(e, key, int(new) if float(new).is_integer() else new)

    # ---- keys

    def handle(self, key: str) -> bool | None:
        """Apply a key; True/False ends the session (save or not), None carries on."""
        if self.prompt:
            self.prompt = False
            match key.lower():
                case "y":
                    return True
                case "n":
                    return False
            self.message = "Back to editing."
            return None
        self.message = ""
        action = KEYS.get(key)
        if not self.slots() and action not in ("data", "write", "quit"):
            return None
        on_option = self.sel[2] is not None
        if on_option and action in ("move_up", "move_down", "close", *LINE_ACTIONS):
            # these act on the section itself: close its options and select it
            self.sel, self.open = self.find(self.entry(self.sel)), None
            on_option = False
        match action:
            case "up":
                self.select(-1)
            case "down":
                self.select(1)
            case "page_up":
                self.select(-10)
            case "page_down":
                self.select(10)
            case "home":
                self.select(-len(self.slots()))
            case "end":
                self.select(len(self.slots()))
            case "open" if not on_option:
                e = self.entry(self.sel)
                self.open = e if option_rows(e) else None
                if self.open is not None:
                    self.select(1)
            case "close":
                self.open = None
            case "move_up":
                self.move(-1)
            case "move_down":
                self.move(1)
            case "toggle" if on_option:
                self.change(self.sel, 0)
            case "toggle":
                e = self.entry(self.sel)
                e.enabled = not e.enabled
            case "more" | "less" if on_option:
                self.change(self.sel, 1 if action == "more" else -1)
            case "more" | "less" if self.entry(self.sel).name in SECTIONS:
                self.adjust(self.entry(self.sel), "priority", 1 if action == "more" else -1)
            case str() if action in LINE_ACTIONS:
                self.put_on_line(int(action.removeprefix("line")) - 1)
            case "data":
                self.scenario = (self.scenario + 1) % len(SCENARIOS)
            case "write":
                self.write()
            case "quit":
                if not self.dirty:
                    return False
                self.prompt = True
        return None

    # ---- screen

    def render_item(self, item: object, width: int, data: object, now: float) -> str:
        cfg, _ = parse_config(self.top | {"lines": [[item]]}, self.path)
        return build(cfg, Ctx(data, now=now, env=os.environ | {"COLUMNS": str(width)}))

    def draw(self, width: int, height: int) -> str:
        now = time.time()
        name, make = SCENARIOS[self.scenario]
        data = make(now)
        generated = self.config()
        cfg, problems = parse_config(generated, self.path)
        preview = build(cfg, Ctx(data, now=now, env=os.environ | {"COLUMNS": str(width)}), problems)
        problems = [p.removeprefix(f"{self.path}: ") for p in [*problems, *check_config(cfg, generated)]]

        title = f" status-line configurator · ~/{self.path.relative_to(Path.home())}" \
            if self.path.is_relative_to(Path.home()) else f" status-line configurator · {self.path}"
        state = " · modified " if self.dirty else " "
        top = [styled(width, (title, BOLD), (f" ({self.note})" if self.note else "", ""), (state, ""),
                      base=INVERSE),
               styled(width, (f"Preview with a {name} (d to change), {width} columns wide:", GREY))]
        top += preview.split("\n") if preview else [styled(width, ("(nothing to show)", GREY))]
        if self.slots():  # the selected section on its own, shown or not
            e = self.entry(self.sel)
            label = "Selected: "
            alone = self.render_item(Entry(e.spec).item(), width - len(label), data, now) if e.known else ""
            top.append(styled(len(label), (label, GREY)) + alone.split("\n")[0] if alone else
                       styled(width, (label, GREY), ("(nothing to show with this data)", GREY)))
        if problems:
            more = f" (+{len(problems) - 1} more; run --check)" if len(problems) > 1 else ""
            top.append(styled(width, (f"⚠ {problems[0]}{more}", YELLOW)))
        top.append(styled(width, ("─" * width, GREY)))

        if self.prompt:
            footer = styled(width, (f" Save to {self.path.name}? y = save and quit · n = quit without "
                                    "saving · any other key = keep editing", BOLD), base=INVERSE)
        else:
            help_text = HELP_OPTION if self.sel[2] is not None else HELP_SECTION
            footer = styled(width, (f" {self.message or help_text}", ""), base=INVERSE)

        room = max(height - len(top) - 1, 1)
        view = self.view()
        at = next((k for k, s in enumerate(view) if s == self.sel), 0)
        if self.sel[2] is not None:  # show the rest of the open panel (its note) when it fits
            tail = max(k for k, s in enumerate(view) if s[:2] == self.sel[:2])
            if tail - at < room and tail >= self.scroll + room:
                self.scroll = tail - room + 1
        if at - 1 <= self.scroll:  # keep the line header above the first item in sight
            self.scroll = max(at - 1, 0)
        elif at >= self.scroll + room:
            self.scroll = at - room + 1
        self.scroll = min(self.scroll, max(len(view) - room, 0))
        body = [self.list_line(s, width) for s in view[self.scroll:self.scroll + room]]
        body += [""] * (room - len(body))
        return "\n".join(line + "\033[K" for line in (top + body)[:height - 1] + [footer])

    def list_line(self, slot: Slot, width: int) -> str:
        r, i, k = slot
        base = INVERSE if slot == self.sel else ""
        if i is None:
            shown = sum(e.enabled for e in self.rows[r])
            about = f" (empty; press {LINE_KEYS} on a section to put it here)" if not shown else ""
            return styled(width, (f"Line {r + 1}", BOLD), (about, GREY))
        e = self.entry(slot)
        if k is not None:
            return self.option_line(e, option_rows(e)[k], width, base)
        about, opts = describe(e)
        arrow = "▾" if e is self.open else "▸" if option_rows(e) else " "
        parts = [(f"{arrow} [{'x' if e.enabled else ' '}] ", ""), (f"{e.name:<13}", "" if e.enabled else GREY)]
        if e.known and e.name in SECTIONS:
            priority = self.value(e, "priority")
            parts.append((f" priority {priority:<3g}", CYAN if "priority" in e.spec else GREY))
        if opts:
            parts.append((f" {opts} ", CYAN))
        parts.append((f" {about}", GREY))
        return styled(width, *parts, base=base)

    def option_line(self, e: Entry, opt: OptRow, width: int, base: str) -> str:
        indent = "      "
        if opt.kind == "text":
            return styled(width, (f"{indent}{opt.key}: edit these in the JSON file", GREY))
        sec = SECTIONS[e.name]
        current = self.value(e, opt.key)
        changed = opt.key in e.spec
        doc = sec.docs.get(opt.key, "")
        match opt.kind:
            case "bool":
                label, value = f"[{'x' if current else ' '}] {opt.key}", ""
            case "choice":
                on = isinstance(current, list) and opt.choice in current
                label, value = f"[{'x' if on else ' '}] {opt.key}: {opt.choice}", ""
                if opt.choice != sec.choices[opt.key][0]:
                    doc = ""  # said once, on the first choice
            case "number":
                label, value = f"    {opt.key}", f"{current:g}" if is_number(current) else str(current)
                doc = f"{doc}  (+/- to change)"
            case _:
                label, value = f"    {opt.key}", str(current) if current not in ("", None) else "none"
                doc = f"{doc}  (space to change)"
        return styled(width, (indent, ""), (f"{label:<28}", ""), (f"{value:<8} ", CYAN if changed else ""),
                      (doc, GREY), base=base)

    # ---- terminal

    def run(self) -> bool:
        """Interact until the user quits; True means save."""
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        out = sys.stdout
        try:
            tty.setcbreak(fd)
            # Ctrl-Z would stop us with the terminal still taken over; make it a plain key.
            attrs, off = termios.tcgetattr(fd), os.fpathconf(fd, "PC_VDISABLE")  # 0xff on macOS
            for name in ("VSUSP", "VDSUSP"):
                if (index := getattr(termios, name, None)) is not None:
                    attrs[6][index] = bytes([off])
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            out.write("\033[?1049h\033[?25l\033[?7l")  # alternate screen, hide cursor, no wrap
            size = None
            redraw = True
            while True:
                if (now_size := terminal_size()) != size:
                    size, redraw = now_size, True
                if redraw:
                    with contextlib.redirect_stderr(io.StringIO()):  # section tracebacks
                        screen = self.draw(size.columns, size.lines)
                    out.write("\033[H" + screen + "\033[J")
                    out.flush()
                    redraw = False
                if (key := read_key(fd, 0.25)) is None:
                    continue
                redraw = True
                if (done := self.handle(key)) is not None:
                    return done
        finally:
            out.write("\033[?7h\033[?25h\033[?1049l")
            out.flush()
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)

    def write(self) -> None:
        """w: save now and keep editing."""
        if not self.dirty:
            self.message = "No changes to save."
            return
        try:
            backup = self.save()
        except OSError as e:
            self.message = f"Couldn't save: {e}"
            return
        self.initial, self.converted, self.note = self.config(), False, ""  # the notes are about the old file
        self.writes += 1
        self.message = f"Saved {self.path.name}" + (f" (previous version: {backup.name})" if backup else "") + "."

    def save(self) -> Path | None:
        """Write the config atomically; returns the backup of the previous file, if any.

        A symlinked config (say, into a dotfiles repo) is written through to its
        target, and an existing file keeps its permissions.
        """
        target = Path(os.path.realpath(self.path))
        backup, mode = None, 0o600
        if target.exists():
            mode = target.stat().st_mode & 0o777
            backup = target.with_name(target.name + ".bak")
            shutil.copy2(target, backup)
        tmp = target.with_name(f".{target.name}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(format_config(self.config()))
            os.chmod(tmp, mode)  # os.open's mode is filtered by the umask
            os.replace(tmp, target)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise
        return backup


def terminal_size() -> os.terminal_size:
    """The real size of the terminal (exported COLUMNS/LINES must not win here)."""
    try:
        return os.get_terminal_size(sys.stdout.fileno())
    except OSError:
        return shutil.get_terminal_size()


def read_key(fd: int, timeout: float) -> str | None:
    """One keypress (a whole escape sequence for arrows etc.), or None after `timeout`."""
    if not select.select([fd], [], [], timeout)[0]:
        return None
    data = os.read(fd, 1)
    if data == b"\x1b":  # an escape sequence follows quickly; a lone Esc doesn't
        while select.select([fd], [], [], 0.1)[0]:
            data += os.read(fd, 1)
            if len(data) == 2 and data[1:] not in (b"[", b"O"):
                break
            if len(data) > 2 and (data[-1:].isalpha() or data[-1:] == b"~"):
                break
    return data.decode("utf-8", "replace")


def configure(path: Path) -> int:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("status-line: --configure needs an interactive terminal", file=sys.stderr)
        return 1
    app = Configurator(path)
    try:
        save = app.run()
    except KeyboardInterrupt:
        print("Interrupted; nothing saved.")
        return 130
    if not save:
        match app.dirty, app.writes:
            case True, 0:
                print("Not saved.")
            case True, _:
                print(f"Saved {path} earlier; the changes after that were not saved.")
            case False, 0:
                print("No changes.")
            case False, _:
                print(f"Saved {path}.")
        return 0
    try:
        backup = app.save()
    except OSError as e:
        print(f"Couldn't save {path}: {e}\nHere is the config, to save by hand:\n", file=sys.stderr)
        print(format_config(app.config()), end="")
        return 1
    print(f"Saved {path}" + (f" (previous version: {backup.name})" if backup else ""))
    cfg, problems = load_config(path)
    for problem in [*problems, *check_config(cfg, app.config())]:
        print(f"  ⚠ {problem}")
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    # Defined here, not at module level, so argparse loads only when there are arguments.
    class Parser(argparse.ArgumentParser):
        def error(self, message: str) -> None:  # usage to stderr, exit 1
            self.print_usage(sys.stderr)
            self.exit(1, f"{self.prog}: error: {message}\n")

    p = Parser(description="Claude Code status line. With no options, reads Claude Code's "
                           "session JSON on stdin and prints the rows configured in "
                           f"~/{CONFIG_PATH.relative_to(Path.home())}.")
    p.add_argument("-c", "--config", type=Path, help="config file to use instead of the default")
    p.add_argument("--check", action="store_true", help="validate the config; exit 1 on problems")
    p.add_argument("--demo", action="store_true", help="render with built-in sample data instead of stdin")
    p.add_argument("--list-sections", action="store_true", help="describe every section and option")
    p.add_argument("--default-config", action="store_true", help="print the built-in default config")
    p.add_argument("--configure", action="store_true",
                   help="full-screen editor: check/uncheck and reorder items with a live preview, "
                        "then save the config on exit")
    return p.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv) if argv else None  # Claude Code passes no arguments
    if args and args.list_sections:
        list_sections()
        return 0
    if args and args.configure:
        return configure(args.config or CONFIG_PATH)
    if args and args.default_config:
        print(json.dumps(DEFAULT_CONFIG, indent=2, ensure_ascii=False))
        return 0
    path = args.config if args and args.config else CONFIG_PATH
    cfg, problems = load_config(path, explicit=bool(args and args.config))
    if args and args.check:
        try:  # load_config already reported an unreadable file
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        problems += check_config(cfg, raw if isinstance(raw, dict) else {})
        for problem in problems:
            print(problem)
        if not problems:
            print(f"{path}: ok" if path.exists() else f"{path}: not found, so the built-in default is used")
        return 1 if problems else 0
    for problem in problems:
        print(f"status-line: {problem}", file=sys.stderr)
    demo = bool(args and args.demo)
    if not demo and sys.stdin.isatty():  # run by hand: nothing will arrive, so don't wait for it
        print("status-line: expects Claude Code's session data on stdin, and none comes from a terminal.\n"
              "Try --demo to see it with sample data, --configure to edit the layout, or --help.",
              file=sys.stderr)
        return 2
    now = time.time()
    data = demo_data(now) if demo else read_stdin()
    sys.stdout.write(build(cfg, Ctx(data, now=now), problems))
    if args and args.demo:
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    if sys.argv[1:]:  # command-line use: let errors show and exit non-zero
        sys.exit(main(sys.argv[1:]))
    try:
        sys.exit(main([]))
    except Exception:
        # Claude Code blanks the line on a non-zero exit; say something instead.
        traceback.print_exc()
        sys.stdout.write("⚠ status-line")
        sys.exit(0)

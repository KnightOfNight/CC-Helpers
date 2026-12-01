# CC-Helpers

Helper scripts for [Claude Code](https://claude.com/claude-code).

## status-line.py

A status line for Claude Code that you arrange without touching code. Choose
from sections such as the session name, folder, git branch and status, pull
request, context use, model, prompt cache, plan limits, cost and the time.
Put them on up to three rows, in any order. When the terminal is too narrow,
the sections you care least about are dropped first.

The layout is a JSON file. Edit it by hand or with the built-in full-screen
configurator, which shows a live preview as you go.

```text
🏷️ my session | 📁 ~/src/app | 🌿 feature/login | 🧠 31% | 🤖 Opus high
```

Quick start (needs Python 3.15):

```sh
git clone https://github.com/KnightOfNight/CC-Helpers.git ~/src/CC-Helpers
ln -s ~/src/CC-Helpers/status-line.py ~/.claude/status-line.py
```

Then set `"statusLine": {"type": "command", "command": "~/.claude/status-line.py"}`
in `~/.claude/settings.json` and run `~/.claude/status-line.py --configure`.

Full documentation: [status-line.md](status-line.md)

## License

GPL-3.0. See [LICENSE](LICENSE).

# herdr-idle-closer

A [herdr](https://herdr.dev) plugin that closes Claude Code sessions you forgot about.
Every few minutes it checks your herdr panes and closes any Claude Code session that
has been idle for longer than a limit you set (8 hours by default).

## Install

```bash
herdr plugin install scottfoster/herdr-idle-closer
```

The background checker starts the next time the herdr server starts. To start it
right away without restarting herdr (which would close your panes):

```bash
herdr plugin action invoke scottfoster.idle-closer.start
```

Requires herdr 0.9.0+ and Python 3.11+ on `PATH`. macOS and Linux.

## What gets closed

A Claude Code pane is closed when it has been idle for at least `idle_hours`.
Idle time runs from the later of:

- the last user or assistant message in the session's transcript
  (`~/.claude/projects/*/<session-id>.jsonl`), and
- the last time herdr saw the agent change state.

These are **never** closed:

- the pane you have focused
- agents that are `working`
- agents that are `blocked` (waiting on a permission prompt or question)

Closing a pane ends the session, but its history is kept. Every close shows a herdr
notification and appends a line to `~/.local/state/herdr-idle-closer/closed.log`
with the command to bring it back:

```
2026-12-11T04:19:12  20.8h  Fix login redirect  cd /path/to/project && claude --resume <session-id>
```

## Settings

On first run the plugin copies `config.example.toml` into herdr's config folder for
the plugin. Find it with:

```bash
herdr plugin config-dir scottfoster.idle-closer
```

```toml
idle_hours = 8      # close after this many idle hours
check_minutes = 5   # how often to check
dry_run = false     # true = log what would close, close nothing
```

Changes apply at the next check. No restart needed.

## Actions

| Action | What it does |
|---|---|
| `scottfoster.idle-closer.status` | Notification with how many sessions are over the limit |
| `scottfoster.idle-closer.sweep` | Check now and close anything over the limit |
| `scottfoster.idle-closer.start` | Start the background checker if it is not running |

From a terminal, `run.sh status` in the plugin folder lists every session with its
idle time. `run.sh stop` stops the checker.

## Files

Logs and state live in `~/.local/state/herdr-idle-closer/` (or `$XDG_STATE_HOME`):
`idle-closer.log`, `closed.log`, `state.json`.

## License

MIT

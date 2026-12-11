# herdr-idle-closer

A [herdr](https://herdr.dev) plugin that keeps herdr tidy. Every few minutes it:

- closes Claude Code sessions that have been idle longer than a limit you set
  (8 hours by default),
- closes panes where Claude has quit and left a shell sitting at its prompt, and
- closes the tab, and the whole workspace, when nothing else is running in it.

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

**Idle sessions.** A Claude Code pane is closed when it has been idle for at least
`idle_hours`. Idle time runs from the later of:

- the last user or assistant message in the session's transcript
  (`~/.claude/projects/*/<session-id>.jsonl`), and
- the last time herdr saw the agent change state.

**Quit sessions.** When Claude Code exits it leaves its shell sitting at a prompt.
A pane where the plugin earlier saw Claude running (as reported by herdr) and that is
now a bare idle shell is closed after `quit_grace_minutes` (15 by default, so you can
still use the shell right after quitting). Text on the screen never decides this:
anything can print Claude's exit message. A session started and quit between two
checks is not noticed.

**Tabs and workspaces.** When a pane is closed, its tab is closed too if every other
pane in it is a bare idle shell. If that leaves nothing but bare idle shells in the
workspace, the whole workspace is closed. A bare idle shell means no agent, nothing
running in the foreground and no background jobs.

These are **never** closed:

- the pane you have focused
- agents that are `working` or `blocked` (waiting on a permission prompt or question)
- other agents (Codex, Gemini, ...)
- any pane with a command running, and any tab or workspace that holds one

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
idle_hours = 8                 # close Claude sessions idle this many hours
quit_grace_minutes = 15        # close quit-Claude shells after this many minutes
close_empty_tabs = true        # also close the tab when nothing else runs in it
close_empty_workspaces = true  # ...and the workspace
check_minutes = 5              # how often to check
dry_run = false                # true = log what would close, close nothing
```

Changes apply at the next check. No restart needed.

## Actions

| Action | What it does |
|---|---|
| `scottfoster.idle-closer.status` | Notification with how many sessions are over the limit |
| `scottfoster.idle-closer.sweep` | Check now and close everything that is due |
| `scottfoster.idle-closer.start` | Start the background checker if it is not running |

From a terminal, `run.sh status` in the plugin folder lists every session with its
idle time. `run.sh stop` stops the checker.

## Files

Logs and state live in `~/.local/state/herdr-idle-closer/` (or `$XDG_STATE_HOME`):
`idle-closer.log`, `closed.log`, `state.json`.

## License

MIT

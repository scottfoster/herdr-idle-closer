#!/usr/bin/env python3
"""Keep herdr tidy: close Claude Code sessions that sit idle, and the shells they leave.

Subcommands:
  start    launch the background checker (detached) unless one is running
  daemon   run the checker loop in the foreground
  status   list Claude panes, idle times and what is due to close (closes nothing)
  sweep    run one check now and close what is due
  stop     stop the background checker

Closes:
  - Claude panes idle >= idle_hours. Idle time = since the later of the last
    user/assistant message in the transcript and the last herdr state change.
  - Panes where herdr earlier reported Claude running and that are now a bare
    shell at its prompt (Claude quit), after quit_grace_minutes.
  - The tab, and the whole workspace, when everything else left in it is a bare
    idle shell (no agent, nothing running, no background jobs).
Never closes the focused pane, working or blocked agents, other agents, or any
pane with a command running.
"""
import argparse
import datetime as dt
import fcntl
import glob
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import tomllib

ROOT = os.path.dirname(os.path.abspath(__file__))
PLUGIN_ID = "scottfoster.idle-closer"
STATE_DIR = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
                         "herdr-idle-closer")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
LOCK_FILE = os.path.join(STATE_DIR, "daemon.lock")
PID_FILE = os.path.join(STATE_DIR, "daemon.pid")
LOG_FILE = os.path.join(STATE_DIR, "idle-closer.log")
CLOSED_FILE = os.path.join(STATE_DIR, "closed.log")
DEFAULTS = {"idle_hours": 8.0, "quit_grace_minutes": 15.0, "check_minutes": 5.0, "dry_run": False,
            "close_empty_tabs": True, "close_empty_workspaces": True}
IDLE_STATES = {"idle", "done"}
TAIL_BYTES = 4 * 1024 * 1024
UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")


def herdr_bin():
    return (os.environ.get("HERDR_BIN_PATH") or shutil.which("herdr")
            or os.path.expanduser("~/.local/bin/herdr"))


def log(msg):
    os.makedirs(STATE_DIR, exist_ok=True)
    line = f"{dt.datetime.now().isoformat(timespec='seconds')} {msg}"
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")
    return line


_config_dir = None


def config_dir():
    """herdr's per-plugin config dir (survives plugin updates); asked of herdr outside a hook."""
    global _config_dir
    if _config_dir is None:
        _config_dir = os.environ.get("HERDR_PLUGIN_CONFIG_DIR") or ""
        if not _config_dir:
            try:
                _config_dir = herdr("plugin", "config-dir", PLUGIN_ID).strip()
            except Exception:
                _config_dir = ""
    return _config_dir or None


def config_path():
    d = config_dir()
    if not d:
        return None
    path = os.path.join(d, "config.toml")
    if not os.path.exists(path):  # first run: seed from the example
        os.makedirs(d, exist_ok=True)
        shutil.copyfile(os.path.join(ROOT, "config.example.toml"), path)
    return path


def load_config():
    cfg = dict(DEFAULTS)
    try:
        path = config_path()
        if path:
            with open(path, "rb") as f:
                cfg.update(tomllib.load(f))
    except Exception as e:  # keep running on a bad edit, with defaults
        log(f"config.toml unreadable, using defaults: {e}")
    return cfg


def herdr(*args, check=True):
    r = subprocess.run([herdr_bin(), *args], capture_output=True, text=True, timeout=30)
    if check and r.returncode != 0:
        raise RuntimeError(f"herdr {' '.join(args)} failed: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout


def list_agents():
    data = json.loads(herdr("agent", "list"))
    return data.get("result", {}).get("agents", [])


def last_message_time(session_id):
    """Epoch seconds of the last user/assistant entry in the transcript, or None."""
    if not session_id or not UUID_RE.match(session_id):
        return None
    paths = glob.glob(os.path.expanduser(f"~/.claude/projects/*/{session_id}.jsonl"))
    if not paths:
        return None
    path = max(paths, key=os.path.getmtime)
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - TAIL_BYTES))
        lines = f.read().splitlines()
    for raw in reversed(lines):
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if entry.get("type") in ("user", "assistant") and entry.get("timestamp"):
            ts = entry["timestamp"].replace("Z", "+00:00")
            try:
                return dt.datetime.fromisoformat(ts).timestamp()
            except ValueError:
                continue
    return None


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def save_state(state):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, STATE_FILE)


def fmt_hours(sec):
    return f"{sec / 3600:.1f}h"


SHELLS = {"bash", "zsh", "fish", "sh", "dash", "ksh", "tcsh", "csh", "nu", "elvish", "xonsh"}
PROMPT_END = re.compile(r"[\$%#>:❯➜»λ]\s*$")
RESUME_LINE = re.compile(r"^\s*claude --resume ([0-9a-fA-F-]{36})\s*$")


def list_panes():
    data = json.loads(herdr("pane", "list"))
    return data.get("result", {}).get("panes", [])


def idle_shell(pane_id):
    """True when the pane is just a shell at its prompt: nothing in the foreground
    but the shell, and the shell has no child processes (no background jobs)."""
    try:
        info = json.loads(herdr("pane", "process-info", "--pane", pane_id))["result"]["process_info"]
    except Exception:
        return False
    shell_pid = info.get("shell_pid")
    procs = info.get("foreground_processes") or []
    if not shell_pid or info.get("foreground_process_group_id") != shell_pid:
        return False
    if any(p.get("name", "").lstrip("-") not in SHELLS for p in procs):
        return False
    kids = subprocess.run(["pgrep", "-P", str(shell_pid)], capture_output=True, text=True)
    return not kids.stdout.strip()


def quit_screen(pane_id):
    """Session id if the pane's screen ends with Claude Code's exit message and a
    bare prompt ("Resume this session with: / claude --resume <id> / prompt").
    Only used to fill in a missing session id for the resume log, never to decide
    whether a pane is closed."""
    try:
        lines = [l.rstrip() for l in herdr("pane", "read", pane_id).splitlines() if l.strip()]
    except Exception:
        return None
    if len(lines) < 3 or lines[-3].strip() != "Resume this session with:":
        return None
    m = RESUME_LINE.match(lines[-2])
    if not m or not PROMPT_END.search(lines[-1]):
        return None
    return m.group(1)


def evaluate(update_state=True, idle_hours=None, quit_grace=None):
    """Return (rows, panes, cfg). Rows cover Claude panes (running or quit), each with
    idle seconds and a reason; reason "over limit" or "quit" means close it."""
    cfg = load_config()
    if idle_hours is not None:
        cfg["idle_hours"] = idle_hours
    if quit_grace is not None:
        cfg["quit_grace_minutes"] = quit_grace
    now = time.time()
    state = load_state()
    if "agents" not in state:  # state from 0.1.0 was the agents map alone
        state = {"agents": state}
    agents_state, claude_seen, quit_state = {}, dict(state.get("claude_panes", {})), {}
    rows = []
    panes = list_panes()
    for a in list_agents():
        if a.get("agent") != "claude":
            continue
        sid = (a.get("agent_session") or {}).get("value")
        key = f"{a.get('pane_id')}|{sid}"
        prev = state["agents"].get(key)
        seq = a.get("state_change_seq")
        status = a.get("agent_status")
        last_msg = last_message_time(sid)
        claude_seen[a["pane_id"]] = {"sid": sid, "seen": now}
        if a.get("focused") or status not in IDLE_STATES:
            since = now  # active or being looked at: clock restarts
        elif prev is None:
            since = last_msg or now  # first sighting: trust transcript, else start now
        elif prev.get("seq") != seq:
            since = now  # changed state since last check
        else:
            since = prev["since"]
        agents_state[key] = {"seq": seq, "since": since}
        idle = max(0.0, now - max(since, last_msg or 0))
        if a.get("focused"):
            reason = "focused"
        elif status not in IDLE_STATES:
            reason = status
        elif idle >= cfg["idle_hours"] * 3600:
            reason = "over limit"
        else:
            reason = "idle"
        rows.append({**a, "session_id": sid, "idle": idle, "reason": reason})
    # Panes where Claude has exited and left a shell sitting at its prompt.
    live = {p["pane_id"] for p in panes}
    for p in panes:
        pid = p["pane_id"]
        if p.get("agent") or p.get("focused"):
            continue
        # Only a pane where herdr itself reported Claude running counts. Screen text is
        # never the trigger: anything can print Claude's exit message into a terminal.
        seen_claude = claude_seen.get(pid)
        if not seen_claude or not idle_shell(pid):
            continue
        sid = seen_claude.get("sid") or quit_screen(pid) or ""
        since = (state.get("quit") or {}).get(pid, now)
        quit_state[pid] = since
        waited = now - since
        rows.append({**p, "session_id": sid, "idle": waited,
                     "terminal_title_stripped": "Claude session (quit)",
                     "reason": "quit" if waited >= cfg["quit_grace_minutes"] * 60 else "quit, waiting"})
    if update_state:
        save_state({"agents": agents_state, "quit": quit_state,
                    "claude_panes": {k: v for k, v in claude_seen.items() if k in live}})
    return rows, panes, cfg


def record_closed(row):
    title = row.get("terminal_title_stripped") or row.get("pane_id")
    cwd = row.get("cwd") or "~"
    sid = row.get("session_id") or ""
    # The resume line is meant to be pasted into a shell: quote what came from outside,
    # and keep terminal titles (which programs set freely) to one tab-free line.
    safe_title = re.sub(r"[\x00-\x1f\x7f]", " ", str(title))
    resume = f"cd {shlex.quote(cwd)} && claude --resume {shlex.quote(sid)}" if UUID_RE.match(sid) \
        else f"(no session id; cwd {shlex.quote(cwd)})"
    with open(CLOSED_FILE, "a") as f:
        f.write(f"{dt.datetime.now().isoformat(timespec='seconds')}\t{fmt_hours(row['idle'])}\t"
                f"{safe_title}\t{resume}\n")


def describe(row):
    what = "quit" if row["reason"] == "quit" else f"idle {fmt_hours(row['idle'])}"
    return f"{row['pane_id']} ({what}): {row.get('terminal_title_stripped') or ''} ({row.get('cwd') or '~'})"


def sweep(only_pane=None, idle_hours=None, quit_grace=None):
    rows, panes, cfg = evaluate(idle_hours=idle_hours, quit_grace=quit_grace)
    dry = cfg.get("dry_run", False)
    targets = {r["pane_id"]: r for r in rows if r["reason"] in ("over limit", "quit")
               and (not only_pane or r["pane_id"] == only_pane)}
    if not targets:
        return rows, cfg, []
    by_ws, by_tab = {}, {}
    for p in panes:
        by_ws.setdefault(p.get("workspace_id"), []).append(p)
        by_tab.setdefault(p.get("tab_id"), []).append(p)
    empty_cache = {}

    def leftover(p):
        """Pane that may go with its tab/workspace: a target, or a bare idle shell."""
        pid = p["pane_id"]
        if pid in targets:
            return True
        if p.get("agent") or p.get("focused"):
            return False
        if pid not in empty_cache:
            empty_cache[pid] = idle_shell(pid)
        return empty_cache[pid]

    actions = []  # (kind, id, [target rows])
    done = set()
    for ws, ws_panes in by_ws.items():
        mine = [targets[p["pane_id"]] for p in ws_panes if p["pane_id"] in targets]
        if not mine:
            continue
        if cfg.get("close_empty_workspaces", True) and all(leftover(p) for p in ws_panes):
            actions.append(("workspace", ws, mine))
            done.update(p["pane_id"] for p in ws_panes)
            continue
        for tab in {targets[p["pane_id"]].get("tab_id") for p in ws_panes if p["pane_id"] in targets}:
            tab_panes = by_tab.get(tab, [])
            tab_mine = [targets[p["pane_id"]] for p in tab_panes if p["pane_id"] in targets]
            if cfg.get("close_empty_tabs", True) and all(leftover(p) for p in tab_panes):
                actions.append(("tab", tab, tab_mine))
                done.update(p["pane_id"] for p in tab_panes)
        for r in mine:
            if r["pane_id"] not in done:
                actions.append(("pane", r["pane_id"], [r]))
    closed = []
    for kind, ident, mine in actions:
        for r in mine:
            log(f"{'[dry run] would close' if dry else 'closing'} {describe(r)}")
        log(f"{'[dry run] would close' if dry else 'closing'} {kind} {ident}")
        if dry:
            continue
        try:
            herdr(kind, "close", ident)
        except Exception as e:
            log(f"failed to close {kind} {ident}: {e}")
            continue
        for r in mine:
            record_closed(r)
        closed.append((kind, ident, mine))
    if closed:
        n = sum(len(m) for _, _, m in closed)
        extra = [f"{sum(k == kind for k, _, _ in closed)} {kind}s" for kind in ("tab", "workspace")
                 if any(k == kind for k, _, _ in closed)]
        herdr("notification", "show", f"Closed {n} Claude session{'s' if n != 1 else ''}",
              "--body", ", ".join(extra) or "panes only", "--sound", "none", check=False)
    return rows, cfg, actions


def cmd_status(notify=False):
    rows, _, cfg = evaluate()
    out = [f"config {config_path()}",
           f"limit {cfg['idle_hours']}h idle, quit panes after {cfg['quit_grace_minutes']}m, "
           f"every {cfg['check_minutes']}m{', DRY RUN' if cfg.get('dry_run') else ''}; checker "
           f"{'running' if daemon_pid() else 'not running'}"]
    for r in sorted(rows, key=lambda r: -r["idle"]):
        out.append(f"{fmt_hours(r['idle']):>6}  {r['reason']:<13}  {r['pane_id']:<8}  "
                   f"{r.get('terminal_title_stripped', '')}")
    print("\n".join(out))
    if notify:
        due = sum(r["reason"] in ("over limit", "quit") for r in rows)
        herdr("notification", "show", "Idle Claude sessions",
              "--body", f"{len(rows)} Claude panes, {due} due to close", "--sound", "none", check=False)


def daemon_pid():
    try:
        pid = int(open(PID_FILE).read().strip())
        os.kill(pid, 0)
        return pid
    except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
        return None


def cmd_daemon():
    os.makedirs(STATE_DIR, exist_ok=True)
    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("checker already running")
        return
    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))
    log(f"checker started (pid {os.getpid()})")
    failures = 0
    while True:
        try:
            sweep()
            failures = 0
        except Exception as e:
            failures += 1
            log(f"check failed ({failures}): {e}")
            if failures >= 12:  # herdr server gone for about an hour
                log("herdr unreachable, checker exiting")
                return
        time.sleep(max(1.0, float(load_config()["check_minutes"])) * 60)


def cmd_start():
    pid = daemon_pid()
    if pid:
        print(f"checker already running (pid {pid})")
        return
    os.makedirs(STATE_DIR, exist_ok=True)
    out = open(LOG_FILE, "a")
    p = subprocess.Popen([sys.executable, os.path.abspath(__file__), "daemon"],
                         stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                         start_new_session=True, close_fds=True, env=os.environ.copy())
    print(f"checker started (pid {p.pid})")


def cmd_stop():
    pid = daemon_pid()
    if not pid:
        print("checker not running")
        return
    os.kill(pid, signal.SIGTERM)
    log(f"checker stopped (pid {pid})")
    print(f"stopped checker (pid {pid})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["start", "daemon", "status", "sweep", "stop"])
    ap.add_argument("--notify", action="store_true", help="status: also show a herdr notification")
    ap.add_argument("--only-pane", help="sweep: act on this pane id only (for testing)")
    ap.add_argument("--idle-hours", type=float, help="sweep: override the idle limit (needs --only-pane)")
    ap.add_argument("--quit-grace", type=float, help="sweep: override quit_grace_minutes")
    args = ap.parse_args()
    if args.cmd == "start":
        cmd_start()
    elif args.cmd == "daemon":
        cmd_daemon()
    elif args.cmd == "status":
        cmd_status(args.notify)
    elif args.cmd == "sweep":
        if args.idle_hours is not None and not args.only_pane:
            ap.error("--idle-hours needs --only-pane")
        _, cfg, actions = sweep(args.only_pane, args.idle_hours, args.quit_grace)
        verb = "would close" if cfg.get("dry_run") else "closed"
        print(f"{len(actions)} to close" if not actions else "\n".join(
            f"{verb} {kind} {ident}: " + "; ".join(describe(r) for r in mine) for kind, ident, mine in actions))
    elif args.cmd == "stop":
        cmd_stop()


if __name__ == "__main__":
    main()

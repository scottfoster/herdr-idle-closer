#!/usr/bin/env python3
"""Close Claude Code panes in herdr that have been idle longer than idle_hours.

Subcommands:
  start    launch the background checker (detached) unless one is running
  daemon   run the checker loop in the foreground
  status   list Claude sessions and how long each has been idle (closes nothing)
  sweep    run one check now and close what is over the limit
  stop     stop the background checker

Idle time = time since the later of (a) the last user/assistant message in the
session's transcript and (b) the last time herdr saw the agent change state or
saw it focused/working. Focused, working and blocked sessions are never closed.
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
DEFAULTS = {"idle_hours": 8.0, "check_minutes": 5.0, "dry_run": False}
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


def evaluate(update_state=True, idle_hours=None):
    """Return (rows, cfg). Each row: dict with agent info, idle seconds, reason."""
    cfg = load_config()
    if idle_hours is not None:
        cfg["idle_hours"] = idle_hours
    now = time.time()
    state = load_state()
    seen = {}
    rows = []
    for a in list_agents():
        if a.get("agent") != "claude":
            continue
        sid = (a.get("agent_session") or {}).get("value")
        key = f"{a.get('pane_id')}|{sid}"
        prev = state.get(key)
        seq = a.get("state_change_seq")
        status = a.get("agent_status")
        last_msg = last_message_time(sid)
        if a.get("focused") or status not in IDLE_STATES:
            since = now  # active or being looked at: clock restarts
        elif prev is None:
            since = last_msg or now  # first sighting: trust transcript, else start now
        elif prev.get("seq") != seq:
            since = now  # changed state since last check
        else:
            since = prev["since"]
        seen[key] = {"seq": seq, "since": since}
        idle_from = max(since, last_msg or 0)
        idle = max(0.0, now - idle_from)
        if a.get("focused"):
            reason = "focused"
        elif status not in IDLE_STATES:
            reason = status
        elif idle >= cfg["idle_hours"] * 3600:
            reason = "over limit"
        else:
            reason = "idle"
        rows.append({**a, "session_id": sid, "idle": idle, "reason": reason})
    if update_state:
        save_state(seen)
    return rows, cfg


def close_row(row, dry_run):
    title = row.get("terminal_title_stripped") or row.get("pane_id")
    cwd = row.get("cwd") or "~"
    sid = row.get("session_id") or ""
    msg = f"{'[dry run] would close' if dry_run else 'closing'} {row['pane_id']} " \
          f"idle {fmt_hours(row['idle'])}: {title} ({cwd})"
    log(msg)
    if dry_run:
        return
    herdr("pane", "close", row["pane_id"])
    # The resume line is meant to be pasted into a shell: quote what came from outside,
    # and keep terminal titles (which programs set freely) to one tab-free line.
    safe_title = re.sub(r"[\x00-\x1f\x7f]", " ", str(title))
    resume = f"cd {shlex.quote(cwd)} && claude --resume {shlex.quote(sid)}" if UUID_RE.match(sid) \
        else f"(no session id; cwd {shlex.quote(cwd)})"
    with open(CLOSED_FILE, "a") as f:
        f.write(f"{dt.datetime.now().isoformat(timespec='seconds')}\t{fmt_hours(row['idle'])}\t"
                f"{safe_title}\t{resume}\n")
    herdr("notification", "show", "Closed idle Claude session",
          "--body", f"{title} (idle {fmt_hours(row['idle'])})", "--sound", "none", check=False)


def sweep(only_pane=None, idle_hours=None):
    rows, cfg = evaluate(idle_hours=idle_hours)
    for row in rows:
        if only_pane and row["pane_id"] != only_pane:
            continue
        if row["reason"] == "over limit":
            try:
                close_row(row, cfg.get("dry_run", False))
            except Exception as e:
                log(f"failed to close {row['pane_id']}: {e}")
    return rows, cfg


def cmd_status(notify=False):
    rows, cfg = evaluate()
    out = [f"config {config_path()}",
           f"limit {cfg['idle_hours']}h, every {cfg['check_minutes']}m"
           f"{', DRY RUN' if cfg.get('dry_run') else ''}; checker "
           f"{'running' if daemon_pid() else 'not running'}"]
    for r in sorted(rows, key=lambda r: -r["idle"]):
        out.append(f"{fmt_hours(r['idle']):>6}  {r['reason']:<10}  {r['pane_id']:<8}  "
                   f"{r.get('terminal_title_stripped', '')}")
    print("\n".join(out))
    if notify:
        over = sum(r["reason"] == "over limit" for r in rows)
        herdr("notification", "show", "Idle Claude sessions",
              "--body", f"{len(rows)} sessions, {over} over the {cfg['idle_hours']}h limit",
              "--sound", "none", check=False)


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
    ap.add_argument("--idle-hours", type=float, help="sweep: override the limit (needs --only-pane)")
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
        rows, _ = sweep(args.only_pane, args.idle_hours)
        closed = [r for r in rows if r["reason"] == "over limit"
                  and (not args.only_pane or r["pane_id"] == args.only_pane)]
        print(f"{len(closed)} over the limit" + "".join(
            f"\n  {r['pane_id']} {fmt_hours(r['idle'])} {r.get('terminal_title_stripped', '')}" for r in closed))
    elif args.cmd == "stop":
        cmd_stop()


if __name__ == "__main__":
    main()

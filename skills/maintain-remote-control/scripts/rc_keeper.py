#!/usr/bin/env python3
"""Keep Remote Control connected for Claude Code sessions in herdr, hc or tmux panes.

Every session whose Remote Control is on, or turns on later, is watched. When a
watched session drops with a "run /remote-control to reconnect" notice, the
script types /remote-control into the session's pane.

State and events live in ~/.local/state/maintain-remote-control (override with
RC_KEEPER_STATE_DIR). Events go to events.log there, one line each.

Usage: rc_keeper.py             run the keeper (one instance per state dir)
       rc_keeper.py --takeover  stop the running keeper and run in its place
       rc_keeper.py --status    print whether it runs and what it watches
       rc_keeper.py --watch PID|NAME  ask the keeper to watch that session
       rc_keeper.py --install-service    run the keeper as a systemd user service
       rc_keeper.py --uninstall-service  remove that service
"""

import fcntl
import glob
import json
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import termios
import time
import traceback
from datetime import datetime

HOME = os.path.expanduser("~")
SESSIONS_DIR = os.path.join(HOME, ".claude", "sessions")
PROJECTS_DIR = os.path.join(HOME, ".claude", "projects")
STATE_DIR = os.environ.get("RC_KEEPER_STATE_DIR") or os.path.join(
    HOME, ".local", "state", "maintain-remote-control")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
EVENTS_FILE = os.path.join(STATE_DIR, "events.log")
LOCK_FILE = os.path.join(STATE_DIR, "keeper.lock")
TAKEOVER_FILE = os.path.join(STATE_DIR, "takeover.json")
REQUESTS_FILE = os.path.join(STATE_DIR, "watch-requests.jsonl")
HERDR = (os.environ.get("RC_KEEPER_HERDR") or shutil.which("herdr")
         or os.path.join(HOME, ".local", "bin", "herdr"))
TMUX = os.environ.get("RC_KEEPER_TMUX") or shutil.which("tmux") or "tmux"
HC = (os.environ.get("RC_KEEPER_HC") or shutil.which("herdr-core") or shutil.which("hc")
      or os.path.join(HOME, ".local", "bin", "herdr-core"))

POLL_SEC = 5
# How long to look for a disconnect notice before treating a drop as the
# user's own /remote-control toggle.
NOTICE_GRACE_SEC = 60
VERIFY_SEC = 45
WAIT_RETRY_SEC = 20
BACKOFF_SEC = [60, 120, 300, 600, 900]
WAIT_REMIND_SEC = 600
TAKEOVER_TIMEOUT_SEC = 20
COMMAND = "/remote-control"

RECONNECT_HINT = "run /remote-control to reconnect"


def now():
    return time.time()


def event(msg):
    line = f"{datetime.now().strftime('%m-%d %H:%M:%S')} {msg}"
    with open(EVENTS_FILE, "a") as f:
        f.write(line + "\n")
    print(line, flush=True)


def proc_stat_fields(pid):
    """Return /proc/<pid>/stat fields from field 3 on, or None."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            stat = f.read()
    except OSError:
        return None
    return stat[stat.rindex(")") + 2:].split()


def proc_start(pid):
    """Return /proc starttime (field 22), which Claude Code stores as procStart."""
    fields = proc_stat_fields(pid)
    return fields[19] if fields else None


def owner_session(sessions):
    """Return (key, name) of the Claude session this keeper was started from."""
    by_pid = {d["pid"]: key for key, d in sessions.items()}
    pid = os.getppid()
    while pid > 1:
        if pid in by_pid:
            key = by_pid[pid]
            return key, sessions[key].get("name", "?")
        fields = proc_stat_fields(pid)
        if not fields:
            break
        pid = int(fields[1])
    return None, None


def read_sessions():
    out = {}
    for path in glob.glob(os.path.join(SESSIONS_DIR, "*.json")):
        try:
            with open(path) as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        pid = d.get("pid")
        if not isinstance(pid, int) or d.get("kind") != "interactive":
            continue
        ps = str(d.get("procStart", ""))
        if proc_start(pid) != ps:
            continue
        d["bridgeSessionId"] = d.get("bridgeSessionId") or None
        out[f"{pid}:{ps}"] = d
    return out


def herdr(*args, timeout=10):
    r = subprocess.run([HERDR, *args], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"herdr {' '.join(args)}: {r.stderr.strip()[:200]}")
    return r.stdout


def herdr_json(*args):
    return json.loads(herdr(*args))["result"]


def pane_foreground_pids(pane_id):
    info = herdr_json("pane", "process-info", "--pane", pane_id)["process_info"]
    return [p.get("pid") for p in info.get("foreground_processes", [])]


def find_pane(pid, cached=None):
    """Return the pane whose foreground process is pid, or None."""
    if cached:
        try:
            if pid in pane_foreground_pids(cached):
                return cached
        except Exception:
            pass
    for p in herdr_json("pane", "list")["panes"]:
        try:
            if pid in pane_foreground_pids(p["pane_id"]):
                return p["pane_id"]
        except Exception:
            continue
    return None


def agent_status(pane_id):
    for a in herdr_json("agent", "list")["agents"]:
        if a.get("pane_id") == pane_id:
            return a.get("agent_status")
    return None


def read_screen(pane_id):
    return herdr("pane", "read", pane_id, "--source", "visible", "--format", "text")


def run(cmd, timeout=10):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}: {r.stderr.strip()[:200]}")
    return r.stdout


def ancestors(pid):
    out = []
    while pid > 1:
        fields = proc_stat_fields(pid)
        if not fields:
            break
        pid = int(fields[1])
        out.append(pid)
    return out


def proc_comm(pid):
    try:
        with open(f"/proc/{pid}/comm") as f:
            return f.read().strip()
    except OSError:
        return ""


def proc_env(pid, name):
    try:
        with open(f"/proc/{pid}/environ", "rb") as f:
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    for item in data.split("\0"):
        if item.startswith(name + "="):
            return item[len(name) + 1:]
    return None


def is_foreground(pid):
    """True when pid's process group owns its terminal (pgrp == tpgid)."""
    fields = proc_stat_fields(pid)
    return bool(fields) and fields[2] == fields[5]


class HerdrPane:
    KEYS = {"enter": "enter", "backspace": "backspace"}

    def __init__(self, pane_id):
        self.ref = pane_id

    def blocked(self):
        return agent_status(self.ref) == "blocked"

    def read(self):
        return read_screen(self.ref)

    def read_styled(self):
        return herdr("pane", "read", self.ref, "--source", "visible", "--format", "ansi")

    def send_text(self, text):
        herdr("pane", "send-text", self.ref, text)

    def press(self, key, count=1):
        herdr("pane", "send-keys", self.ref, *[self.KEYS[key]] * count)


class TmuxPane:
    KEYS = {"enter": "Enter", "backspace": "BSpace"}

    def __init__(self, socket, pane_id):
        self.socket, self.pane_id = socket, pane_id
        self.ref = f"tmux {pane_id}"

    def tmux(self, *args):
        return run([TMUX, "-S", self.socket, *args])

    def blocked(self):
        # tmux cannot tell; a dialog hides the input box, and input_text() waits.
        return False

    def read(self):
        return self.tmux("capture-pane", "-p", "-t", self.pane_id)

    def read_styled(self):
        return self.tmux("capture-pane", "-p", "-e", "-t", self.pane_id)

    def send_text(self, text):
        self.tmux("send-keys", "-t", self.pane_id, "-l", text)

    def press(self, key, count=1):
        self.tmux("send-keys", "-t", self.pane_id, *[self.KEYS[key]] * count)


class HcPane:
    """A terminal of herdr-core (hc).

    Types with `hc keys`, one key per character. `hc send` would wrap the text
    in an <hc from=...> tag for an agent terminal, and Claude Code then takes
    it as a chat message instead of a slash command.
    """
    KEYS = {"enter": "enter", "backspace": "backspace"}

    def __init__(self, address, status):
        self.address, self.status = address, status
        self.ref = f"hc {address}"

    def blocked(self):
        return self.status == "blocked"

    def read(self):
        return run([HC, "read", self.address])

    def read_styled(self):
        return hc_observe(self.address)

    def send_text(self, text):
        # Only characters that are also hc key names (letters, digits, / and -).
        assert all(c.isalnum() or c in "/-" for c in text), text
        run([HC, "keys", self.address, *text])

    def press(self, key, count=1):
        run([HC, "keys", self.address, *[self.KEYS[key]] * count])


def hc_json(*args):
    return json.loads(run([HC, *args, "--json"]))


def hc_observe(address, timeout=5):
    """Return the first paint of an hc terminal with its styling.

    `hc read` gives plain text only. `hc attach --observe` never types or
    resizes, but it needs a terminal of its own and first asks what kind.
    """
    term = hc_json("get", address)
    env = {k: v for k, v in os.environ.items() if not k.startswith("HC_")}
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", term["rows"], term["cols"], 0, 0))
    proc = subprocess.Popen([HC, "attach", "--observe", address], stdin=slave, stdout=slave,
                            stderr=slave, env=env, start_new_session=True)
    os.close(slave)
    buf, answered, deadline = b"", False, time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            if not select.select([master], [], [], 0.2)[0]:
                continue
            try:
                buf += os.read(master, 65536)
            except OSError:
                break
            if not answered and b"\x1b[c" in buf:
                os.write(master, b"\x1b[?62c")
                buf, answered = b"", True
            text = buf.decode("utf-8", "replace")
            if answered and input_text(without_dim(text)) is not None:
                return text
        raise RuntimeError(f"no input box in the first paint of hc {address}")
    finally:
        # Close the pty before waiting: attach blocks on a full one.
        proc.kill()
        os.close(master)
        proc.wait()


def hc_terminal(pid, cached=None):
    """Return the hc terminal whose foreground process is pid, or None."""
    try:
        cwd = os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        cwd = None
    live = [t for t in hc_json("ls")["terminals"] if t.get("state") == "live"]
    order = [cached] if cached else []
    order += [t["address"] for t in live if t.get("cwd") == cwd]
    order += [t["address"] for t in live]
    seen = set()
    for address in order:
        if address in seen:
            continue
        seen.add(address)
        try:
            term = hc_json("get", address)
        except Exception:
            continue
        if (term.get("foreground") or {}).get("pid") == pid:
            return HcPane(address, (term.get("status") or {}).get("state"))
    return None


def locate(pid, cached=None):
    """Return the pane where Claude pid runs in the foreground, or None.

    The nearest multiplexer above pid decides, so tmux inside herdr (or the
    other way round) types into the innermost one.
    """
    for parent in ancestors(pid):
        comm = proc_comm(parent)
        if comm == "herdr-core":
            hc_cached = cached[3:] if cached and cached.startswith("hc ") else None
            return hc_terminal(pid, hc_cached)
        if comm.startswith("tmux"):
            socket = (proc_env(pid, "TMUX") or "").split(",")[0]
            if not socket or not is_foreground(pid):
                return None
            chain = {pid, *ancestors(pid)}
            out = run([TMUX, "-S", socket, "list-panes", "-a", "-F", "#{pane_id} #{pane_pid}"])
            for line in out.splitlines():
                pane_id, pane_pid = line.split()
                if int(pane_pid) in chain:
                    return TmuxPane(socket, pane_id)
            return None
        if comm == "herdr":
            herdr_cached = cached if cached and not cached.startswith(("tmux", "hc ")) else None
            ref = find_pane(pid, herdr_cached)
            return HerdrPane(ref) if ref else None
    return None


def input_text(screen):
    """Return the text in Claude Code's single-line input box, or None.

    The box is a line starting with the prompt mark, with a horizontal rule
    directly above and below it. Multi-line drafts and dialogs return None.
    """
    lines = screen.splitlines()
    for i in range(len(lines) - 2, 0, -1):
        if (lines[i].startswith("❯")
                and lines[i - 1].startswith("─")
                and lines[i + 1].startswith("─")):
            return lines[i][1:].strip("  \t")
    return None


ESCAPE = re.compile(r"\x1b(?:\[([0-9;:?<=>]*)[ -/]*([@-~])|\][^\x07\x1b]*(?:\x07|\x1b\\)|[PX^_][^\x1b]*\x1b\\|[ -/]*[0-~])")


def without_dim(ansi):
    """Return styled screen text as plain text, leaving out dim characters."""
    out, dim, pos = [], False, 0
    for m in ESCAPE.finditer(ansi):
        if not dim:
            out.append(ansi[pos:m.start()])
        else:
            out.append("".join(c for c in ansi[pos:m.start()] if c in "\r\n"))
        pos = m.end()
        if m.group(2) != "m":
            continue
        codes = (m.group(1) or "0").split(";")
        i = 0
        while i < len(codes):
            c = codes[i] or "0"
            if c in ("38", "48", "58"):  # colors: 38;2;r;g;b or 38;5;n
                i += {"2": 5, "5": 3}.get(codes[i + 1] if i + 1 < len(codes) else "", 1)
                continue
            if c == "2":
                dim = True
            elif c in ("0", "22"):
                dim = False
            i += 1
    out.append("" if dim else ansi[pos:])
    return "".join(out).replace("\r\n", "\n")


def draft_text(pane):
    """Return what the user typed in the input box, or None without a box.

    Claude Code shows hints there in dim text (Try "..." in a new session).
    When the styling cannot be read, any text counts as a draft.
    """
    text = input_text(pane.read())
    if not text:
        return text
    try:
        typed = input_text(without_dim(pane.read_styled()))
    except Exception:
        return text
    return text if typed is None else typed


def transcript_path(session_id):
    hits = glob.glob(os.path.join(PROJECTS_DIR, "*", f"{session_id}.jsonl"))
    return hits[0] if hits else None


NOTICE_PREFIXES = ("Remote Control disconnected", "Remote Control not started here")


def latest_disconnect_notice(session_id, since):
    """Return (epoch, content) of the newest Remote Control notice at or after since."""
    path = transcript_path(session_id)
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 512 * 1024))
            tail = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        if not any(p in line for p in NOTICE_PREFIXES):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") != "system" or d.get("subtype") != "informational":
            continue
        content = d.get("content", "")
        if not content.startswith(NOTICE_PREFIXES):
            continue
        ts = datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
        if ts >= since:
            return ts, content
        return None
    return None


def classify(content):
    # Another process on this machine holds the same conversation. Typing
    # /remote-control here would take the connection away from it.
    if content.startswith("Remote Control not started here"):
        return "held"
    if RECONNECT_HINT in content:
        return "reconnect"
    if "/login" in content:
        return "login"
    return "held"


class Keeper:
    def __init__(self, owner):
        self.state = {"started_at": now(), "watched": {}}
        self.fresh = True
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE) as f:
                self.state = json.load(f)
            self.state.pop("baseline", None)
            self.fresh = False
        self.owner_key, self.owner_name = owner

    def take_requests(self, sessions):
        """Watch the sessions that `--watch PID` asked for."""
        try:
            taking = REQUESTS_FILE + ".taking"
            os.replace(REQUESTS_FILE, taking)
        except OSError:
            return
        with open(taking) as f:
            pids = [json.loads(line)["pid"] for line in f if line.strip()]
        os.remove(taking)
        by_pid = {d["pid"]: key for key, d in sessions.items()}
        watched = self.state["watched"]
        for pid in pids:
            key = by_pid.get(pid)
            if key is None:
                event(f"NOWATCH pid {pid} is not a live interactive Claude session")
                continue
            d = sessions[key]
            w = watched.get(key)
            if w and not d["bridgeSessionId"] and w["status"] == "reconnecting":
                # The user asked: skip the rest of the backoff.
                w.update(attempts=0, next_try=now())
                event(f"WATCH {self.label(w)} already watched; retrying now on request")
                continue
            if w and (d["bridgeSessionId"] or w["status"] in ("dropped", "verifying")):
                event(f"WATCH {self.label(w)} already watched ({w['status']})")
                continue
            if not w:
                w = watched[key] = {
                    "pid": pid, "name": d.get("name", "?"), "session_id": d.get("sessionId"),
                    "status": "connected", "bsid": d["bridgeSessionId"], "connected_seen": now(),
                    "attempts": 0,
                }
                if d["bridgeSessionId"]:
                    event(f"WATCH {self.label(w)} connected {d['bridgeSessionId']} (on request)")
                    continue
            # Off and either new or left alone (USEROFF, HELD, NEEDLOGIN): the
            # user asked, so connect it unless another process holds it.
            w.update(attempts=0, dropped_at=now())
            self.clear_wait(w)
            notice = latest_disconnect_notice(d.get("sessionId"), 0)
            if notice and notice[1].startswith("Remote Control not started here"):
                event(f"WATCH {self.label(w)} added on request")
                self.stop_retrying(w, notice[1])
            else:
                w.update(status="reconnecting", next_try=now())
                event(f"WATCH {self.label(w)} added on request; Remote Control is off, connecting")

    def save(self):
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f, indent=1)
        os.replace(tmp, STATE_FILE)

    def label(self, w):
        return f"'{w['name']}' (pid {w['pid']}{', ' + w['pane'] if w.get('pane') else ''})"

    def scan(self):
        sessions = read_sessions()
        watched = self.state["watched"]
        self.take_requests(sessions)

        for key, d in sessions.items():
            bsid = d["bridgeSessionId"]
            # Every session that has Remote Control on is watched from then on.
            if key not in watched and bsid:
                watched[key] = {
                    "pid": d["pid"], "name": d.get("name", "?"), "status": "connected",
                    "bsid": bsid, "connected_seen": now(), "attempts": 0,
                }
                own = " (keeper session)" if key == self.owner_key else ""
                event(f"WATCH {self.label(watched[key])} connected {bsid}{own}")
            if key in watched:
                w = watched[key]
                w["name"] = d.get("name", w["name"])
                w["session_id"] = d.get("sessionId")
                self.step(w, bsid)

        for key in list(watched):
            if key not in sessions:
                event(f"GONE {self.label(watched[key])} process exited, stop watching")
                del watched[key]
        self.save()

    def step(self, w, bsid):
        t = now()
        st = w["status"]

        if bsid:
            if st != "connected":
                how = f"after {w['attempts']} attempt(s)" if w["attempts"] else "by itself or by the user"
                off = f"off {int(t - w['dropped_at'])} s, " if w.get("dropped_at") else ""
                event(f"CONNECTED {self.label(w)} {bsid} ({off}{how})")
                w.pop("dropped_at", None)
            w.update(status="connected", bsid=bsid, connected_seen=t, attempts=0)
            self.clear_wait(w)
            return

        if st == "connected":
            w.update(status="dropped", dropped_at=t)
            event(f"DROP {self.label(w)} Remote Control is off, looking for the reason")
            st = "dropped"

        if st == "dropped":
            notice = latest_disconnect_notice(w["session_id"], w["connected_seen"] - 10)
            if notice:
                if classify(notice[1]) == "reconnect":
                    w.update(status="reconnecting", next_try=t)
                    event(f"LOST {self.label(w)} {notice[1]}")
                else:
                    self.stop_retrying(w, notice[1])
            elif t - w["dropped_at"] > NOTICE_GRACE_SEC:
                if self.screen_says_reconnect(w):
                    w.update(status="reconnecting", next_try=t)
                    event(f"LOST {self.label(w)} reconnect notice found on screen")
                else:
                    w["status"] = "user_off"
                    event(f"USEROFF {self.label(w)} no disconnect notice, treating as turned off on purpose")
            return

        if st == "reconnecting" and t >= w["next_try"]:
            self.attempt(w)
            return

        if st == "verifying":
            if t < w["verify_until"]:
                return
            notice = latest_disconnect_notice(w["session_id"], w["sent_at"] - 1)
            if notice and classify(notice[1]) != "reconnect":
                return self.stop_retrying(w, notice[1])
            why = notice[1] if notice else "no new notice"
            delay = BACKOFF_SEC[min(w["attempts"] - 1, len(BACKOFF_SEC) - 1)]
            w.update(status="reconnecting", next_try=t + delay)
            event(f"FAIL {self.label(w)} attempt {w['attempts']}: {why}; retry in {delay // 60} min")

    def stop_retrying(self, w, notice):
        if classify(notice) == "login":
            w["status"] = "need_login"
            event(f"NEEDLOGIN {self.label(w)} {notice} (not retyping; the user must run /login there)")
        else:
            w["status"] = "held"
            event(f"HELD {self.label(w)} {notice} (not reconnecting)")

    def wait(self, w, reason, detail=""):
        """Log a wait once per reason; detail (such as draft text) may change freely."""
        t = now()
        w["next_try"] = t + WAIT_RETRY_SEC
        if w.get("waiting") != reason:
            w.update(waiting=reason, waiting_since=t, wait_reminded=False)
            event(f"WAIT {self.label(w)} {reason}{detail}; checking again every {WAIT_RETRY_SEC}s")
        elif not w.get("wait_reminded") and t - w["waiting_since"] >= WAIT_REMIND_SEC:
            w["wait_reminded"] = True
            event(f"WAIT {self.label(w)} still waiting after {int(t - w['waiting_since']) // 60} min: {reason}{detail}")

    @staticmethod
    def clear_wait(w):
        for f in ("waiting", "waiting_since", "wait_reminded"):
            w.pop(f, None)

    def attempt(self, w):
        try:
            pane = locate(w["pid"], w.get("pane"))
        except Exception as e:
            # For example herdr refusing a keeper that runs outside herdr.
            return self.wait(w, "cannot query the pane's herdr, hc or tmux", f" ({e})")
        if not pane:
            return self.wait(w, "Claude is not the foreground process of any herdr, hc or tmux pane")
        w["pane"] = pane.ref
        if pane.blocked():
            return self.wait(w, "the session shows an approval or question dialog")
        text = draft_text(pane)
        if text is None:
            return self.wait(w, "input box not found on screen (dialog or multi-line draft)")
        if text:
            return self.wait(w, "input box has a draft", f" ({text[:30]!r})")

        # /remote-control toggles: on a connected session it disconnects.
        if self.bsid_now(w):
            return
        # A takeover SIGTERM between typing and Enter would leave the command
        # in the input box, so hold the signal until the keys are sent.
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        try:
            self.type_command(w, pane)
        except Exception as e:
            return self.wait(w, "typing failed", f" ({e})")
        finally:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})

    def type_command(self, w, pane):
        pane.send_text(COMMAND)
        time.sleep(0.8)
        typed = draft_text(pane)
        if typed != COMMAND:
            w["status"] = "held"
            event(f"ABORT {self.label(w)} input box shows {typed!r} after typing, left as is")
            return
        if self.bsid_now(w):
            pane.press("backspace", len(COMMAND))
            return
        pane.press("enter")
        w["attempts"] += 1
        self.clear_wait(w)
        w.update(status="verifying", sent_at=now(), verify_until=now() + VERIFY_SEC)
        event(f"SENT {self.label(w)} typed {COMMAND} (attempt {w['attempts']})")

    def screen_says_reconnect(self, w):
        """Fallback when the transcript has no notice: the newest Remote Control
        line on screen must be a reconnect hint."""
        try:
            pane = locate(w["pid"], w.get("pane"))
            if not pane:
                return False
            w["pane"] = pane.ref
            for line in reversed(pane.read().splitlines()):
                if "Remote Control disconnected" in line:
                    return RECONNECT_HINT in line
                if "/remote-control is active" in line:
                    return False
        except Exception:
            pass
        return False

    def bsid_now(self, w):
        d = read_sessions().get(f"{w['pid']}:{proc_start(w['pid'])}")
        return d and d["bridgeSessionId"]


def running_keeper():
    """Return {pid, owner, owner_key} of the running keeper, or None."""
    try:
        with open(LOCK_FILE) as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError:
                parts = f.read().strip().split("\t") + ["?", "?", ""]
                return {"pid": parts[0], "owner": parts[1], "owner_key": parts[2]}
    except OSError:
        pass
    return None


def describe(keeper):
    return f"pid {keeper['pid']}, owned by session '{keeper['owner']}'"


def pending_takeover():
    """Return the session name of a takeover started in the last minute, or None."""
    try:
        with open(TAKEOVER_FILE) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    return d["by"] if now() - d["at"] < 60 else None


def status():
    live = read_sessions()
    me_key, me_name = owner_session(live)
    keeper = running_keeper()
    print(f"state dir: {STATE_DIR}")
    print(f"this session: '{me_name}' (pid {me_key.split(':')[0]})" if me_key else
          "this session: not a Claude session")
    if keeper:
        whose = "THIS session" if me_key and keeper["owner_key"] == me_key else "ANOTHER session"
        print(f"keeper: running, {describe(keeper)} ({whose})")
    else:
        print("keeper: NOT running")
    svc = service_state()
    print(f"systemd service: {svc[0]}, {svc[1]}" if svc else "systemd service: not installed")
    if pending_takeover():
        print(f"takeover in progress by session '{pending_takeover()}'")
    if os.path.exists(EVENTS_FILE):
        with open(EVENTS_FILE) as f:
            lines = f.readlines()
        print(f"events.log: {len(lines)} lines")
    else:
        lines = []
        print("events.log: 0 lines")
    if not os.path.exists(STATE_FILE):
        print("no state yet")
        return
    with open(STATE_FILE) as f:
        st = json.load(f)
    print(f"watched: {len(st['watched'])}")
    for key, w in st["watched"].items():
        d = live.get(key)
        rc = "on" if d and d["bridgeSessionId"] else "off"
        line = f"  {w['name']!r} pid {w['pid']} status={w['status']} rc={rc} attempts={w['attempts']}"
        if w.get("waiting"):
            line += f" waiting {int(now() - w['waiting_since']) // 60} min: {w['waiting']}"
        print(line)
    if lines:
        print("last 5 events:")
        for line in lines[-5:]:
            print("  " + line.rstrip())


def request_watch(target):
    """Queue a watch request for a session given by pid or by exact name."""
    sessions = read_sessions().values()
    if target.isdigit():
        hits = [d for d in sessions if d["pid"] == int(target)]
    else:
        hits = [d for d in sessions if d.get("name") == target]
    if len(hits) != 1:
        names = sorted(f"{d.get('name')} (pid {d['pid']})" for d in sessions)
        why = "matches several sessions" if hits else "matches no live interactive Claude session"
        print(f"{target!r} {why}. Live sessions: {', '.join(names)}", file=sys.stderr)
        sys.exit(1)
    pid = hits[0]["pid"]
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(REQUESTS_FILE, "a") as f:
        f.write(json.dumps({"pid": pid}) + "\n")
    if running_keeper():
        print(f"requested; the keeper picks up pid {pid} within {POLL_SEC} s")
    else:
        print(f"requested, but no keeper runs; it is picked up when one starts")


def acquire_lock(owner, takeover):
    owner_key, owner_name = owner[0] or "", owner[1] or "no Claude session"
    lock = open(LOCK_FILE, "a+")
    deadline = now() + (TAKEOVER_TIMEOUT_SEC if takeover else 0)
    old = running_keeper()
    if takeover and old:
        with open(TAKEOVER_FILE, "w") as f:
            json.dump({"by": owner_name, "pid": os.getpid(), "at": now()}, f)
        if old["pid"].isdigit():
            os.kill(int(old["pid"]), signal.SIGTERM)
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if now() >= deadline:
                if takeover and os.path.exists(TAKEOVER_FILE):
                    os.remove(TAKEOVER_FILE)
                keeper = running_keeper()
                print(f"another rc_keeper is already running ({describe(keeper) if keeper else '?'})",
                      file=sys.stderr)
                sys.exit(1)
            time.sleep(0.2)
    lock.seek(0)
    lock.truncate()
    lock.write(f"{os.getpid()}\t{owner_name}\t{owner_key}")
    lock.flush()
    if takeover and os.path.exists(TAKEOVER_FILE):
        os.remove(TAKEOVER_FILE)
    return lock, old


KEEPER = None


def on_sigterm(signum, frame):
    # Save first: the next keeper must see a just-sent command as "verifying",
    # or it may type /remote-control again and toggle the session off.
    if KEEPER:
        KEEPER.save()
    by = pending_takeover()
    event(f"STOP pid {os.getpid()} " + (f"taken over by session '{by}'" if by else "on SIGTERM"))
    sys.exit(0)


SERVICE = "maintain-remote-control"
UNIT_PATH = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"),
                         "systemd", "user", f"{SERVICE}.service")


def under_systemd():
    return bool(os.environ.get("INVOCATION_ID"))


def service_state():
    """Return (is-enabled, is-active) of the user service, or None if not installed."""
    if not os.path.exists(UNIT_PATH):
        return None

    def ask(verb):
        r = subprocess.run(["systemctl", "--user", verb, SERVICE], capture_output=True, text=True)
        return r.stdout.strip() or r.stderr.strip()
    return ask("is-enabled"), ask("is-active")


def install_service():
    # The unit names this script's real path, so a plugin update that moves
    # the script needs another --install-service.
    script = os.path.realpath(__file__)
    unit = (
        "[Unit]\n"
        "Description=Keep Claude Code Remote Control connected (maintain-remote-control)\n\n"
        "[Service]\n"
        f'ExecStart="{sys.executable}" -I -u "{script}" --takeover\n'
        "Restart=on-failure\n"
        "RestartSec=10\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    os.makedirs(os.path.dirname(UNIT_PATH), exist_ok=True)
    with open(UNIT_PATH, "w") as f:
        f.write(unit)
    for verb in (["daemon-reload"], ["enable", SERVICE], ["restart", SERVICE]):
        subprocess.run(["systemctl", "--user", *verb], check=True)
    print(f"installed {UNIT_PATH}; it runs {script}")


def uninstall_service():
    subprocess.run(["systemctl", "--user", "disable", "--now", SERVICE], check=False)
    if os.path.exists(UNIT_PATH):
        os.remove(UNIT_PATH)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    print(f"removed {UNIT_PATH}")


def main():
    args = sys.argv[1:]
    if args == ["--status"]:
        return status()
    if len(args) == 2 and args[0] == "--watch":
        return request_watch(args[1])
    if args == ["--install-service"]:
        return install_service()
    if args == ["--uninstall-service"]:
        return uninstall_service()
    if args not in ([], ["--takeover"]):
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    svc = service_state()
    if not under_systemd() and svc and svc[0] == "enabled":
        # A session keeper would stop the service's keeper, and the service
        # does not restart after a clean stop.
        print(f"the systemd user service runs the keeper; use `systemctl --user restart {SERVICE}`",
              file=sys.stderr)
        sys.exit(3)
    os.makedirs(STATE_DIR, exist_ok=True)
    owner = owner_session(read_sessions())
    owner_name = owner[1] or ("systemd user service" if under_systemd() else "no Claude session")
    owner = (owner[0], owner_name)
    global KEEPER
    lock, old = acquire_lock(owner, args == ["--takeover"])
    k = KEEPER = Keeper(owner)
    signal.signal(signal.SIGTERM, on_sigterm)
    took = f", took over from {describe(old)}" if old else ""
    event(f"START pid {os.getpid()} under session '{owner_name}' "
          f"({'fresh state' if k.fresh else 'resumed state'}, watching {len(k.state['watched'])}{took})")
    while True:
        try:
            k.scan()
        except Exception:
            event("ERROR " + traceback.format_exc().strip().replace("\n", " | ")[-600:])
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()

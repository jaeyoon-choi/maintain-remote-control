---
name: maintain-remote-control
description: Use when the user asks to keep Claude Code Remote Control connected or to reconnect sessions whose /remote-control keeps dropping ("remote-control 끊김", "RC 유지", "끊기면 다시 연결", "이 세션도 유지해줘"), when the user runs this skill in the dedicated keeper session, or when this skill's keeper task or event monitor ends.
---

# Maintain Remote Control

## Overview

One keeper runs `rc_keeper.py`: the systemd user service when it is installed, otherwise the keeper session as a background task. The keeper session tells the user what the script does, in the user's language. The script watches every Claude Code session in herdr, hc (herdr-core) or tmux panes whose Remote Control is on, or turns on later, including the keeper session itself. When a watched session drops with a "run /remote-control to reconnect" notice, the script types `/remote-control` into that session's pane.

The keeper session is the one named `maintain-remote-control`, or a session the user explicitly asks to take the duty. Any other session that loads this skill only runs `--status` and `--watch`.

## Dedicated session

The user keeps one session for this duty. Start it in a herdr pane, an hc terminal or a tmux window. The herdr CLI works only from inside herdr, so a keeper outside herdr cannot reconnect sessions in herdr panes. hc and tmux work from anywhere: hc talks to its own server socket, and the script finds each session's tmux socket in its `TMUX` variable.

```bash
claude -n maintain-remote-control --remote-control maintain-remote-control
```

Then run `/maintain-remote-control:maintain-remote-control` in it. `--remote-control <name>` turns Remote Control on at start, so the keeper also keeps its own session connected.

## systemd user service

Install it once with `python3 -I KEEPER --install-service` (KEEPER is defined in the next section). The service starts at login, comes back 10 seconds after a crash, and belongs to no Claude session. Session restarts, reboots, and Claude Code stopping background tasks when memory runs low therefore do not stop it. `--uninstall-service` removes it. The unit names the script's path at install time, so run `--install-service` again after a plugin update moves the script.

## Start procedure

`KEEPER` below is `scripts/rc_keeper.py` in this skill's base directory, the path that Claude Code shows when it loads the skill. Use the absolute path, because the shell's working directory is elsewhere.

1. Run `test "${HERDR_ENV:-}" = 1`. If it fails, tell the user that this session is not inside herdr, so only sessions in hc terminals and tmux panes can be reconnected, and go on.
2. Run `python3 -I KEEPER --status`. Note `N`, the `events.log` line count, and whether the keeper runs for THIS session.
3. Arm Monitor on `tail -n +<N+1> -F ~/.local/state/maintain-remote-control/events.log` with `timeout_ms: 1800000`. Remember `N + 1` as the first line this Monitor delivers.
4. If `--status` shows `systemd service: enabled`, do not start a keeper here: the script refuses with exit code 3. If the service is not `active`, run `systemctl --user restart maintain-remote-control`. Then go to step 5. Without the service, if the keeper runs for THIS session, go to step 5. Otherwise start it with Bash `run_in_background: true`: `exec python3 -I -u KEEPER --takeover`. `--takeover` stops a keeper that another session runs and starts in its place. The state file keeps the watch list. The Monitor then delivers `START ... under session '<this session>'`.
5. Tell the user in one or two lines which sessions are watched.

To load a changed script, run `systemctl --user restart maintain-remote-control` when the service is installed. Without it, run the step 4 command even when the keeper already runs for THIS session.

## Keeping it running

- **Monitor expired:** run `--status` for the new count `M`. Read the lines from the Monitor's first line through `M` with `sed -n '<first>,<M>p' ~/.local/state/maintain-remote-control/events.log`, report those you have not reported yet, and arm the Monitor again from `M + 1`.
- **Keeper task exited** (only without the service): run `--status`. If Claude Code stopped it because memory ran low, do not start it again on your own: report it and suggest the service. If the keeper runs for ANOTHER session, or a takeover by another session is in progress, that session took over: stop your Monitor with TaskStop, tell the user which session owns the duty now, and do nothing else. If the keeper is NOT running, read the task output, run step 4 once more, and report if it exits again.
- **One keeper only:** start the keeper only with the step 4 command. Do not kill it by hand and do not run another copy of the script. Two keepers type `/remote-control` twice, and the second press disconnects the session.
- **No typing by hand:** do not type `/remote-control` or anything else into another session's pane, and do not clear a draft in its input box. `/remote-control` toggles: on a connected session it disconnects. The script checks the state right before it types.

## User requests

- **Connect a session that is off** ("X 세션도 유지해줘"): run `python3 -I KEEPER --watch "<session name or pid>"`. The keeper connects it, also when it was left alone before (USEROFF, HELD, NEEDLOGIN). An error lists the live session names. Do this only when the user asks, because a session that is off may be off on purpose.
- **The user is on the phone:** a session whose Remote Control is off cannot be reached from the phone. A draft in its input box, an `ABORT`, or a `NEEDLOGIN` needs the terminal; say so.
- **Reset:** delete `state.json` only when the user asks for it. Sessions that are off then drop out of the watch list.

## Events and what to tell the user

| Event | Meaning | Tell the user |
|---|---|---|
| `START`, `STOP` | the keeper started, or stopped (`taken over by session X` on a takeover) | only a STOP that is not a takeover |
| `WATCH` | the session is now watched | one line |
| `NOWATCH` | a `--watch` target is not a live session | the line |
| `DROP`, `LOST`, `SENT` | dropped with a reconnect hint, the script is reconnecting | nothing yet |
| `CONNECTED` | back on; the line says how long it was off, and the remote session id is usually unchanged | one line |
| `FAIL` | the attempt did not reconnect; retries after 1, 2, 5, 10, then every 15 min | per session, the first FAIL, then at most one per hour |
| `WAIT` | pane not ready: draft in the input box, a dialog, Claude not in the foreground, no herdr, hc or tmux pane, or herdr unreachable from this session | the first WAIT, and the `still waiting after 10 min` line with what to clear |
| `NEEDLOGIN` | login expired | run `/login` in that session, then `/remote-control` if it stays off |
| `HELD` | ended elsewhere, or another process on this machine holds the same conversation | the notice; no action |
| `USEROFF` | off without a notice, taken as the user's choice | one line |
| `ABORT` | typed text did not land cleanly and was left in the input box | check that pane's input box |
| `GONE` | the process exited | one line |
| `ERROR` | exception in the script | the line, then investigate |

## Detection details

- **Off signal:** `bridgeSessionId` in `~/.claude/sessions/<pid>.json` turns null. The status line's `📡 RC off` reads the same field.
- **Reason:** the newest `system`/`informational` transcript entry that starts with `Remote Control disconnected` or `Remote Control not started here`. If none appears within 60 seconds, the script looks for the reconnect hint on the pane's screen and otherwise records `USEROFF`.
- **Pane:** the nearest herdr, herdr-core or tmux server above the Claude process decides, so nested multiplexers type into the innermost one. herdr panes come from `herdr pane process-info`, hc terminals from `hc get` (its foreground pid), and tmux panes from `tmux list-panes` on the socket in the session's `TMUX` variable. In hc the script types with `hc keys`, one key per character, because `hc send` wraps text for an agent terminal in an `<hc from=...>` tag that Claude Code takes as a chat message.
- **Checks before typing:** Claude is the pane's foreground process, herdr does not report `blocked` (tmux has no such report, but a dialog hides the input box), the input box is one empty line, and `bridgeSessionId` is still null. Dim text in the input box, such as `Try "..."` in a new session, is a hint from Claude Code and does not count as a draft.

## Cause of "kept dropping after each reconnect"

Remote Control sends heartbeat POSTs while it keeps an event stream open. When heartbeats fail and the stream stays alive, the client rebuilds the transport (close code 4093). After three rebuilds in an hour, it gives up with this notice. A network that resets new connections to Anthropic causes this, for example a TLS-inspecting proxy. To check the current failure rate, count the `000` lines:

```bash
for i in $(seq 8); do curl -s -o /dev/null -w '%{http_code} %{time_appconnect}\n' --max-time 8 https://api.anthropic.com/; done
```

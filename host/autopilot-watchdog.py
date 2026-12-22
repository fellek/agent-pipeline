#!/usr/bin/env python3
"""Report a failed or stuck autopilot via Telegram, from systemd units.

`failed` runs on OnFailure= of the service: systemd restarts it with a growing
delay, so each message is one failed start. `check` runs from a timer: it reports
a fork or task that has run for 3 hours (without one, a state unchanged that
long), and a prompt in the tmux session (a permission prompt the Telegram plugin
did not get through), and a missing or expired Claude login, with which the
session answers nothing. `login` checks only the login, before the service starts
the session, and exits 1 without one. Each finding is sent once, until it changes.

Usage:
  autopilot-watchdog.py failed|check|login
"""

import hashlib
import json
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HOST = Path(__file__).resolve().parent
TELEGRAM = HOST.parent / "bin" / "telegram-send.py"
PIPELINE = Path(".pipeline")
MEMORY = PIPELINE / "watchdog.json"
STALE_SECONDS = 3 * 3600
# Waiting for the maintainer or a new issue is no sign of a stuck session.
IDLE = {"new_issue", "resume", "restart"}
PROMPT = re.compile(r"Do you want to ")
PANE_LINES = 20


def session():
    return subprocess.run(
        [HOST / "autopilot-name.sh"], capture_output=True, text=True, check=True
    ).stdout.strip()


def send(text):
    subprocess.run([TELEGRAM], input=text, text=True, check=True)


def stale(now):
    path = PIPELINE / "state.json"
    if not path.exists():
        return None
    state = json.loads(path.read_text())
    waiting = state.get("waiting_for")
    # task_since outlives its task until the issue ends.
    since = state.get("task_since") if state.get("task_id") else None
    start = datetime.fromisoformat(since).timestamp() if since else path.stat().st_mtime
    age = now - start
    if age < STALE_SECONDS or waiting in IDLE:
        return None
    hours = f"{age / 3600:.0f} h"
    issue = state.get("issue")
    text = f"Seit {hours} kein Ergebnis (wartet auf {waiting})"
    # After the merge, stop no longer stops anything.
    if issue and waiting != "merge_ci":
        text += f", stop #{issue} bricht den Schritt ab"
    return f"stale {start}", text


def prompt(name):
    pane = subprocess.run(
        ["tmux", "capture-pane", "-p", "-t", f"={name}"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    tail = "\n".join(pane.rstrip().splitlines()[-PANE_LINES:])
    match = PROMPT.search(tail)
    if not match:
        return None
    # The rest of the pane keeps changing (spinner, timer), the question does not.
    question = tail[match.start() :].splitlines()[0]
    digest = hashlib.sha256(question.encode()).hexdigest()
    return f"prompt {digest}", f"Session wartet auf eine Eingabe:\n{tail}"


def login(now):
    try:
        # Exits 1 without a login.
        result = subprocess.run(
            ["claude", "auth", "status", "--json"],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        status = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        # A missing or broken claude is reported by autopilot-start.sh.
        return None
    # Until the session uses an expired login, loggedIn stays true.
    expires = status.get("loginExpiresAt")
    expired = expires and datetime.fromisoformat(expires).timestamp() <= now
    if status.get("loggedIn") is not False and not expired:
        return None
    return "login", (
        "Claude-Login fehlt oder ist abgelaufen, der Autopilot steht und "
        "antwortet nicht. Auf dem Host als Benutzer des Autopiloten: "
        "claude auth login, danach systemctl --user restart " + session()
    )


def alerted():
    return json.loads(MEMORY.read_text()) if MEMORY.exists() else []


def report(name, findings, sent):
    PIPELINE.mkdir(exist_ok=True)
    for key, text in findings:
        if key not in sent:
            send(f"{name}: {text}")
            # A later failed send must not repeat this one.
            sent.append(key)
            MEMORY.write_text(json.dumps(sent))
    MEMORY.write_text(json.dumps(sent))


def check(now):
    name = session()
    findings = [f for f in (login(now), stale(now), prompt(name)) if f]
    before = alerted()
    report(name, findings, [key for key, _ in findings if key in before])


def require_login(now):
    # A call that finds its refresh refused drops the login but still prints the old
    # status, so only a second one shows it.
    if finding := login(now) or login(now):
        report(session(), [finding], alerted())
        sys.exit(finding[1])


def main(argv):
    match argv:
        case ["failed"]:
            name = session()
            send(
                f"{name}: Dienst fehlgeschlagen, systemd startet ihn neu "
                f"(journalctl --user -u {name})"
            )
        case ["check"]:
            check(time.time())
        case ["login"]:
            require_login(time.time())
        case _:
            sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])

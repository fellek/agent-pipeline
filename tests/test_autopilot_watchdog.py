import json
import os
import subprocess
from datetime import UTC, datetime

import pytest
from conftest import load_script

NOW = 1_800_000_000


@pytest.fixture
def watchdog(tmp_path, monkeypatch):
    module = load_script("autopilot-watchdog.py")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(module, "session", lambda: "autopilot-app")
    sent = []
    monkeypatch.setattr(module, "send", sent.append)
    module.sent = sent
    module.pane = ""
    module.auth = json.dumps({"loggedIn": True, "loginExpiresAt": None})

    def run(args, **kwargs):
        if args[0] == "claude":
            assert args[1:] == ["auth", "status", "--json"]
            if isinstance(module.auth, Exception):
                raise module.auth
            return subprocess.CompletedProcess(args, 0, stdout=module.auth)
        assert args[:2] == ["tmux", "capture-pane"]
        return subprocess.CompletedProcess(args, 0, stdout=module.pane)

    monkeypatch.setattr(module.subprocess, "run", run)
    return module


def write_state(waiting_for, age_hours, **fields):
    path = os.path.join(".pipeline", "state.json")
    os.makedirs(".pipeline", exist_ok=True)
    with open(path, "w") as state:
        json.dump({"waiting_for": waiting_for, **fields}, state)
    mtime = NOW - age_hours * 3600
    os.utime(path, (mtime, mtime))


def test_stale_running_step_is_reported_once(watchdog):
    write_state("step", 4)

    watchdog.check(NOW)
    watchdog.check(NOW + 900)

    assert watchdog.sent == ["autopilot-app: Seit 4 h kein Ergebnis (wartet auf step)"]


def test_long_running_fork_is_reported_although_the_state_changed(watchdog):
    started = datetime.fromtimestamp(NOW - 4 * 3600, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    write_state("step", 0, issue=82, task_id="t1", task_since=started)

    watchdog.check(NOW)

    text = "Seit 4 h kein Ergebnis (wartet auf step), stop #82 bricht den Schritt ab"
    assert watchdog.sent == [f"autopilot-app: {text}"]


def test_task_since_of_an_ended_task_is_ignored(watchdog):
    started = datetime.fromtimestamp(NOW - 4 * 3600, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    write_state("step", 0, issue=82, task_id=None, task_since=started)
    watchdog.check(NOW)
    assert watchdog.sent == []


def test_no_stop_hint_after_the_merge(watchdog):
    write_state("merge_ci", 4, issue=82)
    watchdog.check(NOW)
    assert watchdog.sent == [
        "autopilot-app: Seit 4 h kein Ergebnis (wartet auf merge_ci)"
    ]


def test_recently_started_fork_is_no_finding(watchdog):
    started = datetime.fromtimestamp(NOW - 3600, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    write_state("step", 10, issue=82, task_id="t1", task_since=started)
    watchdog.check(NOW)
    assert watchdog.sent == []


@pytest.mark.parametrize("waiting_for", ["new_issue", "resume", "restart"])
def test_waiting_for_the_maintainer_is_no_finding(watchdog, waiting_for):
    write_state(waiting_for, 10)
    watchdog.check(NOW)
    assert watchdog.sent == []


def test_recent_state_is_no_finding(watchdog):
    write_state("step", 1)
    watchdog.check(NOW)
    assert watchdog.sent == []


def test_prompt_in_the_session_is_reported_until_it_changes(watchdog):
    watchdog.pane = "output\nDo you want to proceed?\n❯ 1. Yes\n"

    watchdog.check(NOW)
    watchdog.check(NOW)
    watchdog.pane = "other\nDo you want to make this edit?\n"
    watchdog.check(NOW)

    assert len(watchdog.sent) == 2
    assert watchdog.sent[0].startswith(
        "autopilot-app: Session wartet auf eine Eingabe:"
    )
    assert "Do you want to proceed?" in watchdog.sent[0]


def test_prompt_is_not_repeated_when_the_rest_of_the_pane_changes(watchdog):
    watchdog.pane = "12s\nDo you want to proceed?\n"
    watchdog.check(NOW)
    watchdog.pane = "13s\nDo you want to proceed?\n"
    watchdog.check(NOW)
    assert len(watchdog.sent) == 1


def test_a_failed_send_does_not_repeat_the_sent_finding(watchdog, monkeypatch):
    write_state("step", 4)
    watchdog.pane = "Do you want to proceed?"

    def send(text):
        if "Eingabe" in text:
            raise subprocess.CalledProcessError(1, "telegram-send.py")
        watchdog.sent.append(text)

    monkeypatch.setattr(watchdog, "send", send)
    with pytest.raises(subprocess.CalledProcessError):
        watchdog.check(NOW)
    monkeypatch.setattr(watchdog, "send", watchdog.sent.append)
    watchdog.check(NOW)

    assert len(watchdog.sent) == 2
    assert "Eingabe" in watchdog.sent[1]


def test_a_finding_that_clears_is_reported_again_later(watchdog):
    watchdog.pane = "Do you want to proceed?"
    watchdog.check(NOW)
    watchdog.pane = "working"
    watchdog.check(NOW)
    watchdog.pane = "Do you want to proceed?"
    watchdog.check(NOW)
    assert len(watchdog.sent) == 2


def auth(logged_in, expires_in=None):
    expires = expires_in and datetime.fromtimestamp(NOW + expires_in, UTC)
    # The format of Claude Code: milliseconds and Z.
    text = expires and expires.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return json.dumps({"loggedIn": logged_in, "loginExpiresAt": text})


@pytest.mark.parametrize("status", [auth(False), auth(True, -60)])
def test_missing_login_is_reported_until_the_next_login(watchdog, status):
    watchdog.auth = status
    watchdog.check(NOW)
    watchdog.check(NOW)
    assert len(watchdog.sent) == 1
    assert watchdog.sent[0].startswith("autopilot-app: Claude-Login fehlt")
    assert "systemctl --user restart autopilot-app" in watchdog.sent[0]

    watchdog.auth = auth(True, 3600)
    watchdog.check(NOW)
    watchdog.auth = status
    watchdog.check(NOW)
    assert len(watchdog.sent) == 2


@pytest.mark.parametrize(
    "status",
    [
        auth(True),
        auth(True, 3600),
        "no json",
        FileNotFoundError("claude"),
        subprocess.TimeoutExpired("claude", 60),
    ],
)
def test_login_or_unknown_status_is_no_finding(watchdog, status):
    watchdog.auth = status
    watchdog.check(NOW)
    watchdog.require_login(NOW)
    assert watchdog.sent == []


def test_start_without_login_shares_the_report_with_the_check(watchdog):
    watchdog.pane = "Do you want to proceed?"
    watchdog.check(NOW)
    watchdog.auth = auth(False)
    for _ in range(2):
        with pytest.raises(SystemExit, match="Claude-Login"):
            watchdog.main(["login"])
    watchdog.check(NOW)
    assert ["Eingabe" in text for text in watchdog.sent] == [True, False]


def test_start_asks_again_when_the_first_status_is_outdated(watchdog, monkeypatch):
    answers = [auth(True), auth(False)]

    def run(args, **kwargs):
        return subprocess.CompletedProcess(args, 0, stdout=answers.pop(0))

    monkeypatch.setattr(watchdog.subprocess, "run", run)
    with pytest.raises(SystemExit, match="Claude-Login"):
        watchdog.require_login(NOW)
    assert len(watchdog.sent) == 1


def test_a_failed_login_report_is_sent_on_the_next_try(watchdog, monkeypatch):
    def fail(text):
        raise subprocess.CalledProcessError(1, "telegram-send.py")

    watchdog.auth = auth(False)
    monkeypatch.setattr(watchdog, "send", fail)
    with pytest.raises(subprocess.CalledProcessError):
        watchdog.require_login(NOW)
    monkeypatch.setattr(watchdog, "send", watchdog.sent.append)
    with pytest.raises(SystemExit):
        watchdog.require_login(NOW)
    assert len(watchdog.sent) == 1


def test_failed_names_the_journal(watchdog):
    watchdog.main(["failed"])
    journal = "(journalctl --user -u autopilot-app)"
    assert watchdog.sent == [
        f"autopilot-app: Dienst fehlgeschlagen, systemd startet ihn neu {journal}"
    ]


@pytest.mark.parametrize("argv", [[], ["check", "x"], ["other"]])
def test_rejects_invalid_arguments(watchdog, argv):
    with pytest.raises(SystemExit):
        watchdog.main(argv)

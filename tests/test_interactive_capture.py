import json
import sys
import textwrap
from pathlib import Path

from phistory.capture import _write_claude_onboarding
from phistory.registry import get_agent
from phistory.subprocesses import run_pty


def _write_child(tmp_path: Path, name: str, body: str) -> Path:
    script = tmp_path / name
    script.write_text(textwrap.dedent(body), encoding="utf-8")
    return script


# Prints cwd + an env probe + the ready marker, echoes the typed line, then exits
# cleanly. run_pty signals the child to quit after `settle`, so the child must not
# outlive its echo here — it exits 0 immediately once the message arrives.
_TUI = """
    import os, sys
    sys.stdout.write("cwd=%s\\n" % os.getcwd())
    sys.stdout.write("probe=%s\\n" % os.environ.get("PHISTORY_PROBE", ""))
    sys.stdout.write("? for shortcuts\\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    sys.stdout.write("typed=%s" % line)
    sys.stdout.flush()
    sys.exit(0)
"""


def test_run_pty_types_after_marker_and_exits(tmp_path: Path):
    child = _write_child(tmp_path, "tui.py", _TUI)

    result = run_pty([sys.executable, str(child)], message="hello world", settle=2.0)

    assert result.returncode == 0
    assert "typed=hello world" in result.stdout


def test_run_pty_preserves_cwd_and_env(tmp_path: Path):
    child = _write_child(tmp_path, "tui.py", _TUI)
    workdir = tmp_path / "work"
    workdir.mkdir()

    result = run_pty(
        [sys.executable, str(child)],
        cwd=workdir,
        env={"PHISTORY_PROBE": "probe-value"},
        message="x",
        settle=2.0,
    )

    assert result.returncode == 0
    assert f"cwd={workdir}" in result.stdout
    assert "probe=probe-value" in result.stdout


# The marker laid out with cursor-position escapes (as Claude's TUI emits it):
# the raw stream has no contiguous "for shortcuts", only column moves between words.
_ANSI_MARKER = """
    import sys
    sys.stdout.write("\\x1b[3G?\\x1b[5Gfor\\x1b[9Gshortcuts\\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    sys.stdout.write("typed=%s" % line)
    sys.stdout.flush()
    sys.exit(0)
"""


def test_run_pty_detects_marker_split_by_ansi_cursor_moves(tmp_path: Path):
    child = _write_child(tmp_path, "ansi.py", _ANSI_MARKER)

    result = run_pty([sys.executable, str(child)], message="go", settle=2.0, ready_timeout=10)

    assert result.returncode == 0  # marker recognized despite escape codes -> typed -> clean exit
    assert "typed=go" in result.stdout


# An inert dialog, then (after Enter clears it) the real ready marker.
_DIALOG_THEN_MARKER = """
    import sys
    sys.stdout.write("Welcome to Claude Code\\nPress Enter to continue\\n")
    sys.stdout.flush()
    sys.stdin.readline()  # the cleared Enter
    sys.stdout.write("? for shortcuts\\n")
    sys.stdout.flush()
    msg = sys.stdin.readline()
    sys.stdout.write("typed=%s" % msg)
    sys.stdout.flush()
    sys.exit(0)
"""


def test_run_pty_clears_inert_dialog_then_proceeds(tmp_path: Path):
    child = _write_child(tmp_path, "dlg.py", _DIALOG_THEN_MARKER)

    result = run_pty([sys.executable, str(child)], message="go", settle=2.0, timeout=15)

    assert result.returncode == 0
    assert "? for shortcuts" in result.stdout  # reached only after the dialog was cleared
    assert "typed=go" in result.stdout


# Unrelated output, no dialog hint, no ready marker.
_NO_MARKER = """
    import sys, time
    sys.stdout.write("just some unrelated output\\n")
    sys.stdout.flush()
    time.sleep(30)
"""


def test_run_pty_bails_on_ready_timeout_without_spam(tmp_path: Path):
    child = _write_child(tmp_path, "noise.py", _NO_MARKER)

    # ready_timeout (1s) is far below the overall timeout (20s): the marker never
    # appears, so it must bail on the short ready budget, not hang on the long one.
    result = run_pty([sys.executable, str(child)], message="x", ready_timeout=1.0, timeout=20, check=False)

    assert result.returncode != 0  # force-killed after the bounded ready wait
    assert "typed=" not in result.stdout  # never typed: no marker ever appeared
    assert "ready marker" in result.stdout  # fail-fast diagnostic, not a silent timeout


# A persistent inert dialog that never yields a ready marker; echoes each Enter.
_CAP = """
    import sys
    sys.stdout.write("Enter to confirm\\n")
    sys.stdout.flush()
    n = 0
    while True:
        sys.stdin.readline()
        n += 1
        sys.stdout.write("got %d\\n" % n)
        sys.stdout.flush()
"""


def test_run_pty_caps_dialog_clears(tmp_path: Path):
    child = _write_child(tmp_path, "cap.py", _CAP)

    result = run_pty([sys.executable, str(child)], message="x", timeout=8, settle=1.0, check=False)

    assert "got 3" in result.stdout  # cleared up to the cap of 3
    assert "got 4" not in result.stdout  # never cleared beyond the cap


def test_write_claude_onboarding_seeds_minimal_config(tmp_path: Path):
    home = tmp_path / "home"
    work = tmp_path / "work"

    _write_claude_onboarding(home, work)

    config = json.loads((home / ".claude" / ".claude.json").read_text(encoding="utf-8"))
    assert config["hasCompletedOnboarding"] is True
    assert config["customApiKeyResponses"]["approved"] == ["phistory-fake"]
    project = config["projects"][str(work)]
    assert project["hasTrustDialogAccepted"] is True
    assert project["hasCompletedProjectOnboarding"] is True


def test_write_claude_onboarding_without_work_dir(tmp_path: Path):
    home = tmp_path / "home"

    _write_claude_onboarding(home, None)

    config = json.loads((home / ".claude" / ".claude.json").read_text(encoding="utf-8"))
    assert config["hasCompletedOnboarding"] is True
    assert config["projects"] == {}


def test_headless_claude_code_stays_print_mode():
    agent = get_agent("claude-code")

    assert "-p" in agent.run_args
    assert "--no-session-persistence" in agent.run_args
    assert agent.tty_message is None
    assert agent.display_name == "Claude Code -p"


def test_interactive_claude_code_profile():
    agent = get_agent("claude-code-interactive")

    assert agent.display_name == "Claude Code"
    assert agent.home_profile == "claude"
    assert agent.tty_message == "Reply with one short sentence."
    assert "-p" not in agent.run_args
    assert agent.package == "@anthropic-ai/claude-code"

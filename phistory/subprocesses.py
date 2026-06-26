from __future__ import annotations

import fcntl
import os
import pty
import re
import select
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path

from phistory.models import CommandResult


def run(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: int = 120,
    check: bool = True,
) -> CommandResult:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)

    proc = subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        env=merged_env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    result = CommandResult(tuple(argv), proc.returncode, proc.stdout, proc.stderr)
    if check and proc.returncode != 0:
        command = " ".join(argv)
        tail = (proc.stderr or proc.stdout).strip()[-4000:]
        raise RuntimeError(f"command failed ({proc.returncode}): {command}\n{tail}")
    return result


def run_pty(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: int = 120,
    check: bool = True,
    message: str = "",
    ready_marker: str = "for shortcuts",
    ready_timeout: float = 90.0,
    settle: float = 5.0,
    exit_grace: float = 30.0,
) -> CommandResult:
    """Run an interactive TUI client under a PTY.

    Clears inert pre-input dialogs (capped), waits for ``ready_marker`` (the input
    box), types ``message`` once, then after ``settle`` seconds sends SIGINT to the
    child so a wrapper like claude-tap runs its graceful shutdown / export hook. We
    wait up to ``exit_grace`` for it to quit; if it overruns we SIGKILL the process
    group as a last resort.

    If ``ready_marker`` is not reached within ``ready_timeout`` (much shorter than
    the overall ``timeout``), we bail out as a failure rather than waiting on an
    unknown TUI gate — the returned output tail shows whatever screen blocked us.
    Every wait is non-blocking, so the call can never hang.
    A PTY has one stream, returned as ``stdout``.
    """
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)

    pid, fd = pty.fork()
    if pid == 0:  # child (pty.fork already put us in a new session)
        try:
            if cwd is not None:
                os.chdir(str(cwd))
            os.execvpe(argv[0], list(argv), merged_env)
        except Exception:
            os._exit(127)

    # Non-blocking master so os.read never blocks even on a half-closed PTY.
    fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) | os.O_NONBLOCK)

    def reap() -> int | None:
        """Non-blocking reap. Returns exit code, or None if still running."""
        try:
            waited, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return -signal.SIGKILL  # already reaped elsewhere
        if waited == pid:
            return os.waitstatus_to_exitcode(status)
        return None

    debug = bool(os.environ.get("PHISTORY_PTY_DEBUG"))

    def log(msg: str) -> None:
        if debug:
            print(f"[run_pty {time.monotonic() - start:6.2f}s] {msg}", file=sys.stderr, flush=True)

    marker_needle = re.sub(r"\s+", "", ready_marker)
    buf = bytearray()
    start = time.monotonic()
    sent = False
    sent_at = 0.0
    exit_requested_at: float | None = None
    last_sig = 0.0
    dialog_since: float | None = None
    last_advance = 0.0
    clears = 0
    ready_timed_out = False
    returncode: int | None = None

    while time.monotonic() - start < timeout:
        try:
            readable, _, _ = select.select([fd], [], [], 0.2)
        except OSError:
            readable = []
        if readable:
            try:
                chunk = os.read(fd, 8192)
                if chunk:
                    buf += chunk
            except (BlockingIOError, InterruptedError):
                pass
            except OSError:
                pass  # EIO after the slave side closes; treat as no data

        now = time.monotonic()
        # Match against escape-stripped, whitespace-free text: the TUI positions
        # the marker with cursor moves, so the raw stream has no contiguous needle.
        visible = _visible(buf.decode("utf-8", "replace")) if not sent else ""
        # Track how long a dialog has been continuously on screen. Keying off
        # elapsed presence (not byte-stability) survives spinners/cursor blinks
        # that would otherwise keep resetting a "buffer settled" timer forever.
        if not sent and _is_dialog(visible):
            if dialog_since is None:
                dialog_since = now
        else:
            dialog_since = None

        if not sent and marker_needle in visible:
            time.sleep(0.4)  # let the input box settle before typing
            _pty_write(fd, message.encode("utf-8") + b"\r")
            sent = True
            sent_at = now
            log("marker seen -> typed message")
        elif (
            not sent
            and clears < 3
            and dialog_since is not None
            and now - dialog_since >= 1.5
            and now - last_advance >= 1.5
        ):
            # An inert pre-input prompt (security notice, "press Enter to continue").
            # Press Enter to advance toward the input box; capped so unrelated output
            # never turns into an Enter-spam loop. Clearing is not success: we keep
            # waiting for the real ready marker afterwards.
            _pty_write(fd, b"\r")
            last_advance = now
            clears += 1
            dialog_since = None
            log(f"pre-input dialog -> Enter ({clears}/3)")
        elif sent and exit_requested_at is None and now - sent_at >= settle:
            # SIGINT to claude-tap triggers its graceful shutdown: it stops the
            # client and runs the export hook. Interactive Claude ignores Ctrl+D
            # mid-session, so signal the wrapper directly rather than the TUI.
            _safe_signal(pid, signal.SIGINT)
            exit_requested_at = last_sig = now
            log("settle elapsed -> SIGINT to claude-tap")
        elif exit_requested_at is not None and now - last_sig >= 3.0:
            _safe_signal(pid, signal.SIGINT)  # 'Ctrl+C again to force' if it lingers
            last_sig = now
            log("resend SIGINT")

        returncode = reap()
        if returncode is not None:
            log(f"child exited rc={returncode}")
            break
        # Fail fast on an unknown pre-input gate instead of waiting out the full
        # capture timeout; the output tail will show whatever screen blocked us.
        if not sent and now - start >= ready_timeout:
            ready_timed_out = True
            log(f"ready_timeout: marker {ready_marker!r} not seen in {ready_timeout:.0f}s")
            break
        # Bounded wait after we asked the client to quit; never hang on cleanup.
        if exit_requested_at is not None and now - exit_requested_at >= exit_grace:
            log("exit grace exceeded -> will SIGKILL group")
            break

    if returncode is None:  # overran grace/timeout; kill the whole group
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        kill_deadline = time.monotonic() + 5.0
        while time.monotonic() < kill_deadline:
            returncode = reap()
            if returncode is not None:
                break
            time.sleep(0.1)
        if returncode is None:
            returncode = -signal.SIGKILL

    # Non-blocking drain of anything still buffered.
    drain_deadline = time.monotonic() + 1.0
    while time.monotonic() < drain_deadline:
        try:
            readable, _, _ = select.select([fd], [], [], 0.1)
            if not readable:
                break
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            buf += chunk
        except (BlockingIOError, InterruptedError):
            continue
        except OSError:
            break
    try:
        os.close(fd)
    except OSError:
        pass

    output = buf.decode("utf-8", "replace")
    if ready_timed_out:
        output += f"\n[run_pty] ready marker {ready_marker!r} not seen within {ready_timeout:.0f}s\n"
    result = CommandResult(tuple(argv), returncode, output, "")
    if check and returncode != 0:
        command = " ".join(argv)
        raise RuntimeError(f"command failed ({returncode}): {command}\n{output[-4000:]}")
    return result


def _pty_write(fd: int, data: bytes) -> None:
    try:
        os.write(fd, data)
    except OSError:
        pass


def _safe_signal(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except OSError:
        pass


# CSI/OSC escape sequences. Claude's TUI lays text out with cursor-position
# moves (e.g. `\x1b[5Gfor\x1b[9Gshortcuts`), so a marker is not a contiguous
# substring of the raw stream until these are removed.
_ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")


def _visible(text: str) -> str:
    """Strip escape sequences and whitespace so cursor-positioned layout (which
    replaces spaces with column moves) still matches a plain needle."""
    return re.sub(r"\s+", "", _ANSI_RE.sub("", text))


# Inert prompts whose Enter default is safe in the isolated temp workdir, stored
# whitespace-free to match _visible() output.
_DIALOG_HINTS = ("Entertoconfirm", "tocontinue")


def _is_dialog(visible: str) -> bool:
    tail = visible[-2000:]
    return any(hint in tail for hint in _DIALOG_HINTS)

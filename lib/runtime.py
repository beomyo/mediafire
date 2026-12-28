"""Shared runtime paths, cancellation, progress and per-run console logging."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "lib"
TOOLS = LIB / "tools"
STATE = LIB / "state"
LOG_DIR = ROOT / "log"


# --- Cancellation -------------------------------------------------------------
# The GUI sets the event when the user presses 取消 / closes the window. Long
# pipelines call ``check_cancelled()`` at safe points and abort promptly.
class Cancelled(RuntimeError):
    """The user asked the running task to stop."""


_CANCEL_EVENT = threading.Event()


def reset_cancel() -> None:
    _CANCEL_EVENT.clear()


def request_cancel() -> None:
    _CANCEL_EVENT.set()


def is_cancelled() -> bool:
    return _CANCEL_EVENT.is_set()


def check_cancelled() -> None:
    if _CANCEL_EVENT.is_set():
        raise Cancelled("任务已被用户取消")


def sleep_cancellable(seconds: float) -> None:
    """Sleep while staying responsive to the cancel button."""
    deadline = time.monotonic() + max(0.0, float(seconds))
    while True:
        check_cancelled()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.2, remaining))


# --- Progress -----------------------------------------------------------------
# Pipelines report ``current/total`` and a short phase message. The GUI turns
# that into a determinate progress bar and a status line.
_PROGRESS_HANDLER = None


def set_progress_handler(handler) -> None:
    """Install ``handler(current, total, message)`` or ``None``."""
    global _PROGRESS_HANDLER
    _PROGRESS_HANDLER = handler


def report_progress(current: int = 0, total: int = 0, message: str = "") -> None:
    handler = _PROGRESS_HANDLER
    if handler is None:
        return
    try:
        handler(int(current), int(total), str(message or ""))
    except Exception:  # noqa: BLE001 - a broken front-end must not stop work
        pass


# --- Paths and atomic files ---------------------------------------------------
def project_path(value) -> Path:
    """Resolve relative paths against the project root, not the current cwd.

    A GUI started from a shortcut can have an unexpected working directory;
    ``output`` / ``lib/state/...`` must still point inside the toolkit folder.
    """
    raw = os.path.expandvars(os.path.expanduser(str(value or "")))
    path = Path(raw)
    if not path.is_absolute():
        path = ROOT / path
    return path.resolve()


def write_text_atomic(path, text: str) -> Path:
    """Write UTF-8 text via a temporary file so a crash cannot truncate data."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, target)
    return target


# --- Console logging ----------------------------------------------------------
class _Tee:
    def __init__(self, original, log_handle):
        self.original = original
        self.log_handle = log_handle

    def write(self, text):
        self.original.write(text)
        if not self.log_handle.closed:
            self.log_handle.write(text)
            self.log_handle.flush()
        return len(text)

    def flush(self):
        try:
            self.original.flush()
        except Exception:  # noqa: BLE001
            pass
        if not self.log_handle.closed:
            self.log_handle.flush()

    def isatty(self):
        try:
            return self.original.isatty()
        except Exception:  # noqa: BLE001
            return False


_OPEN_LOG_HANDLES: list = []


def setup_run_logging(script_name: str):
    """Mirror stdout/stderr to a unique UTF-8 log file for this run."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time_ns() / 1000) % 1_000_000:06d}"
    log_path = LOG_DIR / f"{script_name}_{timestamp}.log"
    handle = log_path.open("w", encoding="utf-8")
    _OPEN_LOG_HANDLES.append(handle)
    sys.stdout = _Tee(sys.stdout, handle)
    sys.stderr = _Tee(sys.stderr, handle)
    print(f"日志文件: {log_path}")
    return log_path


def close_run_logging() -> None:
    """Close hand-kept log files (called by the GUI when a task ends)."""
    while _OPEN_LOG_HANDLES:
        handle = _OPEN_LOG_HANDLES.pop()
        try:
            handle.flush()
        except Exception:  # noqa: BLE001
            pass
        try:
            handle.close()
        except Exception:  # noqa: BLE001
            pass


# --- Interactive pause hook ---------------------------------------------------
# The download pipeline sometimes has to ask the user to free up disk space.
# In a console that means ``input()``; in the GUI it means a dialog box. The
# active front-end installs a handler via ``set_prompt_handler`` and the worker
# thread blocks until the user acknowledges.
_PROMPT_HANDLER = None


def set_prompt_handler(handler) -> None:
    """Install a callable ``handler(message: str) -> None`` (or ``None``)."""
    global _PROMPT_HANDLER
    _PROMPT_HANDLER = handler


def request_user_continue(message: str) -> None:
    """Block until the user acknowledges ``message`` (console or GUI)."""
    check_cancelled()
    if _PROMPT_HANDLER is not None:
        _PROMPT_HANDLER(message)
        check_cancelled()
        return
    print(message, file=sys.stderr)
    try:
        input()
    except EOFError as error:
        raise RuntimeError("需要用户确认，但当前环境无法读取输入") from error
    check_cancelled()


def hidden_process_kwargs() -> dict:
    """Hide console/GUI windows for helper programs on Windows.

    WinRAR is a GUI application and otherwise pops its window (and progress
    dialogs) every time an archive is extracted; ffprobe and the console
    helpers would flash a console window. ``CREATE_NO_WINDOW`` plus a hidden
    startup window keeps them silent. On other platforms the arguments are
    ignored.
    """
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return {
        "startupinfo": startupinfo,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }


def _terminate_process(process: subprocess.Popen) -> None:
    try:
        process.terminate()
        process.wait(timeout=5)
    except Exception:  # noqa: BLE001
        try:
            process.kill()
        except Exception:  # noqa: BLE001
            pass


def run_command(command, *, timeout: float | None = None, **kwargs) -> subprocess.CompletedProcess:
    """Run a helper process with a timeout and cancel support.

    ``subprocess.run`` cannot be interrupted, and a hung WinRAR / caesiumclt
    process would also stall the archive queue for every other link.
    """
    check_cancelled()
    kwargs.setdefault("stdout", subprocess.PIPE)
    kwargs.setdefault("stderr", subprocess.PIPE)
    kwargs.setdefault("text", True)
    kwargs.setdefault("encoding", "utf-8")
    kwargs.setdefault("errors", "replace")
    for key, value in hidden_process_kwargs().items():
        kwargs.setdefault(key, value)
    process = subprocess.Popen(command, **kwargs)
    deadline = time.monotonic() + timeout if timeout else None
    while True:
        try:
            stdout, stderr = process.communicate(timeout=0.5)
            break
        except subprocess.TimeoutExpired:
            if is_cancelled():
                _terminate_process(process)
                try:
                    process.communicate(timeout=5)
                except Exception:  # noqa: BLE001
                    pass
                raise Cancelled("任务已被用户取消")
            if deadline is not None and time.monotonic() >= deadline:
                _terminate_process(process)
                try:
                    process.communicate(timeout=5)
                except Exception:  # noqa: BLE001
                    pass
                raise TimeoutError(f"命令执行超时（{int(timeout)} 秒）: {command[0]}")
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)

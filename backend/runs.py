"""The one stop for the case that is running now.

Stop, Terminate, and Cancel are the same action. It ends that case's agent
and the command the agent started. macOS and Linux kill the process group.
Windows kills the process tree. Other cases and this API process keep running.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time

from activity import note

_lock = threading.Lock()
_runs: dict[int, "Run"] = {}
_local = threading.local()


class TaskStopped(Exception):
    """The user stopped this case. It is not a failed model call or a finished install."""


class Run:
    def __init__(self, case_id: int, agent: str, task: str):
        self.case_id = case_id
        self.agent = agent
        self.task = task
        self.cancel = threading.Event()
        self.done = threading.Event()
        self.lock = threading.Lock()
        self.process: subprocess.Popen | None = None
        self.changed = ""
        self.applied = False
        self.settled = False


def begin(case_id: int, agent: str, task: str) -> Run:
    run = Run(case_id, agent, task)
    with _lock:
        _runs[case_id] = run
    _local.run = run
    return run


def end(case_id: int) -> None:
    with _lock:
        _runs.pop(case_id, None)
    run = getattr(_local, "run", None)
    if run is not None and run.case_id == case_id:
        _local.run = None


def current() -> Run | None:
    return getattr(_local, "run", None)


def cancelled() -> bool:
    run = current()
    return run is not None and run.cancel.is_set()


def note_change(text: str, *, applied: bool = False) -> None:
    """Remember a change that already landed, so Stop can say what finished."""
    run = current()
    if run is None:
        return
    clean = " ".join(str(text).split())
    if clean:
        run.changed = clean
    if applied:
        run.applied = True


def attach(process: subprocess.Popen) -> None:
    run = current()
    if run is None:
        return
    with run.lock:
        run.process = process
        pending = run.cancel.is_set()
    if pending:
        stop_process(process)
        raise TaskStopped()


def detach(process: subprocess.Popen) -> None:
    run = current()
    if run is None:
        return
    with run.lock:
        if run.process is process:
            run.process = None


def request_stop(case_id: int) -> Run | None:
    """Stop one case. A second call finds the same run and does not start another."""
    with _lock:
        run = _runs.get(case_id)
    if run is None:
        return None
    run.cancel.set()
    with run.lock:
        process = run.process
    if process is not None:
        stop_process(process)
    note("Stopping", "Stopping")
    return run


def stop_process(process: subprocess.Popen | None) -> None:
    """Kill the command and the children it spawned, then wait until they have exited."""
    if process is None or process.pid == os.getpid():
        return
    _end_process(process, force=False)
    _wait_until_gone(process)
    if not _family_gone(process):
        _end_process(process, force=True)
        _wait_until_gone(process)


def _end_process(process: subprocess.Popen, force: bool) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return
    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        os.killpg(process.pid, sig)
    except OSError:
        try:
            process.kill() if force else process.terminate()
        except OSError:
            return


def _family_gone(process: subprocess.Popen) -> bool:
    if process.poll() is None:
        return False
    if os.name == "nt":
        return True
    try:
        os.killpg(process.pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _wait_until_gone(process: subprocess.Popen, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            process.wait(timeout=0.1)
        except subprocess.TimeoutExpired:
            pass
        if _family_gone(process):
            return
    try:
        process.wait(timeout=0.1)
    except subprocess.TimeoutExpired:
        return

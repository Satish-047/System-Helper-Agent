"""Live lines for the one activity panel on macOS, Windows, and Linux.

`lines` keeps the agent notes. `terminal` is the shell transcript: a `> `
prompt, each command, and the output under it. The same prompt is used on
every system. Each new line advances the generation so the poll can append
while a command is still running.
"""

from __future__ import annotations

import re
import sys
import threading

_lock = threading.Lock()
_generation = 0
_phase = "Thinking"
_lines: list[str] = []
_terminal: list[str] = []
_case_id: int | None = None
MAX_TERMINAL_LINES = 160
MAX_LINE = 240


def model_where(client: object) -> str:
    """Model name and URL when the client has them. Test doubles do not."""
    config = getattr(client, "config", None)
    model = getattr(config, "model", "") if config is not None else ""
    url = getattr(config, "base_url", "") if config is not None else ""
    if model and url:
        return f"{model} at {url}"
    return "the model client"


def console(agent: str, message: str) -> None:
    """One debug line on stderr for the terminal that launched the app.

    The window does not show these lines. The API ready message stays on stdout.
    """
    text = " ".join(str(message).split())
    if len(text) > 6000:
        text = text[:6000] + " …"
    print(f"[System Helper] {agent}: {text}", file=sys.stderr, flush=True)


def bind_case(case_id: int | None) -> None:
    """The case the live panel is following, so Stop can address it."""
    global _case_id
    with _lock:
        _case_id = case_id


def reset(phase: str = "Exploring") -> None:
    """Start a new run so the window can tell it apart from the previous one."""
    global _generation, _phase
    with _lock:
        _generation += 1
        _phase = phase
        _lines.clear()
        _terminal.clear()


def note(text: str, phase: str | None = None) -> None:
    """Append one short line. A phase changes the status word above the terminal."""
    global _generation, _phase
    line = " ".join(str(text).split())[:180]
    if not line:
        return
    step = None
    with _lock:
        if phase:
            _phase = phase
        if _lines and _lines[-1] == line:
            return
        _lines.append(line)
        if len(_lines) > 40:
            del _lines[:-40]
        _generation += 1
        step = _shell_step(line)
    if step:
        _append(step)


def _shell_step(text: str) -> str | None:
    """A short agent step can be a prompt line. A machine-status sentence cannot."""
    lowered = text.lower()
    if any(word in lowered for word in ("memory pressure", "system details", "current system", "disk", "network")):
        return None
    if re.search(r"\bload\b", lowered):
        return None
    if " · " not in text and lowered != "stopping":
        return None
    shown = text.replace(" · ", " ")
    if len(shown) > 120:
        return None
    return f"> {shown}"


def command(text: str) -> None:
    """Show the command on its own prompt line. macOS, Windows, and Linux use `> `."""
    line = " ".join(str(text).split())[:MAX_LINE]
    if line:
        _append(f"> {line}")


def output(text: str) -> None:
    """Append one line of a command's output. Empty output is kept as a blank line."""
    for raw in str(text).splitlines() or [""]:
        line = raw.rstrip("\r\n")[:MAX_LINE]
        _append(line)


def _append(line: str) -> None:
    global _generation
    with _lock:
        if _terminal and _terminal[-1] == line and line == "":
            return
        _terminal.append(line)
        if len(_terminal) > MAX_TERMINAL_LINES:
            del _terminal[:-MAX_TERMINAL_LINES]
        _generation += 1


def snapshot() -> dict:
    with _lock:
        return {
            "generation": _generation,
            "phase": _phase,
            "lines": list(_lines),
            "terminal": list(_terminal),
            "caseId": _case_id,
        }

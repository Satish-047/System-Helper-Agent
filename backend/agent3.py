"""Agent 3 retests the approved result.

It reads the stored program name, version, and source, and Agent 2's self-test.
It does not run a fresh full diagnosis and it does not change the computer.
Every write tool is refused. The orchestrator closes the case.
"""

from __future__ import annotations

import json
from typing import Any

from actions import action_kind, installed_release, program_remains
from activity import console, model_where, note
from runs import TaskStopped
from agent_bus import handoff_from
from ai_client import AIClient, ToolCall
from tools import (
    READ_TOOLS,
    case_kernel_dir,
    check_disk_space,
    definitions_for,
    execute_tool,
    program_status,
    read_kernel_config,
    run_command,
    tool_refusal,
)


def verify(case: dict, *, passed: bool = True, suitable: bool = True, client: AIClient | None = None) -> dict[str, Any]:
    """Retest the approved action. The user's 'gone' does not pass this by itself."""
    del suitable
    kind = action_kind(str(case.get("action") or ""))
    file_suitable = kernel_suitable(case)
    own = _agent2_checked(case)
    console(
        "Agent 3",
        f"step start case={case.get('id')} user_passed={passed} kind={kind} "
        f"self_test={own} file_suitable={file_suitable} action={case.get('action')!r}",
    )
    note("Agent 3 · retesting the approved result", "Agent 3 · Retesting")
    decided, failed, suitable_result = _decide(case, kind, user_passed=bool(passed), own=own, file_suitable=file_suitable)
    summary = _summary(decided, failed, own=own, user_passed=bool(passed))
    tool_results: list[dict[str, Any]] = []
    fallback = client is None
    if client is not None:
        try:
            note("Agent 3 · the model is thinking through the retest", "Agent 3 · Thinking")
            console("Agent 3", f"step calling model {model_where(client)}")
            _parsed, tool_results = _ask_model(client, case, passed=bool(passed), failed=failed)
            fallback = False
        except TaskStopped:
            raise
        except Exception as exc:  # noqa: BLE001
            console("Agent 3", f"step model call failed: {exc}")
            summary = f"{summary} The model could not be used ({exc})."
            fallback = True
    console("Agent 3", f"step done passed={decided} suitable={suitable_result} failedCheck={failed!r}")
    note("Agent 3 · retest finished", "Reviewing")
    return {
        "passed": decided,
        "suitable": suitable_result,
        "failedCheck": "" if decided else failed,
        "evidence": summary,
        "summary": summary,
        "observations": [],
        "tool_results": tool_results,
        "fallback": fallback,
    }


def kernel_suitable(case: dict) -> bool | None:
    """False when this case file does not hold the approved text."""
    kind = action_kind(str(case.get("action") or ""))
    if kind != "kernel" and not case.get("kernel"):
        return None
    folder = case_kernel_dir(case)
    if folder is None or not folder.is_dir():
        return None
    current = folder / "current.conf"
    if not current.is_file():
        return False
    approved = " ".join(str(case.get("actionDetail") or case.get("action") or "").split())[:500]
    try:
        text = current.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return text == approved.strip()


def _decide(
    case: dict,
    kind: str,
    *,
    user_passed: bool,
    own: bool | None,
    file_suitable: bool | None,
) -> tuple[bool, str, bool]:
    suitable_result = True if file_suitable is None else file_suitable
    if not user_passed:
        return False, "the original symptom still present", suitable_result
    if kind == "install":
        passed, failed = _install_retest(case)
        return passed, failed, suitable_result
    if kind == "uninstall":
        passed, failed = _uninstall_retest(case)
        return passed, failed, suitable_result
    # Advice does not run Agent 2, so there is no repair check to fail.
    if own is None and not str(case.get("action") or "").strip():
        passed, failed = _fault_retest(case)
        return passed, failed, suitable_result
    if own is not True:
        failed = "case file different" if file_suitable is False else "repair check failed"
        return False, failed, suitable_result
    if kind == "kernel" and file_suitable is False:
        return False, "case file different", False
    passed, failed = _retest_kind(case, kind)
    if kind == "kernel":
        suitable_result = True if file_suitable is None else file_suitable
    return passed, failed, suitable_result


def _retest_kind(case: dict, kind: str) -> tuple[bool, str]:
    if kind == "install":
        return _install_retest(case)
    if kind == "uninstall":
        return _uninstall_retest(case)
    if kind == "appearance":
        return _appearance_retest(case)
    if kind == "fault":
        return _fault_retest(case)
    return True, ""


def _program(case: dict) -> tuple[str, str, str]:
    name = str(case.get("programName") or "").strip()
    version = str(case.get("programVersion") or "").strip()
    source = str(case.get("programSource") or "").strip()
    handoff = handoff_from(case.get("inbox") or [], "agent1")
    return (
        name or str(handoff.get("programName") or "").strip(),
        version or str(handoff.get("programVersion") or "").strip(),
        source or str(handoff.get("programSource") or "").strip(),
    )


def _install_retest(case: dict) -> tuple[bool, str]:
    name, version, source = _program(case)
    if not name:
        return False, "missing program"
    status = program_status(name, roots=case.get("appRoots"))
    return installed_release(status, version, source)


def _listed_names(case: dict) -> list[str]:
    """Confirmed product names. A single programName is not this list."""
    names = _name_list(case.get("programNames"))
    if names:
        return names
    handoff = handoff_from(case.get("inbox") or [], "agent1")
    return _name_list(handoff.get("programNames"))


def _name_list(value: object) -> list[str]:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                value = json.loads(text)
            except json.JSONDecodeError:
                return []
        else:
            value = [text]
    if not isinstance(value, list):
        return []
    names = []
    seen = set()
    for item in value:
        name = " ".join(str(item or "").split()).strip()
        key = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        names.append(name)
    return names


def _uninstall_retest(case: dict) -> tuple[bool, str]:
    listed = _listed_names(case)
    if not listed:
        name, _version, _source = _program(case)
        if not name:
            action = str(case.get("action") or "")
            name = action.split(" ", 1)[1].strip() if action.lower().startswith("uninstall ") else ""
        listed = [name] if name else []
    if not listed:
        return False, "program still present"
    for name in listed:
        if program_remains(case, name):
            return False, "program still present"
    return True, ""


def _appearance_retest(case: dict) -> tuple[bool, str]:
    text = str(case.get("action") or "").lower()
    wants_dark = "dark mode" in text and "light mode" not in text
    wants_light = "light mode" in text
    if wants_dark or wants_light:
        result = run_command(["defaults", "read", "-g", "AppleInterfaceStyle"], timeout=5, quiet=True)
        current_dark = str(result.get("stdout") or "").strip().lower() == "dark"
        if wants_dark and not current_dark:
            return False, "setting unchanged"
        if wants_light and current_dark:
            return False, "setting unchanged"
    if "dock" in text:
        result = run_command(["defaults", "read", "com.apple.dock", "autohide"], timeout=5, quiet=True)
        hide = str(result.get("stdout") or "").strip() == "1"
        wants_hidden = not any(word in text for word in ("show the dock", "turn the dock on"))
        if result.get("ok") and wants_hidden != hide:
            return False, "setting unchanged"
    return True, ""


def _fault_retest(case: dict) -> tuple[bool, str]:
    """Recheck only the signal in the original report. A healthy disk does not decide an install."""
    report = str(case.get("report") or "").lower()
    if any(word in report for word in ("disk", "storage")):
        disk = check_disk_space()
        if disk.get("ok"):
            free_percent = float(disk.get("free_percent") or 100)
            free_gb = float(disk.get("free_gb") or 999)
            if free_percent < 10 or free_gb < 15:
                return False, "the original symptom still present"
    if any(word in report for word in ("wifi", "wi-fi", "internet", "network")) and "driver" not in report:
        from tools import check_network

        if not check_network().get("ok"):
            return False, "the original symptom still present"
    return True, ""


def _summary(passed: bool, failed: str, *, own: bool | None, user_passed: bool) -> str:
    if not user_passed:
        return "The user reported that the problem remains. The check that failed: the original symptom still present."
    if passed:
        return "The retest passed."
    if failed not in {"missing program", "wrong version", "wrong source", "program still present"}:
        if own is False:
            return "Agent 2's self-test failed."
        if own is None:
            return "Agent 2 left no self-test."
    return f"The retest failed: {failed}."


def _agent2_checked(case: dict) -> bool | None:
    """True, false, or None when Agent 2 did not leave a self-test."""
    handoff = handoff_from(case.get("inbox") or [], "agent2")
    test = handoff.get("selfTest")
    if not isinstance(test, dict) or "ok" not in test:
        test = case.get("selfTest")
    if not isinstance(test, dict) or "ok" not in test:
        return None
    return bool(test.get("ok"))


def _ask_model(client: AIClient, case: dict, *, passed: bool, failed: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _agent_prompt()},
        {"role": "user", "content": _user_prompt(case, passed=passed, failed=failed)},
    ]
    tools = definitions_for("agent3", case)
    ran: list[dict[str, Any]] = []
    parsed: dict[str, Any] = {}
    for round_number in range(1, 5):
        console("Agent 3", f"step model round {round_number}")
        response = client.chat(messages, tools=tools, temperature=0.2, max_tokens=700)
        if response.tool_calls:
            names = ", ".join(call.name for call in response.tool_calls)
            console("Agent 3", f"step model round {round_number} returned tool calls: {names}")
            ran.extend(_run_tool_round(case, messages, response.text, response.tool_calls))
            continue
        parsed = _parse_json(response.text)
        console("Agent 3", f"step model round {round_number} parsed {parsed}")
        break
    else:
        console("Agent 3", "step model kept calling tools; asking once without tools")
        response = client.chat(messages, tools=None, temperature=0.2, max_tokens=700)
        parsed = _parse_json(response.text)
    return parsed, ran


def _run_tool_round(case: dict, messages: list[dict[str, Any]], text: str, calls: list[ToolCall]) -> list[dict[str, Any]]:
    ran = []
    tool_calls = []
    for index, call in enumerate(calls):
        console("Agent 3", f"step tool {call.name} args={call.arguments}")
        refusal = tool_refusal("agent3", call.name, case)
        if refusal or call.name not in READ_TOOLS:
            result = {
                "ok": False,
                "tool": call.name,
                "message": refusal or "Agent 3 cannot run this tool.",
                "refused": True,
            }
        elif call.name == "read_kernel_config":
            folder = case_kernel_dir(case)
            result = read_kernel_config("" if folder is None else str(folder))
        else:
            result = execute_tool(call.name, call.arguments, speaker="Agent 3")
        console("Agent 3", f"step tool {call.name} ok={result.get('ok')} refused={result.get('refused')}")
        ran.append(result)
        call_id = call.call_id or f"call_{index}"
        tool_calls.append({
            "id": call_id,
            "type": "function",
            "function": {"name": call.name, "arguments": json.dumps(call.arguments)},
        })
        messages.append({"role": "tool", "tool_call_id": call_id, "content": json.dumps(result)})
    messages.insert(-len(calls), {"role": "assistant", "content": text or "", "tool_calls": tool_calls})
    return ran


def _agent_prompt() -> str:
    return (
        "You are Agent 3 in System Helper. Retest the approved result. "
        "You cannot install, remove, clean files, restart a service, or write the case file. "
        "Do not name a different program or a different repair. "
        "The fact check has already been decided. Explain that result. "
        "Reply with one JSON object only: "
        '{"passed": true, "suitable": true, "summary": "what the retest found", "evidence": ["observation"]}.'
    )


def _user_prompt(case: dict, *, passed: bool, failed: str) -> str:
    name, version, source = _program(case)
    lines = [
        f"Original report: {case.get('report', '')}",
        f"Approved action: {case.get('action', '')}",
        f"Program: {name}",
        f"Version: {version}",
        f"Source: {source}",
        f"The user says the problem is gone: {bool(passed)}",
        f"Failed check: {failed or 'none'}",
    ]
    earlier = handoff_from(case.get("inbox") or [], "agent2")
    if earlier:
        lines.append("Agent 2 handoff:")
        lines.append(json.dumps(earlier))
    return "\n".join(lines)


def _parse_json(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if raw.startswith("```"):
        lines = [line for line in raw.splitlines() if not line.strip().startswith("```")]
        raw = "\n".join(lines).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end < start:
        return {}
    try:
        parsed = json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}

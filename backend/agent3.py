"""Agent 3 retests the original report.

It reads Agent 2's note, then decides whether the symptom passed. It has the
same tools as Agent 2: machine checks, web search, temporary-file cleanup,
service restart, and this case's kernel and scratch files. Cleanup and
service restart run when repairs are enabled. For a kernel change it also
decides whether the new configuration is suitable. The user's report that
the problem remains is final. When the model is not available, the user's
pass or fail answer is kept, and kernel suitability is read from the case
files when those files exist.
"""

from __future__ import annotations

import json
from typing import Any

from activity import console, model_where, note
from agent1 import check_kernel, check_machine, check_software
from agent2 import _tool_definitions, case_dir, is_kernel_case, run_tool
from agent_bus import handoff_from
from ai_client import AIClient, ToolCall


def verify(case: dict, *, passed: bool = True, suitable: bool = True, client: AIClient | None = None) -> dict[str, Any]:
    """Retest one case. The model may use every built-in tool."""
    console(
        "Agent 3",
        f"step start case={case.get('id')} user_passed={passed} caller_suitable={suitable} "
        f"action={case.get('action')!r} model={client is not None}",
    )
    note("Agent 3 · retesting the original problem", "Agent 3 · Retesting")
    note("Agent 3 · comparing the result with the report", "Agent 3 · Retesting")
    file_suitable = kernel_suitable(case)
    console("Agent 3", f"step kernel file suitable={file_suitable}")
    if client is None:
        console("Agent 3", "step no model; keeping the user's pass or fail answer")
        result = _from_report(passed=passed, suitable=suitable, file_suitable=file_suitable)
        console("Agent 3", f"step done passed={result.get('passed')} suitable={result.get('suitable')} evidence={result.get('evidence')!r}")
        note("Agent 3 · retest finished", "Reviewing")
        return result
    try:
        report = str(case.get("report", ""))
        checks = {}
        for name, label, run in (
            ("machine", "disk, memory, load, and network", check_machine),
            ("software", "running programs and crash reports", lambda: check_software(report)),
            ("kernel", "kernel reports", lambda: check_kernel(report)),
        ):
            note(f"Agent 3 · checking {label}", "Agent 3 · Retesting")
            checks[name] = run()
            console("Agent 3", f"step {name} check issues={checks[name].get('issues')} summary={checks[name].get('summary')!r}")
            _preview_check(name, checks[name])
        note("Agent 3 · the model is thinking through the retest", "Agent 3 · Thinking")
        console("Agent 3", f"step calling model {model_where(client)}")
        parsed, tool_results = _ask_model(client, case, passed=passed, suitable=suitable, checks=checks)
        console("Agent 3", f"step model parsed {parsed}")
    except Exception as exc:  # noqa: BLE001
        console("Agent 3", f"step model call failed: {exc}")
        result = _from_report(passed=passed, suitable=suitable, file_suitable=file_suitable)
        result["evidence"] = f"{result['evidence']} The model could not be used ({exc})."
        console("Agent 3", f"step done passed={result.get('passed')} suitable={result.get('suitable')} evidence={result.get('evidence')!r}")
        note("Agent 3 · retest finished", "Reviewing")
        return result
    observations = [str(item) for item in parsed.get("evidence") or []]
    summary = str(parsed.get("summary") or "").strip()
    decided = bool(passed) and bool(parsed.get("passed", passed))
    # Agent 2's own check is part of the retest. A repair that did not land fails.
    own_check = _agent2_checked(case)
    if own_check is False:
        console("Agent 3", "step Agent 2 self-test failed, so this retest fails")
        decided = False
        if "did not" not in summary.lower():
            summary = f"Agent 2's self-test failed. {summary}".strip()
    suitable_result = file_suitable if file_suitable is not None else bool(parsed.get("suitable", suitable))
    console("Agent 3", f"step done passed={decided} suitable={suitable_result} summary={summary!r}")
    note("Agent 3 · retest finished", "Reviewing")
    return {
        "passed": decided,
        "suitable": suitable_result,
        "evidence": summary or _evidence_line(decided, observations),
        "summary": summary,
        "observations": observations,
        "tool_results": tool_results,
        "fallback": False,
    }


def kernel_suitable(case: dict) -> bool | None:
    """Read the case files. None means this retest has no kernel file to judge."""
    if not is_kernel_case(case, case.get("pendingTask")):
        return None
    folder = case_dir(case, "kernel")
    if folder is None:
        return None
    current = folder / "current.conf"
    backup = folder / "backup.conf"
    if not current.exists() or not backup.exists():
        return None
    text = current.read_text(encoding="utf-8")
    previous = backup.read_text(encoding="utf-8")
    if text == previous or "unsuitable" in text.lower():
        return False
    return True


def _from_report(*, passed: bool, suitable: bool, file_suitable: bool | None) -> dict[str, Any]:
    decided = file_suitable if file_suitable is not None else bool(suitable)
    reported = "The user reported that the problem is gone." if passed else "The user reported that the problem remains."
    text = f"{reported} No model was called."
    return {
        "passed": bool(passed),
        "suitable": decided,
        "evidence": text,
        "summary": text,
        "observations": [],
        "fallback": True,
    }


def _preview_check(name: str, check: dict[str, Any]) -> None:
    """One live line for the activity panel. The raw command output stays off it."""
    summary = " ".join(str(check.get("summary") or "").split())
    if not summary:
        issues = [str(item) for item in check.get("issues") or []]
        summary = " ".join(issues) if issues else f"The {name} recheck finished."
    note(f"Agent 3 · {summary}", "Agent 3 · Retesting")


def _agent2_checked(case: dict) -> bool | None:
    """True, false, or None when Agent 2 did not leave a self-test."""
    handoff = handoff_from(case.get("inbox") or [], "agent2")
    test = handoff.get("selfTest")
    if not isinstance(test, dict) or "ok" not in test:
        return None
    return bool(test.get("ok"))


def _ask_model(client: AIClient, case: dict, *, passed: bool, suitable: bool, checks: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _agent_prompt()},
        {"role": "user", "content": _user_prompt(case, passed=passed, suitable=suitable, checks=checks)},
    ]
    tools = _tool_definitions(str(case.get("pendingTask") or "test"), bool(case.get("kernel")))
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
        console("Agent 3", f"step model text-only parse {parsed}")
    return parsed, ran


def _run_tool_round(case: dict, messages: list[dict[str, Any]], text: str, calls: list[ToolCall]) -> list[dict[str, Any]]:
    ran = []
    tool_calls = []
    for index, call in enumerate(calls):
        console("Agent 3", f"step tool {call.name} args={call.arguments}")
        result = run_tool(case, call.name, call.arguments, speaker="Agent 3")
        console("Agent 3", f"step tool {call.name} ok={result.get('ok')} message={result.get('message') or result.get('error')!r}")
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
        "You are Agent 3 in System Helper. Read the earlier logs and Agent 2's handoff first. "
        "You have the same full tool access as Agent 2: "
        "machine checks, web search, temporary-file cleanup, service restart, and this case's files. "
        "Retest the original report. Use web_search when the logs do not show whether the fix is correct. "
        "If the user says the problem remains, or Agent 2's self-test failed, passed must be false. "
        "When the work is wrong, the summary must say what Agent 2 should do on the return. "
        "Judge the original report only. An unrelated crash log must not fail the retest. "
        "For a kernel change, suitable is false when the new configuration should be restored. "
        "Reply with one JSON object only: "
        '{"passed": true, "suitable": true, "summary": "what the retest found", "evidence": ["observation"]}.'
    )


def _user_prompt(case: dict, *, passed: bool, suitable: bool, checks: dict[str, Any]) -> str:
    lines = [
        f"Original report: {case.get('report', '')}",
        f"Action taken: {case.get('action', '')}",
        f"The user says the problem is gone: {bool(passed)}",
        f"Kernel case: {bool(case.get('kernel'))}",
        f"Caller suitability note: {bool(suitable)}",
    ]
    for name, check in checks.items():
        issues = check.get("issues") or []
        if issues:
            lines.append(f"{name} issues still present: " + " ".join(issues))
        else:
            lines.append(f"{name} recheck found nothing to report.")
    earlier = handoff_from(case.get("inbox") or [], "agent2")
    if earlier:
        lines.append("Agent 2 handoff:")
        lines.append(json.dumps(earlier))
    for item in (case.get("history") or [])[-8:]:
        detail = str(item.get("detail") or "").strip()
        if detail:
            lines.append(f"Log {item.get('event', '')}: {detail[:240]}")
    return "\n".join(lines)


def _evidence_line(passed: bool, observations: list[str]) -> str:
    head = "The retest passed." if passed else "The retest failed."
    extra = " ".join(observations).strip()
    return f"{head} {extra}".strip()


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

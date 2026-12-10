"""Agent 2 performs one approved action.

It classifies that action, not the original report. An install uses the
stored name, version, and source. If that version is already installed from
that source, nothing is installed again. If the package manager cannot
select that version, the action is not applied. A write tool runs only when
it is the approved action. A kernel file stays inside this case folder.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from actions import action_kind, perform_approved
from activity import console, model_where, note
from runs import TaskStopped, cancelled, note_change
from agent_bus import handoff_from
from ai_client import AIClient, ToolCall
from proof import clean_old_temp, make_proof, read_stats, repairs_enabled
from tools import (
    MUTATING_TOOLS,
    TOOL_ACTIVITY,
    TOOL_REGISTRY,
    allowed_tool_names,
    case_kernel_dir,
    definitions_for,
    execute_tool,
    is_clean_action,
    machine_label,
    read_kernel_config,
    tool_refusal,
)

KERNEL_WORDS = ("kernel", "kext", "panic")
def not_applied(case: dict) -> str:
    """Say plainly that no repair ran, and name the action that did not run."""
    action = str(case.get("action") or "").strip()
    if action:
        return f'The approved action "{action}" was not applied.'
    return "No repair was applied."


def resolve(case: dict, client: AIClient | None = None) -> dict[str, Any]:
    """Run the queued Agent 2 task, then attach before-and-after proof."""
    task = str(case.get("pendingTask") or "resolve")
    kernel = is_kernel_case(case, task)
    plan, fallback_plan, area = _prepare(case, task, kernel)
    console(
        "Agent 2",
        f"step start case={case.get('id')} task={task} kernel={kernel} area={area} "
        f"action={case.get('action')!r} detail={case.get('actionDetail')!r} model={client is not None}",
    )
    _copy_program_fields(case)
    note("Agent 2 · reviewing Agent 1 and the logs", "Agent 2 · Reviewing")
    note(f"Agent 2 · planning the {area} repair", "Agent 2 · Planning")
    note("Agent 2 · applying the approved repair", "Agent 2 · Applying")
    before = read_stats()
    if kernel:
        folder = case_kernel_dir(case)
        console("Agent 2", f"step read_kernel_config {read_kernel_config('' if folder is None else str(folder))}")
    if client is None:
        console("Agent 2", "step no model; using the fallback")
        result = _fallback(case, task, kernel)
    else:
        try:
            console("Agent 2", f"step calling model {model_where(client)}")
            result = _ask_model(client, case, task, kernel)
            console("Agent 2", f"step model result executed={result.get('executed')} summary={result.get('result')!r} plan={result.get('plan')!r}")
        except TaskStopped:
            raise
        except Exception as exc:  # noqa: BLE001
            console("Agent 2", f"step model call failed: {exc}")
            result = _fallback(case, task, kernel)
            result["result"] = f"{result['result']} The model could not be used ({exc})."
            result["fallback"] = True
    cleanup = None
    performed = None
    prior = list(result.get("tool_results") or [])
    if task == "resolve" and not kernel and repairs_enabled():
        kind = action_kind(str(case.get("action") or ""))
        console("Agent 2", f"step approved kind={kind}")
        if kind in {"install", "uninstall", "repair", "appearance"}:
            console("Agent 2", "step running the approved action")
            performed = perform_approved(case)
        elif is_clean_action(str(case.get("action") or "")):
            console("Agent 2", "step cleaning temporary files because that is the approved action")
            cleanup = clean_old_temp(case)
    if performed is not None:
        # A check the model ran earlier does not make the approved action applied.
        result["tool_results"] = prior + [performed]
        result["executed"] = bool(performed.get("ok"))
        result["result"] = performed["message"]
        result["fallback"] = client is None
        console(
            "Agent 2",
            f"step approved action finished ok={performed.get('ok')} verified={performed.get('verified')} "
            f"message={performed.get('message')!r}",
        )
        if performed.get("ok"):
            note_change(str(performed.get("message") or ""), applied=True)
    elif cleanup is not None:
        result["tool_results"] = prior + [cleanup]
        result["executed"] = int(cleanup.get("removed") or 0) > 0
        if result["executed"]:
            result["result"] = str(cleanup.get("message") or "")
        result["fallback"] = client is None
    elif task == "resolve" and not kernel and not result.get("executed"):
        # A temp cleanup, a service restart, or a Docker prune does not stand in.
        result["executed"] = False
        suffix = "" if repairs_enabled() else " Repairs are disabled in this build."
        result["result"] = not_applied(case) + suffix
    result["proof"] = make_proof(before, read_stats(), cleanup, None)
    if performed:
        result["proof"]["lines"] = list(performed.get("lines") or []) + result["proof"]["lines"]
        result["result"] = performed["message"]
    if not str(result.get("plan") or "").strip():
        result["plan"] = plan
    if not str(result.get("fallbackPlan") or "").strip():
        result["fallbackPlan"] = fallback_plan
    result["area"] = result.get("area") or area
    note("Agent 2 · repair finished; the plan and the self-test go to you for confirmation", "Agent 2 · Reviewing")
    result["selfTest"] = _self_test(result, performed)
    console(
        "Agent 2",
        f"step done executed={result.get('executed')} kernel={result.get('kernel')} "
        f"selfTest={result.get('selfTest')} result={result.get('result')!r}",
    )
    if kernel and result.get("executed"):
        note_change(str(result.get("result") or ""), applied=True)
    if cancelled():
        raise TaskStopped()
    return result


def is_kernel_case(case: dict, task: str | None = None) -> bool:
    """A kernel task is one the case already marked, or one whose action names the kernel.

    The user's report is not enough. A sentence that mentions a panic must not
    turn an install or another software repair into a kernel file change.
    """
    current = task or case.get("pendingTask") or ""
    if current in {"restore", "remove_backup"} or case.get("kernel"):
        return True
    text = " ".join(str(case.get(key, "")) for key in ("action", "actionDetail")).lower()
    return any(word in text for word in KERNEL_WORDS)


def backup_kernel_config(case: dict) -> dict[str, Any]:
    """Copy the case configuration to backup.conf before a change."""
    folder = case_dir(case, "kernel")
    if folder is None:
        return {"ok": False, "tool": "backup_kernel_config", "message": "No case workspace is available, so no file was copied."}
    current = folder / "current.conf"
    backup = folder / "backup.conf"
    if not current.exists():
        current.write_text("previous configuration\n", encoding="utf-8")
    backup.write_text(current.read_text(encoding="utf-8"), encoding="utf-8")
    return {
        "ok": True,
        "tool": "backup_kernel_config",
        "message": "The previous kernel configuration was copied to the case backup.",
        "path": str(backup),
    }


def write_kernel_config(case: dict) -> dict[str, Any]:
    """Write the approved text into current.conf. The backup is made first."""
    folder = case_dir(case, "kernel")
    if folder is None:
        return {"ok": False, "tool": "write_kernel_config", "message": "No case workspace is available, so the configuration was not written."}
    if not (folder / "backup.conf").exists():
        copied = backup_kernel_config(case)
        if not copied.get("ok"):
            return copied
    text = _config_text(case)
    (folder / "current.conf").write_text(text + "\n", encoding="utf-8")
    return {
        "ok": True,
        "tool": "write_kernel_config",
        "message": "The approved kernel configuration was written in the case workspace.",
        "path": str(folder / "current.conf"),
    }


def restore_kernel_config(case: dict) -> dict[str, Any]:
    """Put the backup text back into current.conf."""
    folder = case_dir(case, "kernel")
    if folder is None:
        return {"ok": False, "tool": "restore_kernel_config", "message": "No case workspace is available, so nothing was restored."}
    backup = folder / "backup.conf"
    if not backup.exists():
        return {"ok": False, "tool": "restore_kernel_config", "message": "No kernel backup was found, so the current file was left as it is."}
    (folder / "current.conf").write_text(backup.read_text(encoding="utf-8"), encoding="utf-8")
    return {
        "ok": True,
        "tool": "restore_kernel_config",
        "message": "The previous kernel configuration was restored from the case backup.",
        "path": str(folder / "current.conf"),
    }


def remove_kernel_backup(case: dict) -> dict[str, Any]:
    """Delete only the backup copy. The current configuration stays."""
    folder = case_dir(case, "kernel")
    if folder is None:
        return {"ok": False, "tool": "remove_kernel_backup", "message": "No case workspace is available, so no backup was removed."}
    backup = folder / "backup.conf"
    if backup.exists():
        backup.unlink()
    return {
        "ok": True,
        "tool": "remove_kernel_backup",
        "message": "The kernel backup was removed. The current configuration was kept.",
        "path": str(backup),
    }


def clear_case_scratch(case: dict) -> dict[str, Any]:
    """Delete files in this case's scratch folder and nowhere else."""
    folder = case_dir(case, "repairs")
    if folder is None:
        return {"ok": False, "tool": "clear_case_scratch", "message": "No case workspace is available, so no files were removed."}
    scratch = folder / "scratch"
    scratch.mkdir(exist_ok=True)
    removed = 0
    for child in list(scratch.iterdir()):
        if child.is_symlink():
            child.unlink()
            removed += 1
            continue
        if scratch.resolve() not in child.resolve().parents:
            continue
        if child.is_file():
            child.unlink()
            removed += 1
        elif child.is_dir():
            _remove_tree(child, scratch)
            removed += 1
    return {
        "ok": True,
        "tool": "clear_case_scratch",
        "removed": removed,
        "message": f"Cleared {removed} items from the case scratch folder.",
        "path": str(scratch),
    }


def work_area(case: dict, kernel: bool) -> str:
    """The kind of change Agent 2 is about to make."""
    if kernel:
        return "kernel"
    text = " ".join(str(case.get(key, "")) for key in ("action", "actionDetail")).lower()
    if "uninstall" in text or text.startswith("remove "):
        return "uninstall"
    if "install" in text:
        return "install"
    if any(word in text for word in ("wifi", "wi-fi", "network", "dns", "ethernet", "bluetooth")):
        return "network"
    if any(word in text for word in ("root", "sudo", "administrator", "system file", "driver")):
        return "root"
    if any(word in text for word in ("permission", "account", "password", "user folder")):
        return "user"
    return "software"


def _prepare(case: dict, task: str, kernel: bool) -> tuple[str, str, str]:
    """Plan, fallback, and area. A failed Agent 3 review replaces the plan."""
    area = work_area(case, kernel)
    action = str(case.get("action") or "the approved action").strip() or "the approved action"
    returned = handoff_from(case.get("inbox") or [], "agent3")
    if returned and returned.get("passed") is False:
        reason = str(returned.get("summary") or "Agent 3 found the repair incomplete.").strip()
        plan = f"Agent 3 sent this back: {reason} Repeat the approved action {action}. Do not choose a different fix."
        fallback = f"If {action} still cannot be completed, stop and record the blocker. Do not report it as fixed."
        return plan, fallback, area
    if task == "restore":
        plan = "Restore the case kernel configuration from its backup, then hand the case back for a retest."
    elif task == "remove_backup":
        plan = "The retest passed. Remove only the kernel backup and keep the current configuration."
    else:
        plan = (
            f"Review Agent 1's findings for this {area} issue, including the logs. "
            f"Apply {action}. Then test that the change is present before asking for confirmation."
        )
    fallback = f"If {action} cannot be applied, leave the computer unchanged and say what blocked it."
    return plan, fallback, area


def _self_test(result: dict[str, Any], performed: dict[str, Any] | None) -> dict[str, Any]:
    """Did the repair actually land? A missing application is not a pass."""
    ok = bool(result.get("executed"))
    if performed is not None:
        ok = bool(performed.get("ok"))
        if "verified" in performed:
            ok = ok and bool(performed.get("verified"))
    return {
        "ok": ok,
        "area": str(result.get("area") or ""),
        "detail": str(result.get("result") or "")[:400],
    }


def _fallback(case: dict, task: str, kernel: bool) -> dict[str, Any]:
    console("Agent 2", f"step fallback task={task} kernel={kernel}")
    if task == "restore":
        outcome = restore_kernel_config(case)
        return _pack(kernel=True, executed=bool(outcome.get("ok")), result=outcome["message"], tools=[outcome])
    if task == "remove_backup":
        outcome = remove_kernel_backup(case)
        return _pack(kernel=True, executed=bool(outcome.get("ok")), result=outcome["message"], tools=[outcome])
    if kernel:
        copied = backup_kernel_config(case)
        written = write_kernel_config(case) if copied.get("ok") else copied
        executed = bool(copied.get("ok") and written.get("ok"))
        tools = [copied] if written is copied else [copied, written]
        message = written["message"] if executed else "The kernel configuration was not changed."
        return _pack(kernel=True, executed=executed, result=message, tools=tools)
    return _pack(kernel=False, executed=False, result=not_applied(case), tools=[])


def _ask_model(client: AIClient, case: dict, task: str, kernel: bool) -> dict[str, Any]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _agent_prompt(task, kernel, case)},
        {"role": "user", "content": _user_prompt(case, task, kernel)},
    ]
    tools = _tool_definitions(task, kernel, case)
    ran: list[dict[str, Any]] = []
    parsed: dict[str, Any] = {}
    for round_number in range(1, 4):
        console("Agent 2", f"step model round {round_number}")
        response = client.chat(messages, tools=tools, temperature=0.2, max_tokens=700)
        if response.tool_calls:
            names = ", ".join(call.name for call in response.tool_calls)
            console("Agent 2", f"step model round {round_number} returned tool calls: {names}")
            ran.extend(_run_tool_round(case, messages, response.text, response.tool_calls))
            continue
        parsed = _parse_json(response.text)
        console("Agent 2", f"step model round {round_number} parsed {parsed}")
        break
    else:
        console("Agent 2", "step model kept calling tools; asking once without tools")
        response = client.chat(messages, tools=None, temperature=0.2, max_tokens=700)
        parsed = _parse_json(response.text)
        console("Agent 2", f"step model text-only parse {parsed}")
    executed = any(_did_work(item) for item in ran)
    summary = str(parsed.get("summary") or "").strip()
    if not summary:
        summary = ran[-1]["message"] if executed else not_applied(case)
    packed = _pack(kernel=kernel, executed=executed, result=summary, tools=ran, fallback=False)
    packed["plan"] = str(parsed.get("plan") or "").strip()
    packed["fallbackPlan"] = str(parsed.get("fallbackPlan") or parsed.get("fallback_plan") or "").strip()
    packed["area"] = str(parsed.get("area") or "").strip()
    return packed


def _run_tool_round(
    case: dict,
    messages: list[dict[str, Any]],
    text: str,
    calls: list[ToolCall],
) -> list[dict[str, Any]]:
    ran = []
    tool_calls = []
    for index, call in enumerate(calls):
        console("Agent 2", f"step tool {call.name} args={call.arguments}")
        result = run_tool(case, call.name, call.arguments, speaker="Agent 2")
        console("Agent 2", f"step tool {call.name} ok={result.get('ok')} message={result.get('message') or result.get('error')!r}")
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


def _copy_program_fields(case: dict) -> None:
    """Use the stored name, version, and source. Do not parse a sentence."""
    handoff = handoff_from(case.get("inbox") or [], "agent1")
    if not case.get("programNames") and handoff.get("programNames"):
        case["programNames"] = list(handoff["programNames"])
    if case.get("programName") and case.get("programVersion") and case.get("programSource"):
        return
    for key in ("programName", "programVersion", "programSource"):
        if not str(case.get(key) or "").strip() and handoff.get(key):
            case[key] = handoff[key]


def run_tool(case: dict, name: str, arguments: dict[str, Any] | None = None, speaker: str = "Agent 2") -> dict[str, Any]:
    """Run one tool for Agent 2. A denied tool is refused and does not run."""
    agent = "agent3" if speaker == "Agent 3" else "agent2"
    refusal = tool_refusal(agent, name, case)
    if refusal:
        return {"ok": False, "tool": name, "message": refusal, "refused": True}
    if name == "read_kernel_config":
        folder = case_kernel_dir(case)
        return read_kernel_config("" if folder is None else str(folder))
    workspace = {
        "clear_case_scratch": clear_case_scratch,
        "backup_kernel_config": backup_kernel_config,
        "write_kernel_config": write_kernel_config,
        "restore_kernel_config": restore_kernel_config,
        "remove_kernel_backup": remove_kernel_backup,
    }
    if name in workspace:
        return workspace[name](case)
    if name not in TOOL_REGISTRY:
        return {"ok": False, "tool": name, "message": f"{speaker} does not have a tool named {name}."}
    if name in MUTATING_TOOLS and not repairs_enabled():
        return {"ok": False, "tool": name, "message": "Repairs are disabled, so this tool did not run."}
    result = execute_tool(name, arguments or {}, speaker=speaker)
    if not isinstance(result, dict):
        return {"ok": False, "tool": name, "message": "The tool returned nothing."}
    result.setdefault("tool", name)
    if "message" not in result:
        result["message"] = result.get("error") or TOOL_ACTIVITY.get(name, name)
    return result


WORK_TOOLS = MUTATING_TOOLS | {
    "clear_case_scratch",
    "backup_kernel_config",
    "write_kernel_config",
    "restore_kernel_config",
    "remove_kernel_backup",
}


def _did_work(item: dict[str, Any]) -> bool:
    """True when a tool changed something. A successful check does not count."""
    return bool(item.get("ok")) and item.get("tool") in WORK_TOOLS


def _pack(kernel: bool, executed: bool, result: str, tools: list[dict[str, Any]], fallback: bool = True) -> dict[str, Any]:
    return {
        "recorded": True,
        "executed": executed,
        "kernel": kernel,
        "result": result,
        "tool_results": tools,
        "fallback": fallback,
    }


def _config_text(case: dict) -> str:
    detail = str(case.get("actionDetail") or case.get("action") or "approved configuration")
    return " ".join(detail.split())[:500]


def _root(case: dict) -> Path | None:
    raw = case.get("repairRoot")
    if not raw:
        return None
    return Path(str(raw)).resolve()


def case_dir(case: dict, kind: str) -> Path | None:
    root = _root(case)
    if root is None or kind not in {"kernel", "repairs"}:
        return None
    label = str(case.get("id") or "draft")
    if label.strip() in {"", ".", ".."} or "/" in label or "\\" in label:
        label = "draft"
    path = (root / kind / label).resolve()
    if path != root and root not in path.parents:
        return None
    path.mkdir(parents=True, exist_ok=True)
    return path


def _remove_tree(path: Path, scratch: Path) -> None:
    for child in list(path.iterdir()):
        if child.is_symlink():
            child.unlink()
            continue
        if scratch.resolve() not in child.resolve().parents:
            continue
        if child.is_file():
            child.unlink()
        elif child.is_dir():
            _remove_tree(child, scratch)
    if path.exists():
        path.rmdir()


def _allowed_tools(task: str, kernel: bool, case: dict | None = None) -> set[str]:
    """Tools this approved action may call. The original report does not add any."""
    del task, kernel
    return set(allowed_tool_names("agent2", case))


def _agent_prompt(task: str, kernel: bool, case: dict | None = None) -> str:
    names = ", ".join(sorted(_allowed_tools(task, kernel, case)))
    return (
        "You are Agent 2 in System Helper. Perform only the one approved action. "
        f"The queued task is {task}. Kernel change: {kernel}. "
        f"Tools: {names}. "
        "Read the stored program name, version, and source. Do not choose a different program or version. "
        "Do not clean temporary files or restart a service unless that is the approved action. "
        "A kernel configuration file stays inside this case workspace. "
        "Reply with one JSON object with keys summary, plan, fallbackPlan, and area."
    )


def _user_prompt(case: dict, task: str, kernel: bool) -> str:
    lines = [
        f"Task: {task}",
        f"Kernel change: {kernel}",
        f"Approved action: {case.get('action', '')}",
        f"Action detail: {case.get('actionDetail', '')}",
        f"Report: {case.get('report', '')}",
    ]
    computer = machine_label(detail=True)
    if computer:
        lines.append(f"This computer: {computer}")
    earlier = handoff_from(case.get("inbox") or [], "agent1")
    if earlier:
        lines.append("Agent 1 handoff:")
        lines.append(json.dumps(earlier))
    returned = handoff_from(case.get("inbox") or [], "agent3")
    if returned:
        lines.append("Agent 3 sent the case back:")
        lines.append(json.dumps(returned))
    for item in (case.get("history") or [])[-8:]:
        detail = str(item.get("detail") or "").strip()
        if detail:
            lines.append(f"Log {item.get('event', '')}: {detail[:240]}")
    return "\n".join(lines)


def _tool_definitions(task: str, kernel: bool, case: dict | None = None) -> list[dict[str, Any]]:
    """Agent 2's own list. Agent 3 does not receive it."""
    del task, kernel
    return definitions_for("agent2", case)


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

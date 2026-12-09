"""Agent 1 talks with the user and investigates one computer problem.

It reads the machine, asks the configured model to identify the error, and
can search and open public web pages when the checks are not enough. It does
not apply a repair or ask for an administrator password.
"""

from __future__ import annotations

import json
import os
import platform
import socket
import time
from pathlib import Path
from typing import Any

import windows_repairs
from actions import install_action, uninstall_action
from activity import console, model_where, note
from ai_client import AIClient, ToolCall
from tools import (
    check_disk_space,
    execute_tool,
    list_processes,
    machine_label,
    run_command,
    system_info,
    web_search,
)

AGENT1_TOOLS = {
    "system_info",
    "check_disk_space",
    "check_network",
    "list_processes",
    "web_search",
    "web_browse",
}

ADMINISTRATOR_PROMPTS = {
    "Darwin": (
        "macOS shows an administrator password dialog through the system "
        "authorization prompt. Agent 1 does not open that dialog."
    ),
    "Windows": (
        "Windows shows a User Account Control prompt. Agent 1 does not raise that prompt."
    ),
    "Linux": (
        "Linux asks through sudo or pkexec. Agent 1 does not run either command."
    ),
}


def check_machine() -> dict[str, Any]:
    """Look for machine problems: low disk, memory pressure, high load, or no network."""
    info = system_info()
    disk = check_disk_space()
    network_issue = _network_issue()
    memory = _memory_line()
    issues = []
    disk_issue = _disk_issue(disk)
    if disk_issue:
        issues.append(disk_issue)
    pressure = _memory_pressure_issue()
    if pressure:
        issues.append(pressure)
    load = _load_issue()
    if load:
        issues.append(load)
    if network_issue:
        issues.append(network_issue)
    disk_line = "Disk space could not be read."
    if disk.get("ok"):
        disk_line = f"Disk free {disk['free_gb']} GB ({disk.get('free_percent')}%)."
    summary = _check_summary("machine", issues, f"{platform.system()} {platform.machine()}. {memory} {disk_line}")
    return {
        "ok": bool(info.get("ok")) and bool(disk.get("ok")),
        "kind": "machine",
        "summary": summary,
        "issues": issues,
        "system": info.get("info", {}),
        "disk": disk,
        "changed": False,
    }


def check_software(report: str) -> dict[str, Any]:
    """Look for busy programs and recent application crash reports."""
    processes = list_processes(limit=15).get("processes", [])
    crashes = _recent_reports(software=True)
    issues = _busy_processes(processes)
    issues.extend(_matching_reports(report, crashes, "crash report"))
    # A crash is evidence only when this report is about a crash. The newest
    # dump on the machine is not the subject of an install or a settings question.
    if not issues and crashes and _asks_about_failure(report):
        for item in crashes:
            if _crash_is_noise(item["name"]):
                continue
            issues.append(f"Recent application crash report: {item['name']}.")
            break
    summary = _check_summary(
        "software",
        issues,
        f"{len(processes)} running processes were listed and {len(crashes)} recent crash reports were found.",
    )
    return {
        "ok": True,
        "kind": "software",
        "summary": summary,
        "issues": issues,
        "signals": issues,
        "processes": processes,
        "crashes": [item["name"] for item in crashes],
        "changed": False,
    }


def check_kernel(report: str) -> dict[str, Any]:
    """Look for a kernel panic or a report about the kernel. No file is changed."""
    uname = run_command(["uname", "-srm"], timeout=5)
    name = uname.get("stdout", "") if uname.get("ok") else platform.system()
    panics = _recent_reports(software=False)
    mentioned = any(word in report.lower() for word in ("kernel", "driver", "boot", "panic"))
    # Panic files are evidence for a kernel report. They are not attached to
    # every other request, or the model changes the subject to the panic.
    issues = []
    if mentioned:
        issues = [f"Kernel panic report: {item['name']}." for item in panics[:3]]
        if not issues:
            issues.append("The report mentions a kernel, driver, boot, or panic. No recent panic file was found.")
    summary = _check_summary("kernel", issues, f"Kernel is {name or platform.system()}. No recent panic file was found.")
    return {
        "ok": True,
        "kind": "kernel",
        "relevant": bool(panics or mentioned),
        "summary": summary,
        "issues": issues,
        "uname": name,
        "panics": [item["name"] for item in panics],
        "changed": False,
    }


def _network_issue() -> str | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(4)
    try:
        sock.connect(("1.1.1.1", 443))
    except OSError:
        return "The computer could not open a connection to the public internet."
    finally:
        sock.close()
    return None


def _disk_issue(disk: dict[str, Any]) -> str | None:
    if not disk.get("ok"):
        return "Disk space could not be read."
    free_percent = float(disk.get("free_percent") or 0)
    free_gb = float(disk.get("free_gb") or 0)
    if disk.get("warning") or free_percent < 10 or free_gb < 15:
        return f"Low disk space: {free_gb} GB free ({free_percent}%)."
    return None


def _memory_pressure_issue() -> str | None:
    system = platform.system()
    if system == "Darwin":
        result = run_command(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"], timeout=5, quiet=True)
        # Level 2 is the kernel's ordinary warning while memory is in use.
        # Only the critical level is a problem to show the user.
        if result.get("ok") and result.get("stdout") == "4":
            return "Memory pressure is critical."
    if system == "Linux":
        result = run_command(["sh", "-c", "awk '/MemTotal/ {t=$2} /MemAvailable/ {a=$2} END {if (t>0) print int(a/t*100)}' /proc/meminfo"], timeout=5, quiet=True)
        if result.get("ok") and result.get("stdout", "").isdigit() and int(result["stdout"]) < 10:
            return f"Available memory is only {result['stdout']}%."
    return None


def _load_issue() -> str | None:
    result = run_command(["uptime"], timeout=5)
    text = result.get("stdout", "")
    marker = "load averages:" if "load averages:" in text else "load average:"
    if marker not in text:
        return None
    try:
        first = float(text.split(marker, 1)[1].strip().split()[0].strip(","))
    except (IndexError, ValueError):
        return None
    cpus = os.cpu_count() or 1
    if first > cpus * 2:
        return f"The machine is heavily loaded ({first} on {cpus} processors)."
    return None


def _busy_processes(processes: list[dict[str, Any]]) -> list[str]:
    """Flag a program only when it uses a large share of the whole machine.

    ps reports a single busy core as 100% on macOS and Linux, so one browser
    helper above 80% is ordinary on a multi-core computer. Compare against all
    cores and show the program name only, never its full command line.
    """
    cores = os.cpu_count() or 1
    limit = 80.0 * cores
    issues = []
    for item in processes:
        try:
            cpu = float(str(item.get("cpu", "0")).replace(",", "."))
        except ValueError:
            continue
        if cpu < limit:
            continue
        command = str(item.get("command") or item.get("name") or "").strip()
        # Cut the arguments first, then take the last path part, so spaces in
        # an application path do not mangle the name.
        program = command.split(" --", 1)[0].strip()
        name = Path(program).name if program else "A program"
        issues.append(f"{name[:60]} is using {cpu:.0f}% CPU.")
    return issues[:3]


def _report_dirs() -> list[Path]:
    home = Path.home()
    system = platform.system()
    if system == "Darwin":
        return [home / "Library/Logs/DiagnosticReports", Path("/Library/Logs/DiagnosticReports")]
    if system == "Linux":
        return [Path("/var/crash"), home / ".local/share/crash"]
    local = os.environ.get("LOCALAPPDATA", "")
    if system == "Windows" and local:
        return [Path(local) / "CrashDumps"]
    return []


def _recent_reports(*, software: bool, max_age_days: int = 14, limit: int = 5) -> list[dict[str, str]]:
    suffixes = {".crash", ".ips", ".dmp", ".panic"}
    newest: list[tuple[float, Path]] = []
    cutoff = time.time() - max_age_days * 24 * 60 * 60
    for folder in _report_dirs():
        if not folder.is_dir():
            continue
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for path in entries:
            if not path.is_file() or path.suffix.lower() not in suffixes:
                continue
            try:
                modified = path.stat().st_mtime
            except OSError:
                continue
            if modified < cutoff:
                continue
            kernel_file = any(word in path.name.lower() for word in ("panic", "kernel"))
            if kernel_file == software:
                continue
            newest.append((modified, path))
    newest.sort(reverse=True)
    reports = []
    for _, path in newest[:limit]:
        reports.append({"name": path.name, "snippet": _snippet(path)})
    return reports


def _snippet(path: Path) -> str:
    # Read the start only. A Windows crash dump can be hundreds of megabytes.
    try:
        with path.open("rb") as handle:
            text = handle.read(2000).decode("utf-8", errors="replace")[:500]
    except OSError:
        return ""
    return " ".join(text.split())


def _asks_about_failure(report: str) -> bool:
    text = report.lower()
    return any(word in text for word in ("crash", "crashed", "panic", "freeze", "frozen", "quit", "not opening", "won't open", "wont open"))


def _crash_app_name(filename: str) -> str:
    """The program name at the front of a crash file, without the date stamp."""
    stem = Path(filename).stem
    kept = []
    for part in stem.split("-"):
        if part.isdigit():
            break
        kept.append(part)
    return " ".join(kept) or stem


def _crash_is_noise(filename: str) -> bool:
    """Memory and system traces are not an application the user named."""
    name = _crash_app_name(filename).lower()
    return name.startswith((
        "jetsam",
        "stacks",
        "diagnostic",
        "proactive",
        "retired",
        "excuserfault",
        "hangtracer",
        "diskwrites",
        "cpuresource",
    ))


def _matching_reports(report: str, files: list[dict[str, str]], label: str) -> list[str]:
    """Match the crash file's program name. The dump body is not searched.

    A memory log often names every running program. Searching that body made
    'Install Spotify' look like a Spotify crash.
    """
    words = [word for word in report.lower().split() if len(word) > 3]
    matches = []
    for item in files:
        if _crash_is_noise(item["name"]):
            continue
        app = _crash_app_name(item["name"]).lower()
        if any(word in app or word in item["name"].lower() for word in words):
            matches.append(f"Recent {label} matches the report: {item['name']}.")
    return matches[:3]


def _check_summary(kind: str, issues: list[str], clear: str) -> str:
    if issues:
        return f"{kind.capitalize()} issues: " + " ".join(issues)
    return f"No {kind} issue found. {clear}"


def administrator_requirement(action: str, kernel: bool = False) -> dict[str, Any]:
    """Say whether a later step would need an administrator. Do not elevate."""
    system = platform.system()
    lowered = action.lower()
    required = kernel or any(word in lowered for word in ("kernel", "service", "driver", "system file"))
    return {
        "required": required,
        "platform": system,
        "prompt": ADMINISTRATOR_PROMPTS.get(system, ADMINISTRATOR_PROMPTS["Linux"]),
        "elevated": False,
    }


def administrator_prompts() -> dict[str, str]:
    """Research notes for the administrator prompt on each supported system."""
    return dict(ADMINISTRATOR_PROMPTS)


def decide(findings: dict, choice: str | None = None) -> dict[str, Any]:
    """Recommend approval or rejection, or record the user's choice.

    The choice is stored only. Agent 1 does not run the action.
    """
    recommended = "approve" if findings.get("action") and findings.get("classification") != "unknown" else "reject"
    selected = choice if choice in {"approve", "reject"} else recommended
    if selected == "approve" and not findings.get("action"):
        selected = "reject"
        reason = "Nothing can be approved because Agent 1 did not propose an action."
    elif selected == "approve":
        reason = f"Approve the proposed action: {findings.get('action')}."
    elif findings.get("classification") == "unknown":
        reason = "Reject for now. The report needs more evidence."
    elif not findings.get("action"):
        reason = "Reject a software action. Hardware advice, when present, stays with the user."
    else:
        reason = "Reject the proposed action. The computer stays unchanged."
    return {
        "choice": selected,
        "recommended": recommended,
        "source": "user" if choice in {"approve", "reject"} else "agent1",
        "reason": reason,
        "applied": False,
    }


def investigate(case: dict, client: AIClient | None = None) -> dict[str, Any]:
    """Ask the model to identify the error, searching the web if the checks are not enough."""
    report = str(case.get("report", "")).strip()
    correction = str(case.get("correction", "")).strip()
    logs = relevant_logs(case)
    console("Agent 1", f"step start case={case.get('id')} report={report[:300]!r} correction={correction[:300]!r} earlier_logs={len(logs)}")
    note("Agent 1 · reading your report", "Agent 1 · Investigating")
    if logs:
        note("Agent 1 · reading previous logs and related cases")
        console("Agent 1", f"step earlier logs {logs}")
    note("Agent 1 · checking disk, memory, load, and network")
    machine = check_machine()
    console("Agent 1", f"step machine check issues={machine.get('issues')} summary={machine.get('summary')!r}")
    note("Agent 1 · checking running programs and recent crashes")
    software = check_software(report)
    console("Agent 1", f"step software check issues={software.get('issues')} crashes={software.get('crashes')}")
    note("Agent 1 · checking kernel panic reports")
    kernel = check_kernel(report)
    console("Agent 1", f"step kernel check relevant={kernel.get('relevant')} issues={kernel.get('issues')}")
    checks = {"machine": machine, "software": software, "kernel": kernel}
    model = client if client is not None else _model_client()
    if model is None:
        console("Agent 1", "step no model is configured")
        findings = _unidentified(checks, "No AI model is configured, so the error was not identified. The checks below still ran.")
    else:
        console("Agent 1", f"step calling model {model_where(model)}")
        findings = _ask_model(model, report, correction, checks, logs=logs)
        console(
            "Agent 1",
            f"step model findings classification={findings.get('classification')!r} action={findings.get('action')!r} "
            f"advice={findings.get('advice')!r} summary={findings.get('summary')!r}",
        )
    before_action = findings.get("action")
    _use_built_in_repair(findings, report, correction)
    if findings.get("action") != before_action:
        console("Agent 1", f"step windows repair replaced action {before_action!r} with {findings.get('action')!r}")
    before_align = (findings.get("action"), findings.get("classification"), findings.get("summary"))
    _align_action_with_request(findings, report, correction)
    if (findings.get("action"), findings.get("classification"), findings.get("summary")) != before_align:
        console(
            "Agent 1",
            f"step aligned to the user's words action={findings.get('action')!r} "
            f"classification={findings.get('classification')!r} summary={findings.get('summary')!r}",
        )
    _attach_logs(findings, logs)
    findings["checks"] = checks
    findings["decision"] = decide(findings)
    findings["administrator"] = administrator_requirement(findings.get("action", ""), kernel["relevant"])
    console(
        "Agent 1",
        f"step done classification={findings.get('classification')!r} action={findings.get('action')!r} "
        f"actionDetail={findings.get('actionDetail')!r} advice={findings.get('advice')!r} "
        f"decision={findings.get('decision')}",
    )
    note("Agent 1 · findings are ready for your review", "Reviewing")
    return findings


def _use_built_in_repair(findings: dict[str, Any], report: str, correction: str) -> None:
    """On Windows, propose a repair Agent 2 can run instead of steps for the user.

    The model's own action is read first. When it proposed none, the user's
    words are read. The action then carries the repair's exact name and the
    description of what will run, so that is what the user approves.
    """
    if not windows_repairs.is_windows():
        return
    proposed = str(findings.get("action") or "").strip()
    repair = windows_repairs.find(proposed or f"{report} {correction}")
    if repair is None:
        return
    findings["action"] = repair.title
    findings["actionDetail"] = repair.detail
    if findings.get("classification") in {"hardware", "mixed"}:
        # The advice is a hardware step, so it stays for the user after the repair.
        findings["classification"] = "mixed"
    else:
        findings["classification"] = "software"
        findings["advice"] = ""


def _requested_software_action(report: str, correction: str) -> str | None:
    """The install or uninstall the user actually asked for, if they named one."""
    for source in (correction, report):
        text = str(source or "").strip()
        if not text:
            continue
        if uninstall_action(text):
            return uninstall_action(text)
        if install_action(text):
            return install_action(text)
    return None


def _align_action_with_request(findings: dict[str, Any], report: str, correction: str) -> None:
    """Keep the action on the program the user named.

    A crash log was making 'Install Spotify' come back with no action, and a
    Bluetooth question come back as 'Uninstall pwsh'. The user's own words win.
    """
    requested = _requested_software_action(report, correction)
    if requested:
        target = requested.split(" ", 1)[1]
        verb = "install" if requested.startswith("Install ") else "remove"
        findings["action"] = requested
        findings["actionDetail"] = (
            f"This will install {target} on this computer."
            if verb == "install"
            else f"This will remove {target} from this computer."
        )
        findings["classification"] = "software"
        findings["advice"] = ""
        findings["summary"] = f"I can {verb} {target} on this computer."
        findings["identified"] = True
        return
    action = str(findings.get("action") or "").lower()
    model_named_program = action.startswith("uninstall ") or action.startswith("install ")
    user_named_program = uninstall_action(f"{report} {correction}") or install_action(f"{report} {correction}")
    if model_named_program and not user_named_program:
        # The model named a program the user did not ask to install or remove.
        findings["action"] = ""
        findings["actionDetail"] = ""


def relevant_logs(case: dict) -> list[str]:
    """Lines from this case and earlier cases that actually describe the problem."""
    lines = []
    for item in case.get("history") or []:
        event = str(item.get("event") or "")
        if event in {"Case opened", "Job queued"}:
            continue
        detail = " ".join(str(item.get("detail") or "").split())
        if detail:
            lines.append(f"{event}: {detail[:240]}")
    for item in case.get("related") or []:
        text = " ".join(str(item.get("summary") or item.get("outcome") or "").split())
        if text:
            lines.append(f"Earlier case {item.get('id')}: {text[:240]}")
    return lines[:12]


def _attach_logs(findings: dict[str, Any], logs: list[str]) -> None:
    findings["logs"] = list(logs)
    findings["logsUsed"] = bool(logs)
    if not logs:
        return
    summary = str(findings.get("summary") or "").strip()
    note_text = logs[0]
    if note_text in summary:
        return
    if summary:
        findings["summary"] = f"{summary} Previous logs: {note_text}"
    else:
        findings["summary"] = f"Previous logs describe this problem. {note_text}"


def _model_client() -> AIClient | None:
    try:
        candidate = AIClient()
    except Exception:
        return None
    return candidate if candidate.is_configured() else None


def _ask_model(
    client: AIClient,
    report: str,
    correction: str,
    checks: dict[str, Any],
    logs: list[str] | None = None,
) -> dict[str, Any]:
    found_logs = list(logs or [])
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _agent_prompt()},
        {"role": "user", "content": _user_prompt(report, correction, checks, found_logs)},
    ]
    tools = _tool_definitions()
    parsed: dict[str, Any] = {}
    searched = False
    answered = False
    try:
        for round_number in range(1, 4):
            note("Agent 1 · asking the model to identify the error", "Agent 1 · Thinking")
            console("Agent 1", f"step model round {round_number}")
            response = client.chat(messages, tools=tools, temperature=0.2, max_tokens=900)
            if response.tool_calls:
                names = ", ".join(call.name for call in response.tool_calls)
                console("Agent 1", f"step model round {round_number} returned tool calls: {names}")
                note("Agent 1 · planning the next check", "Agent 1 · Planning")
                searched = searched or _run_tool_round(messages, response.text, response.tool_calls)
                continue
            parsed = _parse_model_text(response.text)
            console(
                "Agent 1",
                f"step model round {round_number} parsed classification={parsed.get('classification')!r} "
                f"action={parsed.get('action')!r} identified={parsed.get('identified')} summary={parsed.get('summary')!r}",
            )
            answered = True
            break
        if not answered:
            console("Agent 1", "step model kept calling tools; asking once without tools")
            response = client.chat(messages, tools=None, temperature=0.2, max_tokens=900)
            parsed = _parse_model_text(response.text)
            console("Agent 1", f"step model text-only parse summary={parsed.get('summary')!r} action={parsed.get('action')!r}")
        if not parsed.get("identified") and not searched and not found_logs:
            console("Agent 1", "step error still unidentified; searching the web and asking the model again")
            result = web_search(correction or report or "computer problem diagnosis")
            searched = True
            messages.append({
                "role": "user",
                "content": "The error is still not identified. Use these public search results and answer again.\n"
                + json.dumps(result),
            })
            response = client.chat(messages, tools=None, temperature=0.2, max_tokens=900)
            parsed = _parse_model_text(response.text)
            console("Agent 1", f"step after web search summary={parsed.get('summary')!r} action={parsed.get('action')!r}")
        if not parsed.get("summary"):
            # The model often chats instead of answering. Ask one last time for
            # the JSON object only, so the window gets a usable answer.
            messages.append({
                "role": "user",
                "content": "Reply now with one JSON object only, no other text. "
                "Use exactly these keys: classification, summary, evidence, "
                "action, actionDetail, advice, identified.",
            })
            note("Agent 1 · asking for a final answer", "Agent 1 · Thinking")
            console("Agent 1", "step asking the model for one JSON object")
            response = client.chat(messages, tools=None, temperature=0.2, max_tokens=800)
            parsed = _parse_model_text(response.text)
            console("Agent 1", f"step final JSON parse summary={parsed.get('summary')!r} action={parsed.get('action')!r}")
    except Exception as exc:  # noqa: BLE001
        console("Agent 1", f"step model call failed: {exc}")
        host = ""
        try:
            host = client.config.base_url
        except AttributeError:
            pass
        where = f" at {host}" if host else ""
        return _unidentified(
            checks,
            f"I could not reach the AI assistant{where}. The checks below still ran. {exc}",
        )
    return _findings_from_model(parsed, checks, searched)


def _run_tool_round(messages: list[dict[str, Any]], text: str, calls: list[ToolCall]) -> bool:
    searched = False
    tool_calls = []
    for index, call in enumerate(calls):
        console("Agent 1", f"step tool {call.name} args={call.arguments}")
        if call.name not in AGENT1_TOOLS:
            result = {"ok": False, "error": "Agent 1 can only inspect the computer or search the public web"}
        else:
            result = execute_tool(call.name, call.arguments)
        console("Agent 1", f"step tool {call.name} result ok={result.get('ok')} error={result.get('error')!r}")
        if call.name in {"web_search", "web_browse"}:
            searched = True
        call_id = call.call_id or f"call_{index}"
        tool_calls.append({
            "id": call_id,
            "type": "function",
            "function": {"name": call.name, "arguments": json.dumps(call.arguments)},
        })
        messages.append({"role": "tool", "tool_call_id": call_id, "content": json.dumps(result)})
    messages.insert(-len(calls), {"role": "assistant", "content": text or "", "tool_calls": tool_calls})
    return searched


def _agent_prompt() -> str:
    built_in = ""
    if windows_repairs.is_windows():
        names = ", ".join(f"'{title}'" for title in windows_repairs.titles())
        built_in = (
            f"This computer can carry out these repairs itself: {names}. "
            "When one of them fits the problem, set action to exactly that name "
            "and do not list manual steps for it. "
        )
    return (
        "You are Agent 1 in System Helper. Talk to the user about a problem on their computer. "
        "The machine, software, and kernel checks run first. Mention a check only when it found an issue. "
        "Read previous logs and related cases before anything else. "
        "If those logs and the checks do not identify the error, call "
        "web_search and, when a result is useful, web_browse. Do not change the computer. "
        "The report names this computer's model and operating system version, and web_search adds "
        "them to every query. Recommend only a fix, driver, or program version that supports them. "
        "When the user wants a program removed, set action to 'Uninstall <name>'. "
        "When they want a program added, set action to 'Install <name>'. "
        "If they asked to install or uninstall a named program, that is the whole task: "
        "set that action, leave advice empty, and do not change the subject to a crash. "
        "Mention a crash only when the crash file's program name appears in the user's report. "
        f"{built_in}"
        "action is the change this computer will perform after approval. "
        "Put manual steps in advice only when this account cannot make the change. "
        "Reply with one JSON object only, using these keys: "
        "classification (software, hardware, mixed, or unknown), "
        "summary (a direct message to the user), evidence (list of strings), "
        "action (one proposed fix, or an empty string), actionDetail, advice, "
        "identified (true only when you can name the error)."
    )


def _user_prompt(report: str, correction: str, checks: dict[str, Any], logs: list[str] | None = None) -> str:
    lines = [f"User report: {report or 'The user has not described the problem yet.'}"]
    if correction:
        lines.append(f"The user added: {correction}")
    if logs:
        lines.append("Previous logs and related cases:")
        lines.extend(f"- {item}" for item in logs)
    else:
        lines.append("Previous logs: none relevant, so the public web may be used if the checks are not enough.")
    computer = machine_label(detail=True)
    if computer:
        lines.append(f"This computer: {computer}")
    for name, check in checks.items():
        issues = check.get("issues") or []
        if issues:
            lines.append(f"{name} issues found: " + " ".join(issues))
        else:
            lines.append(f"{name} check: {check.get('summary', '')}")
    return "\n".join(lines)


def _tool_definitions() -> list[dict[str, Any]]:
    return [
        _tool("system_info", "Read the operating system, memory, and disk", {}),
        _tool("check_disk_space", "Read free disk space", {}),
        _tool("check_network", "Check whether a public host answers", {"host": "Host to test, default 8.8.8.8"}),
        _tool("list_processes", "List running processes", {"limit": "Maximum number of processes"}),
        _tool("web_search", "Search the public web when the error is still unknown", {"query": "Search words"}),
        _tool("web_browse", "Read one public web page", {"url": "http or https page"}),
    ]


def _tool(name: str, description: str, properties: dict[str, str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {key: {"type": "string", "description": text} for key, text in properties.items()},
                "required": [],
            },
        },
    }


def _parse_model_text(text: str) -> dict[str, Any]:
    raw = text.strip()
    if raw.startswith("```"):
        raw = "\n".join(line for line in raw.splitlines() if not line.strip().startswith("```")).strip()
    data: dict[str, Any] = {}
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(raw[start:end + 1])
            if isinstance(parsed, dict):
                data = parsed
        except json.JSONDecodeError:
            data = {}
    classification = str(data.get("classification", "unknown")).lower()
    if classification not in {"software", "hardware", "mixed", "unknown"}:
        classification = "unknown"
    identified = data.get("identified")
    if not isinstance(identified, bool):
        identified = classification != "unknown" and bool(data.get("summary"))
    # Never present the model's scratch reasoning as an answer. If no JSON
    # object came back, leave the summary empty so the window asks for details.
    summary = str(data.get("summary") or "").strip()
    evidence = [str(item) for item in data.get("evidence", []) if str(item).strip()] if isinstance(data.get("evidence"), list) else []
    return {
        "classification": classification,
        "summary": summary,
        "evidence": evidence,
        "action": str(data.get("action") or ""),
        "actionDetail": str(data.get("actionDetail") or data.get("action_detail") or ""),
        "advice": str(data.get("advice") or ""),
        "identified": identified,
    }


def _findings_from_model(parsed: dict[str, Any], checks: dict[str, Any], searched: bool) -> dict[str, Any]:
    evidence = _visible_evidence(checks, parsed.get("evidence") or [])
    if searched:
        computer = machine_label()
        target = f" for {computer}" if computer else ""
        evidence.append(f"Public web search was used{target} because the system checks did not identify the error.")
    return {
        "classification": parsed["classification"],
        "summary": parsed["summary"],
        "evidence": [item for item in evidence if item],
        "action": parsed["action"],
        "actionDetail": parsed["actionDetail"],
        "advice": parsed["advice"],
        "identified": bool(parsed["identified"]),
        "searched": searched,
    }


def _visible_evidence(checks: dict[str, Any], extra: list[str]) -> list[str]:
    """Show issues only. A healthy disk, memory, or kernel reading stays out of the chat."""
    evidence: list[str] = []
    seen: set[str] = set()
    for check in checks.values():
        for item in check.get("issues") or []:
            text = " ".join(str(item).split())
            if text and text not in seen:
                seen.add(text)
                evidence.append(text[:240])
    for item in extra:
        text = " ".join(str(item).split())
        if not text or text in seen:
            continue
        if _is_clear_note(text):
            continue
        seen.add(text)
        evidence.append(text[:240])
    return evidence


def _is_clear_note(text: str) -> bool:
    """True for a line that only says a check was healthy."""
    low = text.lower()
    return any(
        phrase in low
        for phrase in (
            "no machine issue",
            "no software issue",
            "no kernel issue",
            "no recent crash",
            "nothing to report",
            "found no issue",
            "found no problem",
        )
    )


def _unidentified(checks: dict[str, Any], summary: str) -> dict[str, Any]:
    return {
        "classification": "unknown",
        "summary": summary,
        "evidence": _visible_evidence(checks, []),
        "action": "",
        "actionDetail": "",
        "advice": "",
        "identified": False,
        "searched": False,
    }


def _memory_line() -> str:
    if platform.system() == "Darwin":
        result = run_command(["sysctl", "-n", "hw.memsize"], timeout=5, quiet=True)
        if result.get("ok") and result.get("stdout", "").isdigit():
            gigabytes = int(result["stdout"]) / (1024 ** 3)
            return f"Memory {gigabytes:.0f} GB."
    if platform.system() == "Linux":
        result = run_command(["sh", "-c", "awk '/MemTotal/ {print $2}' /proc/meminfo"], timeout=5, quiet=True)
        if result.get("ok") and result.get("stdout", "").isdigit():
            gigabytes = int(result["stdout"]) / (1024 ** 2)
            return f"Memory {gigabytes:.0f} GB."
    return "Memory was not read on this system."

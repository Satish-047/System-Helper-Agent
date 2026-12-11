"""Agent 1 talks with the user and investigates one computer problem.

It classifies the report first, then checks only what that class needs.
An install or uninstall names the program, version, and source and then
stops. A fault is explained by the model. Agent 1 does not install, remove,
or ask for an administrator password.
"""

from __future__ import annotations

import json
import os
import platform
import re
import socket
import time
from pathlib import Path
from typing import Any

import windows_repairs
from actions import (
    BLOCKED_NAMES,
    VENDOR_NAMES,
    _kind,
    install_action,
    local_cask_matches,
    matching_products,
    uninstall_action,
    vendor_support_roots,
)
from activity import console, model_where, note
from runs import TaskStopped
from ai_client import AIClient, ToolCall
from tools import (
    READ_TOOLS,
    case_kernel_dir,
    check_disk_space,
    definitions_for,
    execute_tool,
    list_processes,
    machine_label,
    program_status,
    read_kernel_config,
    run_command,
    system_info,
    tool_refusal,
    web_search,
)

AGENT1_TOOLS = set(READ_TOOLS)

_FAULT_WORDS = (
    "crash",
    "error",
    "fail",
    "broken",
    "slow",
    "freeze",
    "frozen",
    "panic",
    "stopped",
    "won't",
    "wont",
    "will not",
    "cannot",
    "can't",
    "cant",
    "problem",
    "issue",
    "bug",
    "quit",
    "not working",
    "not opening",
    "drops",
    "missing",
    "overheating",
    "corrupt",
    "stuck",
    "hang",
    "hung",
    "unable",
    "not supported",
    "disconnect",
)

# These reports are a fault even though they do not contain a fault word.
# "describe bluetooth configure" is not one of them.
_CONFIGURATION_TASKS = (
    "wifi configuration",
    "wi-fi configuration",
    "bluetooth configuration",
)

_GENERIC_NAMES = {
    "a",
    "an",
    "app",
    "application",
    "computer",
    "it",
    "machine",
    "my",
    "program",
    "system",
    "the",
    "this",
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
        "Linux shows the polkit dialog. Agent 1 does not open that dialog."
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
    """Classify the report, then check only what that class needs."""
    report = str(case.get("report", "")).strip()
    correction = str(case.get("correction", "")).strip()
    route, subject, text = _route_with_correction(report, correction)
    logs = relevant_logs(case)
    console(
        "Agent 1",
        f"step start case={case.get('id')} route={route} subject={subject!r} "
        f"report={report[:300]!r} correction={correction[:300]!r} earlier_logs={len(logs)}",
    )
    note("Agent 1 · reading your report", "Agent 1 · Investigating")
    if logs:
        console("Agent 1", f"step earlier logs count={len(logs)}")
    if route == "install" and subject and not _blocked_name(subject):
        findings = _install_proposal(subject)
    elif route == "uninstall":
        findings = (
            _ask_for_program()
            if not subject or _blocked_name(subject)
            else _uninstall_proposal(subject, logs, text, case.get("appRoots"), case.get("supportRoots"))
        )
    elif route == "fault" or _logs_are_major(logs):
        findings = _fault_finding(case, report, correction, logs, client)
    else:
        findings = _ask_for_detail()
    _attach_logs(findings, logs)
    findings["summary"] = _this_case_only(findings.get("summary"))
    findings["decision"] = decide(findings)
    kernel = (findings.get("checks") or {}).get("kernel") or {}
    findings["administrator"] = administrator_requirement(findings.get("action", ""), bool(kernel.get("relevant")))
    console(
        "Agent 1",
        f"step done classification={findings.get('classification')!r} action={findings.get('action')!r} "
        f"actionDetail={findings.get('actionDetail')!r} advice={findings.get('advice')!r} "
        f"program={findings.get('programName')!r} version={findings.get('programVersion')!r} "
        f"source={findings.get('programSource')!r} decision={findings.get('decision')}",
    )
    note("Agent 1 · findings are ready for your review", "Reviewing")
    return findings


def _route_with_correction(report: str, correction: str) -> tuple[str, str, str]:
    """Keep an install or uninstall when the user only adds a follow-up.

    "It is already installed" and "check again" do not replace the original
    request. A new install or uninstall sentence does.
    """
    report_route, report_subject = _route(report)
    if not correction:
        return report_route, report_subject, report
    correction_route, correction_subject = _route(correction)
    if correction_route in {"install", "uninstall"} and correction_subject:
        return correction_route, correction_subject, correction
    if report_route in {"install", "uninstall"}:
        clearer = _clearer_subject(report_subject, correction)
        if clearer:
            return report_route, clearer, report
        return report_route, report_subject, report
    if correction_route != "unclear":
        return correction_route, correction_subject, correction
    return report_route, report_subject, report


def _clearer_subject(subject: str, correction: str) -> str:
    """A short follow-up name replaces the search name. A sentence does not.

    "Microsoft powerpoint" refines "powerpoint". "check again" and a long
    note such as "it is already installed" stay on the original name.
    """
    words = correction.split()
    if not subject or not 1 <= len(words) <= 4:
        return ""
    fillers = {
        "check", "again", "please", "it", "is", "the", "a", "an", "already",
        "installed", "system", "in", "on", "my", "this",
    }
    if any(word.casefold() in fillers for word in words):
        return ""
    if not all(word.replace("-", "").isalnum() for word in words):
        return ""
    subject_words = set(subject.casefold().split())
    correction_words = {word.casefold() for word in words}
    if subject.casefold() in correction.casefold() or subject_words & correction_words:
        return " ".join(words)
    return ""


def _route(text: str) -> tuple[str, str]:
    """install, uninstall, fault, or unclear, plus the program name when there is one."""
    installed = install_action(text)
    if installed:
        return "install", installed.split(" ", 1)[1]
    if _kind(text) == "uninstall":
        removed = uninstall_action(text)
        if removed:
            return "uninstall", removed.split(" ", 1)[1]
        return "uninstall", ""
    lowered = text.lower()
    if "uninstall" in lowered or "remove the program" in lowered or "remove the app" in lowered:
        return "uninstall", ""
    if _looks_like_fault(text):
        return "fault", ""
    return "unclear", ""


def _looks_like_fault(text: str) -> bool:
    lowered = " ".join(text.lower().split())
    if any(word in lowered for word in _FAULT_WORDS):
        return True
    return any(phrase in lowered for phrase in _CONFIGURATION_TASKS)


def _logs_are_major(logs: list[str]) -> bool:
    blob = " ".join(logs).lower()
    return any(
        phrase in blob
        for phrase in (
            "disk was full",
            "disk is full",
            "low disk",
            "kernel panic",
            "panic",
            "memory pressure",
            "data loss",
            "data at risk",
            "crash",
            "critical",
        )
    )


def _blocked_name(name: str) -> bool:
    return name.strip().lower() in BLOCKED_NAMES or len(name.strip()) < 2


def _blank(**fields: Any) -> dict[str, Any]:
    findings: dict[str, Any] = {
        "classification": "unknown",
        "summary": "",
        "evidence": [],
        "action": "",
        "actionDetail": "",
        "advice": "",
        "programName": "",
        "programVersion": "",
        "programSource": "",
        "programNames": [],
        "identified": False,
        "searched": False,
        "checks": {},
    }
    findings.update(fields)
    return findings


def _install_proposal(name: str) -> dict[str, Any]:
    """Name the version and source. Agent 1 does not install."""
    note(f"Agent 1 · checking {name}", "Agent 1 · Investigating")
    status = program_status(name)
    console("Agent 1", f"step program_status {status}")
    version = str(status.get("availableVersion") or status.get("version") or "").strip()
    source = str(status.get("availableSource") or status.get("source") or "").strip()
    if version and source:
        summary = f"I can install {name} {version} from {source}."
        detail = f"This will install {name} {version} from {source}."
    else:
        summary = f"I cannot find a version of {name} or a source that can supply it on this computer."
        detail = summary
        version = ""
        source = ""
    return _blank(
        classification="software",
        summary=summary,
        action=f"Install {name}",
        actionDetail=detail,
        advice="",
        programName=name,
        programVersion=version,
        programSource=source,
        identified=bool(version and source),
    )


def _uninstall_proposal(
    name: str,
    logs: list[str],
    report: str = "",
    roots: list | None = None,
    support_roots: list | None = None,
) -> dict[str, Any]:
    """Search the installed programs in code, then ask. Agent 1 does not remove them.

    A vendor, the word "all", or more than one match is a search. A model
    timeout cannot skip the search, because the model is not asked. The
    vendor support folder is part of the search.
    """
    note(f"Agent 1 · checking installed apps matching {name}", "Agent 1 · Investigating")
    visible = matching_products(name, roots)
    if support_roots is not None:
        folders = support_roots
    elif roots is None:
        folders = vendor_support_roots(name)
    else:
        folders = []
    support = matching_products(name, folders) if folders else []
    visible_keys = {item.casefold() for item in visible}
    support_only = [item for item in support if item.casefold() not in visible_keys]
    products = sorted(set(visible + support), key=str.casefold)
    console("Agent 1", f"step matching products {products}")
    asks_all = bool(re.search(r"\ball\b", report or "", re.IGNORECASE))
    vendor = name.casefold() in VENDOR_NAMES
    if support_only:
        return _suggest_removal(name, products, includes_support=True)
    if len(products) > 1 or ((vendor or asks_all) and len(products) != 1):
        return _suggest_removal(name, products)
    if len(products) == 1:
        return _one_removal(products[0], logs, roots)
    status = program_status(name, roots=roots)
    console("Agent 1", f"step program_status {status}")
    if status.get("installed") and name.casefold() not in VENDOR_NAMES:
        return _one_removal(name, logs, roots, status)
    # A test passes app roots so it never reads this computer's Caskroom.
    casks = [] if roots is not None else local_cask_matches(name)
    console("Agent 1", f"step matching casks {[item.get('token') for item in casks]}")
    if casks:
        if len(casks) == 1 and name.casefold() not in VENDOR_NAMES and not asks_all:
            return _cask_removal(casks[0])
        return _cask_choices(casks)
    summary = f"No installed app matching {name} was found."
    return _blank(classification="software", summary=summary, programName="", programNames=[], identified=False)


def _cask_removal(record: dict[str, str]) -> dict[str, Any]:
    """Offer the downloaded Homebrew package. The application is still absent."""
    name = record.get("name") or record.get("token") or ""
    version = str(record.get("version") or "").strip()
    named = f"{name} {version}".strip()
    summary = (
        f"Homebrew has {named} downloaded, and the application is not installed. "
        "I can remove that Homebrew package."
    )
    return _blank(
        classification="software",
        summary=summary,
        action=f"Uninstall {name}",
        actionDetail=f"This will remove the Homebrew package {record.get('token') or name} from this computer.",
        advice="",
        programName=name,
        programVersion=version,
        programSource=str(record.get("source") or "Homebrew"),
        programNames=[name],
        identified=True,
    )


def _cask_choices(records: list[dict[str, str]]) -> dict[str, Any]:
    names = [str(item.get("name") or item.get("token") or "") for item in records if item.get("name") or item.get("token")]
    listed = _join_names(names)
    summary = (
        f"I found these Homebrew packages: {listed}. The applications are not installed. "
        "Should I remove these?"
    )
    return _blank(
        classification="software",
        summary=summary,
        action=f"Remove {listed}",
        actionDetail=summary,
        advice="",
        programName="",
        programNames=names,
        identified=True,
    )


def _suggest_removal(name: str, products: list[str], includes_support: bool = False) -> dict[str, Any]:
    """Name the real programs and wait. The vendor word is not the action."""
    if not products:
        summary = f"No installed app matching {name} was found."
        return _blank(classification="software", summary=summary, programName="", programNames=[], identified=False)
    if len(products) == 1 and not includes_support:
        return _one_removal(products[0], [])
    listed = _join_names(products)
    if includes_support:
        summary = (
            f"I found these apps: {listed}. Some of them do not appear in Choose Application "
            "because they are installed in the vendor support folder. Should I remove these?"
        )
    else:
        summary = f"I found these apps: {listed}. Should I remove these?"
    return _blank(
        classification="software",
        summary=summary,
        action=f"Remove {listed}",
        actionDetail=summary,
        advice="",
        programName="",
        programNames=list(products),
        identified=True,
    )


def _one_removal(name: str, logs: list[str], roots: list | None = None, status: dict | None = None) -> dict[str, Any]:
    """Name that one app and wait. Nothing is removed yet."""
    found = status if status is not None else program_status(name, roots=roots)
    version = str(found.get("version") or "").strip()
    source = str(found.get("source") or "").strip()
    impact = _removal_impact(name, logs)
    summary = f"I can remove {name}{f' {version}' if version else ''}."
    if impact:
        summary = f"{impact} {summary}"
    detail = f"This will remove {name}{f' {version}' if version else ''} from this computer."
    return _blank(
        classification="software",
        summary=summary,
        action=f"Uninstall {name}",
        actionDetail=detail,
        advice="",
        programName=name,
        programVersion=version,
        programSource=source,
        programNames=[name],
        identified=True,
    )


def _join_names(names: list[str]) -> str:
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} and {names[1]}"
    return ", ".join(names[:-1]) + ", and " + names[-1]


def _removal_impact(name: str, logs: list[str]) -> str:
    """A warning from this case. Another case's text stays out of the reply."""
    own = [item for item in logs if not _other_case(item)]
    related = [item for item in own if name.lower() in item.lower()]
    blob = " ".join(related or own).lower()
    if any(word in blob for word in ("depend", "required", "data", "major")):
        return f"Removing {name} may have a major impact."
    return ""


def _ask_for_program() -> dict[str, Any]:
    return _blank(
        classification="unknown",
        summary="Tell me the program name to remove. A name such as system or library is too broad, so nothing will be removed.",
        identified=False,
    )


def _ask_for_detail() -> dict[str, Any]:
    return _blank(
        classification="unknown",
        summary="Tell me more about the problem. I need a program name or what is going wrong before I can investigate.",
        identified=False,
    )


def _fault_subject(text: str) -> str:
    match = re.search(
        r"^(.+?) (?:will not|won't|wont|cannot|can't|is not|isn't|does not|doesn't|crashed|crashes|is broken|stopped working)",
        text.strip(),
        re.IGNORECASE,
    )
    if not match:
        return ""
    words = [word for word in match.group(1).split() if word.lower() not in _GENERIC_NAMES]
    if not words:
        return ""
    return " ".join(words)[:80]


def _needs_kernel(text: str) -> bool:
    lowered = text.lower()
    return any(word in lowered for word in ("kernel", "driver", "boot", "panic"))


def _needs_software(text: str) -> bool:
    return _asks_about_failure(text) or bool(_fault_subject(text))


def _program_names_fault(text: str, status: dict[str, Any]) -> bool:
    lowered = text.lower()
    wants_it = any(word in lowered for word in ("not installed", "missing", "won't open", "wont open", "will not open", "not opening"))
    return bool(wants_it and not status.get("installed"))


def _checks_name_fault(checks: dict[str, Any]) -> bool:
    for check in checks.values():
        if isinstance(check, dict) and check.get("issues"):
            return True
    return False


def _fault_finding(
    case: dict,
    report: str,
    correction: str,
    logs: list[str],
    client: AIClient | None,
) -> dict[str, Any]:
    """Check the named thing first. Deeper checks run only when the fault is still unnamed."""
    text = correction or report
    subject = _fault_subject(text)
    checks: dict[str, Any] = {}
    named = False
    if subject:
        note(f"Agent 1 · checking {subject}", "Agent 1 · Investigating")
        status = program_status(subject)
        console("Agent 1", f"step program_status {status}")
        issues = []
        if _program_names_fault(text, status):
            issues.append(f"{subject} is not installed.")
            named = True
        checks["program"] = {
            "ok": bool(status.get("ok")),
            "issues": issues,
            "summary": f"{subject} is {'installed' if status.get('installed') else 'not installed'}.",
        }
    if not named and _logs_are_major(logs):
        named = True
        console("Agent 1", "step logs already name the fault")
    if not named:
        note("Agent 1 · checking disk, memory, load, and network")
        checks["machine"] = check_machine()
        console("Agent 1", f"step machine check issues={checks['machine'].get('issues')}")
        if _needs_software(text):
            note("Agent 1 · checking running programs and recent crashes")
            checks["software"] = check_software(text)
            console("Agent 1", f"step software check issues={checks['software'].get('issues')}")
        if _needs_kernel(text):
            note("Agent 1 · checking kernel panic reports")
            checks["kernel"] = check_kernel(text)
            console("Agent 1", f"step kernel check issues={checks['kernel'].get('issues')}")
        named = _checks_name_fault(checks) or named
    model = client if client is not None else _model_client()
    if model is None:
        console("Agent 1", "step no model is configured")
        findings = _unidentified(checks, "No AI model is configured, so the error was not identified.")
    else:
        console("Agent 1", f"step calling model {model_where(model)}")
        findings = _ask_model(model, report, correction, checks, logs=logs, case=case, allow_search=not named)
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
    findings["checks"] = checks
    findings.setdefault("programName", subject)
    findings.setdefault("programVersion", "")
    findings.setdefault("programSource", "")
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
        text = _this_case_only(item.get("summary") or item.get("outcome") or "")
        if text:
            lines.append(f"Earlier case {item.get('id')}: {text[:240]}")
    return lines[:12]


def _other_case(text: object) -> bool:
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in ("previous log", "earlier case", "earlier log"))


def _problem_words(text: str) -> set[str]:
    """Words that can tie an old log to this report. Fillers never match."""
    skip = {
        "please", "check", "issue", "issues", "problem", "problems", "when", "have",
        "make", "call", "just", "this", "that", "with", "from", "your", "about",
        "after", "before", "still", "into", "they", "them", "been", "will", "would",
        "could", "should", "what", "which", "where", "there", "their", "getting",
        "down", "laptop", "computer", "system", "machine", "because", "while",
    }
    short = {"slow", "fail", "disk", "full", "wifi"}
    words = set(re.findall(r"[a-z0-9]{4,}", text.lower()))
    return {word for word in words if word not in skip and (len(word) >= 5 or word in short)}


def _log_names_a_cause(line: str) -> bool:
    """A repeated complaint is not a cause. A full disk or a crash is."""
    lowered = line.lower()
    markers = (
        "not installed",
        "disk was full",
        "disk is full",
        "disk full",
        "kernel panic",
        "memory pressure",
        "permission denied",
        "timed out",
        "timeout",
        "crash",
        "no network",
        "network is down",
        "driver",
        "corrupt",
        "not found",
    )
    return any(marker in lowered for marker in markers)


def _relevant_logs(text: str, logs: list[str]) -> list[str]:
    """Earlier lines that name a cause for this report, not the same complaint."""
    words = _problem_words(text)
    if not words:
        return []
    found = []
    for line in logs:
        lowered = line.lower()
        if _log_names_a_cause(lowered) and any(word in lowered for word in words):
            found.append(line)
    return found


def _same_problem(report: str, correction: str, checks: dict[str, Any], logs: list[str]) -> bool:
    """True when a check or an earlier log already names this report."""
    if _checks_name_fault(checks):
        return True
    return bool(_relevant_logs(f"{report} {correction}", logs))


def _this_case_only(text: object) -> str:
    """Drop another case's text. The reply describes this case only."""
    cleaned = str(text or "")
    lowered = cleaned.lower()
    cut = len(cleaned)
    for marker in ("previous logs", "earlier case"):
        index = lowered.find(marker)
        if index != -1:
            cut = min(cut, index)
    return " ".join(cleaned[:cut].split()).strip()


def _attach_logs(findings: dict[str, Any], logs: list[str]) -> None:
    """Keep the lines for the model. The summary shown to the user stays unchanged."""
    findings["logs"] = list(logs)
    findings["logsUsed"] = bool(logs)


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
    case: dict | None = None,
    allow_search: bool = True,
) -> dict[str, Any]:
    found_logs = list(logs or [])
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _agent_prompt()},
        {"role": "user", "content": _user_prompt(report, correction, checks, found_logs)},
    ]
    tools = _tool_definitions(case, allow_search=allow_search)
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
                searched = searched or _run_tool_round(messages, response.text, response.tool_calls, case or {})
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
        # Logs and checks come first. A public search runs only when neither
        # names this problem. Advice is allowed only after that search.
        local = _same_problem(report, correction, checks, found_logs)
        console("Agent 1", f"step logs name a cause={local}")
        if allow_search and not local and not searched:
            console("Agent 1", "step logs and checks did not name the problem; searching the web")
            result = web_search(correction or report or "computer problem diagnosis")
            searched = True
            messages.append({
                "role": "user",
                "content": "The logs and checks did not name this problem. These are the public search results. "
                "Answer again. Advice is allowed now, as short steps. Do not mention earlier cases or previous logs.\n"
                + json.dumps(result),
            })
            response = client.chat(messages, tools=None, temperature=0.2, max_tokens=900)
            parsed = _parse_model_text(response.text)
            console("Agent 1", f"step after web search summary={parsed.get('summary')!r} action={parsed.get('action')!r}")
        if not searched:
            parsed["advice"] = ""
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
    except TaskStopped:
        raise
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


def _run_tool_round(messages: list[dict[str, Any]], text: str, calls: list[ToolCall], case: dict) -> bool:
    searched = False
    tool_calls = []
    for index, call in enumerate(calls):
        console("Agent 1", f"step tool {call.name} args={call.arguments}")
        refusal = tool_refusal("agent1", call.name, case)
        if refusal:
            result = {"ok": False, "error": refusal, "refused": True}
        elif call.name == "read_kernel_config":
            folder = case_kernel_dir(case)
            result = read_kernel_config("" if folder is None else str(folder))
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
        "You explain a fault. You do not decide which checks to run, and you do not install or remove anything. "
        "Mention a check only when it found an issue. "
        "Read the earlier logs first, and use one only when it describes the same problem as this message. "
        "Never copy a log, an earlier case, or the words Previous logs into summary, evidence, or advice. "
        "If the logs and the checks do not name this problem, a public search is next. "
        "Leave advice empty until those public search results are in the conversation. Advice is the last option. "
        "Do not change the computer. "
        "The report names this computer's model and operating system version, and web_search adds "
        "them to every query. Recommend only a fix, driver, or program version that supports them. "
        "When the user wants a program removed, set action to 'Uninstall <name>'. "
        "When they want a program added, set action to 'Install <name>'. "
        "If they asked to install or uninstall a named program, that is the whole task: "
        "set that action, leave advice empty, and do not change the subject to a crash. "
        "Mention a crash only when the crash file's program name appears in the user's report. "
        f"{built_in}"
        "action is the change this computer will perform after approval. "
        "Put manual steps in advice only after a public search, and only when this account cannot make the change. "
        "Reply with one JSON object only, using these keys: "
        "classification (software, hardware, mixed, or unknown), "
        "summary (one short sentence to the user, not a paragraph), evidence (list of strings), "
        "action (one proposed fix, or an empty string), actionDetail, advice, "
        "identified (true only when you can name the error). "
        "When advice is needed, write at most five short steps, one step on each line, numbered 1. 2. 3. "
        "Do not write the advice as a paragraph."
    )


def _user_prompt(report: str, correction: str, checks: dict[str, Any], logs: list[str] | None = None) -> str:
    lines = [f"User report: {report or 'The user has not described the problem yet.'}"]
    if correction:
        lines.append(f"The user added: {correction}")
    if logs:
        lines.append("Earlier logs for matching only. Do not repeat these lines in the answer:")
        lines.extend(f"- {item}" for item in logs)
    else:
        lines.append("No earlier log matches this report.")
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


def _tool_definitions(case: dict | None = None, allow_search: bool = True) -> list[dict[str, Any]]:
    """Read tools only. A named fault does not get the web tools."""
    tools = definitions_for("agent1", case)
    if allow_search:
        return tools
    return [item for item in tools if item["function"]["name"] not in {"web_search", "web_browse"}]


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
    summary = _short_summary(data.get("summary"))
    evidence = [str(item) for item in data.get("evidence", []) if str(item).strip()] if isinstance(data.get("evidence"), list) else []
    return {
        "classification": classification,
        "summary": summary,
        "evidence": evidence,
        "action": str(data.get("action") or ""),
        "actionDetail": str(data.get("actionDetail") or data.get("action_detail") or ""),
        "advice": _step_lines(data.get("advice")),
        "identified": identified,
    }


def _short_summary(text: object) -> str:
    """The first sentence only. A thank-you paragraph is not the finding."""
    cleaned = " ".join(str(text or "").split())
    if not cleaned:
        return ""
    sentence = re.split(r"(?<=[.!?])\s+", cleaned)[0].strip()
    return sentence[:180]


def _step_lines(text: object) -> str:
    """Turn a paragraph of advice into a short numbered list."""
    if isinstance(text, list):
        raw = "\n".join(str(item).strip() for item in text if str(item).strip())
    else:
        raw = str(text or "").strip()
    if not raw:
        return ""
    pieces = []
    for line in raw.splitlines():
        cleaned = re.sub(r"^\s*(?:\d+[.)]|[-*])\s*", "", line).strip()
        if cleaned:
            pieces.append(cleaned)
    if len(pieces) <= 1:
        blob = pieces[0] if pieces else ""
        pieces = [part.strip() for part in re.split(r"(?<=[.!?])\s+", blob) if part.strip()]
    steps = []
    for piece in pieces:
        if re.match(r"^(please try|i recommend|here are|try the following|you can do this)\b", piece, re.IGNORECASE):
            continue
        if piece not in steps:
            steps.append(piece)
    steps = steps[:5]
    return "\n".join(f"{index}. {step}" for index, step in enumerate(steps, start=1))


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
        "programName": "",
        "programVersion": "",
        "programSource": "",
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
            if text and text not in seen and not _other_case(text) and not _is_clear_note(text):
                seen.add(text)
                evidence.append(text[:240])
    for item in extra:
        text = " ".join(str(item).split())
        if not text or text in seen or _other_case(text) or _is_clear_note(text):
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
        "programName": "",
        "programVersion": "",
        "programSource": "",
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

"""Before-and-after proof for one Agent 2 repair.

The chart is a small SVG. It records disk space, memory, and any files or
Docker images the repair actually changed.
"""

from __future__ import annotations

import base64
import os
import platform
import tempfile
import time
from pathlib import Path
from typing import Any

from tools import check_disk_space, list_processes, run_command


def repairs_enabled() -> bool:
    """The desktop app turns this on. Tests leave it off so they do not change the computer."""
    return os.environ.get("SYSTEM_HELPER_REPAIR") == "1"


def read_stats() -> dict[str, Any]:
    """Read disk, memory, load, and a few running programs."""
    disk = check_disk_space()
    processes = list_processes(limit=5).get("processes") or []
    names = []
    for item in processes[:3]:
        command = str(item.get("command") or item.get("name") or "").strip()
        if command:
            names.append(command.split("/")[-1][:40])
    load = None
    if hasattr(os, "getloadavg"):
        try:
            load = round(os.getloadavg()[0], 2)
        except OSError:
            load = None
    return {
        "free_gb": disk.get("free_gb"),
        "free_percent": disk.get("free_percent"),
        "total_gb": disk.get("total_gb"),
        "memory": _memory_line(),
        "load": load,
        "programs": names,
    }


def clean_old_temp(case: dict) -> dict[str, Any]:
    """Delete ordinary temp files that have not been touched for a day."""
    root = _temp_root(case)
    if root is None or not root.is_dir():
        return {"ok": False, "tool": "clean_old_temp", "removed": 0, "freed": 0, "message": "The temporary folder could not be read."}
    cutoff = time.time() - 24 * 60 * 60
    removed = 0
    freed = 0
    for child in list(root.iterdir()):
        if removed >= 40:
            break
        try:
            if child.is_symlink() or not child.is_file():
                continue
            if child.resolve().parent != root:
                continue
            info = child.stat()
            if info.st_mtime > cutoff:
                continue
            freed += info.st_size
            child.unlink()
            removed += 1
        except OSError:
            continue
    return {
        "ok": True,
        "tool": "clean_old_temp",
        "removed": removed,
        "freed": freed,
        "message": f"Removed {removed} old temporary files ({_size(freed)}).",
        "path": str(root),
    }


def docker_cleanup(case: dict) -> dict[str, Any] | None:
    """Remove dangling Docker images when the approved action asks for that."""
    text = " ".join(str(case.get(key, "")) for key in ("action", "actionDetail", "report")).lower()
    if "docker" not in text:
        return None
    before = run_command(["docker", "system", "df"], timeout=20)
    if not before.get("ok"):
        return {"ok": False, "tool": "docker_cleanup", "message": "Docker could not be checked.", "before": before.get("stderr") or before.get("error", "")}
    pruned = None
    if any(word in text for word in ("unwanted", "remove", "clean", "prune", "image")):
        pruned = run_command(["docker", "image", "prune", "-f"], timeout=60)
    after = run_command(["docker", "system", "df"], timeout=20)
    removed = "Dangling images were removed." if pruned and pruned.get("ok") else "Docker disk use was checked."
    return {
        "ok": True,
        "tool": "docker_cleanup",
        "message": removed,
        "before": _clip(before.get("stdout", "")),
        "after": _clip(after.get("stdout", "")),
    }


def make_proof(before: dict[str, Any], after: dict[str, Any], cleanup: dict[str, Any] | None, docker: dict[str, Any] | None) -> dict[str, Any]:
    """Build the stat lines and the chart for the chat."""
    lines = [
        f"Disk free before: {_gb(before.get('free_gb'))} ({before.get('free_percent')}%).",
        f"Disk free after: {_gb(after.get('free_gb'))} ({after.get('free_percent')}%).",
        f"Memory: {after.get('memory') or 'unavailable'}.",
    ]
    if after.get("load") is not None:
        lines.append(f"Load average: {after['load']}.")
    if after.get("programs"):
        lines.append("Running: " + ", ".join(after["programs"]) + ".")
    if cleanup:
        lines.append(cleanup.get("message") or "Temporary files were checked.")
    if docker:
        lines.append(docker.get("message") or "Docker was checked.")
        if docker.get("after"):
            lines.append("Docker after: " + docker["after"].splitlines()[0])
    summary = " ".join(lines[:3])
    if cleanup and cleanup.get("removed"):
        summary = f"{cleanup['message']} Disk free moved from {_gb(before.get('free_gb'))} to {_gb(after.get('free_gb'))}."
    elif docker and docker.get("ok"):
        summary = f"{docker['message']} Disk free is {_gb(after.get('free_gb'))}."
    chart = _chart(before, after, cleanup)
    return {
        "summary": summary,
        "lines": lines,
        "image": "data:image/svg+xml;base64," + base64.b64encode(chart.encode("utf-8")).decode("ascii"),
    }


def _temp_root(case: dict) -> Path | None:
    raw = case.get("tempRoot")
    if raw:
        path = Path(str(raw)).resolve()
        return path if path.is_dir() else None
    return Path(tempfile.gettempdir()).resolve()


def _memory_line() -> str:
    if platform.system() == "Darwin":
        total = run_command(["sysctl", "-n", "hw.memsize"], timeout=5)
        pressure = run_command(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"], timeout=5)
        if total.get("ok") and str(total.get("stdout", "")).isdigit():
            gb = int(total["stdout"]) / (1024 ** 3)
            if str(pressure.get("stdout", "")).strip() == "4":
                return f"{gb:.0f} GB, pressure critical"
            return f"{gb:.0f} GB"
    if platform.system() == "Linux":
        try:
            meminfo = Path("/proc/meminfo").read_text(encoding="utf-8")
        except OSError:
            return ""
        total = available = None
        for line in meminfo.splitlines():
            if line.startswith("MemTotal:"):
                total = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                available = int(line.split()[1])
        if total:
            free = f", {available / 1024 / 1024:.1f} GB available" if available is not None else ""
            return f"{total / 1024 / 1024:.0f} GB{free}"
    return platform.system()


def _chart(before: dict[str, Any], after: dict[str, Any], cleanup: dict[str, Any] | None) -> str:
    first = _number(before.get("free_gb"))
    second = _number(after.get("free_gb"))
    peak = max(first, second, 1)
    first_width = int(280 * first / peak)
    second_width = int(280 * second / peak)
    freed = _size(cleanup.get("freed", 0)) if cleanup else "not run"
    removed = cleanup.get("removed", 0) if cleanup else 0
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="560" height="220" viewBox="0 0 560 220">
<rect width="560" height="220" rx="12" fill="#15191e"/>
<text x="24" y="36" fill="#e6edf3" font-family="Segoe UI, sans-serif" font-size="18">Repair proof</text>
<text x="24" y="78" fill="#9aa4af" font-family="Segoe UI, sans-serif" font-size="14">Disk free before</text>
<rect x="180" y="62" width="{first_width}" height="22" rx="4" fill="#3d8bfd"/>
<text x="{188 + first_width}" y="78" fill="#e6edf3" font-family="Segoe UI, sans-serif" font-size="13">{_xml(_gb(before.get('free_gb')))}</text>
<text x="24" y="122" fill="#9aa4af" font-family="Segoe UI, sans-serif" font-size="14">Disk free after</text>
<rect x="180" y="106" width="{second_width}" height="22" rx="4" fill="#3fb950"/>
<text x="{188 + second_width}" y="122" fill="#e6edf3" font-family="Segoe UI, sans-serif" font-size="13">{_xml(_gb(after.get('free_gb')))}</text>
<text x="24" y="168" fill="#c5ced6" font-family="Segoe UI, sans-serif" font-size="14">Temporary files removed: {removed} ({_xml(freed)})</text>
<text x="24" y="196" fill="#c5ced6" font-family="Segoe UI, sans-serif" font-size="14">Memory: {_xml(str(after.get('memory') or 'unavailable'))}</text>
</svg>"""


def _number(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _gb(value: object) -> str:
    if value is None:
        return "unavailable"
    return f"{value} GB"


def _size(value: int) -> str:
    if value >= 1024 ** 3:
        return f"{value / (1024 ** 3):.2f} GB"
    if value >= 1024 ** 2:
        return f"{value / (1024 ** 2):.1f} MB"
    if value >= 1024:
        return f"{value / 1024:.0f} KB"
    return f"{value} B"


def _clip(text: str) -> str:
    lines = [line for line in str(text).splitlines() if line.strip()]
    return " | ".join(lines[:4])[:300]


def _xml(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

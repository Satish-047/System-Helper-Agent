"""PC diagnostic and repair tools for System Helper.

These tools can inspect the computer and perform safe repairs.
Each tool returns a dict with status and result data.
"""

from __future__ import annotations

import ctypes
import ipaddress
import json
import os
import platform
import shutil
import socket
import subprocess
import tempfile
import threading
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse, urlunparse

from activity import command as terminal_command
from activity import note, output as terminal_output

STREAM_LIMIT = 120


def run_command(cmd: list[str], timeout: int = 30, quiet: bool = False) -> dict[str, Any]:
    """Run a command and stream its output to the activity terminal.

    The command line and the first lines it prints appear in the window while
    it runs, so the activity panel behaves like a terminal instead of showing
    only a description of the current step.
    """
    shown = " ".join(str(part) for part in cmd)
    if not quiet:
        terminal_command(shown)
    out: list[str] = []
    err: list[str] = []
    streamed = [0]
    process = None
    try:
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError:
        payload = {"ok": False, "error": f"Command not found: {cmd[0]}" if cmd else "Command not found"}
        if not quiet:
            terminal_output(payload["error"])
        return payload
    except Exception as exc:  # noqa: BLE001
        payload = {"ok": False, "error": str(exc)}
        if not quiet:
            terminal_output(payload["error"])
        return payload

    def read(stream, sink, prefix: str) -> None:
        try:
            for raw in iter(stream.readline, ""):
                line = raw.rstrip("\r\n")
                sink.append(line)
                if not quiet and streamed[0] < STREAM_LIMIT:
                    terminal_output(f"{prefix}{line}" if prefix else line)
                    streamed[0] += 1
        finally:
            stream.close()

    readers = [
        threading.Thread(target=read, args=(process.stdout, out, ""), daemon=True),
        threading.Thread(target=read, args=(process.stderr, err, "! "), daemon=True),
    ]
    for reader in readers:
        reader.start()
    try:
        returncode = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        for reader in readers:
            reader.join(timeout=2)
        if not quiet:
            terminal_output(f"Command timed out after {timeout}s")
        return {"ok": False, "error": f"Command timed out after {timeout}s"}
    except Exception as exc:  # noqa: BLE001
        process.kill()
        process.wait()
        for reader in readers:
            reader.join(timeout=2)
        return {"ok": False, "error": str(exc)}
    for reader in readers:
        reader.join(timeout=2)
    payload = {
        "ok": returncode == 0,
        "returncode": returncode,
        "stdout": "\n".join(out).strip(),
        "stderr": "\n".join(err).strip(),
    }
    if not quiet and not out and not err:
        terminal_output("(no output)")
    return payload


class MEMORYSTATUSEX(ctypes.Structure):
    """The buffer Windows fills in GlobalMemoryStatusEx. It must be exactly 64 bytes.

    A smaller buffer lets Windows write past the end and crash this process.
    """

    _fields_ = [
        ("dwLength", ctypes.c_uint32),
        ("dwMemoryLoad", ctypes.c_uint32),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


# ---------------------------------------------------------------------------
# This computer's model and operating system version
# ---------------------------------------------------------------------------

# Text a maker leaves in the firmware when it never filled the field in.
PLACEHOLDER_NAMES = {
    "",
    "default string",
    "invalid",
    "n/a",
    "none",
    "not applicable",
    "not specified",
    "o.e.m.",
    "oem",
    "system manufacturer",
    "system product name",
    "system version",
    "to be filled by o.e.m.",
    "type1productconfigid",
    "unknown",
}

DMI_DIR = Path("/sys/class/dmi/id")
DEVICE_TREE_MODEL = Path("/sys/firmware/devicetree/base/model")
SEARCH_LIMIT = 300


@lru_cache(maxsize=1)
def machine_identity() -> dict[str, str]:
    """Return this computer's model and operating system version.

    A web search and the model's advice use it, so a fix fits this machine.
    It holds no serial number, host name, or user name.
    """
    system = platform.system()
    try:
        if system == "Windows":
            found = _windows_identity()
        elif system == "Linux":
            found = _linux_identity()
        elif system == "Darwin":
            found = _mac_identity()
        else:
            found = {}
    except Exception:  # noqa: BLE001
        found = {}
    maker = _named(found.get("maker"))
    model = _named(found.get("model"))
    if not model:
        # A self-built computer has no model, so its mainboard names it.
        maker = _named(found.get("board_maker"))
        model = _named(found.get("board"))
    return {
        "model": _model_name(maker, model, _named(found.get("version"))),
        "os": _named(found.get("os")) or system,
        "detail": _named(found.get("detail")),
    }


def machine_label(detail: bool = False) -> str:
    """One line for this computer, for example 'Dell Inc. Latitude 5420, Windows 11 23H2'."""
    identity = machine_identity()
    system = identity["os"]
    if detail and identity["detail"]:
        system = f"{system} ({identity['detail']})"
    return ", ".join(part for part in (identity["model"], system) if part)


def search_query(query: str) -> str:
    """Add the model and operating system version to a search, unless it already names them."""
    text = " ".join(str(query).split())
    identity = machine_identity()
    lowered = text.lower()
    extra = " ".join(part for part in (identity["model"], identity["os"]) if part and part.lower() not in lowered)
    if not extra:
        return text[:SEARCH_LIMIT]
    # Long reports are cut, never the model and version.
    room = max(0, SEARCH_LIMIT - len(extra) - 1)
    return f"{text[:room].strip()} {extra}".strip()[:SEARCH_LIMIT]


def _named(value: object) -> str:
    text = " ".join(str(value or "").replace("\x00", " ").split())
    return "" if text.lower() in PLACEHOLDER_NAMES else text


def _model_name(maker: str, model: str, version: str) -> str:
    if not model:
        return ""
    name = model
    # Lenovo keeps the model number in one field and "ThinkPad ..." in the other.
    if sum(letter.isalpha() for letter in version) >= 5 and version.lower() not in model.lower():
        name = f"{model} {version}"
    if maker and not name.lower().startswith(maker.split()[0].lower()):
        name = f"{maker} {name}"
    return name


def _windows_identity() -> dict[str, str]:
    import winreg

    def read(path: str, name: str) -> str:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
                return str(winreg.QueryValueEx(key, name)[0])
        except OSError:
            return ""

    bios = r"HARDWARE\DESCRIPTION\System\BIOS"
    current = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
    build = read(current, "CurrentBuild")
    # Windows 11 still calls itself Windows 10 in places; the build number tells them apart.
    release = "11" if build.isdigit() and int(build) >= 22000 else platform.release()
    update = read(current, "DisplayVersion") or read(current, "ReleaseId")
    return {
        "maker": read(bios, "SystemManufacturer"),
        "model": read(bios, "SystemProductName"),
        "version": read(bios, "SystemVersion"),
        "board_maker": read(bios, "BaseBoardManufacturer"),
        "board": read(bios, "BaseBoardProduct"),
        "os": " ".join(part for part in ("Windows", release, update) if part),
        "detail": f"build {build}" if build else "",
    }


def _linux_identity() -> dict[str, str]:
    def read(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""

    try:
        name = platform.freedesktop_os_release().get("PRETTY_NAME", "")
    except OSError:
        name = ""
    return {
        "maker": read(DMI_DIR / "sys_vendor"),
        # A board such as a Raspberry Pi names itself in the device tree instead.
        "model": read(DMI_DIR / "product_name") or read(DEVICE_TREE_MODEL),
        "version": read(DMI_DIR / "product_version"),
        "board_maker": read(DMI_DIR / "board_vendor"),
        "board": read(DMI_DIR / "board_name"),
        "os": name or "Linux",
        "detail": f"kernel {platform.release()}",
    }


def _mac_identity() -> dict[str, str]:
    model = run_command(["sysctl", "-n", "hw.model"], timeout=5)
    version = platform.mac_ver()[0]
    return {
        "maker": "Apple",
        "model": model.get("stdout", "") if model.get("ok") else "",
        "os": f"macOS {version}".strip(),
    }


# ---------------------------------------------------------------------------
# Read-only diagnostic tools
# ---------------------------------------------------------------------------

def system_info() -> dict[str, Any]:
    """Return operating system, CPU, memory, and disk information."""
    identity = machine_identity()
    info: dict[str, Any] = {
        "os": platform.system(),
        "os_name": identity["os"],
        "model": identity["model"],
        "os_version": platform.version(),
        "os_release": platform.release(),
        "architecture": platform.machine(),
        "processor": platform.processor(),
        "hostname": platform.node(),
        "python_version": platform.python_version(),
    }

    # Memory info
    try:
        if platform.system() == "Linux":
            with open("/proc/meminfo", "r") as f:
                meminfo = f.read()
            mem_total = None
            mem_available = None
            for line in meminfo.splitlines():
                if line.startswith("MemTotal:"):
                    mem_total = line.split()[1] + " kB"
                elif line.startswith("MemAvailable:"):
                    mem_available = line.split()[1] + " kB"
            info["memory_total"] = mem_total
            info["memory_available"] = mem_available
        elif platform.system() == "Windows":
            mem = MEMORYSTATUSEX()
            mem.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
                info["memory_total"] = f"{mem.ullTotalPhys // 1024} kB"
                info["memory_available"] = f"{mem.ullAvailPhys // 1024} kB"
    except Exception as exc:  # noqa: BLE001
        info["memory_error"] = str(exc)

    # Disk usage
    try:
        usage = shutil.disk_usage("/")
        info["disk_total"] = usage.total
        info["disk_used"] = usage.used
        info["disk_free"] = usage.free
        info["disk_free_percent"] = round((usage.free / usage.total) * 100, 1)
    except Exception as exc:  # noqa: BLE001
        info["disk_error"] = str(exc)

    return {"ok": True, "info": info}


def check_disk_space() -> dict[str, Any]:
    """Check available disk space on the system drive."""
    try:
        usage = shutil.disk_usage("/")
        free_gb = usage.free / (1024 ** 3)
        total_gb = usage.total / (1024 ** 3)
        percent_free = round((usage.free / usage.total) * 100, 1)
        return {
            "ok": True,
            "total_gb": round(total_gb, 2),
            "free_gb": round(free_gb, 2),
            "free_percent": percent_free,
            "warning": percent_free < 10,
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def check_network(host: str = "8.8.8.8") -> dict[str, Any]:
    """Test internet connectivity by attempting a socket connection."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(5)
        try:
            sock.connect((host, 53))
        finally:
            sock.close()
        return {"ok": True, "host": host, "reachable": True}
    except OSError as exc:
        return {"ok": False, "host": host, "reachable": False, "error": str(exc)}


def list_processes(limit: int = 20) -> dict[str, Any]:
    """List currently running processes."""
    try:
        if platform.system() == "Windows":
            result = run_command(["tasklist", "/fo", "csv"], timeout=15)
            if not result["ok"]:
                return result
            lines = result["stdout"].splitlines()
            processes = []
            for line in lines[1:limit + 1]:
                parts = [p.strip('"') for p in line.split(",")]
                if len(parts) >= 2:
                    processes.append({"name": parts[0], "pid": parts[1] if len(parts) > 1 else ""})
        else:
            result = run_command(["ps", "aux"], timeout=15)
            if not result["ok"]:
                return result
            lines = result["stdout"].splitlines()
            processes = []
            for line in lines[1:limit + 1]:
                parts = line.split(None, 10)
                if len(parts) >= 11:
                    processes.append({
                        "user": parts[0],
                        "pid": parts[1],
                        "cpu": parts[2],
                        "mem": parts[3],
                        "command": parts[10],
                    })
        return {"ok": True, "processes": processes, "count": len(processes)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


# ---------------------------------------------------------------------------
# Repair tools (require user approval before execution)
# ---------------------------------------------------------------------------

def clean_temp_files() -> dict[str, Any]:
    """Clean temporary files to free disk space."""
    cleaned = 0
    errors = []

    temp_dirs = []
    if platform.system() == "Windows":
        temp_dirs = [
            os.environ.get("TEMP", r"C:\Windows\Temp"),
            os.environ.get("TMP", r"C:\Windows\Temp"),
        ]
    else:
        temp_dirs = ["/tmp", "/var/tmp"]

    for temp_dir in temp_dirs:
        if not temp_dir or not os.path.isdir(temp_dir):
            continue
        try:
            for entry in os.listdir(temp_dir):
                path = os.path.join(temp_dir, entry)
                try:
                    if os.path.isfile(path) or os.path.islink(path):
                        os.unlink(path)
                        cleaned += 1
                    elif os.path.isdir(path):
                        shutil.rmtree(path, ignore_errors=True)
                        cleaned += 1
                except Exception:
                    errors.append(entry)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))

    return {
        "ok": True,
        "cleaned_items": cleaned,
        "errors": errors[:10],
        "message": f"Cleaned {cleaned} temporary items",
    }


def restart_service(service_name: str) -> dict[str, Any]:
    """Restart a system service."""
    if platform.system() == "Linux":
        result = run_command(["systemctl", "restart", service_name], timeout=30)
    elif platform.system() == "Windows":
        result = run_command(["net", "start", service_name], timeout=30)
    else:
        return {"ok": False, "error": f"Service restart not supported on {platform.system()}"}

    if result["ok"]:
        return {"ok": True, "service": service_name, "message": f"Service {service_name} restarted"}
    return {"ok": False, "service": service_name, "error": result.get("stderr", result.get("error", "Unknown error"))}


# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------

def _public_http_url(url: str) -> str | None:
    """Accept only public http(s) pages. Local and private addresses are refused."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    host = parsed.hostname.strip("[]").lower()
    if host == "localhost" or host.endswith(".local") or host.endswith(".localhost"):
        return None
    try:
        addresses = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror:
        return None
    for entry in addresses:
        try:
            ip = ipaddress.ip_address(entry[4][0])
        except ValueError:
            return None
        if not ip.is_global:
            return None
    return urlunparse(parsed)


def _result_url(href: str) -> str:
    parsed = urlparse(href)
    query = parse_qs(parsed.query)
    if "uddg" in query:
        return unquote(query["uddg"][0])
    if href.startswith("//"):
        return "https:" + href
    return href


class _SearchResultParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.results: list[dict[str, str]] = []
        self._href = ""
        self._capture = False
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        found = {key: value or "" for key, value in attrs}
        if "result__a" not in found.get("class", ""):
            return
        self._href = found.get("href", "")
        self._capture = True
        self._text = []

    def handle_data(self, data: str) -> None:
        if self._capture:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "a" or not self._capture:
            return
        title = " ".join("".join(self._text).split())
        url = _result_url(self._href)
        if title and url.startswith(("http://", "https://")):
            self.results.append({"title": title, "url": url})
        self._capture = False


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript"}:
            self._skip = True

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"}:
            self._skip = False

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def parse_search_results(html: str, limit: int = 5) -> list[dict[str, str]]:
    parser = _SearchResultParser()
    parser.feed(html)
    return parser.results[:limit]


def web_search(query: str, limit: int = 5) -> dict[str, Any]:
    """Search the public web and return titles and links. Nothing is installed.

    The computer's model and operating system version are added to the query,
    so the results are about a fix that supports this machine.
    """
    if not query.split():
        return {"ok": False, "error": "A search query is required"}
    text = search_query(query)
    try:
        import requests
    except ImportError:
        return {"ok": False, "error": "The requests package is not installed"}
    try:
        response = requests.post(
            "https://html.duckduckgo.com/html/",
            data={"q": text},
            headers={"User-Agent": "SystemHelper/0.1"},
            timeout=12,
        )
        response.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "query": text, "error": str(exc)}
    results = parse_search_results(response.text, limit=max(1, min(limit, 8)))
    return {"ok": True, "query": text, "results": results, "count": len(results)}


def web_browse(url: str, limit: int = 4000) -> dict[str, Any]:
    """Read the text of one public web page."""
    safe = _public_http_url(url)
    if safe is None:
        return {"ok": False, "error": "Only public http and https pages can be opened"}
    try:
        import requests
    except ImportError:
        return {"ok": False, "error": "The requests package is not installed"}
    try:
        response = requests.get(
            safe,
            headers={"User-Agent": "SystemHelper/0.1"},
            timeout=12,
            allow_redirects=False,
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "url": safe, "error": str(exc)}
    if response.is_redirect or response.status_code >= 400:
        return {"ok": False, "url": safe, "error": f"The page returned {response.status_code}"}
    parser = _TextParser()
    parser.feed(response.text)
    page = " ".join("".join(parser.parts).split())
    return {"ok": True, "url": safe, "text": page[: max(200, min(limit, 8000))]}


TOOL_ACTIVITY = {
    "system_info": "reading system details",
    "check_disk_space": "checking disk space",
    "check_network": "checking the network",
    "list_processes": "looking at running programs",
    "clean_temp_files": "cleaning temporary files",
    "restart_service": "restarting a service",
    "web_search": "searching the web for this error",
    "web_browse": "reading a web page",
}

TOOL_REGISTRY: dict[str, Any] = {
    "system_info": system_info,
    "check_disk_space": check_disk_space,
    "check_network": check_network,
    "list_processes": list_processes,
    "clean_temp_files": clean_temp_files,
    "restart_service": restart_service,
    "web_search": web_search,
    "web_browse": web_browse,
}


# Tools that change the computer. Agents 2 and 3 may call them when repairs are on.
MUTATING_TOOLS = {"clean_temp_files", "restart_service"}

TOOL_PARAMETERS: dict[str, dict[str, str]] = {
    "system_info": {},
    "check_disk_space": {},
    "check_network": {"host": "Host to test, default 8.8.8.8"},
    "list_processes": {"limit": "Maximum number of processes"},
    "clean_temp_files": {},
    "restart_service": {"service_name": "Service to restart"},
    "web_search": {"query": "Search words"},
    "web_browse": {"url": "http or https page"},
}


def tool_definition(name: str, description: str, properties: dict[str, str] | None = None) -> dict[str, Any]:
    """One OpenAI-style tool definition."""
    fields = properties if properties is not None else TOOL_PARAMETERS.get(name, {})
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {key: {"type": "string", "description": text} for key, text in fields.items()},
                "required": [],
            },
        },
    }


def registry_definitions() -> list[dict[str, Any]]:
    """Definitions for every tool in the registry."""
    return [tool_definition(name, TOOL_ACTIVITY.get(name, name)) for name in sorted(TOOL_REGISTRY)]


def _coerce_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    coerced = dict(arguments)
    if "limit" in coerced:
        try:
            coerced["limit"] = int(coerced["limit"])
        except (TypeError, ValueError):
            pass
    return coerced


def execute_tool(name: str, arguments: dict[str, Any] | None = None, speaker: str = "Agent 1") -> dict[str, Any]:
    """Execute a registered tool by name with optional arguments."""
    arguments = _coerce_arguments(arguments or {})
    label = TOOL_ACTIVITY.get(name)
    if label:
        note(f"{speaker} · {label}")
    if name not in TOOL_REGISTRY:
        result = {"ok": False, "error": f"Unknown tool: {name}"}
        note(f"{speaker} · That check is not available: {name}")
        return result
    try:
        fn = TOOL_REGISTRY[name]
        result = fn(**arguments)
    except TypeError as exc:
        result = {"ok": False, "error": f"Invalid arguments for {name}: {exc}"}
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "error": str(exc)}
    if isinstance(result, dict) and result.get("error"):
        note(f"{speaker} · That check could not finish: {result['error']}")
    return result


def list_available_tools() -> list[str]:
    """Return names of all available tools."""
    return list(TOOL_REGISTRY.keys())


if __name__ == "__main__":
    print("Available tools:", list_available_tools())
    print(json.dumps(system_info(), indent=2)[:500])

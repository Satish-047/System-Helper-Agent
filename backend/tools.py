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
import plistlib
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse, urlunparse

from activity import command as terminal_command
from activity import note, output as terminal_output
from runs import TaskStopped, attach, cancelled, detach, stop_process

STREAM_LIMIT = 120
PULSE_SECONDS = 2


def _password_prompt(line: str) -> bool:
    """A sudo or installer password line is not a place to type in the panel."""
    text = " ".join(str(line).strip().lower().split())
    if text.startswith("password:") or text.startswith("[sudo] password"):
        return True
    return "password for " in text and text.endswith(":")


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
    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "bufsize": 1,
    }
    # A new session on macOS and Linux, and a new group on Windows, so Stop
    # can kill this command and the children it spawned without killing the API.
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True
    try:
        process = subprocess.Popen(cmd, **popen_kwargs)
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
                if _password_prompt(line):
                    continue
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
    stop_pulse = threading.Event()

    def pulse() -> None:
        # An approval prompt can sit with no output. Keep publishing this command.
        while not stop_pulse.wait(PULSE_SECONDS):
            terminal_output(f"… {shown} is still running")

    if not quiet:
        threading.Thread(target=pulse, daemon=True).start()
    stopped = False
    returncode = 1
    try:
        attach(process)
        deadline = time.monotonic() + timeout
        while True:
            if cancelled():
                stop_process(process)
                stopped = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stop_process(process)
                if not quiet:
                    terminal_output(f"Command timed out after {timeout}s")
                return {"ok": False, "error": f"Command timed out after {timeout}s"}
            try:
                returncode = process.wait(timeout=min(0.2, remaining))
            except subprocess.TimeoutExpired:
                if cancelled():
                    stop_process(process)
                    stopped = True
                    break
                continue
            if cancelled():
                stopped = True
            break
    except TaskStopped:
        stopped = True
    except Exception as exc:  # noqa: BLE001
        stop_process(process)
        return {"ok": False, "error": str(exc)}
    finally:
        detach(process)
        stop_pulse.set()
        for reader in readers:
            reader.join(timeout=2)
    if stopped:
        raise TaskStopped()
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


def program_status(name: str = "", roots: Any = None) -> dict[str, Any]:
    """Report one program: installed or not, its version, and its source.

    When no install roots are given, also report the version and source this
    computer's package manager can supply. Nothing is installed or removed.
    """
    target = " ".join(str(name or "").split()).strip()
    if target.lower().endswith(".app"):
        target = target[:-4].strip()
    empty = {
        "ok": False,
        "name": target,
        "installed": False,
        "version": "",
        "source": "",
        "availableVersion": "",
        "availableSource": "",
    }
    if not target:
        empty["error"] = "A program name is required"
        return empty
    listed = _root_list(roots)
    if listed is not None:
        local = _local_program(target, listed)
        remote: dict[str, Any] = {}
    else:
        local = _disk_program(target)
        remote = _manager_program(target)
    # A package-manager record does not make the program installed.
    installed = bool(local.get("installed"))
    if installed:
        version = str(local.get("version") or remote.get("version") or "")
        source = str(remote.get("source") or "") if remote.get("installed") and remote.get("source") else str(local.get("source") or "")
    else:
        version = ""
        source = ""
    return {
        "ok": True,
        "name": target,
        "installed": installed,
        "version": version,
        "source": source,
        "availableVersion": str(remote.get("availableVersion") or ""),
        "availableSource": str(remote.get("availableSource") or ""),
    }


def read_kernel_config(folder: str = "") -> dict[str, Any]:
    """Read this case's current.conf and backup.conf. Nothing is written."""
    if not str(folder or "").strip():
        return {"ok": False, "error": "No case kernel folder is available.", "current": "", "backup": ""}
    path = Path(folder)
    current = path / "current.conf"
    backup = path / "backup.conf"
    return {
        "ok": True,
        "tool": "read_kernel_config",
        "current": _read_text(current),
        "backup": _read_text(backup),
        "currentExists": current.is_file(),
        "backupExists": backup.is_file(),
    }


def case_kernel_dir(case: dict | None) -> Path | None:
    """This case's kernel folder, without creating it."""
    if not isinstance(case, dict):
        return None
    raw = case.get("repairRoot")
    if not raw:
        return None
    root = Path(str(raw)).resolve()
    label = str(case.get("id") or "draft")
    if label.strip() in {"", ".", ".."} or "/" in label or "\\" in label:
        label = "draft"
    path = (root / "kernel" / label).resolve()
    if path != root and root not in path.parents:
        return None
    return path


def _read_text(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _root_list(roots: Any) -> list[Path] | None:
    if roots is None:
        return None
    if isinstance(roots, (str, Path)):
        return [Path(roots)]
    if isinstance(roots, list):
        return [Path(str(item)) for item in roots]
    return None


def _default_app_roots() -> list[Path]:
    home = Path.home()
    system = platform.system()
    if system == "Darwin":
        return [Path("/Applications"), home / "Applications", Path("/Applications/Utilities")]
    if system == "Windows":
        found = []
        for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            raw = os.environ.get(key, "").strip()
            if raw:
                found.append(Path(raw))
        return found
    return [home / "Applications", home / ".local" / "bin", Path("/usr/bin")]


def _local_program(name: str, roots: list[Path]) -> dict[str, Any]:
    system = platform.system()
    if system == "Darwin":
        kind, source = "Darwin", "Applications"
    elif system == "Windows":
        kind, source = "Windows", "Programs"
    else:
        kind, source = "Linux", "Programs"
    for root in roots:
        found = iter_programs(root, name, kind)
        if not found:
            continue
        program = found[0]
        version = _plist_version(program) if kind == "Darwin" else ""
        return {"installed": True, "version": version, "source": source}
    return {"installed": False, "version": "", "source": ""}


def _plist_version(app: Path) -> str:
    plist = app / "Contents" / "Info.plist"
    if not plist.is_file():
        return ""
    try:
        with plist.open("rb") as handle:
            data = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException):
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("CFBundleShortVersionString") or data.get("CFBundleVersion") or "").strip()


def _disk_program(name: str) -> dict[str, Any]:
    """The application on this computer. A package listing is not enough."""
    system = platform.system()
    if system == "Darwin":
        return macos_application(name)
    if system == "Windows":
        return windows_application(name)
    if system == "Linux":
        return linux_application(name)
    return {"installed": False, "version": "", "source": ""}


def _name_key(name: str) -> str:
    return "".join(char for char in name.casefold() if char.isalnum())


def macos_app_roots() -> list[Path]:
    """Folders that hold a macOS application. The Caskroom is not one of them."""
    home = Path.home()
    return [Path("/Applications"), home / "Applications", Path("/Applications/Utilities")]


INSTALL_DEPTH = 4


def name_contains(label: str, requested: str) -> bool:
    """True when the folder name contains the requested program name.

    Hyphens and spaces are the same, so creative-cloud contains Creative Cloud.
    A vendor folder named only Adobe does not.
    """
    wanted = _name_key(requested)
    found = _name_key(label)
    return bool(wanted) and wanted in found


def names_match(label: str, requested: str) -> bool:
    left = _name_key(label)
    right = _name_key(requested)
    return bool(left) and left == right


def walk_install_entries(root: Path, max_depth: int = INSTALL_DEPTH):
    """Files and folders within max_depth of a root. A .app bundle is not entered."""
    if not root.is_dir():
        return
    queue = [(root, 0)]
    while queue:
        current, depth = queue.pop(0)
        if depth >= max_depth:
            continue
        try:
            children = sorted(current.iterdir(), key=lambda path: path.name.casefold())
        except OSError:
            continue
        for child in children:
            if child.is_symlink():
                continue
            yield child, depth + 1
            if child.is_dir() and not child.name.lower().endswith(".app") and depth + 1 < max_depth:
                queue.append((child, depth + 1))


def iter_programs(root: Path, name: str, system: str) -> list[Path]:
    """Program files under one root whose name is the requested name. The first match is first."""
    if not root.is_dir() or not _name_key(name):
        return []
    found: list[Path] = []
    for path, _depth in walk_install_entries(root):
        if _program_file(path, name, system):
            found.append(path)
            break
    return found


def product_folder(root: Path, program: Path, name: str) -> Path:
    """The product folder below the root, or the program file when no folder name matches.

    The highest folder whose name contains the requested name is the product.
    A parent named only Adobe is left out.
    """
    try:
        root_resolved = root.resolve()
        current = program.resolve()
    except OSError:
        return program
    if current == root_resolved or root_resolved not in current.parents:
        return program
    chosen = program
    parent = current.parent
    while parent != root_resolved and root_resolved in parent.parents:
        if name_contains(parent.name, name):
            chosen = parent
        parent = parent.parent
    return chosen


def _program_file(path: Path, name: str, system: str) -> bool:
    if path.is_symlink():
        return False
    if system == "Darwin":
        return path.is_dir() and path.name.lower().endswith(".app") and names_match(path.name[:-4], name)
    if system == "Windows":
        return path.is_file() and path.suffix.casefold() in {".exe", ".bat", ".cmd", ".com"} and names_match(path.stem, name)
    if not path.is_file():
        return False
    label = path.name
    for suffix in (".AppImage", ".appimage"):
        if label.endswith(suffix):
            label = label[: -len(suffix)]
            return names_match(label, name)
    if path.suffix and path.suffix.casefold() not in {".bin", ".run"}:
        return False
    stem = path.stem if path.suffix else path.name
    return names_match(stem, name)


def _catalog_program(name: str):
    """The fixed package for this name, loaded late so actions and tools can share it."""
    from actions import known_program

    return known_program(name)


def macos_application(name: str) -> dict[str, Any]:
    """The .app bundle, including one nested under a vendor folder. A Caskroom .pkg does not count."""
    labels = [name]
    catalog = _catalog_program(name)
    if catalog:
        labels = list(catalog.apps) + [name]
    seen = []
    for label in labels:
        if not label or label in seen or not _name_key(label):
            continue
        seen.append(label)
        for root in macos_app_roots():
            found = iter_programs(root, label, "Darwin")
            if found:
                return {"installed": True, "version": _plist_version(found[0]), "source": "Applications"}
    return {"installed": False, "version": "", "source": ""}


def windows_program_roots() -> list[Path]:
    """Program Files, Program Files (x86), and the user Programs folder."""
    roots: list[Path] = []
    for key in ("ProgramFiles", "ProgramFiles(x86)"):
        raw = os.environ.get(key, "").strip()
        if raw and Path(raw).is_dir():
            roots.append(Path(raw))
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if local:
        programs = Path(local) / "Programs"
        if programs.is_dir() and programs not in roots:
            roots.append(programs)
    return roots


def windows_program_state(token: str) -> str:
    """'present', 'broken', 'absent', or 'unknown' when Program Files cannot be seen."""
    roots = windows_program_roots()
    if not roots:
        return "unknown"
    found_dir = False
    for root in roots:
        if iter_programs(root, token, "Windows"):
            return "present"
        for path, _depth in walk_install_entries(root):
            if path.is_dir() and name_contains(path.name, token):
                found_dir = True
                break
    return "broken" if found_dir else "absent"


def windows_application(name: str) -> dict[str, Any]:
    """Program files on disk, including a vendor folder. A package listing does not count."""
    labels = [name]
    catalog = _catalog_program(name)
    if catalog:
        labels = list(catalog.apps) + [name]
    for label in labels:
        if windows_program_state(label) == "present":
            return {"installed": True, "version": "", "source": "Programs"}
    return {"installed": False, "version": "", "source": ""}


def linux_bin_dirs() -> list[Path]:
    return [Path("/usr/bin"), Path("/usr/local/bin"), Path("/bin"), Path.home() / ".local" / "bin"]


def linux_install_roots() -> list[Path]:
    """Bin directories, /opt, ~/Applications, and the user opt folders."""
    home = Path.home()
    roots = list(linux_bin_dirs())
    for extra in (Path("/opt"), home / "Applications", home / ".local" / "opt"):
        if extra not in roots:
            roots.append(extra)
    return roots


def linux_application(name: str) -> dict[str, Any]:
    """A program that can be launched, including one nested under /opt. A package name does not count."""
    token = _program_token(name)
    if not token and not _name_key(name):
        return {"installed": False, "version": "", "source": ""}
    for root in linux_install_roots():
        if iter_programs(root, name, "Linux"):
            return {"installed": True, "version": "", "source": "Programs"}
    binary = Path("/snap/bin") / token
    mount = Path("/snap") / token
    if binary.exists():
        return {"installed": True, "version": "", "source": "snap"}
    if mount.is_dir():
        try:
            if any(mount.iterdir()):
                return {"installed": True, "version": "", "source": "snap"}
        except OSError:
            pass
    found = _flatpak_on_disk(name, token)
    if found.get("installed"):
        return found
    return {"installed": False, "version": "", "source": ""}


def _flatpak_on_disk(name: str, token: str) -> dict[str, Any]:
    flatpak = shutil.which("flatpak")
    if not flatpak:
        return {"installed": False, "version": "", "source": ""}
    listed = run_command([flatpak, "list", "--app", "--columns=application,name,version"], timeout=30, quiet=True)
    app_id = ""
    version = ""
    needle = token.casefold()
    for line in str(listed.get("stdout") or "").splitlines():
        parts = line.split("\t")
        if not parts or "." not in parts[0]:
            continue
        ident = parts[0].strip()
        label = parts[1].strip() if len(parts) > 1 else ""
        pieces = [part.casefold() for part in ident.split(".")]
        if needle == label.casefold().replace(" ", "-") or needle in pieces or label.casefold() == name.casefold():
            app_id = ident
            version = parts[2].strip() if len(parts) > 2 else ""
            break
    if not app_id:
        return {"installed": False, "version": "", "source": ""}
    for command in (
        [flatpak, "info", "--user", "--show-location", app_id],
        [flatpak, "info", "--show-location", app_id],
    ):
        result = run_command(command, timeout=30, quiet=True)
        lines = [line.strip() for line in str(result.get("stdout") or "").splitlines() if line.strip()]
        if not lines:
            continue
        location = Path(lines[-1])
        try:
            has_files = location.is_dir() and any(location.iterdir())
        except OSError:
            has_files = False
        if has_files:
            return {"installed": True, "version": version, "source": "Flatpak"}
    return {"installed": False, "version": "", "source": ""}


def _manager_program(name: str) -> dict[str, Any]:
    system = platform.system()
    try:
        if system == "Darwin":
            return _brew_program(name)
        if system == "Windows":
            return _winget_program(name)
        if system == "Linux":
            return _linux_program(name)
    except Exception:  # noqa: BLE001
        return {}
    return {}


def _local_cask_token(name: str) -> str:
    """The one Caskroom folder whose name contains every word of this request.

    A short name such as powerpoint matches microsoft-powerpoint. Several
    matches are not a guess, so this returns nothing.
    """
    wanted = {word for word in _program_token(name).split("-") if word}
    if not wanted:
        return ""
    matches: list[str] = []
    for root in (Path("/opt/homebrew/Caskroom"), Path("/usr/local/Caskroom")):
        if not root.is_dir():
            continue
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.is_dir() or child.name.startswith("."):
                continue
            words = set(child.name.casefold().split("-"))
            if wanted <= words and child.name not in matches:
                matches.append(child.name)
    if len(matches) == 1:
        return matches[0]
    return ""


def _program_token(name: str) -> str:
    words = []
    for word in name.replace("_", " ").split():
        piece = "".join(char for char in word if char.isalnum() or char in {".", "+", "-"})
        if piece:
            words.append(piece.lower())
    return "-".join(words)


def _brew_program(name: str) -> dict[str, Any]:
    brew = shutil.which("brew")
    catalog = _catalog_program(name)
    token = catalog.cask if catalog else _program_token(name)
    if not brew or not token:
        return {}
    saved = {key: os.environ.get(key) for key in ("HOMEBREW_NO_AUTO_UPDATE", "HOMEBREW_NO_ENV_HINTS")}
    os.environ["HOMEBREW_NO_AUTO_UPDATE"] = "1"
    os.environ["HOMEBREW_NO_ENV_HINTS"] = "1"
    try:
        cask = run_command([brew, "info", "--cask", "--json=v2", token], timeout=40, quiet=True)
        parsed = _brew_cask(cask.get("stdout") or "")
        if parsed:
            return parsed
        # "powerpoint" is not a cask token. The local cask may be microsoft-powerpoint.
        local = _local_cask_token(name)
        if local and local != token:
            named = run_command([brew, "info", "--cask", "--json=v2", local], timeout=40, quiet=True)
            parsed = _brew_cask(named.get("stdout") or "")
            if parsed:
                return parsed
        formula = run_command([brew, "info", "--json=v2", token], timeout=40, quiet=True)
        return _brew_formula(formula.get("stdout") or "")
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _json_blob(text: str) -> dict[str, Any]:
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end < start:
        return {}
    try:
        parsed = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _brew_cask(text: str) -> dict[str, Any]:
    data = _json_blob(text)
    casks = data.get("casks")
    if not isinstance(casks, list) or not casks:
        return {}
    item = casks[0] if isinstance(casks[0], dict) else {}
    version = str(item.get("version") or "").split(",")[0].strip()
    installed = item.get("installed")
    installed_version = str(installed or "").split(",")[0].strip() if installed else ""
    return {
        "installed": bool(installed_version),
        "version": installed_version,
        "source": "Homebrew" if installed_version else "",
        "availableVersion": version,
        "availableSource": "Homebrew" if version else "",
    }


def _brew_formula(text: str) -> dict[str, Any]:
    data = _json_blob(text)
    formulae = data.get("formulae")
    if not isinstance(formulae, list) or not formulae:
        return {}
    item = formulae[0] if isinstance(formulae[0], dict) else {}
    versions = item.get("versions") if isinstance(item.get("versions"), dict) else {}
    version = str(versions.get("stable") or "").strip()
    installed_rows = item.get("installed") if isinstance(item.get("installed"), list) else []
    installed_version = ""
    if installed_rows and isinstance(installed_rows[0], dict):
        installed_version = str(installed_rows[0].get("version") or "").strip()
    return {
        "installed": bool(installed_version),
        "version": installed_version,
        "source": "Homebrew" if installed_version else "",
        "availableVersion": version,
        "availableSource": "Homebrew" if version else "",
    }


def _winget_program(name: str) -> dict[str, Any]:
    winget = shutil.which("winget")
    if not winget:
        return {}
    catalog = _catalog_program(name)
    flag = "--id" if catalog else "--name"
    query = catalog.winget if catalog else name
    shown = run_command(
        [winget, "show", flag, query, "--accept-source-agreements", "--disable-interactivity"],
        timeout=40,
        quiet=True,
    )
    available = _labelled_version(shown.get("stdout") or "")
    listed = run_command(
        [winget, "list", flag, query, "--accept-source-agreements", "--disable-interactivity"],
        timeout=40,
        quiet=True,
    )
    listed_text = str(listed.get("stdout") or "").casefold()
    installed = query.casefold() in listed_text or name.casefold() in listed_text
    installed_version = _labelled_version(listed.get("stdout") or "") if installed else ""
    return {
        "installed": installed,
        "version": installed_version,
        "source": "winget" if installed else "",
        "availableVersion": available,
        "availableSource": "winget" if available else "",
    }


def _labelled_version(text: str) -> str:
    for line in text.splitlines():
        if line.lower().startswith("version:"):
            return line.split(":", 1)[1].strip()
    return ""


def _linux_program(name: str) -> dict[str, Any]:
    catalog = _catalog_program(name)
    token = catalog.linux if catalog and catalog.linux else _program_token(name)
    flatpak = shutil.which("flatpak")
    if flatpak and catalog and catalog.flatpak:
        listed = run_command([flatpak, "list", "--app", "--columns=application,name,version"], timeout=30, quiet=True)
        for line in str(listed.get("stdout") or "").splitlines():
            parts = line.split("\t")
            if parts and parts[0].strip().casefold() == catalog.flatpak.casefold():
                version = parts[2].strip() if len(parts) > 2 else ""
                return {
                    "installed": True,
                    "version": version,
                    "source": "Flatpak",
                    "availableVersion": version,
                    "availableSource": "Flatpak",
                }
    if flatpak:
        listed = run_command([flatpak, "list", "--app", "--columns=application,name,version"], timeout=30, quiet=True)
        for line in str(listed.get("stdout") or "").splitlines():
            parts = line.split("\t")
            label = parts[1].strip() if len(parts) > 1 else parts[0].strip()
            if token and token in label.casefold().replace(" ", "-"):
                version = parts[2].strip() if len(parts) > 2 else ""
                return {
                    "installed": True,
                    "version": version,
                    "source": "Flatpak",
                    "availableVersion": version,
                    "availableSource": "Flatpak",
                }
    apt = shutil.which("apt-cache")
    if apt and token:
        policy = run_command([apt, "policy", token], timeout=20, quiet=True)
        candidate = ""
        installed = ""
        for line in str(policy.get("stdout") or "").splitlines():
            stripped = line.strip()
            if stripped.startswith("Installed:"):
                installed = stripped.split(":", 1)[1].strip()
            elif stripped.startswith("Candidate:"):
                candidate = stripped.split(":", 1)[1].strip()
        if installed in {"", "(none)"}:
            installed = ""
        if candidate in {"", "(none)"}:
            candidate = ""
        if installed or candidate:
            return {
                "installed": bool(installed),
                "version": installed,
                "source": "apt" if installed else "",
                "availableVersion": candidate,
                "availableSource": "apt" if candidate else "",
            }
    return {}


def is_clean_action(text: str) -> bool:
    """True when the approved action itself is cleaning temporary files."""
    lowered = str(text or "").lower()
    return any(phrase in lowered for phrase in ("temporary file", "temp file", "clean temporary", "clean temp"))


def is_restart_action(text: str) -> bool:
    """True when the approved action is a service restart, not a reboot."""
    lowered = str(text or "").lower()
    if any(phrase in lowered for phrase in ("your mac", "the computer", "the machine", "the pc", "reboot")):
        return False
    return "restart" in lowered and any(word in lowered for word in ("service", "helper", "daemon"))


def is_kernel_action(text: str) -> bool:
    lowered = str(text or "").lower()
    return any(word in lowered for word in ("kernel", "kext", "panic"))


READ_TOOLS = (
    "system_info",
    "check_disk_space",
    "check_network",
    "list_processes",
    "web_search",
    "web_browse",
    "program_status",
    "read_kernel_config",
)

WRITE_TOOLS = (
    "clean_temp_files",
    "restart_service",
    "clear_case_scratch",
    "backup_kernel_config",
    "write_kernel_config",
    "restore_kernel_config",
    "remove_kernel_backup",
)


def allowed_tool_names(agent: str, case: dict | None = None) -> list[str]:
    """Tools one agent may be shown. Agent 1 and Agent 3 never see a write tool."""
    names = list(READ_TOOLS)
    if agent != "agent2":
        return names
    current = case or {}
    task = str(current.get("pendingTask") or "resolve")
    action = " ".join(str(current.get(key) or "") for key in ("action", "actionDetail"))
    names.append("clear_case_scratch")
    if is_clean_action(action):
        names.append("clean_temp_files")
    if is_restart_action(action):
        names.append("restart_service")
    if task == "restore":
        names.append("restore_kernel_config")
    elif task == "remove_backup":
        names.append("remove_kernel_backup")
    elif is_kernel_action(action):
        names.extend(["backup_kernel_config", "write_kernel_config"])
    return names


def definitions_for(agent: str, case: dict | None = None) -> list[dict[str, Any]]:
    """The single tool list for one agent. Denied tools are left out."""
    return [tool_definition(name, TOOL_ACTIVITY.get(name, name)) for name in allowed_tool_names(agent, case)]


def tool_refusal(agent: str, name: str, case: dict | None = None) -> str | None:
    """Why this call must not run, or None when the agent may run it."""
    if name in allowed_tool_names(agent, case):
        return None
    who = {"agent1": "Agent 1", "agent2": "Agent 2", "agent3": "Agent 3"}.get(agent, agent)
    if name in WRITE_TOOLS:
        return f"{who} cannot run {name}."
    return f"{who} does not have a tool named {name}."


TOOL_ACTIVITY = {
    "system_info": "reading system details",
    "check_disk_space": "checking disk space",
    "check_network": "checking the network",
    "list_processes": "looking at running programs",
    "web_search": "searching the web for this error",
    "web_browse": "reading a web page",
    "program_status": "checking whether that program is installed",
    "read_kernel_config": "reading the case kernel configuration",
    "clean_temp_files": "cleaning temporary files",
    "restart_service": "restarting a service",
    "clear_case_scratch": "clearing the case scratch folder",
    "backup_kernel_config": "copying the case kernel configuration",
    "write_kernel_config": "writing the case kernel configuration",
    "restore_kernel_config": "restoring the case kernel configuration",
    "remove_kernel_backup": "removing the case kernel backup",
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
    "program_status": program_status,
    "read_kernel_config": read_kernel_config,
}


# Write tools that change the computer outside this case folder.
# Agent 2 may run one only when that is the approved action and repairs are on.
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
    "program_status": {"name": "Program name"},
    "read_kernel_config": {"folder": "This case's kernel folder"},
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
    except TaskStopped:
        raise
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

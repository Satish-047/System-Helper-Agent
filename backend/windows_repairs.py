"""Repairs Agent 2 can run on Windows after the user approves.

Every repair is a fixed script. The model never supplies a command: Agent 1
picks a repair by name, the user approves that name, and Agent 2 runs it.
A repair that needs an administrator raises the Windows permission prompt.
Nothing changes when the user answers No.
"""

from __future__ import annotations

import base64
import hashlib
import os
import platform
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from activity import note
from tools import run_command

# Windows returns this code when the user answers No to the permission prompt.
DECLINED = 1223

# "wireless" alone also describes mice and headphones, so it needs a second word.
WIFI_WORDS = (
    "wifi",
    "wi-fi",
    "wi fi",
    "wlan",
    "wireless network",
    "wireless adapter",
    "wireless card",
    "wireless connection",
    "wireless driver",
    "wireless lan",
)
PERMISSION = "Answer Yes when Windows asks for permission; the prompt can open behind this window."

# Shared by the Wi-Fi repairs. Written for Windows PowerShell 5.1.
WIFI_HELPERS = r"""
function Wifi { @(Get-NetAdapter -Physical -ErrorAction SilentlyContinue | Where-Object { $_.PhysicalMediaType -match '802\.11' -or $_.InterfaceDescription -match 'Wi-?Fi|Wireless|WLAN|802\.11' }) }
function Connected($found) { @($found | Where-Object { $_.Status -eq 'Up' }).Count -gt 0 }
function Versions($found) { ($found | ForEach-Object { $_.InterfaceDescription + ' (driver ' + $_.DriverVersion + ')' }) -join '; ' }
function WaitForWifi($needUp, $seconds) {
  $deadline = (Get-Date).AddSeconds($seconds)
  do {
    Start-Sleep -Seconds 3
    $found = @(Wifi)
    if ($found.Count -gt 0 -and ((Connected $found) -or -not $needUp)) { break }
  } while ((Get-Date) -lt $deadline)
  $found
}
"""

WIFI_DRIVER = WIFI_HELPERS + r"""
$adapters = @(Wifi)
if ($adapters.Count -eq 0) { throw 'No Wi-Fi adapter was found on this computer.' }
$wasUp = Connected $adapters
Say ('Driver before: ' + (Versions $adapters) + '.')
$installed = 0
try {
  $ids = @()
  foreach ($a in $adapters) { $ids += @((Get-PnpDeviceProperty -InstanceId $a.PnPDeviceID -KeyName 'DEVPKEY_Device_HardwareIds').Data) }
  $session = New-Object -ComObject Microsoft.Update.Session
  $found = $session.CreateUpdateSearcher().Search("IsInstalled=0 and Type='Driver'").Updates
  $wanted = New-Object -ComObject Microsoft.Update.UpdateColl
  foreach ($u in $found) {
    if ($ids -contains $u.DriverHardwareID) {
      if (-not $u.EulaAccepted) { $u.AcceptEula() }
      [void]$wanted.Add($u)
    }
  }
  if ($wanted.Count -eq 0) {
    Say 'Windows Update has no newer driver for this Wi-Fi adapter.'
  } else {
    $downloader = $session.CreateUpdateDownloader()
    $downloader.Updates = $wanted
    [void]$downloader.Download()
    $installer = $session.CreateUpdateInstaller()
    $installer.Updates = $wanted
    $result = $installer.Install()
    if ($result.ResultCode -eq 2 -or $result.ResultCode -eq 3) {
      $installed = $wanted.Count
      foreach ($u in $wanted) { Say ('Installed from Windows Update: ' + $u.Title + '.') }
      if ($result.RebootRequired) { Say 'Restart the computer to finish the driver update.' }
    } else {
      Say ('Windows Update could not install the driver (result ' + $result.ResultCode + ').')
    }
  }
} catch {
  Say ('Windows Update could not be checked: ' + $_.Exception.Message)
}
$reinstalled = $false
if ($installed -eq 0) {
  $pnputil = Join-Path $env:SystemRoot 'System32\pnputil.exe'
  foreach ($a in $adapters) {
    & $pnputil /remove-device $a.PnPDeviceID | Out-Null
    if ($LASTEXITCODE -ne 0 -and $LASTEXITCODE -ne 3010) { throw ('Windows could not remove ' + $a.InterfaceDescription + ' (pnputil code ' + $LASTEXITCODE + ').') }
  }
  & $pnputil /scan-devices | Out-Null
  $reinstalled = $true
}
$now = @(WaitForWifi $wasUp 60)
if ($now.Count -eq 0) { throw 'Windows has not brought the Wi-Fi adapter back yet. Restart the computer to finish.' }
if ($reinstalled) { Say 'The Wi-Fi adapter was removed and Windows installed its driver again.' }
Say ('Driver now: ' + (Versions $now) + '.')
if ($wasUp -and -not (Connected $now)) { Say 'Wi-Fi has not reconnected yet.' }
$status = 'ok'
"""

WIFI_RESTART = WIFI_HELPERS + r"""
$adapters = @(Wifi)
if ($adapters.Count -eq 0) { throw 'No Wi-Fi adapter was found on this computer.' }
$wasUp = Connected $adapters
foreach ($a in $adapters) {
  Restart-NetAdapter -Name $a.Name -Confirm:$false
  Say ('Restarted ' + $a.InterfaceDescription + '.')
}
$now = @(WaitForWifi $wasUp 40)
if ($wasUp) {
  if (Connected $now) { Say 'Wi-Fi is connected again.' } else { Say 'Wi-Fi has not reconnected yet.' }
}
$status = 'ok'
"""

NETWORK_RESET = r"""
$netsh = Join-Path $env:SystemRoot 'System32\netsh.exe'
& $netsh winsock reset | Out-Null
if ($LASTEXITCODE -ne 0) { throw ('Windows could not reset the network sockets (netsh code ' + $LASTEXITCODE + ').') }
Say 'The network sockets were reset.'
& $netsh int ip reset | Out-Null
if ($LASTEXITCODE -eq 0) { Say 'The TCP/IP settings were reset.' } else { Say ('Windows reported a problem while resetting the TCP/IP settings (netsh code ' + $LASTEXITCODE + ').') }
& (Join-Path $env:SystemRoot 'System32\ipconfig.exe') /flushdns | Out-Null
if ($LASTEXITCODE -eq 0) { Say 'The DNS cache was cleared.' }
Say 'Restart the computer to finish the reset.'
$status = 'ok'
"""


@dataclass(frozen=True)
class Repair:
    key: str
    title: str
    detail: str
    activity: str
    done: str
    script: str = ""
    command: tuple[str, ...] = ()
    timeout: int = 120

    @property
    def admin(self) -> bool:
        return bool(self.script)


REPAIRS = (
    Repair(
        key="wifi_driver",
        title="Repair the Wi-Fi driver",
        detail=(
            "Windows will ask for administrator permission. System Helper then asks Windows Update "
            "for a newer driver for the Wi-Fi adapter and installs it. If there is none, it removes "
            "the adapter so Windows installs its driver again. Wi-Fi disconnects for up to a minute "
            "and the repair can take several minutes."
        ),
        activity=f"repairing the Wi-Fi driver. {PERMISSION}",
        done="The Wi-Fi driver repair finished.",
        script=WIFI_DRIVER,
        timeout=900,
    ),
    Repair(
        key="wifi_restart",
        title="Restart the Wi-Fi adapter",
        detail=(
            "Windows will ask for administrator permission. The Wi-Fi adapter is switched off and "
            "on again. Wi-Fi disconnects for a few seconds."
        ),
        activity=f"restarting the Wi-Fi adapter. {PERMISSION}",
        done="The Wi-Fi adapter was restarted.",
        script=WIFI_RESTART,
    ),
    Repair(
        key="network_reset",
        title="Reset network settings",
        detail=(
            "Windows will ask for administrator permission. The network sockets and TCP/IP settings "
            "are reset and the DNS cache is cleared. A manually set IP address is removed, and the "
            "computer must be restarted afterwards."
        ),
        activity=f"resetting network settings. {PERMISSION}",
        done="Network settings were reset.",
        script=NETWORK_RESET,
    ),
    Repair(
        key="dns_flush",
        title="Clear the DNS cache",
        detail="The saved website addresses are cleared. No administrator permission is needed.",
        activity="clearing the DNS cache",
        done="The DNS cache was cleared.",
        command=("ipconfig", "/flushdns"),
        timeout=30,
    ),
)

BY_KEY = {repair.key: repair for repair in REPAIRS}


def is_windows() -> bool:
    return platform.system() == "Windows"


def titles() -> list[str]:
    """The names Agent 1 may put in a proposed action."""
    return [repair.title for repair in REPAIRS]


def find(text: str) -> Repair | None:
    """Return the repair this text asks for, or None when it names none of them."""
    lowered = " ".join(str(text or "").lower().split())
    if not lowered:
        return None
    for repair in REPAIRS:
        if repair.title.lower() in lowered:
            return repair
    wifi = any(word in lowered for word in WIFI_WORDS)
    adapter = wifi or any(word in lowered for word in ("network adapter", "network card", "network driver"))
    if "driver" in lowered and adapter:
        return BY_KEY["wifi_driver"]
    if "dns" in lowered and any(word in lowered for word in ("flush", "clear", "cache", "reset")):
        return BY_KEY["dns_flush"]
    network = adapter or any(word in lowered for word in ("network", "internet", "tcp/ip"))
    if "winsock" in lowered:
        return BY_KEY["network_reset"]
    if "reset" in lowered and network and any(word in lowered for word in ("settings", "stack", "tcp", "configuration")):
        return BY_KEY["network_reset"]
    restart = ("restart", "re-enable", "reenable", "disable and enable", "off and on", "reset")
    if adapter and any(word in lowered for word in restart):
        return BY_KEY["wifi_restart"]
    if wifi and "configuration" in lowered:
        return BY_KEY["wifi_restart"]
    return None


def run(repair: Repair) -> dict[str, Any]:
    """Run one approved repair and say plainly what happened."""
    note(f"Agent 2 · {repair.activity}", "Agent 2 · Applying")
    if not repair.admin:
        result = run_command([_system_tool(repair.command[0]), *repair.command[1:]], timeout=repair.timeout)
        if result.get("ok"):
            return _outcome(True, repair.done, [repair.done])
        reason = result.get("stderr") or result.get("error") or result.get("stdout") or "Windows gave no reason."
        return _outcome(False, f"{repair.title} did not run. {reason}", [str(reason)])
    return _run_as_administrator(repair)


def _run_as_administrator(repair: Repair) -> dict[str, Any]:
    folder = Path(tempfile.mkdtemp(prefix="system-helper-"))
    report = folder / "result.txt"
    script = folder / "repair.ps1"
    try:
        # The report is created here first so this account still owns it and
        # can read it back. A file created by the administrator run could not
        # be read from this side.
        report.write_text("", encoding="utf-8")
        script.write_text(wrap(repair.script, report), encoding="utf-8")
        result = run_command(
            [powershell(), "-NoProfile", "-NonInteractive", "-EncodedCommand", encode(elevate(script))],
            timeout=repair.timeout,
        )
        lines, status = read_report(report)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    if status == "ok":
        return _outcome(True, repair.done, lines or [repair.done])
    if status is not None:
        reason = lines[-1] if lines else "Windows gave no reason."
        return _outcome(False, f"{repair.title} did not finish. {reason}", lines)
    if result.get("returncode") == DECLINED:
        text = "Windows did not give administrator permission, so nothing was changed."
        return _outcome(False, text, [text])
    if "timed out" in str(result.get("error") or ""):
        text = f"{repair.title} is taking longer than expected and may still be running."
        return _outcome(False, text, [text])
    reason = result.get("stdout") or result.get("stderr") or result.get("error") or "Windows gave no reason."
    return _outcome(False, f"{repair.title} could not start. {reason}", [str(reason)])


def wrap(body: str, report: Path) -> str:
    """The script that runs as administrator. It writes each line and a final status to the report."""
    return (
        "$ErrorActionPreference = 'Stop'\n"
        f"$report = {quote(str(report))}\n"
        "$lines = New-Object System.Collections.Generic.List[string]\n"
        "function Say($text) { $lines.Add([string]$text) }\n"
        "$status = 'failed'\n"
        "try {\n"
        f"{body.strip()}\n"
        "} catch {\n"
        "  Say $_.Exception.Message\n"
        "}\n"
        "$lines.Add('STATUS:' + $status)\n"
        "[System.IO.File]::WriteAllLines($report, $lines, (New-Object System.Text.UTF8Encoding($false)))\n"
    )


def launcher(script: Path) -> str:
    """The short command Windows shows in its permission prompt.

    It runs the repair script only when the file still has the content that
    was written, so nothing else can be swapped in between the approval and
    the run. The script is read as text, so the PowerShell execution policy
    for script files does not block it.
    """
    digest = hashlib.sha256(script.read_bytes()).hexdigest().upper()
    return (
        f"$bytes = [System.IO.File]::ReadAllBytes({quote(str(script))})\n"
        "$hash = [System.BitConverter]::ToString([System.Security.Cryptography.SHA256]::Create().ComputeHash($bytes)).Replace('-', '')\n"
        f"if ($hash -ne '{digest}') {{ exit 87 }}\n"
        "& ([scriptblock]::Create([System.Text.Encoding]::UTF8.GetString($bytes)))\n"
    )


def elevate(script: Path) -> str:
    """Ask Windows to run the launcher as administrator and wait for it."""
    arguments = f"-NoProfile -NonInteractive -EncodedCommand {encode(launcher(script))}"
    return (
        "$ErrorActionPreference = 'Stop'\n"
        "try {\n"
        "  $exe = Join-Path $env:SystemRoot 'System32\\WindowsPowerShell\\v1.0\\powershell.exe'\n"
        f"  $process = Start-Process -FilePath $exe -ArgumentList '{arguments}' -Verb RunAs -WindowStyle Hidden -Wait -PassThru\n"
        "  exit $process.ExitCode\n"
        "} catch {\n"
        "  Write-Output $_.Exception.Message\n"
        f"  exit {DECLINED}\n"
        "}\n"
    )


def read_report(report: Path) -> tuple[list[str], str | None]:
    """Return the lines the repair wrote and its status. An empty report means it never ran."""
    try:
        text = report.read_text(encoding="utf-8-sig")
    except OSError:
        return [], None
    lines = []
    status = None
    for raw in text.splitlines():
        line = " ".join(raw.split())
        if line.startswith("STATUS:"):
            status = line[len("STATUS:"):].strip() or "failed"
        elif line:
            lines.append(line[:300])
    if status is None and lines:
        status = "failed"
    return lines[:12], status


def encode(script: str) -> str:
    """PowerShell reads an encoded command as base64 of UTF-16 text."""
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def quote(text: str) -> str:
    """A PowerShell single-quoted string."""
    return "'" + text.replace("'", "''") + "'"


def powershell() -> str:
    return os.path.join(_system_root(), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")


def _system_tool(name: str) -> str:
    return os.path.join(_system_root(), "System32", f"{name}.exe")


def _system_root() -> str:
    return os.environ.get("SystemRoot") or r"C:\Windows"


def _outcome(ok: bool, message: str, lines: list[str]) -> dict[str, Any]:
    return {
        "ok": ok,
        "changed": ok,
        "tool": "perform_approved",
        "removed": 0,
        "message": message,
        "lines": lines,
    }

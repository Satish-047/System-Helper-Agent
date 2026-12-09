"""Run one approved change on this computer.

Agent 2 calls this after the user approves. An uninstall uses this system's
own rules rather than one shared command:

* macOS quits the app, moves it to the Trash, removes the files that belong
  to it across this account's Library, and clears the matching Homebrew cask.
* Windows quits the app, puts it in the Recycle Bin, removes Start menu
  shortcuts and this account's roaming/local/shared data, and deletes the
  uninstall registry entry. winget, Chocolatey, or Scoop finishes the job
  when it knows the app. Homebrew is not used on Windows.
* Linux quits the app, moves it to the Trash, removes its .desktop launcher
  and this account's config, cache, state, and Flatpak data, and lets
  Flatpak, snap, or the distribution package manager remove the package
  without a password prompt.

An install uses Homebrew on macOS, winget/Chocolatey/Scoop on Windows, and
Flatpak, snap, or the distribution package manager on Linux. Homebrew is
never used on Windows or Linux. A package-manager record whose application
files are gone is installed again, and that is not reported as done until
the application is present. A Dock or appearance change uses this account's
settings. Nothing here asks for a password or calls sudo unless this
account can already do so without one.

On Windows an approved network or Wi-Fi driver repair runs from
windows_repairs. Those repairs raise the Windows permission prompt.
"""

from __future__ import annotations

import base64
import os
import platform
import plistlib
import re
import shutil
import time
from pathlib import Path
from typing import Any

import windows_repairs
from activity import console, note
from proof import repairs_enabled
from tools import run_command

BLOCKED_NAMES = {
    "app",
    "application",
    "applications",
    "bin",
    "dock",
    "finder",
    "helper",
    "home",
    "library",
    "mac",
    "macos",
    "program",
    "root",
    "safari",
    "settings",
    "software",
    "system",
    "system helper",
    "terminal",
    "trash",
    "user",
    "usr",
}
FILE_WORDS = ("temporary", "temp file", "cache", "docker", "kernel", "log file")

# A vendor name alone would match every product that vendor made, so it is
# never used to delete a folder.
VENDOR_NAMES = {
    "adobe",
    "apple",
    "autodesk",
    "google",
    "jetbrains",
    "microsoft",
    "mozilla",
    "oracle",
}

# Every place this account's app data lives. The whole list is checked for the
# app name and its bundle identifier, so helper caches, sandbox containers,
# saved window state, login agents, and web storage do not survive the app.
SUPPORT_FOLDERS = (
    "Application Support",
    "Application Support/CrashReporter",
    "Autosave Information",
    "Caches",
    "Containers",
    "Cookies",
    "Group Containers",
    "HTTPStorages",
    "LaunchAgents",
    "Logs",
    "Logs/DiagnosticReports",
    "Preferences",
    "Preferences/ByHost",
    "Saved Application State",
    "WebKit",
    "Application Scripts",
    "Internet Plug-Ins",
    "PreferencePanes",
    "QuickLook",
    "Services",
    "Input Methods",
    "Audio/Plug-Ins",
    "Audio/Plug-Ins/Components",
    "Audio/Plug-Ins/HAL",
    "Audio/Plug-Ins/VST",
    "Audio/Plug-Ins/VST3",
)


def perform_approved(case: dict) -> dict[str, Any] | None:
    """Carry out the approved action. Return None when it is not one of these changes."""
    console("Agent 2", f"step perform_approved action={case.get('action')!r} detail={case.get('actionDetail')!r}")
    if not repairs_enabled():
        console("Agent 2", "step perform_approved skipped because repairs are disabled")
        return None
    if windows_repairs.is_windows():
        # Only the approved action chooses a Windows repair, never the report.
        repair = windows_repairs.find(str(case.get("action") or ""))
        if repair is not None:
            console("Agent 2", f"step windows repair key={repair.key} title={repair.title!r}")
            return windows_repairs.run(repair)
    fields = [str(case.get(key) or "") for key in ("action", "actionDetail", "report")]
    source = next((field for field in fields if _kind(field)), " ".join(fields))
    kind = _kind(source)
    console(
        "Agent 2",
        f"step dispatch kind={kind!r} source={source!r} target={_target_name(source)!r} package={_package_name(source)!r}",
    )
    if kind == "uninstall":
        return uninstall_application(case, _target_name(source))
    if kind == "install":
        return install_package(_target_name(source) or source)
    if kind == "appearance":
        return set_appearance(source)
    return None


def uninstall_application(case: dict, name: str) -> dict[str, Any]:
    """Remove an app and the files it owns on macOS, Windows, or Linux."""
    target = _clean_name(name)
    if target.lower() in BLOCKED_NAMES or len(target) < 3:
        return _done(False, "The application name is too broad, so nothing was removed.", [])
    system = _system(case)
    note(f"Agent 2 · uninstalling {target} on {system}", "Agent 2 · Applying")
    if system == "Windows":
        return _uninstall_windows(case, target)
    if system == "Linux":
        return _uninstall_linux(case, target)
    return _uninstall_macos(case, target)


def _uninstall_macos(case: dict, target: str) -> dict[str, Any]:
    """Quit the app, move it to the Trash, and remove its files end to end."""
    apps = _matching_apps(case, target)
    # A cask stays registered even when its .app was found first, so look for
    # one whenever this is a real uninstall rather than a sandboxed test run.
    casks = [] if case.get("appRoots") else _matching_casks(target)
    details = [(app, _bundle_infos(app)) for app in apps]
    # The .app can already be gone while its preferences, caches, and support
    # files are still in Library. Those still belong to this uninstall.
    if not details:
        details = [(Path(target + ".app"), [])]
    if not apps and not casks and not _leftover_paths(case, details):
        return _done(False, f"{target} is not installed, so nothing was removed.", [])
    if apps:
        _quit_running(details)
    trash = _trash_dir(case)
    trash.mkdir(parents=True, exist_ok=True)
    moved: list[str] = []
    blocked: list[str] = []
    for app, _infos in details:
        if not app.exists():
            continue
        outcome = _move_to_trash(app, trash)
        if outcome == "moved":
            moved.append(app.name)
            note(f"Moved {app.name} to the Trash")
        else:
            blocked.append(app.name)
            note(outcome)
    removed_support = _remove_support_files(case, details)
    _brew_ok, brew_lines, brew_removed = _remove_casks(casks)
    remaining = [path for path in _leftover_paths(case, details) if path.exists()]
    if remaining:
        note("Agent 2 · verifying the uninstall; some files are still there", "Agent 2 · Verifying")
        forced = _force_remove(remaining)
        removed_support.extend(forced)
        remaining = [path for path in remaining if path.exists() or path.is_symlink()]
    casks_left = [] if case.get("appRoots") else _matching_casks(target)
    lines = [f"Moved to Trash: {item}" for item in moved]
    lines.extend(f"Removed {item}" for item in removed_support)
    lines.extend(brew_lines)
    lines.extend(f"macOS kept {item} because this account cannot change it." for item in blocked)
    if remaining:
        lines.append("This Mac still has: " + ", ".join(str(path) for path in remaining[:5]))
    if casks_left:
        lines.append("Homebrew still lists " + ", ".join(casks_left) + ".")
    verified = not remaining and not casks_left
    if not moved and not removed_support and not brew_removed:
        message = f"{target} is still installed. " + " ".join(lines)
        return _done(False, message.strip(), lines, verified=False, leftovers=[str(item) for item in remaining])
    message = f"Uninstalled {target}. " + " ".join(lines)
    if not verified:
        message += " The final check found something and the fallback could not remove it, so it was left in place."
    return _done(
        True,
        message,
        lines,
        removed=len(moved) + len(removed_support) + brew_removed,
        verified=verified,
        leftovers=[str(item) for item in remaining],
    )


def _uninstall_windows(case: dict, target: str) -> dict[str, Any]:
    """Remove a Windows app: files, Start menu, registry entries, and package record.

    Homebrew is never used here. winget, Chocolatey, or Scoop is used when it
    knows the app; otherwise the install folder and this account's settings
    are removed and the app is put in the Recycle Bin.
    """
    installs = _windows_installs(case, target)
    manager, package = _windows_manager(target)
    if not installs and not manager and not _windows_settings_paths(case, target):
        return _done(False, f"{target} is not installed for this account, so nothing was removed.", [])
    _quit_windows(installs)
    moved, blocked = _windows_recycle(case, installs)
    removed_settings = _windows_settings(case, target)
    registry = _windows_registry(target) if not case.get("appRoots") else []
    manager_line, manager_removed = _windows_package_uninstall(manager, package, case)
    remaining = [path for path in installs if path.exists()]
    remaining += [path for path in _windows_settings_paths(case, target) if path.exists()]
    if remaining:
        note("Agent 2 · verifying the uninstall; some files are still there", "Agent 2 · Verifying")
        forced = _force_remove(remaining)
        removed_settings.extend(forced)
        remaining = [path for path in remaining if path.exists()]
    registry_left = _windows_registry_left(target) if not case.get("appRoots") else []
    if registry_left:
        note("Agent 2 · asking Windows for permission to remove the system entry", "Agent 2 · Verifying")
        _windows_root_registry(target)
        registry_left = _windows_registry_left(target)
    manager_left = []
    if manager and not case.get("appRoots"):
        found_again, _ = _windows_manager(target)
        manager_left = [found_again] if found_again else []
    lines = [f"Removed to the Recycle Bin: {item}" for item in moved]
    lines.extend(f"Removed {item}" for item in removed_settings)
    lines.extend(registry)
    if manager_line:
        lines.append(manager_line)
    lines.extend(f"Windows kept {item} because this account cannot change it." for item in blocked)
    if remaining:
        lines.append("Windows still has: " + ", ".join(str(path) for path in remaining[:5]))
    if registry_left:
        lines.append("Windows still lists the system entry: " + ", ".join(registry_left[:5]))
    if manager_left:
        lines.append("Windows still lists the app in " + manager_left[0] + ".")
    verified = not remaining and not registry_left and not manager_left
    if not moved and not removed_settings and not registry and not manager_removed:
        message = f"{target} is still installed. " + " ".join(lines)
        return _done(False, message.strip(), lines, verified=False, leftovers=[str(item) for item in remaining])
    message = f"Uninstalled {target}. " + " ".join(lines)
    if not verified:
        message += " The final check found something and the fallback could not remove it, so it was left in place."
    return _done(
        True,
        message,
        lines,
        removed=len(moved) + len(removed_settings) + len(registry) + manager_removed,
        verified=verified,
        leftovers=[str(item) for item in remaining],
    )


def _uninstall_linux(case: dict, target: str) -> dict[str, Any]:
    """Remove a Linux app: launcher, AppImage, this account's settings, and package.

    System packages need administrator permission, so a package is removed only
    when this account can already do that without a password prompt.
    """
    installs = _linux_installs(case, target)
    manager, package = _linux_manager(target)
    if (
        not installs
        and not manager
        and not _linux_desktop_entries(case, target)
        and not _linux_settings_paths(case, target, None)
    ):
        return _done(False, f"{target} is not installed for this account, so nothing was removed.", [])
    _quit_linux(installs)
    trash = _trash_dir(case)
    trash.mkdir(parents=True, exist_ok=True)
    moved, blocked = _linux_move(case, installs, trash)
    removed_settings = _linux_settings(case, target, package if manager == "Flatpak" else None)
    desktop = _linux_desktop_entries(case, target)
    removed_desktop = _remove_paths(desktop)
    manager_line, manager_removed = _linux_package_uninstall(manager, package)
    remaining = [path for path in installs if path.exists()]
    remaining += [path for path in _linux_settings_paths(case, target, package if manager == "Flatpak" else None) if path.exists()]
    remaining += [path for path in desktop if path.exists()]
    if remaining:
        note("Agent 2 · verifying the uninstall; some files are still there", "Agent 2 · Verifying")
        forced = _force_remove(remaining)
        removed_desktop.extend(forced)
        remaining = [path for path in remaining if path.exists()]
    lines = [f"Moved to Trash: {item}" for item in moved]
    lines.extend(f"Removed {item}" for item in removed_desktop)
    lines.extend(f"Removed {item}" for item in removed_settings)
    if manager_line:
        lines.append(manager_line)
    lines.extend(f"Linux kept {item} because this account needs administrator permission." for item in blocked)
    if remaining:
        lines.append("Linux still has: " + ", ".join(str(path) for path in remaining[:5]))
    verified = not remaining
    if not moved and not removed_settings and not removed_desktop and not manager_removed:
        message = f"{target} is still installed. " + " ".join(lines)
        return _done(False, message.strip(), lines, verified=False, leftovers=[str(item) for item in remaining])
    message = f"Uninstalled {target}. " + " ".join(lines)
    if not verified:
        message += " The final check found something and the fallback could not remove it, so it was left in place."
    return _done(
        True,
        message,
        lines,
        removed=len(moved) + len(removed_settings) + len(removed_desktop) + manager_removed,
        verified=verified,
        leftovers=[str(item) for item in remaining],
    )


def install_package(name: str) -> dict[str, Any]:
    """Install one app with this system's package manager.

    Homebrew and Linux package names are one token, so "Microsoft PowerPoint"
    becomes microsoft-powerpoint. Windows winget matches the program's own name.
    """
    system = _system({})
    if system == "Windows":
        token = _display_name(name)
    else:
        token = _package_name(name) if " " in str(name) else _clean_token(name)
    if not token:
        return _done(False, "The package name is not one package, so nothing was installed.", [])
    if system == "Windows":
        return _install_windows(token)
    if system == "Linux":
        return _install_linux(token)
    brew = shutil.which("brew")
    if not brew:
        return _done(False, "Homebrew is not installed, so the package was not installed.", [])
    return _install_with_homebrew(brew, token.lower())


def _install_with_homebrew(brew: str, token: str) -> dict[str, Any]:
    """Install a Homebrew formula, or a cask when the application is missing.

    Homebrew's own update is turned off for this command. A failed install was
    reporting the tap update and the list of new formulae instead of the package.

    `brew install` exits successfully when the cask record remains after the
    .app was removed. Spotify was in that state: Homebrew said it was
    installed, and Applications had no Spotify.app. A broken app link is
    reinstalled instead of being reported as done.
    """
    saved = {key: os.environ.get(key) for key in ("HOMEBREW_NO_AUTO_UPDATE", "HOMEBREW_NO_ENV_HINTS")}
    os.environ["HOMEBREW_NO_AUTO_UPDATE"] = "1"
    os.environ["HOMEBREW_NO_ENV_HINTS"] = "1"
    try:
        return _homebrew_install(brew, token)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _homebrew_install(brew: str, token: str) -> dict[str, Any]:
    info = run_command([brew, "info", "--cask", token], timeout=60, quiet=True)
    if info.get("ok") and str(info.get("stdout") or "").strip():
        root = _caskroom_root(brew)
        installed = (root / token).is_dir()
        if installed and not _cask_app_missing(root, token):
            return _done(True, f"{token} is already installed with Homebrew.", [f"{token} is already installed."], verified=True)
        action = "reinstall" if installed else "install"
        verb = "reinstalling" if action == "reinstall" else "installing"
        note(f"Agent 2 · {verb} {token} with Homebrew", "Agent 2 · Applying")
        result = run_command([brew, action, "--cask", token], timeout=600)
        if result.get("ok") and not _cask_app_missing(root, token):
            message = f"Installed {token} with Homebrew."
            return _done(True, message, _brew_lines(result) or [message], verified=True)
        detail = _command_text(result) or "Homebrew did not install it."
        if _cask_app_missing(root, token):
            detail = f"Homebrew left {token} without its application. {detail}".strip()
        return _done(False, f"{token} was not installed. {detail}", [detail])
    note(f"Agent 2 · installing {token} with Homebrew", "Agent 2 · Applying")
    result = run_command([brew, "install", token], timeout=600)
    if result.get("ok"):
        message = f"Installed {token} with Homebrew."
        return _done(True, message, _brew_lines(result) or [message], verified=True)
    detail = _command_text(result) or "Homebrew did not install it."
    return _done(False, f"{token} was not installed. {detail}", [detail])


def _caskroom_root(brew: str) -> Path:
    result = run_command([brew, "--prefix"], timeout=15, quiet=True)
    lines = [line.strip() for line in str(result.get("stdout") or "").splitlines() if line.strip()]
    if result.get("ok") and lines:
        return Path(lines[-1]) / "Caskroom"
    return Path("/opt/homebrew/Caskroom")


def _cask_app_missing(root: Path, token: str) -> bool:
    """True when this cask's application link does not point at a real app."""
    folder = root / token
    if not folder.is_dir():
        return False
    apps = [path for path in folder.rglob("*") if path.name.endswith(".app")]
    if not apps:
        return False
    return any(not path.exists() for path in apps)


def _brew_lines(result: dict[str, Any]) -> list[str]:
    text = "\n".join(part for part in (result.get("stdout"), result.get("stderr")) if part)
    return [line.strip() for line in text.splitlines() if line.strip()][:8]


def _command_text(result: dict[str, Any]) -> str:
    parts = [result.get("stderr"), result.get("stdout"), result.get("error")]
    return " ".join(" ".join(str(part).split()) for part in parts if part)[:500]


def _install_windows(token: str) -> dict[str, Any]:
    """winget, then Chocolatey, then Scoop. Homebrew is not used on Windows.

    A manager that still lists the package after its program files are gone
    is told to install it again. A successful exit code is not enough when
    those files are still missing.
    """
    tools = _windows_tools()
    if not tools:
        return _done(False, "winget, Chocolatey, and Scoop are not installed, so nothing was installed.", [])
    listed = _windows_manager(token)[0]
    state = _windows_program_state(token)
    if state == "present" or (listed and state == "unknown"):
        who = listed or "Windows"
        return _done(True, f"{token} is already installed with {who}.", [f"{token} is already installed."], verified=True)
    force = listed if listed and state in {"broken", "absent"} else None
    chosen = [item for item in tools if item[0] == force] if force else tools
    errors: list[str] = []
    for manager, tool in chosen or tools:
        command = _windows_install_argv(tool, manager, token, force=manager == force)
        verb = "reinstalling" if manager == force else "installing"
        note(f"Agent 2 · {verb} {token} with {manager}", "Agent 2 · Applying")
        result = run_command(command, timeout=600)
        state = _windows_program_state(token)
        stale_missing = manager == force and state == "absent"
        if result.get("ok") and state != "broken" and not stale_missing:
            message = f"Installed {token} with {manager}."
            return _done(True, message, _brew_lines(result) or [message], verified=True)
        if state == "broken" or stale_missing:
            detail = f"{manager} left {token} without its program files."
        else:
            detail = _command_text(result) or f"{manager} did not install it."
        errors.append(detail)
        if force:
            break
    detail = errors[-1] if errors else "No package manager installed it."
    return _done(False, f"{token} was not installed. {detail}", errors[-8:] or [detail], verified=False)


def _windows_tools() -> list[tuple[str, str]]:
    found = []
    for manager, binary in (("winget", "winget"), ("Chocolatey", "choco"), ("Scoop", "scoop")):
        tool = shutil.which(binary)
        if tool:
            found.append((manager, tool))
    return found


def _windows_install_argv(tool: str, manager: str, token: str, force: bool) -> list[str]:
    package = token.casefold()
    if manager == "winget":
        command = [tool, "install", "--name", token, "--silent", "--accept-package-agreements", "--accept-source-agreements", "--disable-interactivity"]
        if force:
            command.append("--force")
        return command
    if manager == "Chocolatey":
        command = [tool, "install", "-y", package]
        if force:
            command.append("--force")
        return command
    if force:
        return [tool, "reset", package]
    return [tool, "install", package]


def _windows_program_roots() -> list[Path]:
    roots: list[Path] = []
    for key in ("ProgramFiles", "ProgramFiles(x86)"):
        raw = os.environ.get(key, "").strip()
        if raw and Path(raw).is_dir():
            roots.append(Path(raw))
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if local:
        base = Path(local)
        for extra in (base / "Programs", base / "Microsoft" / "WinGet" / "Packages", base):
            if extra.is_dir() and extra not in roots:
                roots.append(extra)
    return roots


def _windows_program_state(token: str) -> str:
    """'present', 'broken', 'absent', or 'unknown' when Program Files cannot be seen."""
    roots = _windows_program_roots()
    if not roots:
        return "unknown"
    needle = token.casefold()
    found_dir = False
    for root in roots:
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for child in children:
            if needle not in child.name.casefold():
                continue
            if _dir_has_program(child):
                return "present"
            found_dir = True
    return "broken" if found_dir else "absent"


def _dir_has_program(path: Path) -> bool:
    suffixes = {".exe", ".bat", ".cmd", ".com"}
    if path.is_symlink() or path.is_file():
        return path.exists() and path.suffix.casefold() in suffixes
    if not path.is_dir():
        return False
    try:
        candidates = list(path.glob("*"))
    except OSError:
        return False
    for child in list(candidates):
        if child.is_dir():
            try:
                candidates.extend(child.glob("*"))
            except OSError:
                continue
    return any(item.suffix.casefold() in suffixes and item.exists() for item in candidates)


def _install_linux(token: str) -> dict[str, Any]:
    """Flatpak for one account, then snap or the distribution package manager.

    Homebrew is not used. A listed package whose files are gone is installed
    again, and success requires those files to be present afterwards.
    """
    errors: list[str] = []
    flatpak = shutil.which("flatpak")
    if flatpak:
        result = _install_flatpak(flatpak, token)
        if result is not None:
            if result.get("ok"):
                return result
            errors.append(str(result.get("message") or "Flatpak did not install it."))
    snap = shutil.which("snap")
    tool = _linux_package_tool()
    privileged = _sudo_ready() if snap or tool else False
    if snap and privileged:
        result = _install_snap(snap, token)
        if result is not None and result.get("ok"):
            return result
        if result is not None:
            errors.append(str(result.get("message") or "snap did not install it."))
    if tool and privileged:
        result = _install_distro(tool[0], token)
        if result.get("ok"):
            return result
        errors.append(str(result.get("message") or f"{tool[0]} did not install it."))
    if errors:
        return _done(False, errors[-1], errors[-8:], verified=False)
    return _done(False, "No package manager that can install without a password prompt was found, so nothing was installed.", [])


def _install_flatpak(flatpak: str, token: str) -> dict[str, Any] | None:
    app_id, listed = _flatpak_choice(flatpak, token)
    if not app_id:
        return None
    location = _flatpak_location(flatpak, app_id) if listed else None
    if listed and location is not None and location.is_dir():
        return _done(True, f"{token} is already installed with Flatpak.", [f"{app_id} is already installed."], verified=True)
    reinstall = listed and (location is None or not location.is_dir())
    verb = "reinstalling" if reinstall else "installing"
    note(f"Agent 2 · {verb} {token} with Flatpak", "Agent 2 · Applying")
    command = [flatpak, "install", "--user", "-y"]
    if reinstall:
        command.append("--reinstall")
    command.append(app_id)
    result = run_command(command, timeout=600)
    location = _flatpak_location(flatpak, app_id)
    if location is not None and not location.is_dir():
        detail = f"Flatpak left {token} without its application."
        return _done(False, f"{token} was not installed. {detail}", [detail], verified=False)
    if reinstall and (location is None or not location.is_dir()):
        detail = f"Flatpak left {token} without its application."
        return _done(False, f"{token} was not installed. {detail}", [detail], verified=False)
    if result.get("ok"):
        message = f"Installed {token} with Flatpak."
        return _done(True, message, _brew_lines(result) or [message], verified=True)
    detail = _command_text(result) or "Flatpak did not install it."
    return _done(False, f"{token} was not installed. {detail}", [detail])


def _flatpak_choice(flatpak: str, token: str) -> tuple[str | None, bool]:
    listed = run_command([flatpak, "list", "--app", "--columns=application,name"], timeout=60, quiet=True)
    text = str(listed.get("stdout") or "")
    if "." in token:
        return token, token.casefold() in text.casefold()
    found = _match_flatpak(text, token)
    if found:
        return found, True
    search = run_command([flatpak, "search", "--columns=application,name", token], timeout=60, quiet=True)
    return _match_flatpak(str(search.get("stdout") or ""), token), False


def _match_flatpak(text: str, token: str) -> str | None:
    needle = token.casefold()
    partial = None
    for line in text.splitlines():
        parts = re.split(r"\t+", line.strip())
        if len(parts) == 1:
            parts = line.split()
        if not parts:
            continue
        app_id = parts[0].strip()
        if "." not in app_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}", app_id):
            continue
        label = parts[1].strip() if len(parts) > 1 else ""
        pieces = [part.casefold() for part in app_id.split(".")]
        if needle == label.casefold() or needle == app_id.casefold() or needle in pieces:
            return app_id
        if needle in label.casefold() and partial is None:
            partial = app_id
    return partial


def _flatpak_location(flatpak: str, app_id: str) -> Path | None:
    for command in (
        [flatpak, "info", "--user", "--show-location", app_id],
        [flatpak, "info", "--show-location", app_id],
    ):
        result = run_command(command, timeout=30, quiet=True)
        lines = [line.strip() for line in str(result.get("stdout") or "").splitlines() if line.strip()]
        if lines:
            return Path(lines[-1])
    return None


def _install_snap(snap: str, token: str) -> dict[str, Any]:
    package = token.casefold()
    listed = run_command([snap, "list"], timeout=60, quiet=True)
    known = False
    if listed.get("ok"):
        for line in str(listed.get("stdout") or "").splitlines()[1:]:
            parts = line.split()
            if parts and parts[0].casefold() == package:
                known = True
                break
    if known and _snap_installed(package):
        return _done(True, f"{token} is already installed with snap.", [f"{package} is already installed."], verified=True)
    reinstall = known and not _snap_installed(package)
    if reinstall:
        note(f"Agent 2 · reinstalling {token} with snap", "Agent 2 · Applying")
        removed = run_command(["sudo", "-n", snap, "remove", package], timeout=600)
        if not removed.get("ok"):
            detail = _command_text(removed) or "snap could not reinstall it."
            return _done(False, f"{token} was not installed. {detail}", [detail])
    note(f"Agent 2 · installing {token} with snap", "Agent 2 · Applying")
    result = run_command(["sudo", "-n", snap, "install", package], timeout=600)
    if _snap_broken(package) or (reinstall and not _snap_installed(package)):
        detail = f"snap left {token} without its application."
        return _done(False, f"{token} was not installed. {detail}", [detail], verified=False)
    if result.get("ok"):
        message = f"Installed {token} with snap."
        return _done(True, message, _brew_lines(result) or [message], verified=True)
    detail = _command_text(result) or "snap did not install it."
    return _done(False, f"{token} was not installed. {detail}", [detail])


def _snap_paths(package: str) -> tuple[Path, Path]:
    return Path("/snap/bin") / package, Path("/snap") / package


def _snap_installed(package: str) -> bool:
    binary, mount = _snap_paths(package)
    if binary.exists():
        return True
    if not mount.is_dir():
        return False
    try:
        return any(mount.iterdir())
    except OSError:
        return False


def _snap_broken(package: str) -> bool:
    binary, mount = _snap_paths(package)
    if binary.is_symlink() and not binary.exists():
        return True
    if not mount.is_dir():
        return False
    try:
        return not any(mount.iterdir())
    except OSError:
        return True


def _install_distro(tool: str, token: str) -> dict[str, Any]:
    package = token.casefold()
    record = _distro_record(tool, package)
    present = _bin_present(package)
    if record and present is not False:
        return _done(True, f"{token} is already installed with {tool}.", [f"{package} is already installed."], verified=True)
    reinstall = bool(record and present is False)
    verb = "reinstalling" if reinstall else "installing"
    note(f"Agent 2 · {verb} {token} with {tool}", "Agent 2 · Applying")
    result = run_command(_distro_command(tool, package, reinstall), timeout=600)
    present = _bin_present(package)
    if _broken_bin(package) or (reinstall and present is False):
        detail = f"{tool} left {token} without its program files."
        return _done(False, f"{token} was not installed. {detail}", [detail], verified=False)
    if result.get("ok"):
        message = f"Installed {token} with {tool}."
        return _done(True, message, _brew_lines(result) or [message], verified=True)
    detail = _command_text(result) or f"{tool} did not install it."
    return _done(False, f"{token} was not installed. {detail}", [detail])


def _distro_record(tool: str, package: str) -> bool:
    if tool == "apt-get":
        dpkg = shutil.which("dpkg")
        if not dpkg:
            return False
        return bool(run_command([dpkg, "-s", package], timeout=30, quiet=True).get("ok"))
    if tool == "dnf":
        rpm = shutil.which("rpm")
        if not rpm:
            return False
        return bool(run_command([rpm, "-q", package], timeout=30, quiet=True).get("ok"))
    pacman = shutil.which("pacman")
    if not pacman:
        return False
    return bool(run_command([pacman, "-Q", package], timeout=30, quiet=True).get("ok"))


def _distro_command(tool: str, package: str, reinstall: bool) -> list[str]:
    if tool == "dnf":
        action = "reinstall" if reinstall else "install"
        return ["sudo", "-n", "dnf", action, "-y", package]
    if tool == "pacman":
        return ["sudo", "-n", "pacman", "-S", "--noconfirm", package]
    command = ["sudo", "-n", "apt-get", "install", "-y"]
    if reinstall:
        command.append("--reinstall")
    command.append(package)
    return command


def _bin_dirs() -> list[Path]:
    return [Path("/usr/bin"), Path("/usr/local/bin"), Path("/bin")]


def _bin_present(package: str) -> bool | None:
    folders = [path for path in _bin_dirs() if path.is_dir()]
    if not folders:
        return None
    for folder in folders:
        path = folder / package
        if path.exists():
            return True
    return False


def _broken_bin(package: str) -> bool:
    for folder in _bin_dirs():
        path = folder / package
        if path.is_symlink() and not path.exists():
            return True
    return False


def set_appearance(text: str) -> dict[str, Any]:
    """Change dark mode or the dock/taskbar using this system's own settings."""
    system = _system({})
    if system == "Windows":
        return _appearance_windows(text)
    if system == "Linux":
        return _appearance_linux(text)
    return _appearance_macos(text)


def _appearance_macos(text: str) -> dict[str, Any]:
    """Change Dock hiding or dark mode for this account on macOS."""
    lowered = text.lower()
    if "dock" in lowered:
        hide = not any(word in lowered for word in ("show the dock", "turn the dock on", "disable auto"))
        note("Agent 2 · updating Dock settings", "Agent 2 · Applying")
        run_command(["defaults", "write", "com.apple.dock", "autohide", "-bool", "true" if hide else "false"])
        run_command(["killall", "Dock"], timeout=10)
        state = "hidden" if hide else "shown"
        return _done(True, f"The Dock is now {state}.", [f"Dock {state}."], removed=0)
    if "dark mode" in lowered or "light mode" in lowered:
        dark = "dark mode" in lowered and "light mode" not in lowered
        note("Agent 2 · updating appearance", "Agent 2 · Applying")
        flag = "true" if dark else "false"
        result = run_command(
            ["osascript", "-e", f'tell application "System Events" to tell appearance preferences to set dark mode to {flag}'],
            timeout=20,
        )
        if not result.get("ok"):
            return _done(False, "Appearance was not changed.", [result.get("stderr") or result.get("error") or "Appearance was not changed."])
        state = "dark" if dark else "light"
        return _done(True, f"Appearance is now {state} mode.", [f"Appearance {state}."], removed=0)
    return _done(False, "That setting was not changed.", [])


def _appearance_windows(text: str) -> dict[str, Any]:
    """Change dark mode for this account. Windows keeps it per user in the registry."""
    lowered = text.lower()
    if "dock" in lowered or "taskbar" in lowered:
        return _done(
            False,
            "Windows does not let an app change the taskbar from this account, so it was left as it is.",
            [],
        )
    if "dark mode" in lowered or "light mode" in lowered:
        dark = "dark mode" in lowered and "light mode" not in lowered
        note("Agent 2 · updating Windows appearance", "Agent 2 · Applying")
        key = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        value = "0" if dark else "1"  # 0 means dark for app and system surfaces.
        changed = True
        for name in ("AppsUseLightTheme", "SystemUsesLightTheme"):
            result = run_command(["reg", "add", key, "/v", name, "/t", "REG_DWORD", "/d", value, "/f"], timeout=20)
            changed = changed and bool(result.get("ok"))
        if not changed:
            return _done(False, "Appearance was not changed.", ["Windows did not accept the appearance setting."])
        run_command(["rundll32", "user32.dll,UpdatePerUserSystemParameters"], timeout=20)
        state = "dark" if dark else "light"
        return _done(
            True,
            f"Appearance is now {state} mode. Some open apps change after they are restarted.",
            [f"Appearance {state}."],
            removed=0,
        )
    return _done(False, "That setting was not changed.", [])


def _appearance_linux(text: str) -> dict[str, Any]:
    """Change the desktop theme with gsettings, which GNOME-based desktops share."""
    gsettings = shutil.which("gsettings")
    if not gsettings:
        return _done(False, "This desktop does not use gsettings, so the setting was not changed.", [])
    lowered = text.lower()
    if "dock" in lowered:
        hide = not any(word in lowered for word in ("show the dock", "turn the dock on", "disable auto"))
        note("Agent 2 · updating the Linux dock", "Agent 2 · Applying")
        result = run_command([gsettings, "set", "org.gnome.shell.extensions.dash-to-dock", "autohide", "true" if hide else "false"], timeout=20)
        if not result.get("ok"):
            return _done(False, "The dock was not changed.", [result.get("stderr") or result.get("error") or "The dock was not changed."])
        state = "hidden" if hide else "shown"
        return _done(True, f"The dock is now {state}.", [f"Dock {state}."], removed=0)
    if "dark mode" in lowered or "light mode" in lowered:
        dark = "dark mode" in lowered and "light mode" not in lowered
        note("Agent 2 · updating Linux appearance", "Agent 2 · Applying")
        scheme = "prefer-dark" if dark else "default"
        result = run_command([gsettings, "set", "org.gnome.desktop.interface", "color-scheme", scheme], timeout=20)
        if not result.get("ok"):
            result = run_command([gsettings, "set", "org.gnome.desktop.interface", "gtk-theme", "Adwaita-dark" if dark else "Adwaita"], timeout=20)
        if not result.get("ok"):
            return _done(False, "Appearance was not changed.", [result.get("stderr") or result.get("error") or "Appearance was not changed."])
        state = "dark" if dark else "light"
        return _done(True, f"Appearance is now {state} mode.", [f"Appearance {state}."], removed=0)
    return _done(False, "That setting was not changed.", [])


def _kind(text: str) -> str | None:
    lowered = text.lower()
    if "uninstall" in lowered:
        return "uninstall"
    if re.search(r"\binstall\b", lowered) and "uninstall" not in lowered:
        return "install"
    setting = any(word in lowered for word in ("dark mode", "light mode", "hide the dock", "show the dock"))
    asks = any(word in lowered for word in ("enable", "turn on", "switch", "set", "use", "change", "hide", "show"))
    if setting and asks:
        return "appearance"
    if any(word in lowered for word in ("remove", "delete")) and not any(word in lowered for word in FILE_WORDS):
        if any(word in lowered for word in ("app", "application", ".app")) or _target_name(text):
            return "uninstall"
    return None


def _target_name(text: str) -> str:
    quoted = re.findall(r'"([^"]+)"|\'([^\']+)\'', text)
    if quoted:
        return _clean_name(next(part for part in quoted[0] if part))
    match = re.search(
        r"(?:uninstall|install|remove|delete)\s+(.+)",
        text,
        re.IGNORECASE,
    )
    if not match:
        return ""
    name = re.split(
        r"\b(and|then|from|on|using|by|so|because|which|that)\b",
        match.group(1),
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    # "all adobe softwares which are installed" leaves a phrase, not a name.
    fillers = {"all", "the", "my", "app", "apps", "application", "applications",
               "software", "softwares", "program", "programs", "installed"}
    words = [word for word in name.split() if word.lower() not in fillers]
    return _clean_name(" ".join(words).split(".")[0])


def uninstall_action(text: str) -> str | None:
    """Turn a removal request into 'Uninstall <target>' when it asks to remove software."""
    if _kind(text) != "uninstall":
        return None
    name = _target_name(text)
    if not name:
        return None
    return f"Uninstall {name}"


def install_action(text: str) -> str | None:
    """Turn an install request into 'Install <target>' when it names a program."""
    if _kind(text) != "install":
        return None
    name = _target_name(text)
    if not name or len(name) < 2:
        return None
    return f"Install {name}"


def _clean_name(name: str) -> str:
    cleaned = name.strip().strip(".")
    if cleaned.lower().endswith(".app"):
        cleaned = cleaned[:-4]
    return " ".join(cleaned.split())[:80]


def _package_name(text: str) -> str:
    """One package token. "Microsoft PowerPoint" becomes microsoft-powerpoint.

    The first word alone is the vendor for a name like this, and Homebrew has
    no formula called microsoft. Filler words are dropped so "the latest
    version of Zoom" stays zoom.
    """
    target = _target_name(text) or str(text or "")
    fillers = {"a", "an", "the", "latest", "version", "versions", "of", "for", "please", "me"}
    words = []
    for word in target.replace("_", " ").split():
        piece = word.strip(".,:;!?'\"()[]{}")
        if not piece or piece.casefold() in fillers:
            continue
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+._-]*", piece):
            return ""
        words.append(piece.casefold())
    if not words:
        return ""
    return _clean_token("-".join(words))


def _display_name(text: str) -> str:
    """The program name Windows winget matches. A shell fragment is refused."""
    target = _target_name(text) or str(text or "").strip()
    target = " ".join(target.split())
    if not target or re.search(r"[;&|$`<>\\]", target):
        return ""
    return target[:80]


def _clean_token(token: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+._-]{0,60}", token or ""):
        return token
    return ""


def _app_roots(case: dict) -> list[Path]:
    raw = case.get("appRoots")
    if raw:
        return [Path(str(item)).resolve() for item in raw]
    home = Path.home()
    return [Path("/Applications"), home / "Applications", Path("/Applications/Utilities")]


def _trash_dir(case: dict) -> Path:
    raw = case.get("trashRoot")
    if raw:
        return Path(str(raw)).resolve()
    if platform.system() == "Linux":
        data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
        return data_home / "Trash" / "files"
    return Path.home() / ".Trash"


def _library_root(case: dict) -> Path:
    raw = case.get("libraryRoot")
    if raw:
        return Path(str(raw)).resolve()
    return Path.home() / "Library"


def _matching_apps(case: dict, name: str) -> list[Path]:
    """Find app bundles and product folders whose name contains the target.

    Adobe and some other vendors install a product folder (for example
    `/Applications/Adobe Illustrator 2026/`) that holds the real `.app`.
    Removing the whole folder is the uninstall in that case.
    """
    wanted = name.casefold().strip()
    if not wanted:
        return []
    found: list[Path] = []
    for root in _app_roots(case):
        if not root.is_dir():
            continue
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for path in children:
            if path.is_symlink() or not path.is_dir():
                continue
            if path.suffix.casefold() == ".app":
                stem = path.name[:-4]
            elif _is_product_folder(path):
                stem = path.name
            else:
                continue
            if stem.casefold() in BLOCKED_NAMES:
                continue
            if wanted in stem.casefold():
                found.append(path)
    return sorted(set(found))[:12]


def _is_product_folder(path: Path) -> bool:
    """A vendor folder that holds an app bundle or an Uninstall helper."""
    try:
        children = list(path.iterdir())
    except OSError:
        return False
    return any(
        child.name.casefold().endswith(".app") or child.name.casefold().startswith("uninstall")
        for child in children
    )


def _apps_under(root: Path) -> list[Path]:
    found = []
    root_resolved = root.resolve()
    for path in root.rglob("*.app"):
        if not path.is_dir() or path.is_symlink():
            continue
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if root_resolved != resolved and root_resolved not in resolved.parents:
            continue
        if len(path.relative_to(root).parts) > 3:
            continue
        found.append(path)
    return found


def _move_to_trash(app: Path, trash: Path) -> str:
    destination = trash / app.name
    if destination.exists():
        destination = trash / f"{app.stem}-{len(list(trash.glob(app.stem + '*')))}{app.suffix}"
    try:
        shutil.move(str(app), str(destination))
        return "moved"
    except OSError:
        if not repairs_enabled():
            return f"{app.name} was not moved."
        script = 'tell application "Finder" to delete POSIX file "' + str(app).replace("\\", "\\\\").replace('"', '\\"') + '"'
        result = run_command(["osascript", "-e", script], timeout=60)
        if result.get("ok") and not app.exists():
            return "moved"
        return f"{app.name} was not moved."


def _library_roots(case: dict) -> list[Path]:
    """This account's Library, plus the system Library on a real Mac."""
    raw = case.get("libraryRoot")
    if raw:
        return [Path(str(raw)).resolve()]
    roots = [Path.home() / "Library"]
    system = Path("/Library")
    if system.is_dir():
        roots.append(system)
    return roots


def _leftover_paths(case: dict, details: list[tuple[Path, list[dict[str, Any]]]]) -> list[Path]:
    """Library entries that still belong to the app."""
    found: list[Path] = []
    for library in _library_roots(case):
        if not library.is_dir():
            continue
        for app, infos in details:
            names = _app_labels(app, infos)
            identifiers = _app_identifiers(infos)
            for folder in SUPPORT_FOLDERS:
                base = library / folder
                try:
                    children = list(base.iterdir())
                except OSError:
                    continue
                for child in children:
                    if child.is_symlink():
                        continue
                    if not _belongs_to_app(child.name, names, identifiers, folder):
                        continue
                    if _inside(base, child):
                        found.append(child)
    return found


def _remove_support_files(case: dict, details: list[tuple[Path, list[dict[str, Any]]]]) -> list[str]:
    """Delete this account's files for the app across every Library folder.

    The app name and its bundle identifier are matched as a whole name or as
    a prefix before a dot, so `com.spotify.client` also removes
    `com.spotify.client.helper` but never touches `com.spotify.something`.
    """
    return _remove_paths(_leftover_paths(case, details))[:40]


def _app_labels(app: Path, infos: list[dict[str, Any]]) -> set[str]:
    """The app's own name and the names macOS shows for it."""
    labels = {app.name[:-4] if app.name.casefold().endswith(".app") else app.name}
    for info in infos:
        for key in ("CFBundleName", "CFBundleDisplayName"):
            value = str(info.get(key) or "").strip()
            if value:
                labels.add(value)
    return {label for label in labels if _safe_label(label)}


def _app_identifiers(infos: list[dict[str, Any]]) -> set[str]:
    """Bundle identifiers that are specific enough to delete files for."""
    identifiers = set()
    for info in infos:
        identifier = str(info.get("CFBundleIdentifier") or "").strip()
        if identifier.count(".") >= 2 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{2,80}", identifier):
            identifiers.add(identifier)
    return identifiers


def _safe_label(label: str) -> bool:
    """A label that cannot name a whole vendor or escape its folder."""
    cleaned = label.strip()
    if len(cleaned) < 3 or cleaned.casefold() in BLOCKED_NAMES:
        return False
    if any(char in cleaned for char in ("/", "\\", "\x00")) or ".." in cleaned:
        return False
    return cleaned.casefold() not in VENDOR_NAMES


def _belongs_to_app(name: str, names: set[str], identifiers: set[str], folder: str) -> bool:
    """True when one Library entry belongs to the app and nothing else."""
    lowered = name.casefold()
    separators = (".", "_") if folder in {"Application Support/CrashReporter", "Logs/DiagnosticReports"} else (".",)
    for label in names:
        lowered_label = label.casefold()
        if lowered == lowered_label or any(lowered.startswith(lowered_label + sep) for sep in separators):
            return True
    for identifier in identifiers:
        lowered_id = identifier.casefold()
        if lowered == lowered_id or lowered.startswith(lowered_id + "."):
            return True
        if folder == "Group Containers" and _group_owner(name) == lowered_id:
            return True
    return False


def _group_owner(name: str) -> str:
    """The bundle id at the end of a group container, without a team id."""
    lowered = name.casefold()
    if lowered.startswith("group."):
        lowered = lowered[len("group."):]
    parts = lowered.split(".")
    if len(parts) > 3 and re.fullmatch(r"[a-z0-9]{10}", parts[0]):
        lowered = ".".join(parts[1:])
    return lowered


def _quit_running(details: list[tuple[Path, list[dict[str, Any]]]]) -> None:
    """Quit a real installed app. A copy under a test folder is left alone."""
    live = []
    for root in (Path("/Applications"), Path.home() / "Applications", Path("/Applications/Utilities")):
        if root.is_dir():
            live.append(root.resolve())
    for app, _infos in details:
        try:
            resolved = app.resolve()
        except OSError:
            continue
        if not any(resolved == root or root in resolved.parents for root in live):
            continue
        name = app.name[:-4] if app.name.lower().endswith(".app") else app.name
        if not name or name.casefold() in BLOCKED_NAMES:
            continue
        note(f"Agent 2 · quitting {name}", "Agent 2 · Applying")
        run_command(
            ["osascript", "-e", "on run argv\ntell application (item 1 of argv) to quit\nend run", name],
            timeout=20,
        )


def _matching_casks(name: str) -> list[str]:
    """Return Homebrew casks whose name contains every word of the target."""
    brew = shutil.which("brew")
    if not brew:
        return []
    listed = run_command([brew, "list", "--cask"], timeout=30)
    if not listed.get("ok"):
        return []
    wanted = {word for word in name.casefold().replace(" ", "-").split("-") if word}
    matches = []
    for line in str(listed.get("stdout") or "").splitlines():
        cask = line.strip()
        if not _clean_token(cask):
            continue
        words = set(cask.casefold().split("-"))
        if wanted and wanted <= words:
            matches.append(cask)
    return matches


def _remove_casks(casks: list[str]) -> tuple[bool, list[str], int]:
    """Uninstall each cask. An empty list removes nothing."""
    if not casks:
        return False, [], 0
    brew = shutil.which("brew")
    if not brew:
        return False, ["Homebrew is not installed, so no cask was removed."], 0
    lines = []
    removed = 0
    for cask in casks:
        if not _clean_token(cask):
            continue
        note(f"Agent 2 · removing {cask} with Homebrew", "Agent 2 · Applying")
        # --force still clears the cask record when the .app was already
        # moved to the Trash a moment ago.
        result = run_command([brew, "uninstall", "--cask", "--force", cask], timeout=180)
        if result.get("ok"):
            removed += 1
            lines.append(f"Uninstalled {cask}.")
        else:
            lines.append(str(result.get("stderr") or result.get("error") or f"{cask} was not uninstalled."))
    return removed > 0, lines, removed


def _system(case: dict) -> str:
    """Which desktop this is. A case may name it so a test can use this computer."""
    value = str(case.get("platform") or platform.system()).strip().casefold()
    if value.startswith("darwin") or value in {"mac", "macos", "osx"}:
        return "macOS"
    if value.startswith("win"):
        return "Windows"
    if value.startswith("linux"):
        return "Linux"
    return "macOS"


def _bundle_infos(app: Path) -> list[dict[str, Any]]:
    """Info.plist data for the app, or for the apps inside a vendor folder."""
    if app.name.casefold().endswith(".app"):
        return [_bundle_info(app)]
    infos = []
    for path in _apps_under(app)[:8]:
        info = _bundle_info(path)
        if info:
            infos.append(info)
    return infos


def _bundle_info(app: Path) -> dict[str, Any]:
    plist = app / "Contents" / "Info.plist"
    if not plist.is_file():
        return {}
    try:
        with plist.open("rb") as handle:
            data = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException):
        return {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------

def _windows_roots(case: dict) -> list[Path]:
    """Where Windows installs apps for this account and for everyone."""
    raw = case.get("appRoots")
    if raw:
        return [Path(str(item)) for item in raw]
    roots = []
    for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        value = os.environ.get(key)
        if value:
            roots.append(Path(value))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        roots.append(Path(local) / "Programs")
    return roots


def _windows_installs(case: dict, name: str) -> list[Path]:
    """Install folders and executables whose name contains the target."""
    wanted = name.casefold().strip()
    if not wanted:
        return []
    found: list[Path] = []
    for root in _windows_roots(case):
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_symlink():
                continue
            label = child.stem if child.suffix.casefold() in {".exe", ".lnk"} else child.name
            if label.casefold() in BLOCKED_NAMES or wanted not in label.casefold():
                continue
            # A folder the app left behind still counts when its program file is gone.
            if child.is_dir() and not _has_executable(child) and not _label_matches(label, name):
                continue
            if child.is_file() and child.suffix.casefold() != ".exe":
                continue
            found.append(child)
    return sorted(set(found))[:12]


def _has_executable(folder: Path) -> bool:
    try:
        for path in folder.rglob("*.exe"):
            try:
                if len(path.relative_to(folder).parts) <= 2:
                    return True
            except ValueError:
                continue
    except OSError:
        return False
    return False


def _quit_windows(installs: list[Path]) -> None:
    """Stop the app's processes so Windows lets their files go."""
    for item in installs:
        if item.is_file():
            names = [item.name]
        else:
            try:
                names = [path.name for path in item.rglob("*.exe")][:8]
            except OSError:
                continue
        for exe in names:
            if _clean_token(Path(exe).stem):
                run_command(["taskkill", "/IM", exe, "/F"], timeout=20)


def _windows_recycle(case: dict, installs: list[Path]) -> tuple[list[str], list[str]]:
    """Put each install in the Recycle Bin. A test folder is moved instead."""
    moved: list[str] = []
    blocked: list[str] = []
    for item in installs:
        outcome = _move_to_trash(item, _trash_dir(case)) if case.get("trashRoot") else _recycle_windows(item)
        if outcome == "moved":
            moved.append(item.name)
            note(f"Moved {item.name} to the Recycle Bin")
        else:
            blocked.append(item.name)
    return moved, blocked


def _recycle_windows(item: Path) -> str:
    """Use the Windows Recycle Bin API so the app can still be restored."""
    script = (
        "Add-Type -AssemblyName Microsoft.VisualBasic; "
        "$ErrorActionPreference='Stop'; "
        f"$path={_ps_quote(str(item))}; "
        "if (Test-Path -LiteralPath $path -PathType Container) { "
        "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory($path,'OnlyErrorDialogs','SendToRecycleBin') "
        "} else { "
        "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile($path,'OnlyErrorDialogs','SendToRecycleBin') }"
    )
    result = run_command(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout=180)
    return "moved" if result.get("ok") and not item.exists() else f"{item.name} was not moved."


def _windows_settings_paths(case: dict, name: str) -> list[Path]:
    """Roaming, local, shared, temporary, and package-cache data for the app."""
    found: list[Path] = []
    nested = (
        ("Microsoft", "WinGet", "Packages"),
        ("Microsoft", "WinGet", "Links"),
        ("Temp",),
        ("Package Cache",),
    )
    for root in _windows_data_roots(case):
        found.extend(_matching_children(root, [name]))
        for parts in nested:
            found.extend(_matching_children(root.joinpath(*parts), [name]))
    found.extend(_windows_shortcuts(case, name))
    return found


def _matching_children(root: Path, names: list[str]) -> list[Path]:
    """Direct children of one folder that belong to any of these names."""
    try:
        children = list(root.iterdir())
    except OSError:
        return []
    found: list[Path] = []
    for child in children:
        if child.is_symlink():
            continue
        if any(_label_matches(child.name, name) for name in names):
            found.append(child)
    return found


def _windows_settings(case: dict, name: str) -> list[str]:
    """Delete the app's data folders and shortcuts."""
    return _remove_paths(_windows_settings_paths(case, name))


def _windows_data_roots(case: dict) -> list[Path]:
    raw = case.get("dataRoots")
    if raw:
        return [Path(str(item)) for item in raw]
    roots = []
    for key in ("APPDATA", "LOCALAPPDATA", "PROGRAMDATA"):
        value = os.environ.get(key)
        if value:
            roots.append(Path(value))
    return roots


def _windows_shortcuts(case: dict, name: str) -> list[Path]:
    """Start menu and desktop shortcuts that point at this app."""
    raw = case.get("shortcutRoots")
    if raw:
        roots = [Path(str(item)) for item in raw]
    elif case.get("dataRoots"):
        # A sandboxed case names its own folders; never read the real desktop.
        return []
    else:
        roots = []
        for key in ("APPDATA", "PROGRAMDATA"):
            value = os.environ.get(key)
            if value:
                roots.append(Path(value) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
        roots.extend([Path.home() / "Desktop", Path.home() / "OneDrive" / "Desktop"])
    wanted = name.casefold()
    found: list[Path] = []
    for root in roots:
        try:
            links = list(root.rglob("*.lnk")) if root.is_dir() else []
        except OSError:
            continue
        for link in links:
            try:
                if len(link.relative_to(root).parts) > 3:
                    continue
            except ValueError:
                continue
            if wanted in link.stem.casefold():
                found.append(link)
    return found


def _windows_registry(name: str) -> list[str]:
    """Remove this account's uninstall entry and software key for the app."""
    if platform.system() != "Windows":
        return []
    script = (
        "$ErrorActionPreference='SilentlyContinue'; "
        f"$name={_ps_quote(name)}; $removed=@(); "
        "$base='HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall'; "
        "Get-ChildItem $base | ForEach-Object { "
        "$p=Get-ItemProperty $_.PSPath; "
        "if ($p.DisplayName -and $p.DisplayName -like ('*'+$name+'*')) { "
        "$removed+=$_.PSChildName; Remove-Item $_.PSPath -Recurse -Force } }; "
        "Get-ChildItem 'HKCU:\\Software' | ForEach-Object { "
        "if ($_.PSChildName -like ('*'+$name+'*')) { "
        "$removed+=$_.PSChildName; Remove-Item $_.PSPath -Recurse -Force } }; "
        "$removed | ForEach-Object { 'Removed the registry key ' + $_ }"
    )
    result = run_command(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout=120)
    lines = [line.strip() for line in str(result.get("stdout") or "").splitlines() if line.strip()]
    return lines[:20]


def _windows_manager(name: str) -> tuple[str | None, str | None]:
    """The Windows package manager that knows this app, if one does."""
    winget = shutil.which("winget")
    if winget:
        listed = run_command([winget, "list", "--name", name, "--accept-source-agreements", "--disable-interactivity"], timeout=90)
        if listed.get("ok") and name.casefold() in str(listed.get("stdout") or "").casefold():
            return "winget", name
    choco = shutil.which("choco")
    if choco:
        listed = run_command([choco, "list", "--local-only", "--limit-output"], timeout=90)
        if listed.get("ok") and name.casefold() in str(listed.get("stdout") or "").casefold():
            return "Chocolatey", name
    scoop = shutil.which("scoop")
    if scoop:
        listed = run_command([scoop, "list"], timeout=60)
        if listed.get("ok") and name.casefold() in str(listed.get("stdout") or "").casefold():
            return "Scoop", name
    return None, None


def _windows_package_uninstall(manager: str | None, package: str | None, case: dict) -> tuple[str, int]:
    """Let the package manager remove its own record. Homebrew is never used."""
    if case.get("appRoots") or not manager or not package:
        return "", 0
    note(f"Agent 2 · removing {package} with {manager}", "Agent 2 · Applying")
    if manager == "winget":
        command = ["winget", "uninstall", "--name", package, "--silent", "--accept-source-agreements", "--disable-interactivity"]
    elif manager == "Chocolatey":
        command = ["choco", "uninstall", "-y", package]
    else:
        command = ["scoop", "uninstall", package]
    tool = shutil.which(command[0])
    if not tool:
        return f"{manager} is not available, so its record was left alone.", 0
    result = run_command([tool, *command[1:]], timeout=600)
    if result.get("ok"):
        return f"Removed {package} with {manager}.", 1
    detail = result.get("stderr") or result.get("error") or f"{manager} did not remove it."
    return str(detail), 0


def _windows_registry_left(name: str) -> list[str]:
    """Registry keys Windows still shows for the app, user and system."""
    if platform.system() != "Windows":
        return []
    script = (
        "$ErrorActionPreference='SilentlyContinue'; "
        f"$name={_ps_quote(name)}; $found=@(); "
        "foreach ($base in @("
        "'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall',"
        "'HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall',"
        "'HKLM:\\Software\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall')) { "
        "Get-ChildItem $base | ForEach-Object { "
        "$p=Get-ItemProperty $_.PSPath; "
        "if ($p.DisplayName -and $p.DisplayName -like ('*'+$name+'*')) { $found+=$_.PSChildName } } }; "
        "$found"
    )
    result = run_command(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout=120)
    return [line.strip() for line in str(result.get("stdout") or "").splitlines() if line.strip()][:20]


def _windows_root_registry(name: str) -> list[str]:
    """Ask Windows for permission and remove the system-wide uninstall entry."""
    if platform.system() != "Windows":
        return []
    script = (
        "$ErrorActionPreference='SilentlyContinue'; "
        f"$name={_ps_quote(name)}; $removed=@(); "
        "foreach ($base in @("
        "'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall',"
        "'HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall',"
        "'HKLM:\\Software\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall')) { "
        "Get-ChildItem $base | ForEach-Object { "
        "$p=Get-ItemProperty $_.PSPath; "
        "if ($p.DisplayName -and $p.DisplayName -like ('*'+$name+'*')) { "
        "$removed+=$_.PSChildName; Remove-Item $_.PSPath -Recurse -Force } } }; "
        "$removed"
    )
    result = _powershell_elevated(script)
    return [line.strip() for line in str(result.get("stdout") or "").splitlines() if line.strip()][:20]


def _powershell_elevated(script: str, timeout: int = 180) -> dict[str, Any]:
    """Run one fixed PowerShell script with the Windows permission prompt."""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    launcher = (
        "Start-Process -FilePath powershell -Verb RunAs -WindowStyle Hidden -Wait "
        f"-ArgumentList '-NoProfile','-NonInteractive','-EncodedCommand','{encoded}'"
    )
    return run_command(["powershell", "-NoProfile", "-NonInteractive", "-Command", launcher], timeout=timeout)


def _ps_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


# ---------------------------------------------------------------------------
# Linux
# ---------------------------------------------------------------------------

def _linux_app_roots(case: dict) -> list[Path]:
    raw = case.get("appRoots")
    if raw:
        return [Path(str(item)) for item in raw]
    home = Path.home()
    return [home / "Applications", home / ".local" / "bin", home / "bin", Path("/opt"), home / ".local" / "opt"]


def _linux_installs(case: dict, name: str) -> list[Path]:
    """AppImages, launchers, and folders whose name contains the target."""
    wanted = name.casefold().strip()
    if not wanted:
        return []
    found: list[Path] = []
    for root in _linux_app_roots(case):
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_symlink():
                continue
            label = child.name
            for suffix in (".AppImage", ".appimage"):
                if label.endswith(suffix):
                    label = label[: -len(suffix)]
            if label.casefold() in BLOCKED_NAMES or wanted not in label.casefold():
                continue
            try:
                empty = child.is_dir() and not any(child.iterdir())
            except OSError:
                empty = False
            if empty and not _label_matches(label, name):
                continue
            found.append(child)
    return sorted(set(found))[:12]


def _linux_desktop_entries(case: dict, name: str) -> list[Path]:
    """This account's launcher and icon files for the app."""
    data_home = _linux_data_home(case)
    roots = [
        data_home / "applications",
        data_home / "flatpak" / "exports" / "share" / "applications",
        data_home / "icons",
        data_home / "pixmaps",
    ]
    wanted = name.casefold()
    found: list[Path] = []
    for root in roots:
        try:
            entries = list(root.rglob("*")) if root.name == "icons" else list(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink() or entry.is_dir():
                continue
            try:
                if len(entry.relative_to(root).parts) > 4:
                    continue
            except ValueError:
                continue
            if _label_matches(entry.stem, name):
                found.append(entry)
                continue
            if entry.suffix.casefold() != ".desktop":
                continue
            try:
                text = entry.read_text(encoding="utf-8", errors="ignore")[:4000]
            except OSError:
                continue
            for line in text.splitlines():
                if line.startswith("Name=") and wanted in line[5:].casefold():
                    found.append(entry)
                    break
    return found


def _linux_settings_paths(case: dict, name: str, extra: str | None = None) -> list[Path]:
    """This account's config, cache, state, and Flatpak data for the app."""
    found: list[Path] = []
    wanted = [name] + ([extra] if extra else [])
    for root in _linux_data_roots(case):
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_symlink() or not any(_label_matches(child.name, item) for item in wanted):
                continue
            found.append(child)
    return found


def _linux_settings(case: dict, name: str, extra: str | None = None) -> list[str]:
    """Delete this account's config, cache, state, and Flatpak data for the app."""
    return _remove_paths(_linux_settings_paths(case, name, extra))


def _linux_data_roots(case: dict) -> list[Path]:
    raw = case.get("dataRoots")
    if raw:
        return [Path(str(item)) for item in raw]
    home = Path.home()
    share = home / ".local" / "share"
    return [
        home / ".config",
        home / ".cache",
        share,
        home / ".local" / "state",
        home / ".var" / "app",
        home / "snap",
        share / "flatpak" / "app",
    ]


def _linux_data_home(case: dict) -> Path:
    raw = case.get("dataHome")
    if raw:
        return Path(str(raw))
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def _linux_move(case: dict, installs: list[Path], trash: Path) -> tuple[list[str], list[str]]:
    moved: list[str] = []
    blocked: list[str] = []
    for item in installs:
        if _move_to_trash(item, trash) == "moved":
            moved.append(item.name)
            note(f"Moved {item.name} to the Trash")
        else:
            blocked.append(item.name)
    return moved, blocked


def _quit_linux(installs: list[Path]) -> None:
    """Ask the app to quit by the process name that matches its folder."""
    for item in installs:
        name = item.name
        if _clean_token(Path(name).stem):
            run_command(["pkill", "-f", Path(name).stem], timeout=15)


def _linux_manager(name: str) -> tuple[str | None, str | None]:
    """The Linux package that provides this app, if a package manager knows it."""
    flatpak = shutil.which("flatpak")
    if flatpak:
        listed = run_command([flatpak, "list", "--app", "--columns=application,name"], timeout=60)
        for line in str(listed.get("stdout") or "").splitlines():
            parts = line.split("\t")
            if not parts or not _clean_token(parts[0].split(".")[0]):
                continue
            app_id = parts[0].strip()
            label = (parts[1] if len(parts) > 1 else "").strip() or app_id
            if name.casefold() == label.casefold() or name.casefold() in label.casefold():
                return "Flatpak", app_id
    snap = shutil.which("snap")
    if snap:
        listed = run_command([snap, "list"], timeout=60)
        for line in str(listed.get("stdout") or "").splitlines()[1:]:
            parts = line.split()
            if parts and _clean_token(parts[0]) and name.casefold() in parts[0].casefold():
                return "snap", parts[0]
    tool = _linux_package_tool()
    if tool and _distro_record(tool[0], name.casefold()):
        return tool[0], name.casefold()
    return None, None


def _linux_package_tool() -> list[str] | None:
    for manager in ("apt-get", "dnf", "pacman"):
        if shutil.which(manager):
            return [manager]
    return None


def _linux_package_uninstall(manager: str | None, package: str | None) -> tuple[str, int]:
    """Remove a package without a password prompt. System files need root."""
    if not manager or not package:
        return "", 0
    note(f"Agent 2 · removing {package} with {manager}", "Agent 2 · Applying")
    if manager == "Flatpak":
        command = ["flatpak", "uninstall", "--user", "-y", "--delete-data", package]
        result = run_command(command, timeout=600)
        if result.get("ok"):
            return f"Removed {package} with Flatpak.", 1
        return f"Flatpak could not remove {package} for this account.", 0
    if not _sudo_ready():
        return f"Linux needs administrator permission to remove {package}, so it was left installed.", 0
    if manager == "snap":
        command = ["sudo", "-n", "snap", "remove", "--purge", package]
    elif manager == "apt-get":
        command = ["sudo", "-n", "apt-get", "purge", "-y", package]
    elif manager == "dnf":
        command = ["sudo", "-n", "dnf", "remove", "-y", package]
    else:
        command = ["sudo", "-n", "pacman", "-R", "--noconfirm", package]
    result = run_command(command, timeout=600)
    if result.get("ok"):
        return f"Removed {package} with {manager}.", 1
    detail = result.get("stderr") or result.get("error") or f"{manager} did not remove it."
    return str(detail), 0


def _sudo_ready() -> bool:
    """True when this account can run one command as root without a password."""
    if not shutil.which("sudo"):
        return False
    return bool(run_command(["sudo", "-n", "true"], timeout=10).get("ok"))


def _label_matches(name: str, target: str) -> bool:
    """True when a file or folder belongs to the app name or its id.

    `Spotify` matches `Spotify`, `com.spotify.Client`, and `Spotify.Spotify_1`.
    It does not match `Keep` or `NotSpotify`.
    """
    lowered = name.casefold()
    wanted = target.casefold().strip()
    if not wanted or len(wanted) < 3 or lowered in BLOCKED_NAMES or lowered in VENDOR_NAMES:
        return False
    if lowered == wanted or any(lowered.startswith(wanted + sep) for sep in (".", "_", "-", " ")):
        return True
    if " " in wanted:
        return False
    parts = [part for part in re.split(r"[._\-\s]+", lowered) if part]
    return wanted in parts


def _remove_paths(paths: list[Path]) -> list[str]:
    """Delete each path inside its own folder, and report the ones that went."""
    removed: list[str] = []
    for path in paths:
        if path.is_symlink():
            continue
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        except OSError:
            continue
        removed.append(str(path))
    return removed


def _force_remove(paths: list[Path]) -> list[str]:
    """Fallback deletion for files the normal pass could not remove.

    It makes the item writable, tries again, and then uses the one system
    permission route that is available: takeown/icacls on Windows, or a
    passwordless `sudo -n rm` on macOS and Linux. If permission is refused,
    the item is left in place and reported; nothing is hidden.
    """
    removed: list[str] = []
    for path in paths:
        if _delete_forced(path):
            removed.append(str(path))
    return removed


def _delete_forced(path: Path) -> bool:
    if _delete_quiet(path):
        return True
    _make_writable(path)
    if _delete_quiet(path):
        return True
    if platform.system() == "Windows":
        run_command(["takeown", "/F", str(path), "/R", "/D", "Y"], timeout=120)
        user = os.environ.get("USERNAME") or "*S-1-5-32-544"
        run_command(["icacls", str(path), "/grant", f"{user}:F", "/T"], timeout=120)
        if _delete_quiet(path):
            return True
        _powershell_elevated(f"Remove-Item -LiteralPath {_ps_quote(str(path))} -Recurse -Force")
    elif _sudo_ready():
        run_command(["sudo", "-n", "rm", "-rf", "--", str(path)], timeout=120)
    return not (path.exists() or path.is_symlink())


def _delete_quiet(path: Path) -> bool:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        else:
            return True
    except OSError:
        return False
    return not (path.exists() or path.is_symlink())


def _make_writable(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        return
    try:
        os.chmod(path, 0o700)
        for root, folders, files in os.walk(path):
            for name in folders + files:
                try:
                    os.chmod(os.path.join(root, name), 0o700)
                except OSError:
                    continue
    except OSError:
        return


def _inside(root: Path, path: Path) -> bool:
    try:
        resolved = path.resolve()
        base = root.resolve()
    except OSError:
        return False
    return resolved == base or base in resolved.parents


def _done(
    ok: bool,
    message: str,
    lines: list[str],
    removed: int = 0,
    verified: bool | None = None,
    leftovers: list[str] | None = None,
) -> dict[str, Any]:
    payload = {
        "ok": ok,
        "changed": ok,
        "tool": "perform_approved",
        "removed": removed,
        "message": message,
        "lines": lines,
    }
    if verified is not None:
        payload["verified"] = verified
    if leftovers is not None:
        payload["leftovers"] = leftovers
    return payload

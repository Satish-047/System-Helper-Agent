"""Approved uninstall and install actions. They use a temporary Applications folder."""

import json
import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from actions import (
    _approval_argv,
    _package_name,
    install_approved,
    install_package,
    local_cask_matches,
    perform_approved,
    same_version,
    set_appearance,
    uninstall_application,
)
from agent2 import resolve
from tools import program_status


def write_app(root: Path, name: str, identifier: str) -> Path:
    app = root / f"{name}.app"
    contents = app / "Contents"
    contents.mkdir(parents=True)
    (contents / "MacOS").mkdir()
    with (contents / "Info.plist").open("wb") as handle:
        plistlib.dump({"CFBundleName": name, "CFBundleIdentifier": identifier}, handle)
    return app


class ActionTests(unittest.TestCase):
    def test_uninstall_moves_the_app_to_the_trash_and_clears_its_support_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            apps = root / "Applications"
            trash = root / "Trash"
            library = root / "Library"
            support = library / "Application Support" / "Adobe Acrobat"
            support.mkdir(parents=True)
            (support / "cache.dat").write_text("old", encoding="utf-8")
            preference = library / "Preferences"
            preference.mkdir()
            (preference / "com.adobe.acrobat.plist").write_text("prefs", encoding="utf-8")
            other = root / "Keep.app"
            write_app(apps, "Adobe Acrobat", "com.adobe.acrobat")
            write_app(root, "Keep", "com.example.keep")
            case = {
                "action": "Uninstall Adobe Acrobat",
                "actionDetail": "Remove the application.",
                "report": "Please uninstall Adobe Acrobat.",
                "appRoots": [apps],
                "trashRoot": trash,
                "libraryRoot": library,
            }
            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}):
                result = uninstall_application(case, "Adobe Acrobat")
            self.assertTrue(result["ok"])
            self.assertFalse((apps / "Adobe Acrobat.app").exists())
            self.assertTrue((trash / "Adobe Acrobat.app").is_dir())
            self.assertFalse(support.exists())
            self.assertFalse((preference / "com.adobe.acrobat.plist").exists())
            self.assertTrue(other.is_dir())
            self.assertIn("Moved to Trash: Adobe Acrobat.app", result["message"])

    def test_a_broad_name_removes_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            apps = Path(folder) / "Applications"
            write_app(apps, "System Helper", "com.systemhelper.app")
            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}):
                result = uninstall_application({"appRoots": [apps], "trashRoot": Path(folder) / "Trash"}, "system")
            self.assertFalse(result["ok"])
            self.assertTrue((apps / "System Helper.app").is_dir())

    def test_repairs_stay_off_until_the_desktop_app_enables_them(self):
        with tempfile.TemporaryDirectory() as folder:
            apps = Path(folder) / "Applications"
            write_app(apps, "Adobe Acrobat", "com.adobe.acrobat")
            case = {
                "action": "Uninstall Adobe Acrobat",
                "report": "Uninstall Adobe Acrobat",
                "pendingTask": "resolve",
                "appRoots": [apps],
                "trashRoot": Path(folder) / "Trash",
            }
            self.assertIsNone(perform_approved(case))
            result = resolve(case, client=None)
            self.assertFalse(result["executed"])
            self.assertIn("was not applied", result["result"])
            self.assertTrue((apps / "Adobe Acrobat.app").is_dir())

    def test_install_rejects_a_shell_command_and_calls_homebrew_for_one_package(self):
        with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}):
            rejected = install_package("firefox; rm -rf /")
        self.assertFalse(rejected["ok"])
        calls = []

        def fake(cmd, timeout=30, quiet=False):
            calls.append((cmd, timeout))
            if cmd[1:3] == ["info", "--cask"]:
                return {"ok": False, "stdout": "", "stderr": "Error: Cask 'firefox' is unavailable."}
            if cmd[1:] == ["--prefix"]:
                return {"ok": True, "stdout": str(prefix)}
            return {"ok": True, "stdout": ""}

        with tempfile.TemporaryDirectory() as folder:
            prefix = Path(folder)
            (prefix / "bin").mkdir()
            with patch("actions.shutil.which", return_value="/usr/local/bin/brew"), patch("actions.run_command", side_effect=fake):
                with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}):
                    installed = install_package("firefox")
        self.assertFalse(installed["ok"])
        self.assertNotIn("already installed", installed["message"].lower())
        self.assertIn("The package was downloaded and the application was not installed.", installed["message"])
        install = next(item for item in calls if item[1] == 600)
        text = " ".join(install[0])
        self.assertEqual(install[0][0], "osascript")
        self.assertIn("with administrator privileges", text)
        self.assertIn("SUDO_ASKPASS", text)
        self.assertIn("/usr/local/bin/brew install firefox", text)

    def test_microsoft_powerpoint_uses_the_cask_name_not_the_vendor(self):
        self.assertEqual(_package_name("Install microsoft powerpoint"), "microsoft-powerpoint")
        self.assertEqual(_package_name("Install the latest version of Zoom"), "zoom")
        calls = []

        def fake(cmd, timeout=30, quiet=False):
            calls.append(cmd)
            if cmd[1:3] == ["info", "--cask"]:
                return {"ok": True, "stdout": "==> microsoft-powerpoint (Microsoft PowerPoint)\n"}
            return {"ok": True, "stdout": "microsoft-powerpoint was installed"}

        with tempfile.TemporaryDirectory() as folder:
            apps = Path(folder) / "Applications"
            apps.mkdir()
            with patch("actions.shutil.which", return_value="/opt/homebrew/bin/brew"), patch(
                "actions._caskroom_root", return_value=Path(folder) / "Caskroom"
            ), patch("actions.run_command", side_effect=fake), patch("tools.macos_app_roots", return_value=[apps]):
                result = install_package("microsoft powerpoint")
        self.assertFalse(result["ok"])
        self.assertNotIn("already installed", result["message"].lower())
        self.assertIn("The package was downloaded and the application was not installed.", result["message"])
        self.assertEqual(calls[0][1:4], ["info", "--cask", "microsoft-powerpoint"])
        text = " ".join(calls[1])
        self.assertEqual(calls[1][0], "osascript")
        self.assertIn("with administrator privileges", text)
        self.assertIn("SUDO_ASKPASS", text)
        self.assertIn("/opt/homebrew/bin/brew install --cask microsoft-powerpoint", text)

    def test_a_broken_cask_app_is_reinstalled(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            apps = root / "Applications"
            apps.mkdir()
            version = root / "spotify" / "1.3.11.2657"
            version.mkdir(parents=True)
            link = version / "Spotify.app"
            link.symlink_to(root / "missing" / "Spotify.app")
            calls = []

            def fake(cmd, timeout=30, quiet=False):
                calls.append(cmd)
                if "info" in cmd:
                    return {"ok": True, "stdout": "==> spotify (Spotify)\n", "stderr": ""}
                (apps / "Spotify.app").mkdir()
                return {"ok": True, "stdout": "spotify was installed", "stderr": ""}

            with patch("actions.shutil.which", return_value="/opt/homebrew/bin/brew"), patch("actions._caskroom_root", return_value=root), patch("actions.run_command", side_effect=fake), patch("tools.macos_app_roots", return_value=[apps]):
                result = install_package("Spotify")
        self.assertTrue(result["ok"])
        self.assertTrue(result["verified"])
        text = " ".join(calls[1])
        self.assertEqual(calls[1][0], "osascript")
        self.assertIn("with administrator privileges", text)
        self.assertIn("/opt/homebrew/bin/brew reinstall --cask spotify", text)

    def test_resolve_uninstalls_when_repairs_are_enabled(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            apps = root / "Applications"
            write_app(apps, "Adobe Acrobat", "com.adobe.acrobat")
            case = {
                "id": 9,
                "pendingTask": "resolve",
                "action": "Uninstall Adobe Acrobat",
                "actionDetail": "Remove the application from this Mac.",
                "report": "Adobe Acrobat should be uninstalled.",
                "appRoots": [apps],
                "trashRoot": root / "Trash",
                "libraryRoot": root / "Library",
            }
            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}):
                result = resolve(case, client=None)
            self.assertTrue(result["executed"])
            self.assertIn("Uninstalled Adobe Acrobat", result["result"])
            self.assertFalse((apps / "Adobe Acrobat.app").exists())
            self.assertTrue(any(line.startswith("Moved to Trash") for line in result["proof"]["lines"]))

    def test_uninstall_removes_every_file_the_app_owns_on_macos(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            apps = root / "Applications"
            trash = root / "Trash"
            library = root / "Library"
            write_app(apps, "Spotify", "com.spotify.client")
            owned = [
                library / "Caches" / "com.spotify.client.helper",
                library / "HTTPStorages" / "com.spotify.client",
                library / "HTTPStorages" / "com.spotify.client.installer",
                library / "WebKit" / "com.spotify.client",
                library / "Saved Application State" / "com.spotify.client.savedState",
                library / "Preferences" / "com.spotify.client.plist",
                library / "Preferences" / "ByHost" / "com.spotify.client.ABC.plist",
                library / "LaunchAgents" / "com.spotify.client.plist",
                library / "Containers" / "com.spotify.client",
                library / "Group Containers" / "group.com.spotify.client",
                library / "Application Scripts" / "com.spotify.client",
                library / "Application Support" / "CrashReporter" / "Spotify_ABC",
                library / "Logs" / "DiagnosticReports" / "Spotify_2026-11-28.ips",
            ]
            for path in owned:
                path.mkdir(parents=True, exist_ok=True)
            kept = [
                library / "Caches" / "com.spotify.clientish",
                library / "Caches" / "com.example.other",
                library / "Application Support" / "Spotify Helper Tool",
                library / "Group Containers" / "group.com.example.other",
            ]
            for path in kept:
                path.mkdir(parents=True, exist_ok=True)
            case = {
                "platform": "macOS",
                "appRoots": [apps],
                "trashRoot": trash,
                "libraryRoot": library,
            }
            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}), patch("actions.run_command", return_value={"ok": False}):
                result = uninstall_application(case, "Spotify")
            self.assertTrue(result["ok"])
            self.assertTrue((trash / "Spotify.app").is_dir())
            for path in owned:
                self.assertFalse(path.exists(), path)
            for path in kept:
                self.assertTrue(path.is_dir(), path)

    def test_windows_uninstall_removes_app_data_and_never_uses_homebrew(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            programs = root / "Program Files"
            (programs / "Spotify").mkdir(parents=True)
            (programs / "Spotify" / "Spotify.exe").write_text("bin", encoding="utf-8")
            data = [root / "AppData" / "Roaming", root / "AppData" / "Local", root / "ProgramData"]
            for base in data:
                (base / "Spotify").mkdir(parents=True)
                (base / "Keep").mkdir()
            shortcuts = root / "Start Menu"
            shortcuts.mkdir()
            (shortcuts / "Spotify.lnk").write_text("link", encoding="utf-8")
            case = {
                "platform": "Windows",
                "appRoots": [programs],
                "dataRoots": data,
                "shortcutRoots": [shortcuts],
                "trashRoot": root / "Recycle Bin",
            }
            with patch("actions.run_command", return_value={"ok": False}) as run:
                result = uninstall_application(case, "Spotify")
            self.assertTrue(result["ok"])
            self.assertFalse((programs / "Spotify").exists())
            self.assertTrue((root / "Recycle Bin" / "Spotify").is_dir())
            for base in data:
                self.assertFalse((base / "Spotify").exists())
                self.assertTrue((base / "Keep").is_dir())
            self.assertFalse((shortcuts / "Spotify.lnk").exists())
            for call in run.call_args_list:
                self.assertNotIn("brew", " ".join(str(part) for part in call.args[0]))

    def test_linux_uninstall_removes_the_launcher_and_user_data(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            apps = root / "Applications"
            apps.mkdir()
            (apps / "Spotify.AppImage").write_text("bin", encoding="utf-8")
            data_home = root / ".local" / "share"
            launcher = data_home / "applications" / "spotify.desktop"
            launcher.parent.mkdir(parents=True)
            launcher.write_text("[Desktop Entry]\nName=Spotify\n", encoding="utf-8")
            data = [root / ".config", root / ".cache", data_home, root / ".local" / "state"]
            for base in data:
                (base / "Spotify").mkdir(parents=True)
                (base / "Keep").mkdir()
            case = {
                "platform": "Linux",
                "appRoots": [apps],
                "dataRoots": data,
                "dataHome": data_home,
                "trashRoot": root / "Trash",
            }
            with patch("actions.shutil.which", return_value=None), patch("actions.run_command", return_value={"ok": False}):
                result = uninstall_application(case, "Spotify")
            self.assertTrue(result["ok"])
            self.assertFalse((apps / "Spotify.AppImage").exists())
            self.assertTrue((root / "Trash" / "Spotify.AppImage").is_file())
            self.assertFalse(launcher.exists())
            for base in data:
                self.assertFalse((base / "Spotify").exists())
                self.assertTrue((base / "Keep").is_dir())

    def test_uninstall_removes_support_files_when_the_app_is_already_gone(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            apps = root / "Applications"
            apps.mkdir()
            library = root / "Library"
            owned = [
                library / "Application Support" / "Spotify",
                library / "Caches" / "Spotify",
                library / "Preferences" / "Spotify.plist",
                library / "Logs" / "Spotify",
            ]
            for path in owned:
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.suffix:
                    path.write_text("data", encoding="utf-8")
                else:
                    path.mkdir()
            kept = [
                library / "Caches" / "com.spotify.clientish",
                library / "Application Support" / "Keep",
            ]
            for path in kept:
                path.mkdir(parents=True)
            case = {"platform": "macOS", "appRoots": [apps], "trashRoot": root / "Trash", "libraryRoot": library}
            result = uninstall_application(case, "Spotify")
            self.assertTrue(result["ok"])
            for path in owned:
                self.assertFalse(path.exists(), path)
            for path in kept:
                self.assertTrue(path.exists(), path)

    def test_windows_uninstall_removes_package_data_and_a_program_folder_without_its_exe(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            programs = root / "Program Files"
            leftover = programs / "Spotify"
            leftover.mkdir(parents=True)
            (leftover / "Spotify.dll").write_text("bin", encoding="utf-8")
            local = root / "AppData" / "Local"
            owned = [
                local / "Spotify",
                local / "com.spotify.Client",
                local / "Microsoft" / "WinGet" / "Packages" / "Spotify.Spotify_1.2",
                local / "Temp" / "Spotify",
            ]
            for path in owned:
                path.mkdir(parents=True)
            kept = [local / "Keep", local / "NotSpotify", local / "Microsoft" / "WinGet" / "Packages" / "Other.App_1"]
            for path in kept:
                path.mkdir(parents=True)
            case = {
                "platform": "Windows",
                "appRoots": [programs],
                "dataRoots": [local],
                "trashRoot": root / "Recycle Bin",
            }
            with patch("actions.run_command", return_value={"ok": False}) as run:
                result = uninstall_application(case, "Spotify")
            self.assertTrue(result["ok"])
            self.assertFalse(leftover.exists())
            self.assertTrue((root / "Recycle Bin" / "Spotify").is_dir())
            for path in owned:
                self.assertFalse(path.exists(), path)
            for path in kept:
                self.assertTrue(path.is_dir(), path)
            for call in run.call_args_list:
                self.assertNotIn("brew", " ".join(str(part) for part in call.args[0]))

    def test_linux_uninstall_removes_flatpak_snap_and_config_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            apps = root / "Applications"
            apps.mkdir()
            data_home = root / ".local" / "share"
            launcher = data_home / "applications" / "com.spotify.Client.desktop"
            launcher.parent.mkdir(parents=True)
            launcher.write_text("[Desktop Entry]\nName=Spotify\n", encoding="utf-8")
            icon = data_home / "icons" / "hicolor" / "128x128" / "apps" / "spotify.png"
            icon.parent.mkdir(parents=True)
            icon.write_text("icon", encoding="utf-8")
            other_icon = data_home / "icons" / "hicolor" / "128x128" / "apps" / "notspotify.png"
            other_icon.write_text("icon", encoding="utf-8")
            data = [
                root / ".config",
                root / ".cache",
                data_home,
                root / ".local" / "state",
                root / ".var" / "app",
                root / "snap",
                data_home / "flatpak" / "app",
            ]
            owned = [
                root / ".config" / "spotify",
                root / ".var" / "app" / "com.spotify.Client",
                root / "snap" / "spotify",
                data_home / "flatpak" / "app" / "com.spotify.Client",
            ]
            for path in owned:
                path.mkdir(parents=True)
            kept = [root / ".config" / "Keep", root / ".config" / "NotSpotify"]
            for path in kept:
                path.mkdir(parents=True)
            calls = []

            def which(name):
                return "/usr/bin/flatpak" if name == "flatpak" else None

            def run(cmd, timeout=30, quiet=False):
                calls.append(cmd)
                if "list" in cmd:
                    return {"ok": True, "stdout": "com.spotify.Client\tSpotify\n"}
                return {"ok": True, "stdout": "removed"}

            case = {
                "platform": "Linux",
                "appRoots": [apps],
                "dataRoots": data,
                "dataHome": data_home,
                "trashRoot": root / "Trash",
            }
            with patch("actions.shutil.which", side_effect=which), patch("actions.run_command", side_effect=run):
                result = uninstall_application(case, "Spotify")
            self.assertTrue(result["ok"])
            self.assertFalse(launcher.exists())
            self.assertFalse(icon.exists())
            self.assertTrue(other_icon.is_file())
            for path in owned:
                self.assertFalse(path.exists(), path)
            for path in kept:
                self.assertTrue(path.is_dir(), path)
            uninstall = next(cmd for cmd in calls if "uninstall" in cmd)
            self.assertIn("--delete-data", uninstall)
            self.assertIn("com.spotify.Client", uninstall)
            for cmd in calls:
                self.assertNotIn("brew", " ".join(str(part) for part in cmd))

    def test_linux_purge_removes_a_distro_package_and_its_config(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / ".config" / "spotify"
            config.mkdir(parents=True)
            calls = []

            def which(name):
                if name in {"apt-get", "dpkg", "sudo"}:
                    return "/usr/bin/" + name
                return None

            def run(cmd, timeout=30, quiet=False):
                calls.append(cmd)
                if cmd and Path(str(cmd[0])).name == "dpkg":
                    return {"ok": True, "stdout": "Status: install ok installed\n"}
                return {"ok": True, "stdout": "purged"}

            case = {
                "platform": "Linux",
                "appRoots": [root / "Applications"],
                "dataRoots": [root / ".config"],
                "dataHome": root / ".local" / "share",
                "trashRoot": root / "Trash",
            }
            with patch("actions.platform.system", return_value="Linux"), patch(
                "actions.shutil.which", side_effect=which
            ), patch("actions.run_command", side_effect=run):
                result = uninstall_application(case, "Spotify")
            self.assertTrue(result["ok"])
            self.assertFalse(config.exists())
            purge = next(cmd for cmd in calls if "purge" in cmd)
            self.assertEqual(purge[:5], ["pkexec", "apt-get", "purge", "-y", "spotify"])
            self.assertNotIn("sudo", purge)
            for cmd in calls:
                self.assertNotIn("brew", " ".join(str(part) for part in cmd))

    def test_windows_install_uses_winget_not_homebrew(self):
        with tempfile.TemporaryDirectory() as folder:
            programs = Path(folder)

            def run(cmd, timeout=30, quiet=False):
                if "install" in " ".join(str(part) for part in cmd):
                    app = programs / "Spotify"
                    app.mkdir(exist_ok=True)
                    (app / "Spotify.exe").write_text("bin", encoding="utf-8")
                return {"ok": True, "stdout": ""}

            with patch("actions.platform.system", return_value="Windows"), patch(
                "actions.shutil.which", side_effect=lambda name: "/winget" if name == "winget" else None
            ), patch("actions.run_command", side_effect=run) as recorded, patch.dict(
                os.environ, {"ProgramFiles": str(programs), "ProgramFiles(x86)": "", "LOCALAPPDATA": ""}
            ):
                result = install_package("Spotify")
                self.assertTrue((programs / "Spotify" / "Spotify.exe").is_file())
        self.assertTrue(result["ok"])
        command = next(call.args[0] for call in recorded.call_args_list if "install" in " ".join(call.args[0]))
        text = " ".join(command)
        self.assertEqual(command[0], "powershell")
        self.assertIn("-Verb RunAs", text)
        self.assertIn("winget", text)
        self.assertIn("install", text)
        self.assertNotIn("--silent", text)
        self.assertNotIn("--disable-interactivity", text)
        self.assertNotIn("brew", text)
        for call in recorded.call_args_list:
            self.assertNotIn("brew", " ".join(str(part) for part in call.args[0]))

    def test_windows_reinstalls_when_the_program_files_are_gone(self):
        with tempfile.TemporaryDirectory() as folder:
            programs = Path(folder)
            (programs / "Spotify").mkdir()
            calls = []

            def run(cmd, timeout=30, quiet=False):
                calls.append(cmd)
                if "list" in cmd:
                    return {"ok": True, "stdout": "Spotify Spotify.Spotify 1.2\n"}
                (programs / "Spotify" / "Spotify.exe").write_text("bin", encoding="utf-8")
                return {"ok": True, "stdout": "installed"}

            with patch("actions.platform.system", return_value="Windows"), patch(
                "actions.shutil.which", side_effect=lambda name: "/winget" if name == "winget" else "/brew" if name == "brew" else None
            ), patch("actions.run_command", side_effect=run), patch.dict(
                os.environ, {"ProgramFiles": str(programs), "ProgramFiles(x86)": "", "LOCALAPPDATA": ""}
            ):
                result = install_package("Spotify")
        self.assertTrue(result["ok"])
        self.assertTrue(result["verified"])
        install = next(cmd for cmd in calls if "install" in " ".join(cmd))
        text = " ".join(install)
        self.assertIn("-Verb RunAs", text)
        self.assertIn("--force", text)
        self.assertIn("--id", text)
        self.assertIn("Spotify.Spotify", text)
        for cmd in calls:
            self.assertNotIn("brew", " ".join(cmd))

    def test_windows_install_is_not_done_when_the_program_stays_missing(self):
        with tempfile.TemporaryDirectory() as folder:
            programs = Path(folder)
            calls = []

            def run(cmd, timeout=30, quiet=False):
                calls.append(cmd)
                if "list" in cmd:
                    return {"ok": True, "stdout": "Spotify Spotify.Spotify 1.2\n"}
                return {"ok": True, "stdout": "already installed"}

            with patch("actions.platform.system", return_value="Windows"), patch(
                "actions.shutil.which", side_effect=lambda name: "/winget" if name == "winget" else None
            ), patch("actions.run_command", side_effect=run), patch.dict(
                os.environ, {"ProgramFiles": str(programs), "ProgramFiles(x86)": "", "LOCALAPPDATA": ""}
            ):
                result = install_package("Spotify")
        self.assertFalse(result["ok"])
        self.assertFalse(result["verified"])
        self.assertNotIn("already installed", result["message"].lower())
        self.assertIn("The package was downloaded and the application was not installed.", result["message"])
        install = next(cmd for cmd in calls if "install" in " ".join(cmd) and "list" not in cmd)
        text = " ".join(install)
        self.assertIn("-Verb RunAs", text)
        self.assertIn("--force", text)
        self.assertNotIn("brew", text)

    def test_linux_install_uses_flatpak_not_homebrew(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder) / "spotify"
            calls = []

            def which(name):
                if name == "flatpak":
                    return "/usr/bin/flatpak"
                if name == "brew":
                    return "/opt/homebrew/bin/brew"
                return None

            def run(cmd, timeout=30, quiet=False):
                calls.append(cmd)
                if "search" in cmd:
                    return {"ok": True, "stdout": "com.spotify.Client\tSpotify\n"}
                if "list" in cmd:
                    return {"ok": True, "stdout": ""}
                if "info" in cmd:
                    return {"ok": True, "stdout": f"{app}\n"} if app.is_dir() else {"ok": False, "stdout": ""}
                app.mkdir()
                return {"ok": True, "stdout": "installed"}

            with patch("actions.platform.system", return_value="Linux"), patch(
                "actions.shutil.which", side_effect=which
            ), patch("actions.run_command", side_effect=run):
                result = install_package("Spotify")
        self.assertTrue(result["ok"])
        self.assertTrue(result["verified"])
        install = next(cmd for cmd in calls if "install" in cmd)
        self.assertEqual(install[:4], ["/usr/bin/flatpak", "install", "--user", "-y"])
        self.assertIn("com.spotify.Client", install)
        self.assertNotIn("--reinstall", install)
        for cmd in calls:
            self.assertNotIn("brew", " ".join(cmd))

    def test_linux_reinstalls_a_flatpak_whose_files_are_gone(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder) / "spotify"
            calls = []

            def run(cmd, timeout=30, quiet=False):
                calls.append(cmd)
                if "list" in cmd:
                    return {"ok": True, "stdout": "com.spotify.Client\tSpotify\n"}
                if "info" in cmd:
                    return {"ok": True, "stdout": f"{app}\n"}
                app.mkdir()
                return {"ok": True, "stdout": "installed"}

            with patch("actions.platform.system", return_value="Linux"), patch(
                "actions.shutil.which", side_effect=lambda name: "/usr/bin/flatpak" if name == "flatpak" else None
            ), patch("actions.run_command", side_effect=run):
                result = install_package("Spotify")
        self.assertTrue(result["ok"])
        self.assertTrue(result["verified"])
        install = next(cmd for cmd in calls if "install" in cmd)
        self.assertIn("--reinstall", install)
        self.assertIn("com.spotify.Client", install)
        for cmd in calls:
            self.assertNotIn("brew", " ".join(cmd))

    def test_linux_install_is_not_done_when_the_flatpak_stays_missing(self):
        missing = Path("/tmp/system-helper-missing-spotify-flatpak")
        calls = []

        def run(cmd, timeout=30, quiet=False):
            calls.append(cmd)
            if "list" in cmd:
                return {"ok": True, "stdout": "com.spotify.Client\tSpotify\n"}
            if "info" in cmd:
                return {"ok": True, "stdout": f"{missing}\n"}
            return {"ok": True, "stdout": "already installed"}

        with patch("actions.platform.system", return_value="Linux"), patch(
            "actions.shutil.which", side_effect=lambda name: "/usr/bin/flatpak" if name == "flatpak" else None
        ), patch("actions.run_command", side_effect=run):
            result = install_package("Spotify")
        self.assertFalse(result["ok"])
        self.assertFalse(result["verified"])
        self.assertNotIn("already installed", result["message"].lower())
        self.assertIn("The package was downloaded and the application was not installed.", result["message"])
        self.assertIn("--reinstall", next(cmd for cmd in calls if "install" in cmd))

    def test_linux_reinstalls_a_snap_whose_command_is_gone(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            binary = root / "bin" / "spotify"
            binary.parent.mkdir()
            binary.symlink_to(root / "missing")
            calls = []

            def which(name):
                if name == "snap":
                    return "/usr/bin/snap"
                if name == "sudo":
                    return "/usr/bin/sudo"
                return None

            def run(cmd, timeout=30, quiet=False):
                calls.append(cmd)
                if cmd[:3] == ["sudo", "-n", "true"]:
                    return {"ok": True, "stdout": ""}
                if "list" in cmd:
                    return {"ok": True, "stdout": "Name Version\nspotify 1.2\n"}
                if "remove" in cmd:
                    return {"ok": True, "stdout": "removed"}
                if "install" in cmd:
                    binary.unlink()
                    binary.write_text("bin", encoding="utf-8")
                    return {"ok": True, "stdout": "installed"}
                return {"ok": False, "stdout": ""}

            with patch("actions.platform.system", return_value="Linux"), patch(
                "actions.shutil.which", side_effect=which
            ), patch("actions.run_command", side_effect=run), patch(
                "actions._snap_paths", return_value=(binary, root / "spotify")
            ):
                result = install_package("Spotify")
        self.assertTrue(result["ok"])
        self.assertTrue(result["verified"])
        self.assertIn("remove", next(cmd for cmd in calls if "remove" in cmd))
        install = next(cmd for cmd in calls if "install" in cmd)
        self.assertEqual(install[:3], ["pkexec", "/usr/bin/snap", "install"])
        self.assertNotIn("sudo", install)
        self.assertNotIn("-n", install)
        self.assertIn("spotify", install)
        for cmd in calls:
            self.assertNotIn("brew", " ".join(str(part) for part in cmd))

    def test_linux_reinstalls_a_distro_package_whose_program_is_gone(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            link = root / "spotify"
            link.symlink_to(root / "missing-binary")
            calls = []

            def which(name):
                if name == "apt-get":
                    return "/usr/bin/apt-get"
                if name == "dpkg":
                    return "/usr/bin/dpkg"
                if name == "sudo":
                    return "/usr/bin/sudo"
                return None

            def run(cmd, timeout=30, quiet=False):
                calls.append(cmd)
                if cmd[:3] == ["sudo", "-n", "true"]:
                    return {"ok": True, "stdout": ""}
                if Path(cmd[0]).name == "dpkg":
                    return {"ok": True, "stdout": "Status: install ok installed\n"}
                if "install" in cmd:
                    link.unlink()
                    link.write_text("bin", encoding="utf-8")
                    return {"ok": True, "stdout": "installed"}
                return {"ok": False, "stdout": ""}

            with patch("actions.platform.system", return_value="Linux"), patch(
                "actions.shutil.which", side_effect=which
            ), patch("actions.run_command", side_effect=run), patch("actions._bin_dirs", return_value=[root]):
                result = install_package("Spotify")
        self.assertTrue(result["ok"])
        self.assertTrue(result["verified"])
        install = next(cmd for cmd in calls if "install" in cmd)
        self.assertEqual(install[:4], ["pkexec", "apt-get", "install", "-y"])
        self.assertNotIn("sudo", install)
        self.assertNotIn("-n", install)
        self.assertIn("--reinstall", install)
        self.assertIn("spotify", install)
        for cmd in calls:
            self.assertNotIn("brew", " ".join(str(part) for part in cmd))

    def test_a_caskroom_installer_package_is_not_an_installed_application(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            apps = root / "Applications"
            apps.mkdir()
            cask = root / "Caskroom"
            version = cask / "microsoft-powerpoint" / "16.115.26112915"
            version.mkdir(parents=True)
            (version / "Microsoft_PowerPoint_16.115.26112915_Installer.pkg").write_text("pkg", encoding="utf-8")
            calls = []

            def run(cmd, timeout=30, quiet=False):
                calls.append(list(cmd))
                if "--json=v2" in cmd and "--cask" in cmd:
                    payload = {"casks": [{"version": "16.115.26112915", "installed": "16.115.26112915"}]}
                    return {"ok": True, "stdout": json.dumps(payload), "stderr": ""}
                if "info" in cmd and "--cask" in cmd:
                    return {"ok": True, "stdout": "==> microsoft-powerpoint (Microsoft PowerPoint)\n", "stderr": ""}
                if "cancelled" in getattr(run, "mode", ""):
                    return {"ok": False, "stdout": "", "stderr": "User cancelled the authorization."}
                return {"ok": True, "stdout": "downloaded", "stderr": ""}

            brew = "/opt/homebrew/bin/brew"
            with patch("tools.macos_app_roots", return_value=[apps]), patch("tools.shutil.which", return_value=brew), patch(
                "actions.shutil.which", return_value=brew
            ), patch("tools.run_command", side_effect=run), patch("actions.run_command", side_effect=run), patch(
                "actions._caskroom_root", return_value=cask
            ):
                status = program_status("Microsoft PowerPoint")
                result = install_approved("Microsoft PowerPoint", "16.115.26112915", "Homebrew")
                run.mode = "cancelled"
                declined = install_package("Microsoft PowerPoint")
                self.assertFalse((apps / "Microsoft PowerPoint.app").exists())
        self.assertFalse(status["installed"])
        self.assertEqual(status["version"], "")
        self.assertEqual(status["availableVersion"], "16.115.26112915")
        self.assertEqual(status["availableSource"], "Homebrew")
        self.assertFalse(result["ok"])
        self.assertNotIn("already installed", result["message"].lower())
        self.assertIn("was not applied", result["message"])
        self.assertIn("The package was downloaded and the application was not installed.", result["message"])
        install = next(cmd for cmd in calls if "reinstall" in " ".join(cmd))
        text = " ".join(install)
        self.assertEqual(install[0], "osascript")
        self.assertIn("with administrator privileges", text)
        self.assertIn("SUDO_ASKPASS", text)
        self.assertIn("reinstall --cask microsoft-powerpoint", text)
        self.assertIn("The install was not approved.", declined["message"])
        self.assertNotIn("already installed", declined["message"].lower())

    def test_a_short_name_matches_the_downloaded_cask_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cask = root / "Caskroom"
            version = cask / "microsoft-powerpoint" / "16.115.26112915"
            version.mkdir(parents=True)
            (version / "Microsoft_PowerPoint_16.115.26112915_Installer.pkg").write_text("pkg", encoding="utf-8")
            (cask / "microsoft-excel" / "16.115").mkdir(parents=True)
            with patch("actions.shutil.which", return_value="/opt/homebrew/bin/brew"), patch(
                "actions._caskroom_root", return_value=cask
            ):
                one = local_cask_matches("powerpoint")
                exact = local_cask_matches("Microsoft Powerpoint")
                many = local_cask_matches("microsoft")
                other = local_cask_matches("vlc")
        self.assertEqual(one, [{
            "token": "microsoft-powerpoint",
            "name": "Microsoft Powerpoint",
            "version": "16.115.26112915",
            "source": "Homebrew",
        }])
        self.assertEqual(exact, one)
        self.assertEqual({item["token"] for item in many}, {"microsoft-powerpoint", "microsoft-excel"})
        self.assertEqual(other, [])

    def test_uninstall_removes_a_downloaded_cask_when_the_app_is_absent(self):
        calls = []

        def run(cmd, timeout=30, quiet=False):
            calls.append(list(cmd))
            if any("uninstall" in str(part) for part in cmd):
                return {"ok": True, "stdout": "Uninstalled microsoft-powerpoint", "stderr": ""}
            return {"ok": True, "stdout": "", "stderr": ""}

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            case = {
                "action": "Uninstall Microsoft Powerpoint",
                "programName": "Microsoft Powerpoint",
                "programVersion": "16.115.26112915",
                "programSource": "Homebrew",
                "report": "please uninstall powerpoint",
                "supportRoots": [],
                "libraryRoot": root / "Library",
                "trashRoot": root / "Trash",
            }
            missing = {"ok": True, "installed": False, "version": "", "source": "", "availableVersion": "", "availableSource": ""}
            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}), patch(
                "actions.program_status", return_value=missing
            ), patch("actions.program_remains", return_value=False), patch(
                "actions._matching_casks", return_value=["microsoft-powerpoint"]
            ), patch("actions.shutil.which", return_value="/opt/homebrew/bin/brew"), patch(
                "actions.run_command", side_effect=run
            ), patch("actions._matching_apps", return_value=[]), patch("actions._leftover_paths", return_value=[]):
                result = perform_approved(case)
        self.assertNotIn("already not installed", result["message"].lower())
        text = " ".join(str(part) for cmd in calls for part in cmd)
        self.assertIn("brew", text)
        self.assertIn("uninstall", text)
        self.assertIn("--cask", text)
        self.assertIn("microsoft-powerpoint", text)
        self.assertIn("osascript", text)
        self.assertIn("with administrator privileges", text)
        self.assertNotIn("sudo -n", text)

    def test_a_windows_listing_without_program_files_runs_the_installer(self):
        with tempfile.TemporaryDirectory() as folder:
            programs = Path(folder)
            calls = []

            def which(name):
                return "/winget" if name == "winget" else None

            def run(cmd, timeout=30, quiet=False):
                calls.append(list(cmd))
                if "list" in cmd or "show" in cmd:
                    return {"ok": True, "stdout": "Name Id Version\nSpotify Spotify.Spotify 1.2.3\nVersion: 1.2.3\n", "stderr": ""}
                if getattr(run, "mode", "") == "declined":
                    return {"ok": False, "stdout": "", "stderr": "The user dismissed User Account Control."}
                return {"ok": True, "stdout": "downloaded", "stderr": ""}

            with patch("tools.platform.system", return_value="Windows"), patch("actions.platform.system", return_value="Windows"), patch(
                "tools.shutil.which", side_effect=which
            ), patch("actions.shutil.which", side_effect=which), patch("tools.run_command", side_effect=run), patch(
                "actions.run_command", side_effect=run
            ), patch.dict(os.environ, {"ProgramFiles": str(programs), "ProgramFiles(x86)": "", "LOCALAPPDATA": ""}):
                status = program_status("Spotify")
                result = install_package("Spotify")
                run.mode = "declined"
                declined = install_package("Spotify")
                self.assertFalse((programs / "Spotify").exists())
        self.assertFalse(status["installed"])
        self.assertFalse(result["ok"])
        self.assertNotIn("already installed", result["message"].lower())
        self.assertIn("The package was downloaded and the application was not installed.", result["message"])
        install = next(cmd for cmd in calls if "install" in " ".join(cmd) and "list" not in cmd)
        text = " ".join(install)
        self.assertIn("-Verb RunAs", text)
        self.assertIn("--force", text)
        self.assertNotIn("--silent", text)
        self.assertNotIn("--disable-interactivity", text)
        self.assertNotIn("brew", text)
        self.assertIn("The install was not approved.", declined["message"])

    def test_a_linux_package_record_without_the_program_runs_the_installer(self):
        with tempfile.TemporaryDirectory() as folder:
            bins = Path(folder)
            calls = []

            def which(name):
                if name in {"apt-get", "dpkg", "apt-cache", "sudo"}:
                    return "/usr/bin/" + name
                return None

            def run(cmd, timeout=30, quiet=False):
                calls.append(list(cmd))
                if list(cmd[:3]) == ["sudo", "-n", "true"]:
                    return {"ok": False, "stdout": "", "stderr": "sudo: a password is required"}
                if Path(str(cmd[0])).name == "dpkg":
                    return {"ok": True, "stdout": "Status: install ok installed\n", "stderr": ""}
                if Path(str(cmd[0])).name == "apt-cache":
                    return {"ok": True, "stdout": "Installed: 1.2.3\nCandidate: 1.2.3\n", "stderr": ""}
                if getattr(run, "mode", "") == "declined":
                    return {"ok": False, "stdout": "", "stderr": "polkit: authorization dismissed"}
                return {"ok": True, "stdout": "downloaded", "stderr": ""}

            with patch("tools.platform.system", return_value="Linux"), patch("actions.platform.system", return_value="Linux"), patch(
                "tools.shutil.which", side_effect=which
            ), patch("actions.shutil.which", side_effect=which), patch("tools.linux_bin_dirs", return_value=[bins]), patch(
                "actions._bin_dirs", return_value=[bins]
            ), patch("tools.run_command", side_effect=run), patch("actions.run_command", side_effect=run):
                status = program_status("Spotify")
                result = install_package("Spotify")
                run.mode = "declined"
                declined = install_package("Spotify")
                self.assertFalse((bins / "spotify").exists())
        self.assertFalse(status["installed"])
        self.assertFalse(result["ok"])
        self.assertNotIn("already installed", result["message"].lower())
        self.assertIn("The package was downloaded and the application was not installed.", result["message"])
        install = next(cmd for cmd in calls if "apt-get" in cmd and "install" in cmd)
        self.assertEqual(install[:4], ["pkexec", "apt-get", "install", "-y"])
        self.assertNotIn("sudo", install)
        self.assertNotIn("-n", install)
        self.assertIn("spotify", install)
        self.assertFalse(any(cmd[:3] == ["sudo", "-n", "true"] for cmd in calls))
        self.assertIn("The install was not approved.", declined["message"])

    def test_same_release_compares_version_segments(self):
        self.assertTrue(same_version("16.115", "16.115.26112915"))
        self.assertTrue(same_version("16.115.26112915", "16.115"))
        self.assertFalse(same_version("1.2.3", "9.9.9"))
        self.assertFalse(same_version("16.114", "16.115"))
        self.assertFalse(same_version("1.2.3", "1.2.30"))
        self.assertFalse(same_version("", "16.115"))

    def test_a_present_release_is_verified_on_mac_windows_and_linux(self):
        present = {
            "macOS": {
                "installed": True,
                "version": "16.115",
                "source": "Applications",
                "availableVersion": "16.115.26112915",
                "availableSource": "Homebrew",
                "approvedSource": "Homebrew",
            },
            "Windows": {
                "installed": True,
                "version": "",
                "source": "Programs",
                "availableVersion": "16.115.26112915",
                "availableSource": "winget",
                "approvedSource": "winget",
            },
            "Linux": {
                "installed": True,
                "version": "",
                "source": "Programs",
                "availableVersion": "16.115.26112915",
                "availableSource": "apt",
                "approvedSource": "apt",
            },
        }
        for system, status in present.items():
            approved = status["approvedSource"]
            with self.subTest(system=system), patch("actions.program_status", return_value={"ok": True, **status}), patch(
                "actions.install_package"
            ) as install, patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}):
                recorded = install_approved("Microsoft PowerPoint", "16.115.26112915", approved)
                case = {
                    "pendingTask": "resolve",
                    "action": "Install Microsoft PowerPoint",
                    "programName": "Microsoft PowerPoint",
                    "programVersion": "16.115.26112915",
                    "programSource": approved,
                }
                done = resolve(case, client=None)
            install.assert_not_called()
            self.assertTrue(recorded["verified"])
            self.assertNotIn("not version", recorded["message"])
            self.assertTrue(done["selfTest"]["ok"])
            self.assertTrue(done["executed"])

        other = {
            "ok": True,
            "installed": True,
            "version": "16.114",
            "source": "Applications",
            "availableVersion": "16.115.26112915",
            "availableSource": "Homebrew",
        }
        with patch("actions.program_status", return_value=other), patch(
            "actions.install_package", return_value={"ok": True, "message": "Installed Microsoft PowerPoint.", "lines": []}
        ):
            refused = install_approved("Microsoft PowerPoint", "16.115.26112915", "Homebrew")
        self.assertFalse(refused["verified"])
        self.assertIn("not version", refused["message"])

    def test_one_approval_dialog_covers_mac_windows_and_linux(self):
        install = ["install", "--name", "Microsoft PowerPoint"]
        with patch("actions.platform.system", return_value="Darwin"):
            mac = " ".join(_approval_argv(["/opt/homebrew/bin/brew", "install", "--cask", "microsoft-powerpoint"]))
        with patch("actions.platform.system", return_value="Windows"):
            windows = " ".join(_approval_argv(["winget", *install]))
        with patch("actions.platform.system", return_value="Linux"):
            linux = _approval_argv(["apt-get", "install", "-y", "microsoft-powerpoint"])
        self.assertIn("osascript", mac)
        self.assertIn("with administrator privileges", mac)
        self.assertIn("SUDO_ASKPASS", mac)
        self.assertIn("brew install --cask microsoft-powerpoint", mac)
        self.assertNotIn("Password:", mac)
        self.assertIn("-Verb RunAs", windows)
        self.assertIn("winget", windows)
        self.assertNotIn("brew", windows.lower())
        self.assertNotIn("Password:", windows)
        self.assertEqual(linux[:2], ["pkexec", "apt-get"])
        self.assertNotIn("sudo", linux)
        self.assertNotIn("-n", linux)

    def test_windows_dark_mode_uses_the_registry_not_macos_scripts(self):
        with patch("actions.platform.system", return_value="Windows"), patch("actions.run_command", return_value={"ok": True}) as run:
            result = set_appearance("Turn on dark mode")
        self.assertTrue(result["ok"])
        commands = [call.args[0] for call in run.call_args_list]
        self.assertTrue(any(command[0] == "reg" for command in commands))
        self.assertFalse(any("osascript" in " ".join(command) for command in commands))

    def test_linux_dark_mode_uses_gsettings(self):
        with patch("actions.platform.system", return_value="Linux"), patch(
            "actions.shutil.which", return_value="/usr/bin/gsettings"
        ), patch("actions.run_command", return_value={"ok": True}) as run:
            result = set_appearance("Enable dark mode")
        self.assertTrue(result["ok"])
        self.assertIn("gsettings", run.call_args.args[0][0])

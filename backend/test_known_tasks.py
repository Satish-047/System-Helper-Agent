"""The five programs and four problem reports, on macOS, Windows, and Linux.

No installer is started. The package command, the approval dialog, and the
application check are asserted with stand-ins.
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from actions import (
    _linux_package_uninstall,
    _remove_casks,
    _windows_package_uninstall,
    install_package,
    known_program,
)
from tools import program_status
from agent1 import _route, _use_built_in_repair
from windows_repairs import find

# name, Homebrew cask, winget id, Linux package, command name, application that proves it
PROGRAMS = (
    ("Spotify", "spotify", "Spotify.Spotify", "spotify", "spotify", "Spotify"),
    ("Google Chrome", "google-chrome", "Google.Chrome", "google-chrome-stable", "google-chrome", "Google Chrome"),
    ("Microsoft Edge", "microsoft-edge", "Microsoft.Edge", "microsoft-edge-stable", "microsoft-edge", "Microsoft Edge"),
    ("Microsoft Office", "microsoft-office", "Microsoft.Office", "", "", "Microsoft Word"),
    ("TeamViewer", "teamviewer", "TeamViewer.TeamViewer", "teamviewer", "teamviewer", "TeamViewer"),
)

REPORTS = (
    "My Laptop is not working properly",
    "Laptop Slow down",
    "Wifi Configuration",
    "Bluetooth Configuration",
)


class KnownTaskTests(unittest.TestCase):
    def test_each_program_installs_from_the_mac_cask_as_the_user(self):
        for name, cask, _winget, _linux, _binary, app in PROGRAMS:
            with self.subTest(name=name):
                self._assert_mac_install(name, cask, app)

    def test_a_download_without_the_application_is_not_installed(self):
        calls = []

        def fake(cmd, timeout=30, quiet=False):
            calls.append(cmd)
            if "info" in cmd:
                return {"ok": True, "stdout": "==> spotify (Spotify)\n", "stderr": ""}
            return {"ok": True, "stdout": "downloaded", "stderr": ""}

        with tempfile.TemporaryDirectory() as folder:
            apps = Path(folder) / "Applications"
            apps.mkdir()
            with patch("actions.platform.system", return_value="Darwin"), patch(
                "actions.shutil.which", return_value="/opt/homebrew/bin/brew"
            ), patch("actions._caskroom_root", return_value=Path(folder) / "Caskroom"), patch(
                "actions.run_command", side_effect=fake
            ), patch("tools.macos_app_roots", return_value=[apps]), patch.dict(os.environ, {"USER": "tester"}):
                result = install_package("Spotify")
        self.assertFalse(result["ok"])
        self.assertFalse(result["verified"])
        self.assertIn("The package was downloaded and the application was not installed.", result["message"])
        text = " ".join(calls[-1])
        self.assertIn("sudo -A -u tester", text)
        self.assertNotIn("sudo -n", text)

    def test_each_program_installs_from_its_winget_id(self):
        for name, _cask, winget, _linux, _binary, _app in PROGRAMS:
            with self.subTest(name=name):
                self._assert_windows_install(name, winget)

    def test_each_linux_package_uses_polkit_and_office_is_refused(self):
        for name, _cask, _winget, package, binary, _app in PROGRAMS:
            with self.subTest(name=name):
                if not package:
                    self._assert_linux_office(name)
                else:
                    self._assert_linux_install(name, package, binary)

    def test_spotify_uses_its_flatpak_id_before_the_distro_package(self):
        with tempfile.TemporaryDirectory() as folder:
            location = Path(folder) / "com.spotify.Client"
            calls = []

            def fake(cmd, timeout=30, quiet=False):
                calls.append(cmd)
                if "install" in cmd:
                    location.mkdir(exist_ok=True)
                    return {"ok": True, "stdout": "installed", "stderr": ""}
                if "info" in cmd:
                    return {"ok": True, "stdout": str(location) + "\n", "stderr": ""}
                return {"ok": True, "stdout": "", "stderr": ""}

            with patch("actions.platform.system", return_value="Linux"), patch(
                "actions.shutil.which", side_effect=lambda binary: "/usr/bin/flatpak" if binary == "flatpak" else None
            ), patch("actions.run_command", side_effect=fake):
                result = install_package("Spotify")
        self.assertTrue(result["verified"])
        install = next(cmd for cmd in calls if "install" in cmd)
        self.assertIn("com.spotify.Client", install)
        self.assertNotIn("apt-get", " ".join(str(part) for part in install))

    def test_uninstall_uses_the_same_package_id_and_the_approval_dialog(self):
        with patch("actions.platform.system", return_value="Darwin"), patch(
            "actions.shutil.which", return_value="/opt/homebrew/bin/brew"
        ), patch.dict(os.environ, {"USER": "tester"}):
            calls = []

            def fake(cmd, timeout=30, quiet=False):
                calls.append(cmd)
                return {"ok": True, "stdout": "uninstalled", "stderr": ""}

            with patch("actions.run_command", side_effect=fake):
                _remove_casks(["google-chrome"])
        text = " ".join(calls[0])
        self.assertEqual(calls[0][0], "osascript")
        self.assertIn("with administrator privileges", text)
        self.assertIn("sudo -A -u tester", text)
        self.assertIn("brew uninstall --cask --force google-chrome", text)
        self.assertNotIn("sudo -n", text)

        with patch("actions.platform.system", return_value="Windows"), patch(
            "actions.shutil.which", side_effect=lambda binary: "/winget" if binary == "winget" else None
        ):
            calls = []

            def windows(cmd, timeout=30, quiet=False):
                calls.append(cmd)
                return {"ok": True, "stdout": "", "stderr": ""}

            with patch("actions.run_command", side_effect=windows):
                note, removed = _windows_package_uninstall("winget", "Microsoft Edge", {})
        self.assertEqual(removed, 1)
        text = " ".join(calls[0])
        self.assertIn("-Verb RunAs", text)
        self.assertIn("--id", text)
        self.assertIn("Microsoft.Edge", text)
        self.assertNotIn("brew", text.lower())
        self.assertIn("Removed", note)

        with patch("actions.platform.system", return_value="Linux"), patch(
            "actions.shutil.which", return_value="/usr/bin/apt-get"
        ):
            calls = []

            def linux(cmd, timeout=30, quiet=False):
                calls.append(cmd)
                return {"ok": True, "stdout": "purged", "stderr": ""}

            with patch("actions.run_command", side_effect=linux):
                note, removed = _linux_package_uninstall("apt-get", "teamviewer")
        self.assertEqual(removed, 1)
        self.assertEqual(calls[0][:5], ["pkexec", "apt-get", "purge", "-y", "teamviewer"])
        self.assertNotIn("sudo", calls[0])

    def test_the_four_reports_are_faults_on_every_system(self):
        for report in REPORTS:
            with self.subTest(report=report):
                self.assertEqual(_route(report), ("fault", ""))
        self.assertEqual(_route("describe bluetooth configure"), ("unclear", ""))
        for name, _cask, _winget, _linux, _binary, _app in PROGRAMS:
            self.assertEqual(_route(f"Install {name}")[0], "install")
            self.assertEqual(_route(f"Uninstall {name}")[0], "uninstall")

    def test_vs_code_uses_the_visual_studio_code_package(self):
        found = known_program("VS Code")
        self.assertEqual(found.cask, "visual-studio-code")
        self.assertEqual(known_program("VSCode").winget, "Microsoft.VisualStudioCode")
        self.assertEqual(known_program("Visual Studio Code").linux, "code")
        self.assertEqual(known_program("Visual Studio Code").flatpak, "com.visualstudio.code")
        calls = []

        def fake(cmd, timeout=30, quiet=False):
            calls.append(cmd)
            if "info" in cmd and "--cask" in cmd:
                return {
                    "ok": True,
                    "stdout": '{"casks":[{"token":"visual-studio-code","version":"1.96.2"}]}',
                    "stderr": "",
                }
            return {"ok": True, "stdout": "", "stderr": ""}

        with patch("tools.platform.system", return_value="Darwin"), patch(
            "tools.shutil.which", return_value="/opt/homebrew/bin/brew"
        ), patch("tools.run_command", side_effect=fake), patch("tools.macos_app_roots", return_value=[]):
            status = program_status("VS Code")
        self.assertEqual(calls[0][1:4], ["info", "--cask", "--json=v2"])
        self.assertEqual(calls[0][4], "visual-studio-code")
        self.assertEqual(status["availableVersion"], "1.96.2")
        self.assertEqual(status["availableSource"], "Homebrew")
        self.assertFalse(status["installed"])
        self._assert_mac_install("VS Code", "visual-studio-code", "Visual Studio Code")
        self._assert_windows_install("VS Code", "Microsoft.VisualStudioCode")
        self._assert_linux_install("VS Code", "code", "code")

    def test_wifi_configuration_is_the_windows_adapter_repair(self):
        repair = find("Wifi Configuration")
        self.assertIsNotNone(repair)
        self.assertEqual(repair.key, "wifi_restart")
        self.assertIsNone(find("Bluetooth Configuration"))
        findings = {"action": "", "classification": "software", "advice": "old advice"}
        with patch("windows_repairs.is_windows", return_value=True):
            _use_built_in_repair(findings, "Wifi Configuration", "")
        self.assertEqual(findings["action"], "Restart the Wi-Fi adapter")
        self.assertEqual(findings["advice"], "")
        left = {"action": "", "classification": "software", "advice": "keep"}
        with patch("windows_repairs.is_windows", return_value=False):
            _use_built_in_repair(left, "Wifi Configuration", "")
        self.assertEqual(left["action"], "")
        self.assertEqual(left["advice"], "keep")

    def _assert_mac_install(self, name: str, cask: str, app: str) -> None:
        with tempfile.TemporaryDirectory() as folder:
            apps = Path(folder) / "Applications"
            apps.mkdir()

            def fake(cmd, timeout=30, quiet=False):
                if "info" in cmd:
                    return {"ok": True, "stdout": f"==> {cask}\n", "stderr": ""}
                (apps / f"{app}.app").mkdir()
                return {"ok": True, "stdout": "installed", "stderr": ""}

            with patch("actions.platform.system", return_value="Darwin"), patch(
                "actions.shutil.which", return_value="/opt/homebrew/bin/brew"
            ), patch("actions._caskroom_root", return_value=Path(folder) / "Caskroom"), patch(
                "actions.run_command", side_effect=fake
            ) as recorded, patch("tools.macos_app_roots", return_value=[apps]), patch.dict(
                os.environ, {"USER": "tester"}
            ):
                result = install_package(name)
        self.assertTrue(result["ok"], result.get("message"))
        self.assertTrue(result["verified"])
        command = next(call.args[0] for call in recorded.call_args_list if call.args[0][0] == "osascript")
        text = " ".join(command)
        self.assertIn("with administrator privileges", text)
        self.assertIn("SUDO_ASKPASS", text)
        self.assertIn("sudo -A -u tester", text)
        self.assertIn(f"/opt/homebrew/bin/brew install --cask {cask}", text)
        self.assertNotIn("sudo -n", text)

    def _assert_windows_install(self, name: str, winget: str) -> None:
        with tempfile.TemporaryDirectory() as folder:
            programs = Path(folder)

            catalog = known_program(name)
            label = catalog.name if catalog else name

            def fake(cmd, timeout=30, quiet=False):
                if "install" in " ".join(str(part) for part in cmd):
                    app = programs / label
                    app.mkdir(exist_ok=True)
                    (app / f"{label}.exe").write_text("bin", encoding="utf-8")
                return {"ok": True, "stdout": "", "stderr": ""}

            with patch("actions.platform.system", return_value="Windows"), patch(
                "actions.shutil.which", side_effect=lambda binary: "/winget" if binary == "winget" else None
            ), patch("actions.run_command", side_effect=fake) as recorded, patch.dict(
                os.environ, {"ProgramFiles": str(programs), "ProgramFiles(x86)": "", "LOCALAPPDATA": ""}
            ):
                result = install_package(name)
        self.assertTrue(result["ok"], result.get("message"))
        self.assertTrue(result["verified"])
        command = next(call.args[0] for call in recorded.call_args_list if "install" in " ".join(call.args[0]))
        text = " ".join(command)
        self.assertEqual(command[0], "powershell")
        self.assertIn("-Verb RunAs", text)
        self.assertIn("--id", text)
        self.assertIn(winget, text)
        self.assertNotIn("brew", text.lower())

    def _assert_linux_install(self, name: str, package: str, binary: str) -> None:
        with tempfile.TemporaryDirectory() as folder:
            bins = Path(folder)

            def which(binary_name):
                if binary_name == "apt-get":
                    return "/usr/bin/apt-get"
                return None

            def fake(cmd, timeout=30, quiet=False):
                if "install" in cmd:
                    (bins / binary).write_text("bin", encoding="utf-8")
                return {"ok": True, "stdout": "", "stderr": ""}

            with patch("actions.platform.system", return_value="Linux"), patch(
                "actions.shutil.which", side_effect=which
            ), patch("actions._bin_dirs", return_value=[bins]), patch("actions.run_command", side_effect=fake) as recorded:
                result = install_package(name)
        self.assertTrue(result["ok"], result.get("message"))
        self.assertTrue(result["verified"])
        command = next(call.args[0] for call in recorded.call_args_list if "install" in call.args[0])
        self.assertEqual(command[:4], ["pkexec", "apt-get", "install", "-y"])
        self.assertEqual(command[-1], package)
        self.assertNotIn("sudo", command)

    def _assert_linux_office(self, name: str) -> None:
        with patch("actions.platform.system", return_value="Linux"), patch("actions.run_command") as recorded:
            result = install_package(name)
        self.assertFalse(result["ok"])
        self.assertFalse(result["verified"])
        self.assertIn("not available", result["message"].lower())
        recorded.assert_not_called()


if __name__ == "__main__":
    unittest.main()

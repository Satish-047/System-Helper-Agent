"""An application nested under a vendor folder is installed, and uninstall removes that product."""

import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from actions import _is_product_folder, _uninstall_approved, uninstall_application
from agent2 import resolve
from agent3 import verify
from ai_client import AIResponse
from tools import linux_application, macos_application, program_status, windows_application


def write_bundle(folder: Path, name: str, identifier: str, version: str) -> Path:
    app = folder / f"{name}.app"
    contents = app / "Contents"
    contents.mkdir(parents=True)
    (contents / "MacOS").mkdir()
    with (contents / "Info.plist").open("wb") as handle:
        plistlib.dump(
            {"CFBundleName": name, "CFBundleIdentifier": identifier, "CFBundleShortVersionString": version},
            handle,
        )
    return app


class Down:
    def chat(self, messages, tools=None, temperature=0.2, max_tokens=700):
        raise RuntimeError("model down")


class FakeClient:
    def chat(self, messages, tools=None, temperature=0.2, max_tokens=700):
        return AIResponse(text='{"passed": true, "suitable": true, "summary": "It is gone.", "evidence": []}', tool_calls=[])


class NestedAppTests(unittest.TestCase):
    def test_creative_cloud_is_found_and_uninstalled_on_mac_windows_and_linux(self):
        self._mac()
        self._windows()
        self._linux()

    def _mac(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            apps = root / "Applications"
            bundle = write_bundle(
                apps / "Utilities" / "Adobe Creative Cloud" / "ACC",
                "Creative Cloud",
                "com.adobe.acc",
                "6.4.1",
            )
            helper = bundle / "Contents" / "Helpers" / "Helper.app"
            helper.mkdir(parents=True)
            keep = write_bundle(apps / "Utilities", "Keep", "com.example.keep", "1.0")
            other = write_bundle(apps / "Adobe", "Photoshop", "com.adobe.photoshop", "25.0")
            direct = write_bundle(apps, "Microsoft PowerPoint", "com.microsoft.powerpoint", "16.115")
            product = apps / "Utilities" / "Adobe Creative Cloud"
            case = {
                "platform": "macOS",
                "action": "Uninstall Creative Cloud",
                "programName": "Creative Cloud",
                "appRoots": [apps],
                "trashRoot": root / "Trash",
                "libraryRoot": root / "Library",
                "selfTest": {"ok": True, "detail": "Creative Cloud is already not installed."},
            }
            with patch("tools.macos_app_roots", return_value=[apps]), patch("tools.shutil.which", return_value=None):
                status = program_status("Creative Cloud")
                found = macos_application("Creative Cloud")
                hidden = macos_application("Helper")
                powerpoint = macos_application("Microsoft PowerPoint")
            self.assertTrue(status["installed"])
            self.assertEqual(status["version"], "6.4.1")
            self.assertEqual(status["source"], "Applications")
            self.assertTrue(found["installed"])
            self.assertEqual(found["version"], "6.4.1")
            self.assertEqual(found["source"], "Applications")
            self.assertFalse(hidden["installed"])
            self.assertTrue(powerpoint["installed"])
            self.assertTrue(_is_product_folder(product, "Creative Cloud"))
            self.assertFalse(_is_product_folder(apps / "Adobe", "Creative Cloud"))
            with patch("tools.platform.system", return_value="Darwin"):
                present = program_status("Creative Cloud", roots=[apps])
            self.assertTrue(present["installed"])
            self.assertEqual(present["version"], "6.4.1")
            still = verify(case, passed=True, client=FakeClient())
            failed_model = verify(case, passed=True, client=Down())
            self.assertFalse(still["passed"])
            self.assertEqual(still["failedCheck"], "program still present")
            self.assertEqual(failed_model["failedCheck"], "program still present")
            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}):
                result = resolve(case, client=Down())
            self.assertNotIn("already not installed", result["result"].lower())
            self.assertFalse(product.exists())
            self.assertTrue((root / "Trash" / "Adobe Creative Cloud").is_dir())
            self.assertTrue(keep.is_dir())
            self.assertTrue(other.is_dir())
            self.assertTrue((apps / "Adobe").is_dir())
            self.assertTrue(direct.is_dir())
            with patch("tools.platform.system", return_value="Darwin"):
                gone = program_status("Creative Cloud", roots=[apps])
            self.assertFalse(gone["installed"])
            passed = verify(case, passed=True, client=Down())
            self.assertTrue(passed["passed"])
            self.assertEqual(passed["failedCheck"], "")

        with tempfile.TemporaryDirectory() as folder:
            empty = Path(folder) / "Applications"
            empty.mkdir()
            with patch("tools.macos_app_roots", return_value=[empty]), patch("tools.shutil.which", return_value=None), patch(
                "actions.vendor_support_roots", return_value=[]
            ):
                missing = program_status("Creative Cloud")
                declined = _uninstall_approved({"action": "Uninstall Creative Cloud", "programName": "Creative Cloud"}, "Uninstall Creative Cloud")
            self.assertFalse(missing["installed"])
            self.assertIn("already not installed", declined["message"].lower())

    def _windows(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            programs = root / "Program Files"
            exe = programs / "Adobe" / "Adobe Creative Cloud" / "ACC" / "Creative Cloud.exe"
            exe.parent.mkdir(parents=True)
            exe.write_text("bin", encoding="utf-8")
            other = programs / "Adobe" / "Photoshop" / "Photoshop.exe"
            other.parent.mkdir(parents=True)
            other.write_text("bin", encoding="utf-8")
            direct = programs / "Spotify" / "Spotify.exe"
            direct.parent.mkdir(parents=True)
            direct.write_text("bin", encoding="utf-8")
            product = programs / "Adobe" / "Adobe Creative Cloud"
            case = {
                "platform": "Windows",
                "action": "Uninstall Creative Cloud",
                "programName": "Creative Cloud",
                "appRoots": [programs],
                "trashRoot": root / "Recycle Bin",
            }
            env = {"ProgramFiles": str(programs), "ProgramFiles(x86)": "", "LOCALAPPDATA": ""}
            with patch("tools.platform.system", return_value="Windows"), patch.dict(os.environ, env), patch(
                "tools.shutil.which", return_value=None
            ):
                status = program_status("Creative Cloud")
                found = windows_application("Creative Cloud")
                spotify = windows_application("Spotify")
            self.assertTrue(status["installed"])
            self.assertEqual(status["source"], "Programs")
            self.assertTrue(found["installed"])
            self.assertEqual(found["source"], "Programs")
            self.assertTrue(spotify["installed"])
            with patch("actions.run_command", return_value={"ok": False}):
                result = uninstall_application(case, "Creative Cloud")
            self.assertTrue(result["ok"])
            self.assertNotIn("already not installed", result["message"].lower())
            self.assertFalse(product.exists())
            self.assertTrue((root / "Recycle Bin" / "Adobe Creative Cloud").is_dir())
            self.assertTrue(other.is_file())
            self.assertTrue((programs / "Adobe").is_dir())
            self.assertTrue(direct.is_file())
            with patch("tools.platform.system", return_value="Windows"):
                gone = program_status("Creative Cloud", roots=[programs])
            self.assertFalse(gone["installed"])

    def _linux(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            opt = root / "opt"
            binary = opt / "adobe" / "creative-cloud" / "bin" / "creative-cloud"
            binary.parent.mkdir(parents=True)
            binary.write_text("bin", encoding="utf-8")
            other = opt / "adobe" / "photoshop" / "photoshop"
            other.parent.mkdir(parents=True)
            other.write_text("bin", encoding="utf-8")
            direct_root = root / "bin"
            direct = direct_root / "spotify"
            direct.parent.mkdir(parents=True)
            direct.write_text("bin", encoding="utf-8")
            product = opt / "adobe" / "creative-cloud"
            case = {
                "platform": "Linux",
                "action": "Uninstall Creative Cloud",
                "programName": "Creative Cloud",
                "appRoots": [opt],
                "trashRoot": root / "Trash",
                "dataRoots": [root / ".config"],
                "dataHome": root / ".local" / "share",
            }
            with patch("tools.platform.system", return_value="Linux"), patch(
                "tools.linux_install_roots", return_value=[opt, direct_root]
            ), patch("tools.shutil.which", return_value=None):
                status = program_status("Creative Cloud")
                found = linux_application("Creative Cloud")
                spotify = linux_application("Spotify")
            self.assertTrue(status["installed"])
            self.assertEqual(status["source"], "Programs")
            self.assertTrue(found["installed"])
            self.assertEqual(found["source"], "Programs")
            self.assertTrue(spotify["installed"])
            with patch("actions.shutil.which", return_value=None), patch("actions.run_command", return_value={"ok": False}):
                result = uninstall_application(case, "Creative Cloud")
            self.assertTrue(result["ok"])
            self.assertNotIn("already not installed", result["message"].lower())
            self.assertFalse(product.exists())
            self.assertTrue((root / "Trash" / "creative-cloud").is_dir())
            self.assertTrue(other.is_file())
            self.assertTrue((opt / "adobe").is_dir())
            self.assertTrue(direct.is_file())
            with patch("tools.platform.system", return_value="Linux"):
                gone = program_status("Creative Cloud", roots=[opt])
            self.assertFalse(gone["installed"])

    def test_a_program_five_levels_down_is_outside_the_search(self):
        with tempfile.TemporaryDirectory() as folder:
            apps = Path(folder) / "Applications"
            write_bundle(apps / "a" / "b" / "c" / "d", "Creative Cloud", "com.adobe.acc", "1")
            with patch("tools.macos_app_roots", return_value=[apps]):
                self.assertFalse(macos_application("Creative Cloud")["installed"])


if __name__ == "__main__":
    unittest.main()

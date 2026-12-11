"""A vendor uninstall includes programs in the vendor support folder."""

import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from actions import _delete_elevated, _uninstall_approved, perform_approved, vendor_support_roots
from agent1 import investigate
from agent3 import verify
from orchestrator import apply_accept, apply_decline


SUPPORT_SENTENCE = (
    "Some of them do not appear in Choose Application "
    "because they are installed in the vendor support folder. Should I remove these?"
)


class Down:
    def chat(self, messages, tools=None, temperature=0.2, max_tokens=700):
        raise RuntimeError("model down")


def write_bundle(folder: Path, name: str) -> Path:
    app = folder / f"{name}.app"
    contents = app / "Contents"
    contents.mkdir(parents=True)
    with (contents / "Info.plist").open("wb") as handle:
        plistlib.dump({"CFBundleName": name, "CFBundleIdentifier": "com.example.keep"}, handle)
    return app


class VendorSupportTests(unittest.TestCase):
    def test_support_programs_are_listed_and_removed_on_each_system(self):
        self._mac()
        self._windows()
        self._linux()

    def _mac(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            apps = root / "Applications"
            apps.mkdir()
            library = root / "Library"
            vendor = library / "Application Support" / "Adobe"
            product = vendor / "Creative Cloud Desktop App"
            product.mkdir(parents=True)
            helper = product / "Core Sync.app" / "Contents" / "Crash Reporter.app"
            helper.mkdir(parents=True)
            protected = library / "LaunchAgents" / "Creative Cloud Desktop App.plist"
            protected.parent.mkdir(parents=True)
            protected.write_text("agent", encoding="utf-8")
            container = library / "Group Containers" / "Creative Cloud Desktop App"
            container.mkdir(parents=True)
            (container / "data").write_text("keep", encoding="utf-8")
            case = {
                "report": "remove All Adobe Apps",
                "appRoots": [apps],
                "supportRoots": [vendor],
            }
            findings = investigate(case, client=Down())
            self.assertIn("Creative Cloud Desktop App", findings["summary"])
            self.assertIn(SUPPORT_SENTENCE, findings["summary"])
            self.assertNotIn("Crash Reporter", findings["programNames"])
            self.assertNotIn("already not installed", findings["summary"].lower())
            self.assertNotEqual(findings["programName"].casefold(), "adobe")
            self.assertNotIn("Uninstall Adobe", findings["action"])
            self.assertTrue(product.is_dir())

            review = {
                "report": case["report"],
                "step": "review",
                "classification": "software",
                "summary": findings["summary"],
                "action": findings["action"],
                "actionDetail": findings["actionDetail"],
                "programName": findings["programName"],
                "programNames": list(findings["programNames"]),
            }
            declined = apply_decline(apply_accept(review).case)
            self.assertEqual(declined.case["approval"], "declined")
            self.assertTrue(product.is_dir())

            refused = _uninstall_approved(
                {
                    "platform": "macOS",
                    "action": "Uninstall Adobe",
                    "programName": "Adobe",
                    "appRoots": [apps],
                    "supportRoots": [vendor],
                },
                "Uninstall Adobe",
            )
            self.assertFalse(refused["ok"])
            self.assertNotIn("already not installed", refused["message"].lower())
            self.assertTrue(product.is_dir())

            approved = {
                "platform": "macOS",
                "action": findings["action"],
                "programName": "",
                "programNames": list(findings["programNames"]),
                "appRoots": [apps],
                "supportRoots": [vendor],
                "trashRoot": root / "Trash",
                "libraryRoot": library,
            }
            held = dict(approved)
            still = verify(held, passed=True, client=Down())
            self.assertFalse(still["passed"])
            self.assertEqual(still["failedCheck"], "program still present")

            calls = []

            def command(argv, timeout=120, quiet=False):
                calls.append(list(argv))
                text = " ".join(str(part) for part in argv)
                self.assertNotEqual(list(argv[:3]), ["sudo", "-n", "rm"])
                if argv and Path(str(argv[0])).name == "osascript" and "administrator privileges" in text:
                    if "LaunchAgents" in text and protected.exists():
                        protected.unlink()
                    return {"ok": True, "stdout": ""}
                return {"ok": False, "stderr": "ignored"}

            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}), patch(
                "actions.shutil.which", return_value=None
            ), patch("actions._remove_paths", return_value=[]), patch(
                "actions._delete_quiet", return_value=False
            ), patch("actions.run_command", side_effect=command):
                result = perform_approved(approved)
            self.assertTrue(any(
                Path(str(argv[0])).name == "osascript" and "administrator privileges" in " ".join(map(str, argv))
                for argv in calls
            ))
            self.assertFalse(any(list(argv[:3]) == ["sudo", "-n", "rm"] for argv in calls))
            self.assertFalse(product.exists())
            self.assertTrue(vendor.is_dir())
            self.assertFalse(protected.exists())
            self.assertIn(str(container), result["message"])
            self.assertFalse(result["verified"])
            self.assertTrue(container.is_dir())

            gone = verify(approved, passed=True, client=Down())
            self.assertTrue(gone["passed"])
            self.assertEqual(gone["failedCheck"], "")
            product.mkdir()
            back = verify(approved, passed=True, client=Down())
            self.assertFalse(back["passed"])
            self.assertEqual(back["failedCheck"], "program still present")

    def test_hidden_markers_are_not_apps_and_leave_with_the_product(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            apps = root / "Applications"
            apps.mkdir()
            library = root / "Library"
            vendor = library / "Application Support" / "Adobe"
            product = vendor / "Creative Cloud Desktop App"
            product.mkdir(parents=True)
            marker = vendor / ".adobefeatureflagnotification"
            marker.write_text("flag", encoding="utf-8")
            status = vendor / ".adobestatusnotification"
            status.write_text("ok", encoding="utf-8")
            other = library / "Application Support" / "Microsoft" / ".microsoftflag"
            other.parent.mkdir(parents=True)
            other.write_text("stay", encoding="utf-8")
            findings = investigate({
                "report": "remove All Adobe Apps",
                "appRoots": [apps],
                "supportRoots": [vendor],
            }, client=Down())
            self.assertEqual(findings["programNames"], ["Creative Cloud Desktop App"])
            self.assertNotIn("adobefeatureflagnotification", findings["summary"].casefold())
            self.assertNotIn("adobestatusnotification", findings["summary"].casefold())
            approved = {
                "platform": "macOS",
                "action": findings["action"],
                "programName": "",
                "programNames": list(findings["programNames"]),
                "appRoots": [apps],
                "supportRoots": [vendor],
                "trashRoot": root / "Trash",
                "libraryRoot": library,
            }
            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}), patch(
                "actions.shutil.which", return_value=None
            ), patch("actions.run_command", return_value={"ok": False}):
                result = perform_approved(approved)
            self.assertTrue(result["ok"])
            self.assertFalse(product.exists())
            self.assertFalse(marker.exists())
            self.assertFalse(status.exists())
            self.assertTrue(vendor.is_dir())
            self.assertTrue(other.is_file())
            self.assertNotIn("Still installed", result["message"])

    def test_a_cancelled_dialog_names_the_protected_file_and_leaves_it(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            apps = root / "Applications"
            apps.mkdir()
            library = root / "Library"
            vendor = library / "Application Support" / "Adobe"
            product = vendor / "Creative Cloud Desktop App"
            product.mkdir(parents=True)
            protected = library / "LaunchAgents" / "Creative Cloud Desktop App.plist"
            protected.parent.mkdir(parents=True)
            protected.write_text("agent", encoding="utf-8")
            approved = {
                "platform": "macOS",
                "action": "Remove Creative Cloud Desktop App",
                "programName": "",
                "programNames": ["Creative Cloud Desktop App"],
                "appRoots": [apps],
                "supportRoots": [vendor],
                "trashRoot": root / "Trash",
                "libraryRoot": library,
            }

            def command(argv, timeout=120, quiet=False):
                text = " ".join(str(part) for part in argv)
                self.assertNotIn("sudo -n", text)
                if argv and Path(str(argv[0])).name == "osascript":
                    return {"ok": False, "stderr": "User canceled."}
                return {"ok": False, "stderr": "ignored"}

            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}), patch(
                "actions.shutil.which", return_value=None
            ), patch("actions._remove_paths", return_value=[]), patch(
                "actions._delete_quiet", return_value=False
            ), patch("actions.run_command", side_effect=command):
                result = perform_approved(approved)
            self.assertTrue(protected.is_file())
            self.assertIn(str(protected), result["message"])
            self.assertIn("cancelled", result["message"].lower())
            self.assertFalse(result["verified"])

    def test_microsoft_uses_the_same_support_search(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            apps = root / "Applications"
            apps.mkdir()
            support = root / "support"
            edge = support / "Microsoft" / "Edge WebView"
            edge.mkdir(parents=True)
            adobe = support / "Adobe" / "Creative Cloud Desktop App"
            adobe.mkdir(parents=True)
            findings = investigate({
                "report": "Uninstall Microsoft",
                "appRoots": [apps],
                "supportRoots": [support / "Microsoft", support / "Adobe"],
            }, client=Down())
            self.assertEqual(findings["programNames"], ["Edge WebView"])
            self.assertIn(SUPPORT_SENTENCE, findings["summary"])
            self.assertNotIn("Creative Cloud", findings["summary"])
            self.assertNotEqual(findings["programName"].casefold(), "microsoft")
            self.assertTrue(adobe.is_dir())
            self.assertTrue(edge.is_dir())

    def test_spotify_removal_leaves_another_vendors_support_programs(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            apps = root / "Applications"
            spotify = write_bundle(apps, "Spotify")
            library = root / "Library"
            own = library / "Application Support" / "Spotify"
            own.mkdir(parents=True)
            (own / "data").write_text("mine", encoding="utf-8")
            other = library / "Application Support" / "Adobe" / "Creative Cloud Desktop App"
            other.mkdir(parents=True)
            (other / "app").write_text("stay", encoding="utf-8")
            case = {
                "platform": "macOS",
                "action": "Uninstall Spotify",
                "programName": "Spotify",
                "programNames": ["Spotify"],
                "appRoots": [apps],
                "trashRoot": root / "Trash",
                "libraryRoot": library,
            }
            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}), patch(
                "actions.shutil.which", return_value=None
            ), patch("actions.run_command", return_value={"ok": False}):
                result = perform_approved(case)
            self.assertTrue(result["ok"])
            self.assertFalse(spotify.exists())
            self.assertFalse(own.exists())
            self.assertTrue(other.is_dir())
            self.assertTrue((other / "app").is_file())

    def test_remove_all_apps_asks_for_a_name(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            vendor = root / "Adobe"
            product = vendor / "Creative Cloud Desktop App"
            product.mkdir(parents=True)
            findings = investigate({
                "report": "remove all apps",
                "appRoots": [root / "Applications"],
                "supportRoots": [vendor],
            }, client=Down())
            self.assertIn("program name", findings["summary"].lower())
            self.assertEqual(findings["action"], "")
            self.assertEqual(findings["programNames"], [])
            self.assertTrue(product.is_dir())

    def test_protected_files_use_the_system_dialog_on_windows_and_linux(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "Library" / "LaunchAgents" / "Creative Cloud Desktop App.plist"
            path.parent.mkdir(parents=True)
            path.write_text("agent", encoding="utf-8")
            calls = []

            def command(argv, timeout=120, quiet=False):
                calls.append(list(argv))
                text = " ".join(str(part) for part in argv)
                self.assertNotIn("sudo -n", text)
                if "RunAs" in text and path.exists():
                    path.unlink()
                return {"ok": True, "stdout": ""}

            with patch("actions._delete_quiet", return_value=False), patch("actions.run_command", side_effect=command):
                outcome = _delete_elevated(path, "Windows")
            self.assertEqual(outcome, "removed")
            self.assertFalse(path.exists())
            self.assertTrue(any("RunAs" in " ".join(map(str, argv)) for argv in calls))
            self.assertFalse(any(list(argv[:2]) == ["sudo", "-n"] for argv in calls))

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "usr" / "lib" / "adobe" / "Creative Cloud Desktop App"
            path.mkdir(parents=True)
            calls = []

            def command(argv, timeout=120, quiet=False):
                calls.append(list(argv))
                text = " ".join(str(part) for part in argv)
                self.assertNotIn("sudo -n", text)
                if argv and argv[0] == "pkexec" and path.exists():
                    path.rmdir()
                return {"ok": True, "stdout": ""}

            with patch("actions._delete_quiet", return_value=False), patch("actions.run_command", side_effect=command):
                outcome = _delete_elevated(path, "Linux")
            self.assertEqual(outcome, "removed")
            self.assertFalse(path.exists())
            self.assertTrue(any(argv and argv[0] == "pkexec" for argv in calls))

    def test_support_locations_follow_the_vendor(self):
        with patch("actions.platform.system", return_value="Darwin"):
            mac = [str(path) for path in vendor_support_roots("Microsoft")]
        self.assertTrue(any(path.endswith("/Library/Application Support/Microsoft") for path in mac))
        self.assertFalse(any(path.endswith("/Adobe") or path.endswith("/adobe") for path in mac))
        with patch("actions.platform.system", return_value="Windows"), patch.dict(
            os.environ,
            {"ProgramData": r"C:\ProgramData", "CommonProgramFiles": r"C:\Program Files\Common Files", "CommonProgramFiles(x86)": ""},
        ):
            windows = [str(path) for path in vendor_support_roots("Microsoft")]
        self.assertTrue(any(path.endswith(str(Path("ProgramData") / "Microsoft")) or path.endswith("ProgramData\\Microsoft") or path.endswith("ProgramData/Microsoft") for path in windows))
        self.assertTrue(any("Common Files" in path and path.endswith("Microsoft") for path in windows))
        self.assertFalse(any(path.endswith("Adobe") for path in windows))
        with patch("actions.platform.system", return_value="Linux"):
            linux = [str(path) for path in vendor_support_roots("adobe")]
        self.assertTrue(any(path.endswith("/usr/lib/Adobe") or path.endswith("/usr/lib/adobe") for path in linux))
        self.assertTrue(any(path.endswith("/opt/Adobe") or path.endswith("/opt/adobe") for path in linux))
        self.assertFalse(any("Microsoft" in path for path in linux))

    def _windows(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            programs = root / "Program Files"
            programs.mkdir()
            vendor = root / "ProgramData" / "Adobe"
            product = vendor / "Creative Cloud Desktop App"
            product.mkdir(parents=True)
            foreign = root / "ProgramData" / "Microsoft" / "Edge WebView"
            foreign.mkdir(parents=True)
            findings = investigate({
                "report": "Uninstall Adobe",
                "appRoots": [programs],
                "supportRoots": [vendor],
            }, client=Down())
            self.assertEqual(findings["programNames"], ["Creative Cloud Desktop App"])
            self.assertIn(SUPPORT_SENTENCE, findings["summary"])
            self.assertNotIn("already not installed", findings["summary"].lower())
            approved = {
                "platform": "Windows",
                "action": findings["action"],
                "programName": "",
                "programNames": list(findings["programNames"]),
                "appRoots": [programs],
                "supportRoots": [vendor],
                "trashRoot": root / "Trash",
                "dataRoots": [root / "AppData"],
            }
            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}), patch(
                "actions.shutil.which", return_value=None
            ), patch("actions.run_command", return_value={"ok": False}):
                result = perform_approved(approved)
            self.assertTrue(result["ok"])
            self.assertFalse(product.exists())
            self.assertTrue(vendor.is_dir())
            self.assertTrue(foreign.is_dir())
            self.assertNotIn("already not installed", result["message"].lower())

    def _linux(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            visible = root / "opt-visible"
            visible.mkdir()
            lib = root / "usr" / "lib" / "adobe"
            product = lib / "Creative Cloud Desktop App"
            product.mkdir(parents=True)
            opt = root / "opt" / "adobe" / "Adobe Sync"
            opt.mkdir(parents=True)
            foreign = root / "usr" / "lib" / "microsoft" / "Edge WebView"
            foreign.mkdir(parents=True)
            findings = investigate({
                "report": "Uninstall Adobe",
                "appRoots": [visible],
                "supportRoots": [lib, root / "opt" / "adobe"],
            }, client=Down())
            self.assertEqual(findings["programNames"], ["Adobe Sync", "Creative Cloud Desktop App"])
            self.assertIn(SUPPORT_SENTENCE, findings["summary"])
            approved = {
                "platform": "Linux",
                "action": findings["action"],
                "programName": "",
                "programNames": list(findings["programNames"]),
                "appRoots": [visible],
                "supportRoots": [lib, root / "opt" / "adobe"],
                "trashRoot": root / "Trash",
                "dataRoots": [root / ".config"],
                "dataHome": root / ".local" / "share",
            }
            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}), patch(
                "actions.shutil.which", return_value=None
            ), patch("actions.run_command", return_value={"ok": False}):
                result = perform_approved(approved)
            self.assertTrue(result["ok"])
            self.assertFalse(product.exists())
            self.assertFalse(opt.exists())
            self.assertTrue(lib.is_dir())
            self.assertTrue((root / "opt" / "adobe").is_dir())
            self.assertTrue(foreign.is_dir())
            self.assertNotIn("already not installed", result["message"].lower())


if __name__ == "__main__":
    unittest.main()

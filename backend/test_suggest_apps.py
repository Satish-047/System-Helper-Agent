"""A vendor or "all" request lists the installed programs and waits for Approve."""

import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from actions import _uninstall_approved, perform_approved
from agent1 import investigate
from agent3 import verify
from orchestrator import apply_accept, apply_decline, finish_investigation
from store import connect, create_case, get_case, prepare


NAMES = [
    "Adobe Application Manager",
    "Adobe Creative Cloud Experience",
    "Adobe Installers",
    "Adobe Sync",
]
QUESTION = (
    "I found these apps: Adobe Application Manager, Adobe Creative Cloud Experience, "
    "Adobe Installers, and Adobe Sync. Should I remove these?"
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


def plant(root: Path, nested: str) -> dict[str, Path]:
    """Four product folders, one unrelated app, and a helper inside one product."""
    parent = root / nested if nested else root
    parent.mkdir(parents=True, exist_ok=True)
    folders = {}
    for name in NAMES:
        folder = parent / name
        folder.mkdir()
        folders[name] = folder
    helper = parent / "Adobe Sync" / "Core Sync.app" / "Contents" / "Crash Reporter.app"
    helper.mkdir(parents=True)
    buried = parent / "Adobe Sync" / "Adobe Crash Reporter"
    buried.mkdir()
    return folders


class SuggestAppsTests(unittest.TestCase):
    def test_remove_all_adobe_apps_lists_the_products_on_each_system(self):
        self._mac()
        self._windows()
        self._linux()

    def _mac(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            utilities = root / "Utilities"
            folders = plant(utilities, "")
            keep = write_bundle(utilities, "Keep")
            self._ask_and_remove(
                "macOS",
                [utilities],
                folders,
                keep,
                root,
                library=root / "Library",
            )

    def _windows(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            programs = root / "Program Files"
            folders = plant(programs, "Adobe")
            keep = programs / "Keep"
            keep.mkdir(parents=True)
            (keep / "Keep.exe").write_text("bin", encoding="utf-8")
            self._ask_and_remove("Windows", [programs], folders, keep, root)
            self.assertTrue((programs / "Adobe").is_dir())

    def _linux(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            opt = root / "opt"
            folders = plant(opt, "adobe")
            keep = opt / "keep"
            keep.mkdir(parents=True)
            (keep / "keep").write_text("bin", encoding="utf-8")
            self._ask_and_remove(
                "Linux",
                [opt],
                folders,
                keep,
                root,
                data_roots=[root / ".config"],
                data_home=root / ".local" / "share",
            )
            self.assertTrue((opt / "adobe").is_dir())

    def _ask_and_remove(self, platform_name, roots, folders, keep, root, library=None, data_roots=None, data_home=None):
        case = {"report": "remove All Adobe Apps", "appRoots": [str(item) for item in roots]}
        findings = investigate(case, client=Down())
        self.assertEqual(findings["summary"], QUESTION)
        self.assertNotIn("Uninstall Adobe", findings["summary"])
        self.assertNotIn("Uninstall Adobe", findings["action"])
        self.assertNotIn("already not installed", findings["summary"].lower())
        self.assertNotIn("Previous logs", findings["summary"])
        self.assertNotEqual(findings["programName"].casefold(), "adobe")
        self.assertEqual(findings["programNames"], NAMES)
        self.assertNotIn("Crash Reporter", findings["programNames"])
        self.assertNotIn("Adobe Crash Reporter", findings["programNames"])
        for folder in folders.values():
            self.assertTrue(folder.is_dir())
        self.assertTrue(keep.exists())

        refused = _uninstall_approved(
            {
                "platform": platform_name,
                "action": "Uninstall Adobe",
                "programName": "Adobe",
                "appRoots": roots,
            },
            "Uninstall Adobe",
        )
        self.assertFalse(refused["ok"])
        self.assertNotIn("already not installed", refused["message"].lower())
        for folder in folders.values():
            self.assertTrue(folder.is_dir())

        review = {
            "report": "remove All Adobe Apps",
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
        for folder in folders.values():
            self.assertTrue(folder.is_dir())

        approved = {
            "platform": platform_name,
            "action": findings["action"],
            "actionDetail": findings["actionDetail"],
            "programName": findings["programName"],
            "programNames": list(findings["programNames"]),
            "appRoots": roots,
            "trashRoot": root / "Trash",
            "selfTest": {"ok": True, "detail": "removed"},
        }
        if library is not None:
            approved["libraryRoot"] = library
        if data_roots is not None:
            approved["dataRoots"] = data_roots
        if data_home is not None:
            approved["dataHome"] = data_home
        held = verify(approved, passed=True, client=Down())
        self.assertFalse(held["passed"])
        self.assertEqual(held["failedCheck"], "program still present")
        bare = dict(approved)
        bare.pop("selfTest")
        missing_check = verify(bare, passed=True, client=Down())
        self.assertFalse(missing_check["passed"])
        self.assertEqual(missing_check["failedCheck"], "program still present")

        with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}), patch(
            "actions.shutil.which", return_value=None
        ), patch("actions.run_command", return_value={"ok": False}):
            result = perform_approved(approved)
        self.assertTrue(result["ok"])
        self.assertNotIn("already not installed", result["message"].lower())
        for folder in folders.values():
            self.assertFalse(folder.exists())
        self.assertTrue(keep.exists())
        gone = verify(approved, passed=True, client=Down())
        self.assertTrue(gone["passed"])
        self.assertEqual(gone["failedCheck"], "")
        folders["Adobe Sync"].mkdir()
        back = verify(approved, passed=True, client=Down())
        self.assertFalse(back["passed"])
        self.assertEqual(back["failedCheck"], "program still present")

    def test_one_named_program_is_named_and_left_in_place(self):
        with tempfile.TemporaryDirectory() as folder:
            apps = Path(folder) / "Applications"
            app = write_bundle(apps, "Creative Cloud")
            findings = investigate(
                {"report": "Uninstall Creative Cloud", "appRoots": [apps]},
                client=Down(),
            )
            self.assertIn("Creative Cloud", findings["summary"])
            self.assertEqual(findings["action"], "Uninstall Creative Cloud")
            self.assertNotIn("already not installed", findings["summary"].lower())
            self.assertTrue(app.is_dir())

    def test_confirmed_names_are_stored_on_the_case(self):
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "helper.db"
            prepare(database)
            connection = connect(database)
            try:
                saved = create_case(connection, {
                    "status": "investigating",
                    "report": "remove All Adobe Apps",
                    "step": "investigating",
                    "programName": "",
                    "programNames": NAMES,
                    "summary": QUESTION,
                    "action": "Remove " + ", ".join(NAMES),
                })
                again = get_case(connection, saved["id"])
            finally:
                connection.close()
        self.assertEqual(again["programNames"], NAMES)
        self.assertNotEqual(again["programName"].casefold(), "adobe")
        finished = finish_investigation(
            {"report": "remove All Adobe Apps", "status": "investigating", "step": "investigating"},
            {"classification": "software", "summary": QUESTION, "action": "Remove Adobe Sync", "programName": "", "programNames": NAMES},
        )
        self.assertEqual(finished.case["programNames"], NAMES)
        self.assertNotEqual(finished.case["programName"].casefold(), "adobe")


if __name__ == "__main__":
    unittest.main()

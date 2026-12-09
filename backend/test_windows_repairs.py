"""Tests for the Windows repairs. No command runs; PowerShell is replaced with a fake."""

import base64
import hashlib
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import windows_repairs
from actions import perform_approved
from agent1 import _agent_prompt, _use_built_in_repair
from agent2 import resolve
from ai_client import AIResponse, ToolCall
from windows_repairs import BY_KEY, DECLINED, REPAIRS, elevate, find, run


def decode(text: str) -> str:
    return base64.b64decode(text).decode("utf-16-le")


def script_path(command: list[str]) -> Path:
    """Follow the command the way Windows would and return the repair script it points at."""
    outer = decode(command[command.index("-EncodedCommand") + 1])
    inner = decode(re.search(r"-EncodedCommand ([A-Za-z0-9+/=]+)'", outer).group(1))
    path = Path(re.search(r"ReadAllBytes\('(.+?)'\)", inner).group(1))
    digest = re.search(r"\$hash -ne '([0-9A-F]{64})'", inner).group(1)
    assert hashlib.sha256(path.read_bytes()).hexdigest().upper() == digest
    return path


class FakePowerShell:
    """Stands in for the administrator run. It writes the report the real script would."""

    def __init__(self, report: str | None, returncode: int = 0):
        self.report = report
        self.returncode = returncode
        self.commands: list[list[str]] = []
        self.script = ""

    def __call__(self, command, timeout=30):
        self.commands.append(command)
        path = script_path(command)
        self.script = path.read_text(encoding="utf-8")
        if self.report is not None:
            (path.parent / "result.txt").write_text(self.report, encoding="utf-8")
        return {"ok": self.returncode == 0, "returncode": self.returncode, "stdout": "", "stderr": ""}


class FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)

    def chat(self, messages, tools=None, temperature=0.2, max_tokens=700):
        text, tool_calls = self.replies.pop(0)
        return AIResponse(text=text, tool_calls=tool_calls)


class FindTests(unittest.TestCase):
    def test_the_reported_wifi_driver_problem_names_the_driver_repair(self):
        self.assertEqual(find("Wifi Driver not supported perfectly can you fix this ?").key, "wifi_driver")
        self.assertEqual(find("Update the network adapter driver to the latest version").key, "wifi_driver")

    def test_each_repair_is_found_by_its_own_name(self):
        for repair in REPAIRS:
            self.assertIs(find(f"Please {repair.title.lower()} now"), repair)

    def test_other_wording_reaches_the_matching_repair(self):
        self.assertEqual(find("flush the DNS cache").key, "dns_flush")
        self.assertEqual(find("run netsh winsock reset").key, "network_reset")
        self.assertEqual(find("reset the network stack").key, "network_reset")
        self.assertEqual(find("disable and enable the wi-fi adapter").key, "wifi_restart")

    def test_unrelated_text_names_no_repair(self):
        self.assertIsNone(find(""))
        self.assertIsNone(find("The printer driver stopped working"))
        self.assertIsNone(find("My wireless headphones need a new driver"))
        self.assertIsNone(find("Clean temporary files"))


class RunTests(unittest.TestCase):
    def test_a_finished_repair_returns_the_lines_the_script_wrote(self):
        fake = FakePowerShell("Driver before: Test (driver 1).\nDriver now: Test (driver 2).\nSTATUS:ok\n")
        with patch("windows_repairs.run_command", fake):
            result = run(BY_KEY["wifi_driver"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["message"], "The Wi-Fi driver repair finished.")
        self.assertEqual(result["lines"], ["Driver before: Test (driver 1).", "Driver now: Test (driver 2)."])
        self.assertEqual(result["tool"], "perform_approved")
        self.assertEqual(fake.commands[0][-2], "-EncodedCommand")
        self.assertEqual(fake.commands[0][1:3], ["-NoProfile", "-NonInteractive"])
        self.assertIn("pnputil.exe", fake.script)
        self.assertIn("STATUS:", fake.script)

    def test_the_temporary_folder_is_removed_afterwards(self):
        fake = FakePowerShell("STATUS:ok\n")
        with patch("windows_repairs.run_command", fake):
            run(BY_KEY["wifi_restart"])
        self.assertFalse(script_path_exists(fake.commands[0]))

    def test_a_declined_permission_prompt_changes_nothing(self):
        fake = FakePowerShell(None, returncode=DECLINED)
        with patch("windows_repairs.run_command", fake):
            result = run(BY_KEY["network_reset"])
        self.assertFalse(result["ok"])
        self.assertIn("did not give administrator permission", result["message"])

    def test_a_repair_that_stops_reports_the_reason(self):
        fake = FakePowerShell("No Wi-Fi adapter was found on this computer.\nSTATUS:failed\n")
        with patch("windows_repairs.run_command", fake):
            result = run(BY_KEY["wifi_restart"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["message"], "Restart the Wi-Fi adapter did not finish. No Wi-Fi adapter was found on this computer.")

    def test_a_repair_that_never_started_is_not_reported_as_done(self):
        fake = FakePowerShell(None, returncode=87)
        with patch("windows_repairs.run_command", fake):
            result = run(BY_KEY["wifi_driver"])
        self.assertFalse(result["ok"])
        self.assertIn("could not start", result["message"])

    def test_the_dns_cache_is_cleared_without_the_permission_prompt(self):
        with patch.dict(os.environ, {"SystemRoot": "C:\\Windows"}), patch("windows_repairs.run_command", return_value={"ok": True, "stdout": ""}) as command:
            result = run(BY_KEY["dns_flush"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["message"], "The DNS cache was cleared.")
        called = command.call_args.args[0]
        self.assertTrue(called[0].endswith("ipconfig.exe"))
        self.assertEqual(called[1:], ["/flushdns"])

    def test_the_command_windows_shows_stays_short(self):
        # Windows limits the command line of an administrator run to about 2,000 characters.
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / ("long name " * 12) / "repair.ps1"
            script.parent.mkdir()
            script.write_text(windows_repairs.wrap(BY_KEY["wifi_driver"].script, script.parent / "result.txt"), encoding="utf-8")
            outer = elevate(script)
        shown = re.search(r"-ArgumentList '(.+?)'", outer).group(1)
        self.assertLess(len(shown), 2000)

    def test_a_path_with_an_apostrophe_cannot_end_the_quoted_text(self):
        self.assertEqual(windows_repairs.quote("C:\\Users\\O'Neil\\x"), "'C:\\Users\\O''Neil\\x'")


def script_path_exists(command: list[str]) -> bool:
    outer = decode(command[command.index("-EncodedCommand") + 1])
    inner = decode(re.search(r"-EncodedCommand ([A-Za-z0-9+/=]+)'", outer).group(1))
    return Path(re.search(r"ReadAllBytes\('(.+?)'\)", inner).group(1)).exists()


class WorkflowTests(unittest.TestCase):
    def test_only_the_approved_action_chooses_the_repair(self):
        done = {"ok": True, "changed": True, "tool": "perform_approved", "removed": 0, "message": "Done.", "lines": []}
        with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}), patch("windows_repairs.is_windows", return_value=True), patch("windows_repairs.run", return_value=done) as ran:
            result = perform_approved({"action": "Repair the Wi-Fi driver", "report": "The Wi-Fi is slow"})
            self.assertEqual(result, done)
            self.assertEqual(ran.call_args.args[0].key, "wifi_driver")
            ran.reset_mock()
            other = perform_approved({"action": "Clean temporary files", "report": "The Wi-Fi driver is broken"})
            self.assertIsNone(other)
            ran.assert_not_called()

    def test_no_windows_repair_runs_on_another_system_or_with_repairs_off(self):
        with patch("windows_repairs.run") as ran:
            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}), patch("windows_repairs.is_windows", return_value=False):
                perform_approved({"action": "Repair the Wi-Fi driver"})
            with patch("windows_repairs.is_windows", return_value=True):
                self.assertIsNone(perform_approved({"action": "Repair the Wi-Fi driver"}))
        ran.assert_not_called()

    def test_agent1_proposes_the_repair_instead_of_manual_steps(self):
        findings = {
            "classification": "software",
            "summary": "The Wi-Fi driver looks outdated.",
            "action": "",
            "actionDetail": "",
            "advice": "1. Open Device Manager. 2. Update the driver.",
        }
        with patch("windows_repairs.is_windows", return_value=True):
            _use_built_in_repair(findings, "Wifi Driver not supported perfectly can you fix this ?", "")
        self.assertEqual(findings["action"], "Repair the Wi-Fi driver")
        self.assertEqual(findings["actionDetail"], BY_KEY["wifi_driver"].detail)
        self.assertEqual(findings["classification"], "software")
        self.assertEqual(findings["advice"], "")

    def test_agent1_keeps_a_hardware_step_for_the_user(self):
        findings = {"classification": "hardware", "action": "Restart the Wi-Fi adapter", "advice": "Move closer to the router."}
        with patch("windows_repairs.is_windows", return_value=True):
            _use_built_in_repair(findings, "The Wi-Fi drops", "")
        self.assertEqual(findings["classification"], "mixed")
        self.assertEqual(findings["advice"], "Move closer to the router.")

    def test_agent1_leaves_other_findings_alone(self):
        findings = {"classification": "software", "action": "Clean temporary files", "actionDetail": "Old files.", "advice": ""}
        before = dict(findings)
        with patch("windows_repairs.is_windows", return_value=True):
            _use_built_in_repair(findings, "The Wi-Fi driver is broken", "")
        self.assertEqual(findings, before)
        manual = {"classification": "software", "action": "", "advice": "Open Device Manager."}
        with patch("windows_repairs.is_windows", return_value=False):
            _use_built_in_repair(manual, "Wifi Driver not supported", "")
        self.assertEqual(manual["action"], "")

    def test_agent1_is_told_the_repair_names_only_on_windows(self):
        with patch("windows_repairs.is_windows", return_value=True):
            self.assertIn("'Repair the Wi-Fi driver'", _agent_prompt())
        with patch("windows_repairs.is_windows", return_value=False):
            self.assertNotIn("Repair the Wi-Fi driver", _agent_prompt())

    def test_a_refused_repair_is_not_counted_as_applied(self):
        # The model's own check succeeds, but the approved repair did not run.
        call = ToolCall(name="check_disk_space", arguments={}, call_id="call-1")
        client = FakeClient([("", [call]), ('{"summary": "The driver was repaired."}', [])])
        refused = {
            "ok": False,
            "changed": False,
            "tool": "perform_approved",
            "removed": 0,
            "message": "Windows did not give administrator permission, so nothing was changed.",
            "lines": [],
        }
        case = {"id": 4, "pendingTask": "resolve", "action": "Repair the Wi-Fi driver", "report": "Wifi driver problem"}
        with tempfile.TemporaryDirectory() as folder:
            case["repairRoot"] = folder
            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}), patch("agent2.perform_approved", return_value=refused):
                result = resolve(case, client=client)
        self.assertFalse(result["executed"])
        self.assertEqual(result["result"], refused["message"])


if __name__ == "__main__":
    unittest.main()

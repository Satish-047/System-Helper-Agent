"""Tests for Agent 1. The model and the web are replaced with fakes."""

import ctypes
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ai_client import AIResponse, ToolCall
from agent1 import (
    _busy_processes,
    _disk_issue,
    _matching_reports,
    _step_lines,
    check_kernel,
    check_machine,
    check_software,
    decide,
    investigate,
)
from orchestrator import apply, finish_investigation, open_case
from store import case_context, connect, create_case, prepare
from tools import MEMORYSTATUSEX, parse_search_results, system_info, web_browse


SOFTWARE_REPLY = """{
  "classification": "software",
  "summary": "A test summary.",
  "evidence": ["Test evidence"],
  "action": "Test action",
  "actionDetail": "Test detail.",
  "advice": "",
  "identified": true
}"""

UNKNOWN_REPLY = """{
  "classification": "unknown",
  "summary": "I cannot tell what failed from the checks alone.",
  "evidence": [],
  "action": "",
  "actionDetail": "",
  "advice": "",
  "identified": false
}"""

SEARCH_REPLY = """{
  "classification": "software",
  "summary": "A test search summary.",
  "evidence": ["Test search evidence"],
  "action": "Test action",
  "actionDetail": "Test detail.",
  "advice": "",
  "identified": true
}"""


class FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def chat(self, messages, tools=None, temperature=0.2, max_tokens=900):
        self.calls.append(tools)
        self.messages = messages
        text, tool_calls = self.replies.pop(0)
        return AIResponse(text=text, tool_calls=tool_calls)


class Agent1Tests(unittest.TestCase):
    def test_a_paragraph_of_advice_becomes_short_steps(self):
        paragraph = (
            "I recommend running a disk check to see if files are corrupted. "
            "Open Spotlight and type Disk Utility. "
            "Select the startup disk and click First Aid."
        )
        steps = _step_lines(paragraph).splitlines()
        self.assertEqual(steps, [
            "1. Open Spotlight and type Disk Utility.",
            "2. Select the startup disk and click First Aid.",
        ])
        reply = """{
          "classification": "mixed",
          "summary": "The laptop is slow. I will look at the disk next.",
          "evidence": [],
          "action": "",
          "actionDetail": "",
          "advice": "%s",
          "identified": true
        }""" % paragraph
        client = FakeClient([(reply, []), (reply, [])])
        clear = {"ok": True, "issues": [], "summary": "No machine issue found.", "kind": "machine", "crashes": []}
        search = {"ok": True, "results": []}
        with patch("agent1._recent_reports", return_value=[]), patch("agent1.check_machine", return_value=clear), patch(
            "agent1.check_software", return_value=clear
        ), patch("agent1.web_search", return_value=search):
            result = investigate({"report": "the laptop is getting slow"}, client=client)
        self.assertEqual(result["summary"], "The laptop is slow.")
        self.assertEqual(result["advice"].splitlines(), steps)

    def test_model_message_is_the_reply(self):
        client = FakeClient([(SOFTWARE_REPLY, []), (SOFTWARE_REPLY, [])])
        clear = {"ok": True, "issues": [], "summary": "No machine issue found.", "kind": "machine", "crashes": []}
        search = {"ok": True, "results": []}
        with patch("agent1._recent_reports", return_value=[]), patch("agent1.check_machine", return_value=clear), patch(
            "agent1.check_software", return_value=clear
        ), patch("agent1.web_search", return_value=search):
            result = investigate({"report": "The application crashed"}, client=client)
        self.assertEqual(result["classification"], "software")
        self.assertEqual(result["summary"], "A test summary.")
        self.assertIn("Test evidence", result["evidence"])
        self.assertFalse(any(item.startswith("No machine issue found") for item in result["evidence"]))
        self.assertFalse(any(item.startswith("No software issue found") for item in result["evidence"]))
        self.assertFalse(any(item.startswith("No kernel issue found") for item in result["evidence"]))
        self.assertTrue(result["identified"])
        self.assertFalse(result["decision"]["applied"])

    def test_previous_logs_are_read_before_the_web(self):
        early = """{
          "classification": "software",
          "summary": "The disk was full.",
          "evidence": ["Earlier case 3: The disk was full."],
          "action": "",
          "actionDetail": "",
          "advice": "1. Delete old files.",
          "identified": true
        }"""
        client = FakeClient([(early, [])])
        clear = {"ok": True, "issues": [], "summary": "No machine issue found.", "kind": "machine", "crashes": []}
        case = {
            "report": "It stopped because the disk was full",
            "related": [{
                "id": 3,
                "report": "The disk was full",
                "summary": "The disk was full.",
                "outcome": "Fixed.",
            }],
        }
        with patch("agent1.web_search") as searched, patch("agent1.check_machine", return_value=clear), patch("agent1.check_software", return_value=clear):
            result = investigate(case, client=client)
        searched.assert_not_called()
        self.assertTrue(result["logsUsed"])
        self.assertEqual(result["advice"], "")
        self.assertIn("The disk was full.", client.messages[1]["content"])
        self.assertNotIn("Previous logs", result["summary"])
        self.assertNotIn("Earlier case", result["summary"])
        self.assertFalse(any("Earlier case" in item or "Previous log" in item for item in result["evidence"]))

    def test_a_repeated_complaint_does_not_count_as_a_cause(self):
        early = """{
          "classification": "software",
          "summary": "It appears there is an issue with WhatsApp calling on your Mac.",
          "evidence": ["Earlier logs indicate a potential issue with WhatsApp calling."],
          "action": "",
          "actionDetail": "",
          "advice": "",
          "identified": true
        }"""
        later = """{
          "classification": "software",
          "summary": "WhatsApp calls fail when the connection drops.",
          "evidence": ["A public note about WhatsApp calls."],
          "action": "",
          "actionDetail": "",
          "advice": "1. Update WhatsApp.\\n2. Try the call again.",
          "identified": true
        }"""
        client = FakeClient([(early, []), (later, [])])
        search = {"ok": True, "results": [{"title": "WhatsApp calls", "url": "https://example.com/help"}]}
        clear = {"ok": True, "issues": [], "summary": "No machine issue found.", "kind": "machine", "crashes": []}
        case = {
            "report": "please check whatsapp calling issue it was fail when i have to make a call",
            "related": [{
                "id": 23,
                "report": "please check whatsapp calling issue it was fail when i have to make a call",
                "summary": "It appears there is an issue with WhatsApp calling on your Mac.",
                "outcome": "",
            }],
        }
        with patch("agent1.web_search", return_value=search) as searched, patch("agent1.check_machine", return_value=clear), patch("agent1.check_software", return_value=clear):
            result = investigate(case, client=client)
        searched.assert_called_once()
        self.assertEqual(result["advice"].splitlines(), [
            "1. Update WhatsApp.",
            "2. Try the call again.",
        ])
        shown = " ".join([result["summary"], result["advice"], *result["evidence"]])
        self.assertNotIn("Earlier log", shown)

    def test_unrelated_logs_do_not_appear_and_advice_waits_for_search(self):
        early = """{
          "classification": "software",
          "summary": "WhatsApp calls fail.",
          "evidence": ["Earlier case 22: Homebrew package for Microsoft PowerPoint."],
          "action": "",
          "actionDetail": "",
          "advice": "1. Reinstall WhatsApp now.",
          "identified": true
        }"""
        later = """{
          "classification": "software",
          "summary": "WhatsApp calls fail when the connection drops.",
          "evidence": ["A public note about WhatsApp calls."],
          "action": "",
          "actionDetail": "",
          "advice": "1. Update WhatsApp.\\n2. Try the call again.",
          "identified": true
        }"""
        client = FakeClient([(early, []), (later, [])])
        search = {"ok": True, "results": [{"title": "WhatsApp calls", "url": "https://example.com/help"}]}
        clear = {"ok": True, "issues": [], "summary": "No machine issue found.", "kind": "machine", "crashes": []}
        case = {
            "report": "please check whatsapp calling issue it was fail when i have to make a call",
            "related": [{
                "id": 22,
                "report": "uninstall Microsoft Powerpoint",
                "summary": "Homebrew package for Microsoft PowerPoint.",
                "outcome": "Still there.",
            }],
        }
        with patch("agent1.web_search", return_value=search) as searched, patch("agent1.check_machine", return_value=clear), patch("agent1.check_software", return_value=clear):
            result = investigate(case, client=client)
        searched.assert_called_once()
        self.assertTrue(result["searched"])
        self.assertEqual(result["advice"].splitlines(), [
            "1. Update WhatsApp.",
            "2. Try the call again.",
        ])
        shown = " ".join([result["summary"], result["advice"], *result["evidence"]])
        self.assertNotIn("Earlier case", shown)
        self.assertNotIn("Previous log", shown)
        self.assertNotIn("PowerPoint", shown)

    def test_a_new_install_or_uninstall_reply_stays_on_this_case(self):
        related = [{
            "id": 12,
            "report": "Uninstall Creative Cloud",
            "summary": "I can remove Creative Cloud. Previous logs: Earlier case 11: the disk was full.",
            "outcome": "Fixed.",
        }]
        status = {
            "ok": True,
            "installed": True,
            "version": "6.4.1",
            "source": "Applications",
            "availableVersion": "6.4.1",
            "availableSource": "Homebrew",
        }
        replies = []
        for system in ("Darwin", "Windows", "Linux"):
            with self.subTest(system=system), patch("agent1.platform.system", return_value=system), patch(
                "agent1.program_status", return_value=status
            ), patch("agent1.matching_products", return_value=[]):
                installed = investigate({"report": "Install Creative Cloud", "related": related})
                removed = investigate({"report": "Uninstall Creative Cloud", "related": related})
            replies.append((installed["summary"], removed["summary"]))
            self.assertEqual(installed["summary"], "I can install Creative Cloud 6.4.1 from Homebrew.")
            self.assertEqual(removed["summary"], "I can remove Creative Cloud 6.4.1.")
            for result in (installed, removed):
                self.assertNotIn("Previous logs", result["summary"])
                self.assertNotIn("Earlier case", result["summary"])
                self.assertNotIn("the disk was full", result["summary"].lower())
        self.assertEqual(replies[0], replies[1])
        self.assertEqual(replies[1], replies[2])

    def test_install_and_remove_do_not_pull_an_unrelated_case_into_the_reply(self):
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "helper.db"
            prepare(database)
            connection = connect(database)
            try:
                old = create_case(connection, {
                    "status": "fixed",
                    "report": "Uninstall Spotify",
                    "summary": "I can remove Spotify. Previous logs: Earlier case 12: the disk was full.",
                    "outcome": "Fixed.",
                    "step": "closed",
                })
                current = create_case(connection, {
                    "status": "investigating",
                    "report": "Install Firefox",
                    "step": "investigating",
                })
                context = case_context(connection, current["id"], "Install Firefox")
                shared = case_context(connection, current["id"], "Uninstall Spotify")
            finally:
                connection.close()
        self.assertEqual(context["related"], [])
        self.assertEqual([item["id"] for item in shared["related"]], [old["id"]])
        text = f"{shared['related'][0]['summary']}"
        with patch("agent1.program_status", return_value={"ok": True, "installed": True, "version": "3", "source": "Applications", "availableVersion": "", "availableSource": ""}):
            reply = investigate({
                "report": "Uninstall Spotify",
                "related": shared["related"],
            })
        self.assertNotIn("Previous logs", reply["summary"])
        self.assertNotIn("Earlier case", reply["summary"])
        self.assertNotIn("the disk was full", reply["summary"].lower())
        self.assertNotIn(text, reply["summary"])

    def test_unknown_error_searches_before_the_final_answer(self):
        client = FakeClient([(UNKNOWN_REPLY, []), (SEARCH_REPLY, [])])
        search = {"ok": True, "results": [{"title": "Disk full", "url": "https://example.com/help"}]}
        clear = {"ok": True, "issues": [], "summary": "No machine issue found.", "kind": "machine", "crashes": []}
        with patch("agent1.check_machine", return_value=clear), patch("agent1.check_software", return_value=clear), patch("agent1.web_search", return_value=search) as searched:
            result = investigate({"report": "It just stopped"}, client=client)
        searched.assert_called_once()
        self.assertTrue(result["searched"])
        self.assertEqual(result["classification"], "software")
        self.assertEqual(result["summary"], "A test search summary.")

    def test_model_can_request_a_web_search_tool(self):
        call = ToolCall(name="web_search", arguments={"query": "a test problem"}, call_id="call-1")
        client = FakeClient([("", [call]), (SEARCH_REPLY, [])])
        clear = {"ok": True, "issues": [], "summary": "No machine issue found.", "kind": "machine", "crashes": []}
        with patch("agent1._recent_reports", return_value=[]), patch("agent1.check_machine", return_value=clear), patch("agent1.check_software", return_value=clear), patch("agent1.execute_tool", return_value={"ok": True, "results": []}) as tool:
            result = investigate({"report": "The application crashed"}, client=client)
        tool.assert_called_once()
        self.assertEqual(tool.call_args.args[0], "web_search")
        self.assertTrue(result["searched"])
        self.assertEqual(len(client.calls), 2)

    def test_install_request_names_version_and_source_without_a_full_diagnosis(self):
        client = FakeClient([(SOFTWARE_REPLY, [])])
        status = {
            "ok": True,
            "installed": False,
            "version": "",
            "source": "",
            "availableVersion": "1.2.3",
            "availableSource": "Homebrew",
        }
        with patch("agent1.program_status", return_value=status) as status_call, patch("agent1.check_machine") as machine, patch("agent1.check_software") as software, patch("agent1.check_kernel") as kernel:
            result = investigate({"report": "Install Spotify"}, client=client)
        status_call.assert_called_once()
        machine.assert_not_called()
        software.assert_not_called()
        kernel.assert_not_called()
        self.assertEqual(client.calls, [])
        self.assertEqual(result["action"], "Install Spotify")
        self.assertEqual(result["classification"], "software")
        self.assertEqual(result["advice"], "")
        self.assertEqual(result["programName"], "Spotify")
        self.assertEqual(result["programVersion"], "1.2.3")
        self.assertEqual(result["programSource"], "Homebrew")
        self.assertIn("1.2.3", result["summary"])
        self.assertIn("Homebrew", result["summary"])

    def test_a_follow_up_keeps_the_uninstall_search(self):
        status = {
            "ok": True,
            "installed": True,
            "version": "16.115",
            "source": "Applications",
            "availableVersion": "16.115.26112915",
            "availableSource": "Homebrew",
        }

        def products(query, roots=None):
            text = str(query or "").casefold()
            if "vlc" in text:
                return ["VLC"]
            if "powerpoint" in text:
                return ["Microsoft PowerPoint"]
            return []

        case = {"report": "uninstall Microsoft Powerpoint"}
        with patch("agent1.vendor_support_roots", return_value=[]), patch("agent1.matching_products", side_effect=products), patch("agent1.program_status", return_value=status):
            already = investigate({**case, "correction": "in the system already installed Microsoft powerpoint"})
            again = investigate({**case, "correction": "check again"})
            noise = investigate({**case, "correction": "dfdsf"})
            changed = investigate({**case, "correction": "uninstall VLC"})
        self.assertEqual(already["action"], "Uninstall Microsoft PowerPoint")
        self.assertEqual(again["action"], "Uninstall Microsoft PowerPoint")
        self.assertEqual(noise["action"], "Uninstall Microsoft PowerPoint")
        self.assertNotEqual(already["classification"], "unknown")
        self.assertEqual(changed["action"], "Uninstall VLC")

    def test_a_short_name_finds_the_downloaded_homebrew_cask(self):
        status = {
            "ok": True,
            "installed": False,
            "version": "",
            "source": "",
            "availableVersion": "",
            "availableSource": "",
        }
        record = {
            "token": "microsoft-powerpoint",
            "name": "Microsoft Powerpoint",
            "version": "16.115.26112915",
            "source": "Homebrew",
        }
        seen = []

        def casks(name):
            seen.append(name)
            if "powerpoint" in str(name).casefold():
                return [record]
            return []

        case = {"report": "please uninstall powerpoint"}
        with patch("agent1.vendor_support_roots", return_value=[]), patch("agent1.matching_products", return_value=[]), patch(
            "agent1.program_status", return_value=status
        ), patch("agent1.local_cask_matches", side_effect=casks):
            found = investigate(case)
            named = investigate({**case, "correction": "Microsoft powerpoint"})
            again = investigate({**case, "correction": "check again"})
            missing = investigate({"report": "please uninstall vlc"})
        self.assertEqual(found["action"], "Uninstall Microsoft Powerpoint")
        self.assertEqual(found["programVersion"], "16.115.26112915")
        self.assertEqual(found["programSource"], "Homebrew")
        self.assertIn("not installed", found["summary"].lower())
        self.assertIn("16.115.26112915", found["summary"])
        self.assertEqual(named["action"], "Uninstall Microsoft Powerpoint")
        self.assertEqual(again["action"], "Uninstall Microsoft Powerpoint")
        self.assertIn("Microsoft powerpoint", seen)
        self.assertIn("powerpoint", seen)
        self.assertEqual(missing["action"], "")
        self.assertIn("no installed app", missing["summary"].lower())

    def test_an_unclear_report_asks_for_detail_and_does_not_queue_agent2(self):
        client = FakeClient([(SOFTWARE_REPLY, [])])
        result = investigate({"report": "describe bluetooth configure"}, client=client)
        self.assertEqual(client.calls, [])
        self.assertEqual(result["classification"], "unknown")
        self.assertEqual(result["action"], "")
        self.assertIn("more", result["summary"].lower())
        opened = open_case("describe bluetooth configure")
        reviewed = finish_investigation(opened.case, result)
        self.assertEqual(reviewed.case["step"], "review")
        self.assertIsNone(reviewed.job)
        accepted = apply(reviewed.case, "accept")
        self.assertEqual(accepted.case["step"], "review")
        self.assertIsNone(accepted.job)

    def test_a_blocked_uninstall_name_asks_for_the_program(self):
        client = FakeClient([(SOFTWARE_REPLY, [])])
        result = investigate({"report": "Uninstall system"}, client=client)
        self.assertEqual(client.calls, [])
        self.assertEqual(result["classification"], "unknown")
        self.assertEqual(result["action"], "")
        self.assertEqual(result["programName"], "")
        self.assertIn("program name", result["summary"].lower())

    def test_unrelated_crash_does_not_become_the_action(self):
        reply = """{
          "classification": "software",
          "summary": "PowerShell crashed.",
          "evidence": [],
          "action": "Uninstall pwsh",
          "actionDetail": "Remove PowerShell.",
          "advice": "",
          "identified": true
        }"""
        client = FakeClient([(reply, [])])
        status = {"ok": True, "installed": True, "version": "1", "source": "macOS", "availableVersion": "", "availableSource": ""}
        with patch("agent1._recent_reports", return_value=[]), patch("agent1.program_status", return_value=status):
            result = investigate({"report": "Bluetooth will not connect"}, client=client)
        self.assertEqual(result["action"], "")

    def test_unrelated_memory_log_is_not_a_software_issue(self):
        crashes = [{
            "name": "JetsamEvent-2026-12-02-105145.ips",
            "snippet": '{"bug_type":"298","process":"Spotify"}',
        }]
        with patch("agent1.list_processes", return_value={"processes": []}), patch("agent1._recent_reports", return_value=crashes):
            result = check_software("Install Spotify")
        self.assertEqual(result["issues"], [])

    def test_user_can_reject_without_applying_a_fix(self):
        findings = {"classification": "software", "action": "Test action"}
        rejected = decide(findings, "reject")
        self.assertEqual(rejected["choice"], "reject")
        self.assertEqual(rejected["source"], "user")
        self.assertFalse(rejected["applied"])

    def test_search_results_are_read_from_the_page(self):
        html = (
            '<a class="result__a" href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fhelp">'
            "How to fix a full disk</a>"
        )
        results = parse_search_results(html)
        self.assertEqual(results, [{"title": "How to fix a full disk", "url": "https://example.com/help"}])

    def test_machine_software_and_kernel_checks_look_for_issues(self):
        self.assertEqual(_disk_issue({"ok": True, "warning": True, "free_gb": 4, "free_percent": 3}), "Low disk space: 4.0 GB free (3.0%).")
        self.assertIsNone(_disk_issue({"ok": True, "warning": False, "free_gb": 80, "free_percent": 40}))
        cores = os.cpu_count() or 1
        busy = _busy_processes([
            {"command": "/Applications/Test App.app/TestApp --flag", "cpu": str(95 * cores)},
            {"command": "idle", "cpu": "1.0"},
        ])
        self.assertEqual(busy, [f"TestApp is using {95 * cores}% CPU."])
        # One core pegged on a multi-core machine is ordinary and not an issue.
        if cores > 1:
            self.assertEqual(_busy_processes([{"command": "Helper", "cpu": "106.8"}]), [])
        matched = _matching_reports("a test problem", [{"name": "TestApp.ips", "snippet": "crashed on launch"}], "crash report")
        self.assertIn("TestApp.ips", matched[0])

        machine = check_machine()
        software = check_software("test problem")
        kernel = check_kernel("the a test problem")
        self.assertEqual(machine["kind"], "machine")
        self.assertIn("issues", machine)
        self.assertIn("disk", machine)
        self.assertEqual(software["kind"], "software")
        self.assertIn("crashes", software)
        self.assertFalse(kernel["changed"])
        self.assertIn("issues", kernel)
        if kernel["issues"]:
            self.assertTrue(kernel["relevant"])
        else:
            self.assertIn("No kernel issue found", kernel["summary"])

    def test_windows_memory_reading_uses_a_full_size_buffer(self):
        # Windows writes 64 bytes here. A smaller buffer crashes the local API.
        self.assertEqual(ctypes.sizeof(MEMORYSTATUSEX), 64)
        seen = {}

        def fill(reference):
            status = reference._obj
            seen["length"] = status.dwLength
            status.ullTotalPhys = 16 * 1024 ** 3
            status.ullAvailPhys = 4 * 1024 ** 3
            return 1

        fake = SimpleNamespace(kernel32=SimpleNamespace(GlobalMemoryStatusEx=fill))
        with patch("tools.platform.system", return_value="Windows"), patch("tools.ctypes.windll", fake, create=True):
            info = system_info()["info"]
        self.assertEqual(seen["length"], 64)
        self.assertEqual(info["memory_total"], f"{16 * 1024 ** 2} kB")
        self.assertEqual(info["memory_available"], f"{4 * 1024 ** 2} kB")

    def test_browse_refuses_local_addresses(self):
        self.assertFalse(web_browse("file:///etc/passwd")["ok"])
        self.assertFalse(web_browse("http://127.0.0.1/")["ok"])
        self.assertFalse(web_browse("http://localhost/admin")["ok"])


if __name__ == "__main__":
    unittest.main()

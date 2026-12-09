"""Tests for Agent 1. The model and the web are replaced with fakes."""

import ctypes
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ai_client import AIResponse, ToolCall
from agent1 import (
    _busy_processes,
    _disk_issue,
    _matching_reports,
    check_kernel,
    check_machine,
    check_software,
    decide,
    investigate,
)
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
        text, tool_calls = self.replies.pop(0)
        return AIResponse(text=text, tool_calls=tool_calls)


class Agent1Tests(unittest.TestCase):
    def test_model_message_is_the_reply(self):
        client = FakeClient([(SOFTWARE_REPLY, [])])
        with patch("agent1._recent_reports", return_value=[]):
            result = investigate({"report": "route software"}, client=client)
        self.assertEqual(result["classification"], "software")
        self.assertEqual(result["summary"], "A test summary.")
        self.assertEqual(result["evidence"], ["Test evidence"])
        self.assertFalse(any(item.startswith("No machine issue found") for item in result["evidence"]))
        self.assertFalse(any(item.startswith("No software issue found") for item in result["evidence"]))
        self.assertFalse(any(item.startswith("No kernel issue found") for item in result["evidence"]))
        self.assertTrue(result["identified"])
        self.assertFalse(result["decision"]["applied"])

    def test_previous_logs_are_read_before_the_web(self):
        client = FakeClient([(UNKNOWN_REPLY, [])])
        case = {
            "report": "It just stopped",
            "related": [{
                "id": 3,
                "report": "It just stopped",
                "summary": "The disk was full.",
                "outcome": "Fixed.",
            }],
        }
        with patch("agent1.web_search") as searched:
            result = investigate(case, client=client)
        searched.assert_not_called()
        self.assertTrue(result["logsUsed"])
        self.assertIn("The disk was full.", result["summary"])

    def test_unknown_error_searches_before_the_final_answer(self):
        client = FakeClient([(UNKNOWN_REPLY, []), (SEARCH_REPLY, [])])
        search = {"ok": True, "results": [{"title": "Disk full", "url": "https://example.com/help"}]}
        with patch("agent1.web_search", return_value=search) as searched:
            result = investigate({"report": "It just stopped"}, client=client)
        searched.assert_called_once()
        self.assertTrue(result["searched"])
        self.assertEqual(result["classification"], "software")
        self.assertEqual(result["summary"], "A test search summary.")

    def test_model_can_request_a_web_search_tool(self):
        call = ToolCall(name="web_search", arguments={"query": "a test problem"}, call_id="call-1")
        client = FakeClient([("", [call]), (SEARCH_REPLY, [])])
        with patch("agent1.execute_tool", return_value={"ok": True, "results": []}) as tool:
            result = investigate({"report": "route software"}, client=client)
        tool.assert_called_once()
        self.assertEqual(tool.call_args.args[0], "web_search")
        self.assertTrue(result["searched"])
        self.assertEqual(len(client.calls), 2)

    def test_install_request_is_kept_when_the_model_talks_about_a_crash(self):
        reply = """{
          "classification": "software",
          "summary": "A crash should be fixed before installing anything.",
          "evidence": ["JetsamEvent"],
          "action": "",
          "actionDetail": "",
          "advice": "Download Spotify from the website.",
          "identified": true
        }"""
        client = FakeClient([(reply, [])])
        with patch("agent1._recent_reports", return_value=[]):
            result = investigate({"report": "Install Spotify"}, client=client)
        self.assertEqual(result["action"], "Install Spotify")
        self.assertEqual(result["classification"], "software")
        self.assertEqual(result["advice"], "")
        self.assertIn("install Spotify", result["summary"])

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
        with patch("agent1._recent_reports", return_value=[]):
            result = investigate({"report": "describe bluetooth configure"}, client=client)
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

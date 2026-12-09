"""Tests for Agent 3. The model is replaced with a fake client."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import orchestrator
from agent3 import verify
from ai_client import AIResponse, ToolCall
from store import connect, list_jobs, prepare


class FakeClient:
    def __init__(self, text):
        self.text = text
        self.replies = None

    def chat(self, messages, tools=None, temperature=0.2, max_tokens=700):
        return AIResponse(text=self.text, tool_calls=[])


class ScriptedClient:
    def __init__(self, replies):
        self.replies = list(replies)

    def chat(self, messages, tools=None, temperature=0.2, max_tokens=700):
        text, tool_calls = self.replies.pop(0)
        return AIResponse(text=text, tool_calls=tool_calls)


def kernel_findings(case):
    return {
        "classification": "software",
        "summary": "The kernel configuration needs a change.",
        "evidence": ["A panic was reported."],
        "action": "Update kernel configuration",
        "actionDetail": "this configuration is unsuitable",
        "advice": "",
    }


CLEAR = {"ok": True, "issues": [], "summary": "Nothing to report."}


class Agent3Tests(unittest.TestCase):
    def setUp(self):
        self.machine = patch("agent3.check_machine", return_value=CLEAR)
        self.software = patch("agent3.check_software", return_value=CLEAR)
        self.kernel = patch("agent3.check_kernel", return_value=CLEAR)
        self.machine.start()
        self.software.start()
        self.kernel.start()

    def tearDown(self):
        self.kernel.stop()
        self.software.stop()
        self.machine.stop()

    def test_reported_result_is_kept_when_the_model_is_absent(self):
        failed = verify({"report": "The app will not open", "pendingTask": "test"}, passed=False, client=None)
        passed = verify({"report": "The app will not open", "pendingTask": "test"}, passed=True, client=None)
        self.assertFalse(failed["passed"])
        self.assertTrue(failed["fallback"])
        self.assertTrue(passed["passed"])
        self.assertTrue(passed["suitable"])

    def test_user_saying_the_problem_remains_overrides_the_model(self):
        client = FakeClient('{"passed": true, "suitable": true, "summary": "It looks fine.", "evidence": []}')
        result = verify({"report": "The app will not open", "pendingTask": "test"}, passed=False, client=client)
        self.assertFalse(result["passed"])
        self.assertFalse(result["fallback"])

    def test_a_failed_self_test_is_sent_back(self):
        client = FakeClient('{"passed": true, "suitable": true, "summary": "It looks fine.", "evidence": []}')
        case = {
            "report": "Install Spotify",
            "pendingTask": "test",
            "inbox": [{
                "sender": "agent2",
                "body": {"params": {"handoff": {"selfTest": {"ok": False}, "summary": "Spotify.app is missing."}}},
            }],
        }
        result = verify(case, passed=True, client=client)
        self.assertFalse(result["passed"])
        self.assertIn("self-test failed", result["summary"])

    def test_retest_shows_a_live_preview_of_each_check(self):
        from activity import reset, snapshot

        reset("Agent 3 · Retesting")
        client = FakeClient('{"passed": true, "suitable": true, "summary": "It looks fine.", "evidence": []}')
        verify({"report": "The app will not open", "pendingTask": "test"}, passed=True, client=client)
        lines = snapshot()["lines"]
        self.assertTrue(any("the model is thinking through the retest" in line for line in lines))
        self.assertTrue(any("Nothing to report." in line for line in lines))
        self.assertFalse(any(line.startswith("$ ") or "memory_pressure" in line for line in lines))

    def test_model_can_fail_a_retest_the_user_thought_passed(self):
        client = FakeClient('{"passed": false, "suitable": true, "summary": "The crash is still there.", "evidence": ["crash report remains"]}')
        result = verify({"report": "The app will not open", "pendingTask": "test"}, passed=True, client=client)
        self.assertFalse(result["passed"])
        self.assertIn("crash", result["evidence"])

    def test_unsuitable_kernel_file_is_not_accepted(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            folder_path = root / "kernel" / "9"
            folder_path.mkdir(parents=True)
            (folder_path / "backup.conf").write_text("previous configuration\n", encoding="utf-8")
            (folder_path / "current.conf").write_text("this configuration is unsuitable\n", encoding="utf-8")
            before = (folder_path / "current.conf").read_text(encoding="utf-8")
            client = FakeClient('{"passed": true, "suitable": true, "summary": "The model accepted it.", "evidence": []}')
            case = {
                "id": 9,
                "repairRoot": root,
                "kernel": True,
                "pendingTask": "test",
                "report": "kernel panic",
                "action": "Update kernel configuration",
            }
            result = verify(case, passed=True, suitable=True, client=client)
            self.assertTrue(result["passed"])
            self.assertFalse(result["suitable"])
            self.assertEqual((folder_path / "current.conf").read_text(encoding="utf-8"), before)
            self.assertTrue((folder_path / "backup.conf").exists())

    def test_orchestrator_sends_an_unsuitable_kernel_back_to_agent2(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            database = root / "helper.db"
            prepare(database)
            connection = connect(database)
            try:
                with patch("orchestrator.agent1", kernel_findings), patch("orchestrator.get_ai_client", return_value=None):
                    session = orchestrator.Session(connection)
                    session.open("The computer stops with a kernel panic")
                    session.case["repairRoot"] = str(root)
                    session.run_job()
                    session.apply_user("accept")
                    session.apply_user("approve")
                    session.run_job()
                    returned = session.run_job(passed=True)
                    self.assertEqual(returned.case["returnCount"], 1)
                    self.assertEqual(returned.job["task"], "restore")
                    retested = session.run_job()
                    self.assertEqual(retested.job["task"], "test")
                jobs = list_jobs(connection, session.case_id)
            finally:
                connection.close()
        self.assertEqual(
            [item["payload"]["task"] for item in jobs],
            ["investigate", "resolve", "test", "restore", "test"],
        )
        self.assertEqual(jobs[2]["payload"]["result"]["suitable"], False)
        self.assertEqual(jobs[3]["status"], "done")
        self.assertEqual(jobs[4]["status"], "queued")

    def test_model_can_clean_temporary_files_when_repairs_are_enabled(self):
        call = ToolCall(name="clean_temp_files", arguments={}, call_id="call-1")
        client = ScriptedClient([
            ("", [call]),
            ('{"passed": true, "suitable": true, "summary": "Temporary files were removed.", "evidence": []}', []),
        ])
        cleaned = {"ok": True, "cleaned_items": 2, "message": "Cleaned 2 temporary items"}
        seen = []

        def fake_clean():
            seen.append(True)
            return cleaned

        with patch("agent2.repairs_enabled", return_value=True), patch.dict("tools.TOOL_REGISTRY", {"clean_temp_files": fake_clean}):
            result = verify({"report": "The disk is full", "pendingTask": "test"}, passed=True, client=client)
        self.assertEqual(seen, [True])
        self.assertTrue(result["passed"])
        self.assertTrue(result["tool_results"][0]["ok"])
        self.assertEqual(result["tool_results"][0]["tool"], "clean_temp_files")


if __name__ == "__main__":
    unittest.main()

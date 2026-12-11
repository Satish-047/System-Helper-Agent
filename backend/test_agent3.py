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
        self.tools = None

    def chat(self, messages, tools=None, temperature=0.2, max_tokens=700):
        if self.tools is None:
            self.tools = tools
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


class Agent3Tests(unittest.TestCase):
    def test_a_missing_self_test_fails_even_when_the_user_says_it_is_gone(self):
        failed = verify({"report": "The app will not open", "action": "Test action", "pendingTask": "test"}, passed=False, client=None)
        gone = verify({"report": "The app will not open", "action": "Test action", "pendingTask": "test"}, passed=True, client=None)
        self.assertFalse(failed["passed"])
        self.assertEqual(failed["failedCheck"], "the original symptom still present")
        self.assertTrue(failed["fallback"])
        self.assertFalse(gone["passed"])
        self.assertIn("no self-test", gone["summary"])
        self.assertTrue(gone["fallback"])

    def test_advice_with_no_repair_passes_when_the_user_says_it_is_gone(self):
        case = {
            "report": "please check my laptop is getting slow down",
            "action": "",
            "classification": "mixed",
            "pendingTask": "test",
        }
        gone = verify(case, passed=True, client=None)
        remains = verify(case, passed=False, client=None)
        self.assertTrue(gone["passed"])
        self.assertEqual(gone["failedCheck"], "")
        self.assertFalse(remains["passed"])
        self.assertEqual(remains["failedCheck"], "the original symptom still present")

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

    def test_retest_does_not_run_a_full_diagnosis(self):
        from activity import reset, snapshot

        reset("Agent 3 · Retesting")
        client = FakeClient('{"passed": true, "suitable": true, "summary": "It looks fine.", "evidence": []}')
        verify({
            "report": "The app will not open",
            "action": "Test action",
            "pendingTask": "test",
            "selfTest": {"ok": True},
        }, passed=True, client=client)
        lines = snapshot()["lines"]
        self.assertTrue(any("the model is thinking through the retest" in line for line in lines))
        self.assertFalse(any("checking disk, memory, load, and network" in line for line in lines))
        self.assertFalse(any(line.startswith("$ ") or "memory_pressure" in line for line in lines))

    def test_user_saying_the_problem_is_gone_fails_when_the_version_or_source_is_wrong(self):
        client = FakeClient('{"passed": true, "suitable": true, "summary": "It looks fine.", "evidence": ["unrelated crash"]}')
        case = {
            "report": "Install Spotify",
            "action": "Install Spotify",
            "programName": "Spotify",
            "programVersion": "1.2.3",
            "programSource": "Homebrew",
            "pendingTask": "test",
            "selfTest": {"ok": True},
        }
        wrong_version = {
            "ok": True,
            "installed": True,
            "version": "9.9.9",
            "source": "Homebrew",
            "availableVersion": "9.9.9",
            "availableSource": "Homebrew",
        }
        wrong_source = {
            "ok": True,
            "installed": True,
            "version": "1.2.3",
            "source": "Applications",
            "availableVersion": "1.2.3",
            "availableSource": "Applications",
        }
        with patch("agent3.program_status", return_value=wrong_version):
            version = verify(case, passed=True, client=client)
        self.assertFalse(version["passed"])
        self.assertEqual(version["failedCheck"], "wrong version")
        self.assertNotIn("unrelated crash", version["summary"])
        client = FakeClient('{"passed": true, "suitable": true, "summary": "It looks fine.", "evidence": []}')
        with patch("agent3.program_status", return_value=wrong_source):
            source = verify(case, passed=True, client=client)
        self.assertFalse(source["passed"])
        self.assertEqual(source["failedCheck"], "wrong source")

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
            self.assertFalse(result["passed"])
            self.assertFalse(result["suitable"])
            self.assertEqual(result["failedCheck"], "case file different")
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
                    current = root / "kernel" / str(session.case_id) / "current.conf"
                    current.write_text("a different configuration\n", encoding="utf-8")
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

    def test_a_present_release_passes_on_mac_windows_and_linux_even_when_the_self_test_failed(self):
        releases = {
            "macOS": {
                "programSource": "Homebrew",
                "installed": True,
                "version": "16.115",
                "source": "Applications",
                "availableVersion": "16.115.26112915",
                "availableSource": "Homebrew",
            },
            "Windows": {
                "programSource": "winget",
                "installed": True,
                "version": "",
                "source": "Programs",
                "availableVersion": "16.115.26112915",
                "availableSource": "winget",
            },
            "Linux": {
                "programSource": "apt",
                "installed": True,
                "version": "",
                "source": "Programs",
                "availableVersion": "16.115.26112915",
                "availableSource": "apt",
            },
        }

        class Down:
            def chat(self, messages, tools=None, temperature=0.2, max_tokens=700):
                raise RuntimeError("model down")

        for system, fields in releases.items():
            source = fields["programSource"]
            status = {"ok": True, **{key: value for key, value in fields.items() if key != "programSource"}}
            case = {
                "action": "Install Microsoft PowerPoint",
                "programName": "Microsoft PowerPoint",
                "programVersion": "16.115.26112915",
                "programSource": source,
                "selfTest": {"ok": False, "detail": "The installed program is not version 16.115.26112915 from Homebrew."},
                "report": "Install Microsoft PowerPoint",
            }
            denying = FakeClient('{"passed": false, "suitable": false, "summary": "Agent 2 failed.", "evidence": []}')
            with self.subTest(system=system), patch("agent3.program_status", return_value=status):
                result = verify(case, passed=True, client=denying)
                without_self_test = dict(case)
                without_self_test.pop("selfTest")
                missing_check = verify(without_self_test, passed=True, client=None)
                stayed = verify(case, passed=True, client=Down())
                remains = verify(case, passed=False, client=denying)
            self.assertTrue(result["passed"])
            self.assertEqual(result["failedCheck"], "")
            self.assertNotIn("self-test failed", result["summary"])
            self.assertTrue(missing_check["passed"])
            self.assertTrue(stayed["passed"])
            self.assertEqual(stayed["failedCheck"], "")
            self.assertFalse(remains["passed"])
            self.assertEqual(remains["failedCheck"], "the original symptom still present")

        wrong_version = {"ok": True, "installed": True, "version": "16.114", "source": "Applications", "availableVersion": "16.115.26112915", "availableSource": "Homebrew"}
        wrong_source = {"ok": True, "installed": True, "version": "16.115", "source": "Applications", "availableVersion": "16.115.26112915", "availableSource": "Applications"}
        missing = {"ok": True, "installed": False, "version": "", "source": "", "availableVersion": "16.115.26112915", "availableSource": "Homebrew"}
        case = {
            "action": "Install Microsoft PowerPoint",
            "programName": "Microsoft PowerPoint",
            "programVersion": "16.115.26112915",
            "programSource": "Homebrew",
            "selfTest": {"ok": False},
        }
        with patch("agent3.program_status", return_value=wrong_version):
            version = verify(case, passed=True, client=None)
        with patch("agent3.program_status", return_value=wrong_source):
            source = verify(case, passed=True, client=None)
        with patch("agent3.program_status", return_value=missing):
            absent = verify(case, passed=True, client=Down())
        self.assertEqual(version["failedCheck"], "wrong version")
        self.assertNotIn("repair check failed", version["summary"])
        self.assertEqual(source["failedCheck"], "wrong source")
        self.assertNotIn("repair check failed", source["summary"])
        self.assertFalse(absent["passed"])
        self.assertEqual(absent["failedCheck"], "missing program")

    def test_a_failed_model_call_does_not_pass_while_the_application_is_missing(self):
        class Down:
            def chat(self, messages, tools=None, temperature=0.2, max_tokens=700):
                raise RuntimeError("model down")

        case = {
            "action": "Install Spotify",
            "programName": "Spotify",
            "programVersion": "1.2.3",
            "programSource": "Homebrew",
            "selfTest": {"ok": True, "detail": "Installed."},
        }
        missing = {"ok": True, "installed": False, "version": "", "source": "", "availableVersion": "1.2.3", "availableSource": "Homebrew"}
        with patch("agent3.program_status", return_value=missing):
            result = verify(case, passed=True, client=Down())
        self.assertFalse(result["passed"])
        self.assertEqual(result["failedCheck"], "missing program")

    def test_agent3_is_refused_every_write_tool(self):
        call = ToolCall(name="clean_temp_files", arguments={}, call_id="call-1")
        client = ScriptedClient([
            ("", [call]),
            ('{"passed": true, "suitable": true, "summary": "Temporary files were removed.", "evidence": []}', []),
        ])
        seen = []

        def fake_clean():
            seen.append(True)
            return {"ok": True, "cleaned_items": 2, "message": "Cleaned 2 temporary items"}

        with patch("agent2.repairs_enabled", return_value=True), patch.dict("tools.TOOL_REGISTRY", {"clean_temp_files": fake_clean}):
            result = verify({
                "report": "The disk is full",
                "action": "Test action",
                "pendingTask": "test",
                "selfTest": {"ok": True},
            }, passed=True, client=client)
        self.assertEqual(seen, [])
        self.assertTrue(result["tool_results"][0]["refused"])
        self.assertFalse(result["tool_results"][0]["ok"])
        names = [item["function"]["name"] for item in client.tools]
        for denied in ("clean_temp_files", "restart_service", "write_kernel_config", "backup_kernel_config"):
            self.assertNotIn(denied, names)


if __name__ == "__main__":
    unittest.main()

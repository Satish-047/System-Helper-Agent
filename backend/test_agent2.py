"""Tests for Agent 2. The model is replaced with a fake client."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import orchestrator
from agent2 import clear_case_scratch, resolve
from agent_bus import list_messages
from ai_client import AIResponse, ToolCall
from store import connect, get_case, list_history, list_jobs, prepare


class FakeClient:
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
        "actionDetail": "approved kernel setting",
        "advice": "",
    }


class Agent2Tests(unittest.TestCase):
    def test_empty_cleanup_does_not_count_as_the_approved_action(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}):
                result = resolve(
                    {
                        "id": 12,
                        "tempRoot": folder,
                        "pendingTask": "resolve",
                        "action": "Restart your Mac",
                        "actionDetail": "Restarting can fix Bluetooth.",
                        "report": "Verify Bluetooth Configuration",
                    },
                    client=None,
                )
        self.assertFalse(result["executed"])
        self.assertIn("was not applied", result["result"])
        self.assertNotIn("Restart your Mac was applied", result["result"])

    def test_a_panic_in_the_report_does_not_make_a_software_repair_a_kernel_change(self):
        result = resolve(
            {
                "report": "kernel panic while using Bluetooth",
                "action": "Restart your Mac",
                "actionDetail": "Restart the computer.",
                "pendingTask": "resolve",
            },
            client=None,
        )
        self.assertFalse(result["kernel"])

    def test_fallback_records_a_software_action_without_changes(self):
        result = resolve(
            {
                "report": "route software",
                "action": "Test action",
                "actionDetail": "Remove temporary files.",
                "pendingTask": "resolve",
            },
            client=None,
        )
        self.assertTrue(result["recorded"])
        self.assertFalse(result["executed"])
        self.assertFalse(result["kernel"])
        self.assertTrue(result["fallback"])
        self.assertIn("was not applied", result["result"])
        self.assertIn("Disk free before", " ".join(result["proof"]["lines"]))
        self.assertIn("Review Agent 1", result["plan"])
        self.assertTrue(result["fallbackPlan"])
        self.assertEqual(result["area"], "software")
        self.assertFalse(result["selfTest"]["ok"])

    def test_enabled_repair_removes_old_temp_files_and_returns_a_chart(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            old = root / "old.tmp"
            old.write_text("x" * 2048, encoding="utf-8")
            old_time = time.time() - 3 * 24 * 60 * 60
            os.utime(old, (old_time, old_time))
            fresh = root / "fresh.tmp"
            fresh.write_text("keep", encoding="utf-8")
            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}):
                result = resolve(
                    {
                        "id": 8,
                        "tempRoot": root,
                        "pendingTask": "resolve",
                        "action": "Clean temporary files",
                        "actionDetail": "Remove old temporary files.",
                        "report": "A slow test machine",
                    },
                    client=None,
                )
            self.assertFalse(old.exists())
            self.assertTrue(fresh.exists())
            self.assertTrue(result["executed"])
            self.assertTrue(result["proof"]["image"].startswith("data:image/svg+xml;base64,"))
            self.assertIn("Removed 1 old temporary files", result["result"])

    def test_kernel_backup_restore_and_removal_stay_inside_the_case(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            case = {
                "id": 4,
                "repairRoot": root,
                "pendingTask": "resolve",
                "action": "Update kernel configuration",
                "actionDetail": "approved kernel setting",
                "report": "kernel panic on boot",
            }
            applied = resolve(case, client=None)
            current = root / "kernel" / "4" / "current.conf"
            backup = root / "kernel" / "4" / "backup.conf"
            self.assertTrue(applied["executed"])
            self.assertTrue(applied["kernel"])
            self.assertEqual(current.read_text(encoding="utf-8").strip(), "approved kernel setting")
            self.assertEqual(backup.read_text(encoding="utf-8").strip(), "previous configuration")

            case["pendingTask"] = "restore"
            restored = resolve(case, client=None)
            self.assertTrue(restored["executed"])
            self.assertEqual(current.read_text(encoding="utf-8"), backup.read_text(encoding="utf-8"))

            case["pendingTask"] = "remove_backup"
            removed = resolve(case, client=None)
            self.assertTrue(removed["executed"])
            self.assertFalse(backup.exists())
            self.assertTrue(current.exists())

    def test_case_id_cannot_escape_the_workspace(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            case = {
                "id": "..",
                "repairRoot": root,
                "pendingTask": "resolve",
                "action": "Update kernel configuration",
                "actionDetail": "kept inside the workspace",
                "report": "kernel panic",
            }
            resolve(case, client=None)
            self.assertTrue((root / "kernel" / "draft" / "current.conf").exists())
            self.assertFalse((root.parent / "current.conf").exists())

    def test_model_clears_only_the_case_scratch_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            scratch = root / "repairs" / "7" / "scratch"
            scratch.mkdir(parents=True)
            (scratch / "old.tmp").write_text("old", encoding="utf-8")
            (root / "keep.txt").write_text("keep", encoding="utf-8")
            call = ToolCall(name="clear_case_scratch", arguments={}, call_id="call-1")
            client = FakeClient([("", [call]), ('{"summary": "The case scratch folder was cleared."}', [])])
            result = resolve(
                {
                    "id": 7,
                    "repairRoot": root,
                    "pendingTask": "resolve",
                    "action": "Test action",
                    "actionDetail": "Clear the case scratch folder.",
                    "report": "The disk is full",
                },
                client=client,
            )
            self.assertTrue(result["executed"])
            self.assertFalse(result["fallback"])
            self.assertFalse((scratch / "old.tmp").exists())
            self.assertEqual((root / "keep.txt").read_text(encoding="utf-8"), "keep")

    def test_model_can_restart_a_service_when_repairs_are_enabled(self):
        call = ToolCall(name="restart_service", arguments={"service_name": "system"}, call_id="call-1")
        client = FakeClient([("", [call]), ('{"summary": "The service was restarted."}', [])])
        case = {
            "id": 3,
            "pendingTask": "resolve",
            "action": "Restart the helper",
            "actionDetail": "Start it again.",
            "report": "The app stopped",
        }
        with tempfile.TemporaryDirectory() as folder:
            case["repairRoot"] = folder
            blocked = resolve(case, client=client)
        self.assertFalse(blocked["executed"])
        self.assertFalse(blocked["tool_results"][0]["ok"])
        self.assertIn("did not run", blocked["tool_results"][0]["message"])

        client = FakeClient([("", [call]), ('{"summary": "The service was restarted."}', [])])
        with tempfile.TemporaryDirectory() as folder:
            case["repairRoot"] = folder
            case["tempRoot"] = folder
            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}), patch("tools.platform.system", return_value="Linux"), patch("tools.run_command", return_value={"ok": True, "stdout": "", "stderr": ""}) as run:
                result = resolve(case, client=client)
        self.assertTrue(result["executed"])
        self.assertTrue(result["tool_results"][0]["ok"])
        run.assert_any_call(["systemctl", "restart", "system"], timeout=30)

    def test_scratch_helper_ignores_a_missing_workspace(self):
        result = clear_case_scratch({"pendingTask": "resolve"})
        self.assertFalse(result["ok"])

    def test_orchestrator_stores_the_kernel_repair_on_the_case_and_in_history(self):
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
                    resolved = session.run_job()
                    self.assertEqual(resolved.case["step"], "testing")
                    self.assertTrue(resolved.case["kernel"])
                    self.assertTrue(get_case(connection, session.case_id)["kernel"])
                    tested = session.run_job(passed=True)
                    self.assertEqual(tested.job["task"], "remove_backup")
                    finished = session.run_job()
                    self.assertEqual(finished.case["status"], "fixed")
                case_id = str(session.case_id)
                self.assertTrue((root / "kernel" / case_id / "current.conf").exists())
                self.assertFalse((root / "kernel" / case_id / "backup.conf").exists())
                messages = list_messages(connection, session.case_id)
                jobs = list_jobs(connection, session.case_id)
                history = list_history(connection, session.case_id)
            finally:
                connection.close()
        self.assertEqual([item["payload"]["task"] for item in jobs], ["investigate", "resolve", "test", "remove_backup"])
        self.assertTrue(all(item["status"] == "done" for item in jobs))
        self.assertEqual([item["sender"] for item in messages], ["agent1", "agent2", "agent3", "agent2"])
        self.assertEqual(messages[1]["recipient"], "agent3")
        self.assertEqual(messages[0]["body"]["params"]["handoff"]["summary"], "The kernel configuration needs a change.")
        self.assertTrue(messages[1]["body"]["params"]["handoff"]["plan"])
        self.assertIn("selfTest", messages[1]["body"]["params"]["handoff"])
        self.assertEqual(messages[1]["jobId"], jobs[1]["id"])
        self.assertTrue(any(item["event"] == "Agent message" for item in history))
        self.assertTrue(any(item["event"] == "Outcome recorded" for item in history))

    def test_a_blocked_uninstall_name_removes_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            apps = root / "Applications"
            app = apps / "System.app"
            app.mkdir(parents=True)
            case = {
                "id": 3,
                "pendingTask": "resolve",
                "action": "Uninstall system",
                "actionDetail": "Remove it.",
                "report": "Install Spotify",
                "appRoots": [apps],
                "trashRoot": root / "Trash",
            }
            with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}):
                result = resolve(case, client=None)
            self.assertTrue(app.is_dir())
            self.assertFalse(result["executed"])
            self.assertIn("was not applied", result["result"])

    def test_installs_only_the_approved_version_and_source(self):
        installed = {
            "ok": True,
            "installed": True,
            "version": "1.2.3",
            "source": "Homebrew",
            "availableVersion": "1.2.3",
            "availableSource": "Homebrew",
        }
        missing = {
            "ok": True,
            "installed": False,
            "version": "",
            "source": "",
            "availableVersion": "1.2.3",
            "availableSource": "Homebrew",
        }
        other = {
            "ok": True,
            "installed": False,
            "version": "",
            "source": "",
            "availableVersion": "9.0.0",
            "availableSource": "Homebrew",
        }
        case = {
            "id": 5,
            "pendingTask": "resolve",
            "action": "Install Spotify",
            "report": "Uninstall VLC",
            "programName": "Spotify",
            "programVersion": "1.2.3",
            "programSource": "Homebrew",
        }
        with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}), patch("actions.install_package") as install, patch("actions.program_status", return_value=installed):
            done = resolve(case, client=None)
        install.assert_not_called()
        self.assertTrue(done["executed"])
        self.assertTrue(done["selfTest"]["ok"])
        self.assertIn("already installed", done["result"])

        calls = {"n": 0}

        def statuses(_name, roots=None):
            del roots
            calls["n"] += 1
            if calls["n"] == 1:
                return missing
            return installed

        with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}), patch("actions.install_package", return_value={"ok": True, "verified": True, "message": "Installed Spotify with Homebrew.", "lines": ["Installed Spotify."]}) as install, patch("actions.program_status", side_effect=statuses):
            applied = resolve(dict(case), client=None)
        install.assert_called_once_with("Spotify")
        self.assertTrue(applied["executed"])
        self.assertTrue(applied["selfTest"]["ok"])

        with patch.dict(os.environ, {"SYSTEM_HELPER_REPAIR": "1"}), patch("actions.install_package") as install, patch("actions.program_status", return_value=other):
            refused = resolve(dict(case), client=None)
        install.assert_not_called()
        self.assertFalse(refused["executed"])
        self.assertFalse(refused["selfTest"]["ok"])
        self.assertIn("was not applied", refused["result"])
        self.assertIn("cannot select", refused["result"])


if __name__ == "__main__":
    unittest.main()

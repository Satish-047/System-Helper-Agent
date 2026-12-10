"""Route tests for the first orchestrator.

Agent 1 is stubbed here. These tests check the workflow, not the model.
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import orchestrator
from orchestrator import act, apply, open_case, open_report, run_pending
from store import connect, list_history, list_jobs, prepare


def scripted_agent1(case: dict) -> dict:
    """A neutral stand-in for Agent 1. The live agent is never called in these tests."""
    text = f"{case.get('report', '')} {case.get('correction', '')}".lower()
    if "route mixed" in text:
        classification, action, advice = "mixed", "Test action", "A second test step."
    elif "route hardware" in text:
        classification, action, advice = "hardware", "", "A test step."
    elif "route software" in text:
        classification, action, advice = "software", "Test action", ""
    else:
        classification, action, advice = "unknown", "", ""
    return {
        "classification": classification,
        "summary": "A neutral test result.",
        "evidence": ["Test evidence"],
        "action": action,
        "actionDetail": "Test detail." if action else "",
        "advice": advice,
    }


def scripted_agent2(case: dict) -> dict:
    """A neutral stand-in that reports the approved action as applied."""
    return {
        "recorded": True,
        "executed": True,
        "kernel": bool(case.get("kernel")),
        "result": "Test action applied.",
        "tool_results": [],
        "fallback": True,
        "selfTest": {"ok": True, "area": "software", "detail": "Test action applied."},
    }


SOFTWARE = "route software"
HARDWARE = "route hardware"
UNKNOWN = "route unknown"
MIXED = "route mixed"


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.agent = patch("orchestrator.agent1", scripted_agent1)
        self.model = patch("orchestrator.get_ai_client", return_value=None)
        self.helper = patch("orchestrator.agent2", scripted_agent2)
        self.agent.start()
        self.model.start()
        self.helper.start()

    def tearDown(self):
        self.helper.stop()
        self.model.stop()
        self.agent.stop()

    def test_new_report_calls_agent1(self):
        opened = open_case(SOFTWARE)
        self.assertEqual(opened.job["agent"], "agent1")
        self.assertEqual(opened.job["task"], "investigate")
        reviewed = run_pending(opened.case, opened.job)
        self.assertEqual(reviewed.case["step"], "review")
        self.assertEqual(reviewed.case["classification"], "software")
        self.assertIsNone(reviewed.job)

    def test_correction_calls_agent1_again(self):
        reviewed = self.review(SOFTWARE)
        corrected = apply(reviewed.case, "correction", {"text": "please look again"})
        self.assertEqual(corrected.job["agent"], "agent1")
        self.assertNotEqual(corrected.job["agent"], "agent2")
        again = run_pending(corrected.case, corrected.job)
        self.assertEqual(again.case["step"], "review")
        self.assertEqual(again.case["correction"], "please look again")
        self.assertIsNone(again.job)

    def test_accepted_software_waits_for_approval(self):
        accepted = apply(self.review(SOFTWARE).case, "accept")
        self.assertEqual(accepted.case["step"], "approval")
        self.assertIsNone(accepted.job)

    def test_decline_without_hardware_stops(self):
        declined = apply(self.at_approval(SOFTWARE).case, "decline")
        self.assertEqual(declined.case["status"], "stopped")
        self.assertEqual(declined.case["step"], "closed")
        self.assertIsNone(declined.job)

    def test_a_cancelled_install_does_not_start_agent3(self):
        def declined(case):
            del case
            return {
                "recorded": True,
                "executed": False,
                "kernel": False,
                "result": "microsoft-powerpoint was not installed. The install was not approved.",
                "tool_results": [],
                "fallback": True,
                "selfTest": {"ok": False, "area": "install", "detail": "The install was not approved."},
            }

        approved = apply(self.at_approval(SOFTWARE).case, "approve")
        with patch("orchestrator.agent2", declined):
            stopped = run_pending(approved.case, approved.job)
        self.assertIsNone(stopped.job)
        self.assertNotEqual(stopped.case["step"], "testing")
        self.assertFalse(stopped.case["actionExecuted"])
        self.assertIn("The install was not approved.", stopped.case["outcome"])

    def test_approve_calls_agent2_then_agent3(self):
        approved = apply(self.at_approval(SOFTWARE).case, "approve")
        self.assertEqual(approved.job["agent"], "agent2")
        self.assertEqual(approved.job["task"], "resolve")
        testing = run_pending(approved.case, approved.job)
        self.assertEqual(testing.job["agent"], "agent3")
        self.assertEqual(testing.job["task"], "test")

    def test_a_present_install_closes_and_does_not_queue_resolve(self):
        testing = self.at_test(SOFTWARE)
        case = testing.case
        case["action"] = "Install Microsoft PowerPoint"
        case["programName"] = "Microsoft PowerPoint"
        case["programVersion"] = "16.115.26112915"
        case["programSource"] = "Homebrew"
        case["selfTest"] = {"ok": False, "detail": "The installed program is not version 16.115.26112915 from Homebrew."}
        case["actionExecuted"] = False
        present = {
            "ok": True,
            "installed": True,
            "version": "16.115",
            "source": "Applications",
            "availableVersion": "16.115.26112915",
            "availableSource": "Homebrew",
        }
        with patch("agent3.program_status", return_value=present):
            finished = run_pending(case, testing.job, passed=True)
        self.assertEqual(finished.case["status"], "fixed")
        self.assertEqual(finished.case["step"], "closed")
        self.assertIsNone(finished.job)

        again = self.at_test(SOFTWARE)
        other = dict(again.case)
        other["action"] = "Install Microsoft PowerPoint"
        other["programName"] = "Microsoft PowerPoint"
        other["programVersion"] = "16.115.26112915"
        other["programSource"] = "Homebrew"
        other["selfTest"] = {"ok": False}
        missing = {"ok": True, "installed": False, "version": "", "source": "", "availableVersion": "", "availableSource": ""}
        with patch("agent3.program_status", return_value=missing):
            returned = run_pending(other, again.job, passed=True)
        self.assertEqual(returned.job["agent"], "agent2")
        self.assertEqual(returned.job["task"], "resolve")
        self.assertNotEqual(returned.case["step"], "closed")

    def test_passed_test_closes_as_fixed(self):
        testing = self.at_test(SOFTWARE)
        finished = run_pending(testing.case, testing.job, passed=True)
        self.assertEqual(finished.case["status"], "fixed")
        self.assertEqual(finished.case["step"], "closed")
        self.assertIsNone(finished.job)

    def test_first_failure_returns_to_agent2(self):
        testing = self.at_test(SOFTWARE)
        failed = run_pending(testing.case, testing.job, passed=False)
        self.assertEqual(failed.case["returnCount"], 1)
        self.assertEqual(failed.job["agent"], "agent2")
        self.assertEqual(failed.case["step"], "resolving")

    def test_second_failure_returns_to_agent2(self):
        second = self.fail_again(self.fail_once(SOFTWARE))
        self.assertEqual(second.case["returnCount"], 2)
        self.assertEqual(second.job["agent"], "agent2")

    def test_failure_after_two_returns_closes(self):
        third = self.fail_again(self.fail_again(self.fail_once(SOFTWARE)))
        self.assertEqual(third.case["status"], "failing")
        self.assertEqual(third.case["returnCount"], 2)
        self.assertEqual(third.case["step"], "closed")
        self.assertIsNone(third.job)

    def test_accepted_hardware_waits_without_agent2(self):
        accepted = apply(self.review(HARDWARE).case, "accept")
        self.assertEqual(accepted.case["classification"], "hardware")
        self.assertEqual(accepted.case["status"], "waiting")
        self.assertEqual(accepted.case["step"], "waiting")
        self.assertIsNone(accepted.job)

    def test_unknown_asks_for_evidence_without_agent2(self):
        reviewed = self.review(UNKNOWN)
        self.assertEqual(reviewed.case["classification"], "unknown")
        accepted = apply(reviewed.case, "accept")
        self.assertEqual(accepted.case["step"], "review")
        self.assertIn("More evidence", accepted.case["outcome"])
        self.assertIsNone(accepted.job)

    def test_software_advice_does_not_wait_after_the_repair(self):
        case = self.at_approval(SOFTWARE).case
        case["advice"] = "1. Download it from the website."
        case["action"] = "Install Spotify"
        approved = apply(case, "approve")
        testing = run_pending(approved.case, approved.job)
        self.assertEqual(testing.case["step"], "testing")
        self.assertEqual(testing.job["task"], "test")

    def test_declining_software_with_advice_stops(self):
        case = self.at_approval(SOFTWARE).case
        case["advice"] = "Check Bluetooth in System Settings."
        case["action"] = "Uninstall pwsh"
        declined = apply(case, "decline")
        self.assertEqual(declined.case["status"], "stopped")
        self.assertEqual(declined.case["step"], "closed")
        self.assertIsNone(declined.job)

    def test_mixed_approval_waits_for_hardware_then_tests(self):
        reviewed = self.review(MIXED)
        self.assertEqual(reviewed.case["classification"], "mixed")
        approved = apply(apply(reviewed.case, "accept").case, "approve")
        self.assertEqual(approved.job["agent"], "agent2")
        waiting = run_pending(approved.case, approved.job)
        self.assertEqual(waiting.case["step"], "waiting")
        self.assertIsNone(waiting.job)
        testing = apply(waiting.case, "hardware_done")
        self.assertEqual(testing.job["agent"], "agent3")
        finished = run_pending(testing.case, testing.job, passed=True)
        self.assertEqual(finished.case["status"], "fixed")

    def test_project_route_stops_before_the_retest(self):
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "helper.db"
            prepare(database)
            connection = connect(database)
            try:
                opened = open_report(connection, SOFTWARE)
                self.assertEqual(opened["case"]["step"], "review")
                self.assertIsNone(opened["job"])
                accepted = act(connection, opened["case"]["id"], {"event": "accept"})
                approved = act(connection, accepted["case"]["id"], {"event": "approve"})
                self.assertEqual(approved["case"]["step"], "testing")
                self.assertEqual(approved["job"]["task"], "test")
                failed = act(connection, approved["case"]["id"], {"event": "test", "passed": False})
                self.assertEqual(failed["case"]["returnCount"], 1)
                self.assertEqual(failed["job"]["task"], "test")
                finished = act(connection, failed["case"]["id"], {"event": "test", "passed": True})
                self.assertEqual(finished["case"]["status"], "fixed")
                self.assertIsNone(finished["job"])
            finally:
                connection.close()

    def test_saved_case_keeps_history_and_jobs(self):
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "helper.db"
            prepare(database)
            connection = connect(database)
            try:
                session = orchestrator.Session(connection)
                session.open(SOFTWARE)
                session.run_job()
                session.apply_user("accept")
                session.apply_user("approve")
                session.run_job()
                session.run_job(passed=True)
                self.assertEqual(session.case["status"], "fixed")
                self.assertEqual(session.case["step"], "closed")
                events = [item["event"] for item in list_history(connection, session.case_id)]
                jobs = list_jobs(connection, session.case_id)
            finally:
                connection.close()
        self.assertIn("Case opened", events)
        self.assertIn("Outcome recorded", events)
        self.assertEqual([item["payload"]["task"] for item in jobs], ["investigate", "resolve", "test"])
        self.assertTrue(all(item["status"] == "done" for item in jobs))

    def review(self, report: str):
        opened = open_case(report)
        return run_pending(opened.case, opened.job)

    def at_approval(self, report: str):
        return apply(self.review(report).case, "accept")

    def at_test(self, report: str):
        approved = apply(self.at_approval(report).case, "approve")
        return run_pending(approved.case, approved.job)

    def fail_once(self, report: str):
        testing = self.at_test(report)
        return run_pending(testing.case, testing.job, passed=False)

    def fail_again(self, failed):
        resolved = run_pending(failed.case, failed.job)
        return run_pending(resolved.case, resolved.job, passed=False)


if __name__ == "__main__":
    unittest.main()

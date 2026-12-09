"""Application test for the routes the window uses.

The model is not called. One report is opened, approved, retested, and
deleted. History, jobs, and agent messages stay on that same case.
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

from api import handle, is_authorized
from store import connect, prepare
from test_orchestrator import scripted_agent1, scripted_agent2


class AppTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        database = Path(self.folder.name) / "app.db"
        prepare(database)
        self.connection = connect(database)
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
        self.connection.close()
        self.folder.cleanup()

    def request(self, method, path, body=None):
        route, _, query = path.partition("?")
        parts = [part for part in route.split("/") if part]
        return handle(self.connection, method, parts, parse_qs(query), body)

    def test_window_flow_keeps_history_jobs_and_messages_together(self):
        status, opened = self.request("POST", "/orchestrator/open", {"report": "route software"})
        self.assertEqual(status, 201)
        case_id = opened["case"]["id"]
        self.assertEqual(opened["case"]["step"], "review")
        self.assertEqual(opened["jobs"][0]["payload"]["task"], "investigate")
        self.assertEqual(opened["messages"][0]["sender"], "agent1")
        self.assertEqual(opened["messages"][0]["jobId"], opened["jobs"][0]["id"])

        status, accepted = self.request("POST", f"/orchestrator/cases/{case_id}", {"event": "accept"})
        self.assertEqual(status, 200)
        self.assertEqual(accepted["case"]["step"], "approval")

        status, approved = self.request("POST", f"/orchestrator/cases/{case_id}", {"event": "approve"})
        self.assertEqual(approved["job"]["task"], "test")
        repair = next(job for job in approved["jobs"] if job["payload"]["task"] == "resolve")
        note = next(message for message in approved["messages"] if message["sender"] == "agent2")
        self.assertEqual(repair["status"], "done")
        self.assertEqual(note["jobId"], repair["id"])
        self.assertEqual(note["caseId"], case_id)
        self.assertIn("Test action applied", repair["payload"]["result"]["result"])

        status, history = self.request("GET", f"/history?caseId={case_id}")
        self.assertEqual(status, 200)
        events = [item["event"] for item in history]
        self.assertIn("Agent message", events)
        self.assertIn("Approval recorded", events)

        status, jobs = self.request("GET", f"/jobs?caseId={case_id}")
        status_messages, messages = self.request("GET", f"/messages?caseId={case_id}")
        self.assertEqual(status, 200)
        self.assertEqual(status_messages, 200)
        self.assertEqual([item["id"] for item in jobs], [item["id"] for item in approved["jobs"]])
        self.assertEqual([item["id"] for item in messages], [item["id"] for item in approved["messages"]])

        status, finished = self.request("POST", f"/orchestrator/cases/{case_id}", {"event": "test", "passed": True})
        self.assertEqual(finished["case"]["status"], "fixed")
        self.assertIn("Outcome recorded", [item["event"] for item in self.request("GET", f"/history?caseId={case_id}")[1]])

        status, listed = self.request("GET", "/cases")
        self.assertTrue(any(item["id"] == case_id and item["status"] == "fixed" for item in listed))

        status, removed = self.request("DELETE", f"/cases/{case_id}")
        self.assertEqual((status, removed), (200, {"ok": True}))
        self.assertEqual(self.request("GET", f"/history?caseId={case_id}")[1], [])
        self.assertEqual(self.request("GET", f"/jobs?caseId={case_id}")[1], [])
        self.assertEqual(self.request("GET", f"/messages?caseId={case_id}")[1], [])

    def test_local_api_requires_the_per_launch_token(self):
        self.assertFalse(is_authorized("secret", ""))
        self.assertFalse(is_authorized("secret", "wrong"))
        self.assertTrue(is_authorized("secret", "secret"))
        self.assertFalse(is_authorized("", "secret"))

    def test_tool_endpoint_rejects_mutating_tools(self):
        status, body = self.request("POST", "/tools/execute", {"tool": "clean_temp_files"})
        self.assertEqual(status, 403)
        self.assertIn("read-only", body["error"])

    def test_job_list_requires_a_case(self):
        with self.assertRaises(ValueError):
            self.request("GET", "/jobs")

    def test_unknown_route_is_not_found(self):
        status, body = self.request("GET", "/missing")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "Not found")


if __name__ == "__main__":
    unittest.main()

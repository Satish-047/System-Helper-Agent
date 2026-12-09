"""The live panel narrates what each agent is doing."""

import unittest

from activity import note, reset, snapshot
from api import handle
from tools import execute_tool, run_command


class ActivityTests(unittest.TestCase):
    def test_activity_shows_agent_tasks_not_shell_commands(self):
        reset("Agent 1 · Investigating")
        run_command(["uname", "-s"], timeout=5)
        execute_tool("check_disk_space")
        current = snapshot()
        self.assertEqual(current["generation"], snapshot()["generation"])
        self.assertEqual(current["phase"], "Agent 1 · Investigating")
        self.assertFalse(any(line.startswith("$ ") for line in current["lines"]))
        self.assertFalse(any("memory_pressure" in line or line.startswith("$ ") for line in current["lines"]))
        self.assertIn("Agent 1 · checking disk space", current["lines"])
        self.assertGreater(current["generation"], 0)

    def test_a_new_run_clears_the_previous_lines(self):
        reset("Exploring")
        note("old line")
        previous = snapshot()["generation"]
        reset("Thinking")
        current = snapshot()
        self.assertEqual(current["generation"], previous + 1)
        self.assertEqual(current["lines"], [])
        self.assertEqual(current["phase"], "Thinking")

    def test_activity_route_returns_the_terminal(self):
        reset("Reviewing")
        note("Retesting the computer", "Reviewing")
        status, payload = handle(None, "GET", ["activity"], {}, None)
        self.assertEqual(status, 200)
        self.assertEqual(payload["phase"], "Reviewing")
        self.assertIn("Retesting the computer", payload["lines"])


if __name__ == "__main__":
    unittest.main()

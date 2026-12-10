"""The live panel narrates what each agent is doing."""

import json
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from activity import command, note, output, reset, snapshot
from api import handle
from tools import execute_tool, run_command

ROOT = Path(__file__).resolve().parents[1]
INSTALLERS = (
    ("macOS", "brew install --cask microsoft-powerpoint"),
    ("Windows", "winget install --name Microsoft PowerPoint"),
    ("Windows", "choco install microsoft-powerpoint"),
    ("Windows", "scoop install microsoft-powerpoint"),
    ("Linux", "pkexec apt-get install -y microsoft-powerpoint"),
    ("Linux", "pkexec dnf install -y microsoft-powerpoint"),
    ("Linux", "pkexec pacman -S microsoft-powerpoint"),
    ("Linux", "flatpak install com.microsoft.Powerpoint"),
    ("Linux", "pkexec snap install microsoft-powerpoint"),
)


def painted(current):
    """The same list the window paints from one snapshot."""
    result = subprocess.run(
        [
            "node",
            "-e",
            "const view=require('./renderer/activity_view.js');"
            "const snap=JSON.parse(require('fs').readFileSync(0,'utf8'));"
            "const shown=view.activityLines(snap);"
            "if(shown[0]!=='> ') process.exit(2);"
            "if(shown.some((line,index)=>index===0?false:/memory pressure|current system|disk|\\bload\\b|network/i.test(line)&&line.startsWith('> '))) process.exit(3);"
            "process.stdout.write(JSON.stringify({shown, pinned:view.pinnedToBottom(0,200,100), bottom:view.pinnedToBottom(180,200,20), unlaid:view.pinnedToBottom(0,40,0)}));",
        ],
        input=json.dumps(current),
        text=True,
        cwd=ROOT,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr or result.stdout or f"paint exited {result.returncode}")
    return json.loads(result.stdout)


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
        self.assertFalse(any("password:" in line.lower() for line in current["terminal"]))
        self.assertGreater(current["generation"], 0)
        shell = painted(current)["shown"]
        self.assertEqual(shell[0], "> ")
        self.assertFalse(any("disk" in line.lower() or "memory" in line.lower() or "network" in line.lower() for line in shell))

    def test_a_password_prompt_is_not_a_line_in_the_panel(self):
        reset("Agent 2 · Applying")
        result = run_command(
            [sys.executable, "-c", "print('Password:')\nprint('[sudo] password for user:')\nprint('still installing')"],
            timeout=5,
        )
        self.assertTrue(result["ok"])
        shown = painted(snapshot())["shown"]
        self.assertEqual(shown[0], "> ")
        self.assertTrue(any("still installing" in line for line in shown))
        output_lines = [line for line in shown if not line.startswith("> ") and not line.startswith("! ")]
        self.assertFalse(any("password:" in line.lower() for line in output_lines))

    def test_the_terminal_opens_on_a_prompt(self):
        reset("Agent 1 · Investigating")
        note("Memory pressure is critical on the current system")
        note("Agent 1 · checking disk, memory, load, and network")
        note("Agent 1 · checking Microsoft PowerPoint")
        shown = painted(snapshot())["shown"]
        self.assertEqual(shown[0], "> ")
        self.assertEqual(shown[1], "> Agent 1 checking Microsoft PowerPoint")
        self.assertFalse(any("memory" in line.lower() or "disk" in line.lower() or "network" in line.lower() for line in shown))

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

    def test_every_system_installer_is_painted_while_it_is_still_running(self):
        source = (ROOT / "renderer" / "renderer.js").read_text(encoding="utf-8")
        page = (ROOT / "renderer" / "index.html").read_text(encoding="utf-8")
        self.assertIn("activityLines(state.activity)", source)
        self.assertIn("terminal: snap.terminal || []", source)
        self.assertIn('dataset.pinned !== "false"', source)
        self.assertIn("node.dataset.text === rows[index]", source)
        self.assertNotIn("Agent 3 · Retesting", source)
        self.assertLess(page.index("activity_view.js"), page.index("renderer.js"))
        reset("Agent 2 · Applying")
        note("Agent 2 · waiting while the installer runs", "Agent 2 · Applying")
        previous = snapshot()["generation"]
        systems = set()
        for system, cmdline in INSTALLERS:
            systems.add(system)
            command(cmdline)
            output(f"waiting for approval on {system}")
            current = snapshot()
            self.assertGreater(current["generation"], previous)
            previous = current["generation"]
            payload = painted(current)
            shown = payload["shown"]
            self.assertEqual(shown[0], "> ")
            self.assertIn(f"> {cmdline}", shown)
            self.assertIn(f"waiting for approval on {system}", shown)
            self.assertFalse(any(line.startswith("$ ") for line in shown))
            self.assertNotEqual(shown, [current["phase"]])
            self.assertFalse(payload["pinned"])
            self.assertTrue(payload["bottom"])
            self.assertTrue(payload["unlaid"])
        self.assertEqual(systems, {"macOS", "Windows", "Linux"})
        transcript = "\n".join(snapshot()["terminal"])
        for tool in ("brew", "winget", "choco", "scoop", "apt-get", "dnf", "pacman", "flatpak", "snap"):
            self.assertIn(tool, transcript)

        reset("Agent 2 · Applying")
        seen = {}

        def watch():
            while "done" not in seen:
                current = snapshot()
                text = current.get("terminal") or []
                if any("approval-wait" in line for line in text) and any("is still running" in line for line in text):
                    seen["live"] = current
                    return
                time.sleep(0.02)

        watcher = threading.Thread(target=watch)
        watcher.start()
        with patch("tools.PULSE_SECONDS", 0.05):
            result = run_command(
                [sys.executable, "-c", "import time; print('approval-wait', flush=True); time.sleep(0.35)"],
                timeout=5,
            )
        seen["done"] = True
        watcher.join(timeout=2)
        self.assertTrue(result["ok"])
        self.assertIn("live", seen)
        live = painted(seen["live"])["shown"]
        self.assertEqual(live[0], "> ")
        self.assertTrue(any(line.startswith("> ") and line != "> " for line in live))
        self.assertTrue(any("approval-wait" in line and not line.startswith("> ") for line in live))
        self.assertTrue(any("is still running" in line and not line.startswith("> ") for line in live))
        self.assertFalse(any("memory pressure" in line.lower() or "current system" in line.lower() for line in live))
        self.assertNotEqual(live, [seen["live"]["phase"]])


if __name__ == "__main__":
    unittest.main()

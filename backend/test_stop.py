"""Stop, Terminate, and Cancel are one action on macOS, Windows, and Linux."""

import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import runs
from activity import snapshot as activity_snapshot
from ai_client import AIClient, AIConfig
from api import handle
from orchestrator import CLEAN_STOP, act, open_report, stop_case
from store import connect, list_history, list_jobs, prepare
from test_orchestrator import scripted_agent1, scripted_agent2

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
SLEEPER = (
    "import os, subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "open(os.environ['STOP_CHILD_PID'], 'w', encoding='utf-8').write(str(child.pid))\n"
    "time.sleep(60)\n"
)


def proposal(case):
    del case
    return {
        "classification": "software",
        "summary": "I can install Microsoft PowerPoint.",
        "evidence": [],
        "action": "Install Microsoft PowerPoint",
        "actionDetail": "This will install Microsoft PowerPoint from Homebrew.",
        "advice": "",
        "programName": "Microsoft PowerPoint",
        "programVersion": "16.115",
        "programSource": "Homebrew",
    }


def alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def wait_dead(pid, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return not alive(pid)


class StopTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.database = Path(self.folder.name) / "stop.db"
        prepare(self.database)
        self.connection = connect(self.database)

    def tearDown(self):
        self.connection.close()
        self.folder.cleanup()

    def test_stop_kills_every_system_installer_and_does_not_start_agent3(self):
        """One stop ends brew, winget, choco, scoop, apt, dnf, pacman, flatpak, and snap."""
        first = None
        for system, command in INSTALLERS:
            with self.subTest(system=system, command=command):
                stopped = self.stop_installer(command)
                if first is None:
                    first = stopped
        self.assertIsNotNone(first)
        before = list_history(self.connection, first["case"]["id"])
        updated = first["case"]["updatedAt"]
        outcome = first["case"]["outcome"]
        again = stop_case(self.connection, first["case"]["id"])
        self.assertEqual(again["case"]["outcome"], outcome)
        self.assertEqual(again["case"]["updatedAt"], updated)
        self.assertEqual(again["case"]["status"], first["case"]["status"])
        self.assertEqual(again["case"]["step"], first["case"]["step"])
        self.assertEqual(list_history(self.connection, first["case"]["id"]), before)
        status, payload = handle(
            self.connection,
            "POST",
            ["orchestrator", "cases", str(first["case"]["id"]), "stop"],
            {},
            {},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["case"]["outcome"], outcome)
        self.assertEqual(list_history(self.connection, first["case"]["id"]), before)
        other = open_report(self.connection, "A different report")
        self.assertNotEqual(other["case"]["id"], first["case"]["id"])
        self.assertEqual(other["case"]["step"], "review")
        self.assertNotEqual(other["case"]["status"], "failing")
        self.windows_tree_uses_the_same_stop()

    def stop_installer(self, command):
        child_path = Path(self.folder.name) / f"child-{abs(hash(command))}.pid"
        seen = threading.Event()
        errors = []

        def agent(case):
            del case
            from activity import command as show
            from tools import run_command

            os.environ["STOP_CHILD_PID"] = str(child_path)
            show(command)
            seen.set()
            run_command([sys.executable, "-c", SLEEPER], timeout=20)
            return {"executed": True, "result": "already installed", "recorded": True}

        with patch("orchestrator.agent1", proposal), patch("orchestrator.agent2", agent), patch(
            "orchestrator.get_ai_client", return_value=None
        ):
            opened = open_report(self.connection, "Install Microsoft PowerPoint")
            case_id = opened["case"]["id"]
            act(self.connection, case_id, {"event": "accept"})
            def run():
                worker = connect(self.database)
                try:
                    act(worker, case_id, {"event": "approve"})
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
                finally:
                    worker.close()

            thread = threading.Thread(target=run)
            thread.start()
            self.assertTrue(seen.wait(5), command)
            deadline = time.monotonic() + 5
            while not child_path.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(child_path.is_file(), command)
            child = int(child_path.read_text(encoding="utf-8").strip())
            try:
                panel = activity_snapshot()
                self.assertIn(command, "\n".join(panel["terminal"]))
                self.assertEqual(panel["caseId"], case_id)
                stopped = stop_case(self.connection, case_id)
                thread.join(10)
                self.assertFalse(thread.is_alive(), command)
                self.assertEqual(errors, [])
                self.assertTrue(wait_dead(child), command)
                self.assertNotEqual(child, os.getpid())
            finally:
                if alive(child):
                    try:
                        os.kill(child, signal.SIGKILL)
                    except OSError:
                        pass
        case = stopped["case"]
        self.assertEqual(case["outcome"], CLEAN_STOP)
        self.assertNotIn("already installed", case["outcome"].lower())
        self.assertFalse(case["actionExecuted"])
        self.assertNotEqual(case["approval"], "declined")
        self.assertEqual(case["status"], "investigating")
        self.assertEqual(case["step"], "review")
        jobs = list_jobs(self.connection, case["id"])
        self.assertFalse(any(job["payload"].get("task") == "test" for job in jobs))
        self.assertFalse(any((job["payload"].get("result") or {}).get("executed") for job in jobs))
        stopped_lines = [item for item in list_history(self.connection, case["id"]) if item["event"] == "Task stopped"]
        self.assertEqual(len(stopped_lines), 1)
        self.assertEqual(stopped_lines[0]["detail"], "agent2 resolve")
        panel = activity_snapshot()
        self.assertIn("Stopping", panel["lines"])
        self.assertIn(CLEAN_STOP, panel["lines"])
        self.assertEqual(panel["phase"], "Stopped")
        return stopped

    def windows_tree_uses_the_same_stop(self):
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
        )
        try:
            with patch("runs.os.name", "nt"), patch("runs.subprocess.run") as taskkill:
                def kill(argv, **kwargs):
                    del kwargs
                    self.assertEqual(argv[0], "taskkill")
                    self.assertIn("/T", argv)
                    self.assertIn("/F", argv)
                    self.assertIn(str(process.pid), argv)
                    os.killpg(process.pid, signal.SIGKILL)

                taskkill.side_effect = kill
                runs.stop_process(process)
            self.assertIsNotNone(process.poll())
            self.assertGreaterEqual(taskkill.call_count, 1)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)

    def test_stop_during_the_model_call_does_not_approve_findings(self):
        started = threading.Event()

        class Blocking:
            def chat(self, messages, tools=None, temperature=0.2, max_tokens=900, timeout=180):
                del messages, tools, temperature, max_tokens, timeout
                started.set()
                run = runs.current()
                if run is None or not run.cancel.wait(5):
                    raise AssertionError("Stop did not reach the model call")
                raise runs.TaskStopped()

        client = Blocking()

        def agent(case):
            from agent1 import investigate

            return investigate(case, client=client)

        clear = {"ok": True, "issues": [], "summary": "clear"}
        errors = []
        with patch("orchestrator.agent1", agent), patch("orchestrator.get_ai_client", return_value=None), patch(
            "agent1.check_machine", return_value=clear
        ), patch("agent1.check_software", return_value=clear), patch("agent1.check_kernel", return_value=clear):
            def run():
                worker = connect(self.database)
                try:
                    open_report(worker, "The application crashed")
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
                finally:
                    worker.close()

            thread = threading.Thread(target=run)
            thread.start()
            self.assertTrue(started.wait(5))
            case_id = activity_snapshot()["caseId"]
            stopped = stop_case(self.connection, case_id)
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        case = stopped["case"]
        self.assertEqual(case["outcome"], CLEAN_STOP)
        self.assertEqual(case["status"], "stopped")
        self.assertEqual(case["step"], "closed")
        self.assertNotEqual(case["approval"], "approved")
        self.assertEqual(case["action"], "")
        self.assertEqual(case["classification"], "")
        jobs = list_jobs(self.connection, case["id"])
        self.assertFalse(any(job["payload"].get("task") == "test" for job in jobs))
        detail = [item["detail"] for item in list_history(self.connection, case["id"]) if item["event"] == "Task stopped"]
        self.assertEqual(detail, ["agent1 investigate"])

    def test_a_change_that_already_landed_is_described_and_not_continued(self):
        def agent(case):
            del case
            from runs import note_change
            from tools import run_command

            note_change("The installer had copied Spotify onto the computer.")
            run_command([sys.executable, "-c", "import time; time.sleep(30)"], timeout=20)
            return {"executed": True, "result": "already installed"}

        with patch("orchestrator.agent1", proposal), patch("orchestrator.agent2", agent), patch(
            "orchestrator.get_ai_client", return_value=None
        ):
            opened = open_report(self.connection, "Install Microsoft PowerPoint")
            case_id = opened["case"]["id"]
            act(self.connection, case_id, {"event": "accept"})

            def run():
                worker = connect(self.database)
                try:
                    act(worker, case_id, {"event": "approve"})
                finally:
                    worker.close()

            thread = threading.Thread(target=run)
            thread.start()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                panel = activity_snapshot()
                if any("python" in line for line in panel.get("terminal") or []):
                    break
                time.sleep(0.05)
            stopped = stop_case(self.connection, case_id)
            thread.join(10)
        case = stopped["case"]
        self.assertIn("The installer had copied Spotify onto the computer.", case["outcome"])
        self.assertIn("was stopped", case["outcome"])
        self.assertNotIn("already installed", case["outcome"].lower())
        self.assertFalse(case["actionExecuted"])
        self.assertEqual(case["status"], "investigating")
        self.assertNotEqual(case["step"], "closed")
        jobs = list_jobs(self.connection, case["id"])
        self.assertFalse(any(job["payload"].get("task") == "test" for job in jobs))

    def test_stop_does_not_decline_an_approval_that_has_not_started(self):
        with patch("orchestrator.agent1", scripted_agent1), patch("orchestrator.agent2", scripted_agent2), patch(
            "orchestrator.get_ai_client", return_value=None
        ):
            opened = open_report(self.connection, "route software")
            accepted = act(self.connection, opened["case"]["id"], {"event": "accept"})
            self.assertEqual(accepted["case"]["step"], "approval")
            stopped = stop_case(self.connection, opened["case"]["id"])
        self.assertEqual(stopped["case"]["step"], "approval")
        self.assertNotEqual(stopped["case"]["approval"], "declined")
        self.assertNotIn("Task stopped", [item["event"] for item in list_history(self.connection, opened["case"]["id"])])

    def test_stop_leaves_another_cases_process_running(self):
        release = threading.Event()
        ready = {1: threading.Event(), 2: threading.Event()}
        processes = {}

        def work(case_id):
            runs.begin(case_id, "agent2", "resolve")
            process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                start_new_session=True,
            )
            processes[case_id] = process
            runs.attach(process)
            ready[case_id].set()
            release.wait(5)
            runs.detach(process)
            runs.end(case_id)

        threads = [threading.Thread(target=work, args=(case_id,)) for case_id in (1, 2)]
        for thread in threads:
            thread.start()
        self.assertTrue(ready[1].wait(5))
        self.assertTrue(ready[2].wait(5))
        try:
            runs.request_stop(1)
            self.assertIsNotNone(processes[1].poll())
            self.assertIsNone(processes[2].poll())
            self.assertNotEqual(processes[1].pid, os.getpid())
        finally:
            release.set()
            for process in processes.values():
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except OSError:
                        pass
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
            for thread in threads:
                thread.join(5)

    def test_the_model_call_returns_without_waiting_out_its_timeout(self):
        started = threading.Event()
        run = runs.begin(7, "agent1", "investigate")

        def hang(url, headers=None, json=None, timeout=None):
            del url, headers, json, timeout
            started.set()
            run.cancel.wait(5)
            return SimpleNamespace(status_code=200, text="", json=lambda: {})

        client = AIClient(AIConfig(api_key="k", base_url="http://127.0.0.1:9/v1", model="test"))
        client._requests = SimpleNamespace(post=hang)

        def stop():
            self.assertTrue(started.wait(2))
            run.cancel.set()

        threading.Thread(target=stop, daemon=True).start()
        try:
            with self.assertRaises(runs.TaskStopped):
                client.chat([{"role": "user", "content": "hi"}], timeout=180)
        finally:
            runs.end(7)

    def test_the_window_has_one_stop_control(self):
        source = (ROOT / "renderer" / "renderer.js").read_text(encoding="utf-8")
        page = (ROOT / "renderer" / "index.html").read_text(encoding="utf-8")
        self.assertIn('button.textContent = working ? "Cancel" : "Send"', source)
        self.assertIn('button.title = working ? "Cancel" : "Send"', source)
        self.assertIn('button.setAttribute("aria-label", working ? "Terminate" : "Send")', source)
        self.assertEqual(source.count("/stop"), 1)
        self.assertIn("finishWork", source)
        self.assertIn("caseWatch = false", source)
        self.assertEqual(page.count('data-stop="true"'), 1)
        self.assertIn(">Send</button>", page)
        self.assertNotIn(">Stop</button>", page)
        self.assertIn('caseId: snap.caseId || state.activity.caseId || null', source)


if __name__ == "__main__":
    unittest.main()

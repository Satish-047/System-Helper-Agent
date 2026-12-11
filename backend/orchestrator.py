"""Workflow coordinator for one System Helper case.

Agent 1 investigates. Agent 2 applies one approved repair and is the only
agent that may change this case's kernel configuration file. Agent 3 retests.
When the model is not available, Agent 2 records a software action without
changing the computer, and Agent 3 keeps the reported pass or fail result.
Kernel backup, restore, and backup removal still run, because those steps
do not need the model.

Each finished job posts a message for the next agent. The message is stored
with the job and copied into history.
"""

from __future__ import annotations

import copy
from contextlib import contextmanager
from dataclasses import dataclass

from activity import bind_case, note, reset
from ai_client import AIClient
from agent_bus import deliver, list_messages, read_for
from runs import TaskStopped, begin, cancelled, current as current_run, end, request_stop
from store import (
    DATA_DIR,
    add_history,
    complete_job,
    create_case,
    create_job,
    get_case,
    case_context,
    list_history,
    list_jobs,
    update_case,
)

MAX_RETURNS = 2

# ---------------------------------------------------------------------------
# AI client (lazy singleton)
# ---------------------------------------------------------------------------

_ai_client: AIClient | None = None
_ai_provider = ""


def get_ai_client() -> AIClient | None:
    """Return a configured AI client, or None if AI is not set up.

    A switch between DeepSeek, Qwen, and live Gemini builds a new client.
    """
    global _ai_client, _ai_provider
    from ai_client import active_provider

    provider = active_provider()
    if _ai_client is not None and _ai_provider == provider:
        return _ai_client
    _ai_provider = provider
    try:
        candidate = AIClient()
        _ai_client = candidate if candidate.is_configured() else None
    except Exception:
        _ai_client = None
    return _ai_client


def use_ai() -> bool:
    return get_ai_client() is not None


# ---------------------------------------------------------------------------
# Transition dataclass
# ---------------------------------------------------------------------------

@dataclass
class Transition:
    case: dict
    job: dict | None
    events: list[dict]


# ---------------------------------------------------------------------------
# Case templates
# ---------------------------------------------------------------------------

def blank_case(report: str) -> dict:
    return {
        "report": report.strip(),
        "status": "investigating",
        "step": "investigating",
        "classification": "",
        "evidence": [],
        "summary": "",
        "action": "",
        "actionDetail": "",
        "approval": "",
        "advice": "",
        "correction": "",
        "outcome": "",
        "returnCount": 0,
        "kernel": False,
        "actionExecuted": True,
        "pendingTask": "",
        "programName": "",
        "programVersion": "",
        "programSource": "",
        "programNames": [],
    }



# ---------------------------------------------------------------------------
# Agent dispatch
# ---------------------------------------------------------------------------

def agent1(case: dict) -> dict:
    """Agent 1 talks to the user, checks this computer, and asks the model to identify the error."""
    from agent1 import investigate

    return investigate(case)


def agent2(case: dict) -> dict:
    """Apply the approved repair. The model is optional; kernel file tasks still run."""
    from agent2 import resolve

    return resolve(case, client=get_ai_client())


def agent3(case: dict, *, passed: bool = True, suitable: bool = True) -> dict:
    """Retest the original report. Agent 3 does not write files."""
    from agent3 import verify

    return verify(case, passed=passed, suitable=suitable, client=get_ai_client())


# ---------------------------------------------------------------------------
# Session and workflow (unchanged logic, uses updated agents)
# ---------------------------------------------------------------------------

class Session:
    """Save each transition on a case, history row, and job row."""

    def __init__(self, connection):
        self.connection = connection
        self.case_id = None
        self.case = None
        self.job_id = None
        self.job = None

    @classmethod
    def resume(cls, connection, case_id: int) -> "Session":
        saved = get_case(connection, case_id)
        if saved is None:
            raise ValueError("case not found")
        session = cls(connection)
        session.case_id = case_id
        session.case = {
            "id": saved["id"],
            "report": saved["report"],
            "status": saved["status"],
            "step": saved["step"],
            "classification": saved["classification"],
            "evidence": list(saved["evidence"]),
            "summary": saved["summary"],
            "action": saved["action"],
            "actionDetail": saved["actionDetail"],
            "approval": saved["approval"],
            "advice": saved["advice"],
            "correction": saved["correction"],
            "outcome": saved["outcome"],
            "returnCount": saved["returnCount"],
            "kernel": bool(saved.get("kernel")),
            "actionExecuted": bool(saved.get("actionExecuted", True)),
            "plan": saved.get("plan", ""),
            "fallbackPlan": saved.get("fallbackPlan", ""),
            "programName": saved.get("programName", ""),
            "programVersion": saved.get("programVersion", ""),
            "programSource": saved.get("programSource", ""),
            "programNames": list(saved.get("programNames") or []),
            "pendingTask": "",
            "repairRoot": str(DATA_DIR),
        }
        queued = [job for job in list_jobs(connection, case_id) if job["status"] == "queued"]
        if queued:
            current = queued[-1]
            session.job_id = current["id"]
            session.job = {
                "agent": current["payload"]["agent"],
                "task": current["payload"]["task"],
            }
            session.case["pendingTask"] = session.job["task"]
        return session

    def open(self, report: str) -> Transition:
        transition = open_case(report)
        saved = create_case(self.connection, case_payload(transition.case))
        self.case_id = saved["id"]
        self.case = transition.case
        self.case["id"] = self.case_id
        self.case.setdefault("repairRoot", str(DATA_DIR))
        self._write_events(transition)
        self._queue(transition.job)
        return transition

    def apply_user(self, name: str, payload: dict | None = None) -> Transition:
        self._require_case()
        transition = apply(self.case, name, payload)
        self._commit(transition)
        return transition

    def run_job(self, *, passed: bool = True, suitable: bool = True) -> Transition:
        self._require_case()
        if self.job is None or self.job_id is None:
            raise ValueError("No agent job is waiting")
        self.case["inbox"] = read_for(self.connection, self.case_id, self.job["agent"])
        context = case_context(self.connection, self.case_id, self.case.get("report", ""))
        self.case["history"] = context["history"]
        self.case["related"] = context["related"]
        self.case.setdefault("repairRoot", str(DATA_DIR))
        run = current_run()
        if run is not None:
            run.agent = self.job["agent"]
            run.task = self.job["task"]
        if cancelled():
            raise TaskStopped()
        result = agent_result_for(self.case, self.job, passed=passed, suitable=suitable)
        if cancelled():
            raise TaskStopped()
        deliver(self.connection, self.case_id, self.job_id, self.job, result)
        complete_job(self.connection, self.job_id, result)
        transition = apply(self.case, "agent_result", result)
        self._commit(transition)
        return transition

    def _require_case(self) -> None:
        if self.case is None or self.case_id is None:
            raise ValueError("Open a case first")

    def _commit(self, transition: Transition) -> None:
        self.case = transition.case
        self.case["id"] = self.case_id
        update_case(self.connection, self.case_id, case_payload(self.case))
        self._write_events(transition)
        self.job = None
        self.job_id = None
        self._queue(transition.job)

    def _write_events(self, transition: Transition) -> None:
        for item in transition.events:
            add_history(self.connection, self.case_id, item["event"], item.get("detail", ""))

    def _queue(self, job: dict | None) -> None:
        if job is None:
            return
        saved = create_job(self.connection, self.case_id, {**job, "caseId": self.case_id})
        self.job = job
        self.job_id = saved["id"]


# ---------------------------------------------------------------------------
# Workflow transitions
# ---------------------------------------------------------------------------

def open_case(report: str) -> Transition:
    text = report.strip()
    if text == "":
        raise ValueError("A report is required")
    case = blank_case(text)
    job = make_job("agent1", "investigate")
    case["pendingTask"] = job["task"]
    return Transition(
        case,
        job,
        [event("Case opened", text), event("Job queued", job_label(job))],
    )


def apply(case: dict, name: str, payload: dict | None = None) -> Transition:
    current = copy.deepcopy(case)
    detail = payload or {}
    if name == "agent_result":
        return apply_result(current, detail)
    if name == "correction":
        return apply_correction(current, detail)
    if name == "accept":
        return apply_accept(current)
    if name == "approve":
        return apply_approve(current)
    if name == "decline":
        return apply_decline(current)
    if name == "hardware_done":
        return apply_hardware_done(current)
    raise ValueError("event is not recognised")


def run_pending(case: dict, job: dict | None, *, passed: bool = True, suitable: bool = True) -> Transition:
    if job is None:
        raise ValueError("No agent job is waiting")
    result = agent_result_for(case, job, passed=passed, suitable=suitable)
    return apply(case, "agent_result", result)


def agent_result_for(case: dict, job: dict, *, passed: bool = True, suitable: bool = True) -> dict:
    task = job.get("task")
    if task == "investigate":
        return agent1(case)
    if task in {"resolve", "restore", "remove_backup"}:
        return agent2(case)
    if task == "test":
        return agent3(case, passed=passed, suitable=suitable)
    raise ValueError("job task is not recognised")


def apply_result(case: dict, result: dict) -> Transition:
    task = case.get("pendingTask")
    if task == "investigate":
        return finish_investigation(case, result)
    if task == "resolve":
        return finish_resolve(case, result)
    if task == "restore":
        return finish_restore(case)
    if task == "remove_backup":
        return close_fixed(case, "The backup of the previous configuration was removed.")
    if task == "test":
        return finish_test(case, result)
    raise ValueError("No agent job is waiting")


def finish_investigation(case: dict, result: dict) -> Transition:
    case["classification"] = result.get("classification", "")
    case["summary"] = result.get("summary", "")
    case["evidence"] = list(result.get("evidence") or [])
    case["action"] = result.get("action", "")
    case["actionDetail"] = result.get("actionDetail", "")
    case["advice"] = result.get("advice", "")
    case["programName"] = str(result.get("programName") or "")
    case["programVersion"] = str(result.get("programVersion") or "")
    case["programSource"] = str(result.get("programSource") or "")
    raw_names = result.get("programNames")
    case["programNames"] = [
        str(item).strip() for item in raw_names if str(item).strip()
    ] if isinstance(raw_names, list) else []
    case["pendingTask"] = ""
    case["step"] = "review"
    case["status"] = "investigating"
    return Transition(case, None, [event("Findings ready", case["summary"])])


def finish_resolve(case: dict, result: dict) -> Transition:
    case["kernel"] = bool(result.get("kernel"))
    case["actionExecuted"] = bool(result.get("executed"))
    case["plan"] = str(result.get("plan") or "")
    case["fallbackPlan"] = str(result.get("fallbackPlan") or "")
    test = result.get("selfTest")
    case["selfTest"] = test if isinstance(test, dict) else {}
    case["pendingTask"] = ""
    # Store tool results in evidence for history
    tool_results = result.get("tool_results", [])
    if tool_results:
        case.setdefault("_tool_results", []).extend(tool_results)
    # Advice is a hardware step only on a mixed or hardware case. Manual notes
    # left beside a software install must not block the retest.
    if "the install was not approved" in str(result.get("result") or "").lower():
        case["actionExecuted"] = False
        case["pendingTask"] = ""
        case["step"] = "approval"
        case["status"] = "investigating"
        case["outcome"] = str(result.get("result") or "")
        return Transition(case, None, [event("Action recorded", case["outcome"])])
    if str(case.get("advice") or "").strip() and case.get("classification") in {"mixed", "hardware"}:
        case["step"] = "waiting"
        case["status"] = "waiting"
        case["outcome"] = "The software action was recorded. The hardware step is still waiting on you."
        return Transition(case, None, [event("Action recorded", result.get("result", "")), event("Hardware step waiting", case["outcome"])])
    job = make_job("agent3", "test")
    case["pendingTask"] = job["task"]
    case["step"] = "testing"
    case["status"] = "investigating"
    return Transition(
        case,
        job,
        [event("Action recorded", result.get("result", "")), event("Job queued", job_label(job))],
    )


def finish_restore(case: dict) -> Transition:
    job = make_job("agent3", "test")
    case["pendingTask"] = job["task"]
    case["step"] = "testing"
    case["status"] = "investigating"
    return Transition(
        case,
        job,
        [event("Backup restored", "The previous configuration was recorded as restored."), event("Job queued", job_label(job))],
    )


def finish_test(case: dict, result: dict) -> Transition:
    passed = bool(result.get("passed"))
    unsuitable = bool(case.get("kernel")) and result.get("suitable") is False
    if passed and not unsuitable:
        from actions import action_kind

        install_landed = action_kind(str(case.get("action") or "")) == "install"
        if case.get("action") and case.get("actionExecuted") is False and not install_landed:
            return close_failing(case, "Still failing. The approved action did not run, so the problem was not repaired.")
        if case.get("kernel"):
            job = make_job("agent2", "remove_backup")
            case["pendingTask"] = job["task"]
            case["step"] = "resolving"
            case["status"] = "investigating"
            return Transition(case, job, [event("Test passed", result.get("evidence", "")), event("Job queued", job_label(job))])
        action = str(case.get("action") or "").strip() or "The approved action"
        return close_fixed(case, f"Fixed. {action} was applied and the original symptom passed the test.")
    if case.get("approval") != "approved":
        return close_failing(case, "Still failing. The test failed and there is no approved action to try again.")
    if case.get("returnCount", 0) >= MAX_RETURNS:
        return close_failing(case, "Still failing. The test failed after the two permitted returns.")
    case["returnCount"] = case.get("returnCount", 0) + 1
    task = "restore" if unsuitable else "resolve"
    job = make_job("agent2", task)
    case["pendingTask"] = job["task"]
    case["step"] = "resolving"
    case["status"] = "investigating"
    detail = "The new configuration is unsuitable." if unsuitable else "The test failed."
    return Transition(
        case,
        job,
        [event("Test failed", detail), event("Job queued", job_label(job))],
    )


def apply_correction(case: dict, detail: dict) -> Transition:
    require_step(case, "review")
    text = str(detail.get("text") or "").strip()
    if text == "":
        raise ValueError("A correction is required")
    case["correction"] = text
    job = make_job("agent1", "investigate")
    case["pendingTask"] = job["task"]
    case["step"] = "investigating"
    case["status"] = "investigating"
    return Transition(
        case,
        job,
        [event("Correction recorded", text), event("Job queued", job_label(job))],
    )


def apply_accept(case: dict) -> Transition:
    require_step(case, "review")
    kind = case.get("classification")
    if kind == "unknown":
        case["outcome"] = "More evidence is needed before a fix can be chosen."
        return Transition(case, None, [event("More evidence needed", case["outcome"])])
    if kind == "hardware":
        case["step"] = "waiting"
        case["status"] = "waiting"
        case["outcome"] = "Waiting on you to complete the hardware step."
        return Transition(case, None, [event("Hardware step waiting", case["outcome"])])
    if kind in {"software", "mixed"}:
        if not str(case.get("action") or "").strip():
            if case.get("advice"):
                case["step"] = "waiting"
                case["status"] = "waiting"
                case["outcome"] = "Waiting on you to complete the manual step."
                return Transition(case, None, [event("Hardware step waiting", case["outcome"])])
            case["step"] = "review"
            case["status"] = "investigating"
            case["outcome"] = "No action was proposed, so there is nothing to approve. Add a correction."
            return Transition(case, None, [event("Approval blocked", case["outcome"])])
        case["step"] = "approval"
        case["status"] = "investigating"
        return Transition(case, None, [event("Approval needed", case.get("action", ""))])
    raise ValueError("classification is not recognised")


def apply_approve(case: dict) -> Transition:
    require_step(case, "approval")
    case["approval"] = "approved"
    job = make_job("agent2", "resolve")
    case["pendingTask"] = job["task"]
    case["step"] = "resolving"
    case["status"] = "investigating"
    return Transition(
        case,
        job,
        [event("Approval recorded", "approved"), event("Job queued", job_label(job))],
    )


def apply_decline(case: dict) -> Transition:
    require_step(case, "approval")
    case["approval"] = "declined"
    if str(case.get("advice") or "").strip() and case.get("classification") in {"mixed", "hardware"}:
        case["step"] = "waiting"
        case["status"] = "waiting"
        case["outcome"] = "You declined the software action. The hardware step is still waiting on you."
        return Transition(case, None, [event("Approval recorded", "declined"), event("Hardware step waiting", case["outcome"])])
    case["step"] = "closed"
    case["status"] = "stopped"
    case["pendingTask"] = ""
    case["outcome"] = "Stopped. You declined the action, so nothing was changed."
    return Transition(case, None, [event("Approval recorded", "declined"), event("Outcome recorded", case["outcome"])])


def apply_hardware_done(case: dict) -> Transition:
    require_step(case, "waiting")
    job = make_job("agent3", "test")
    case["pendingTask"] = job["task"]
    case["step"] = "testing"
    case["status"] = "investigating"
    return Transition(
        case,
        job,
        [event("Hardware step reported", "You reported that the hardware step is done."), event("Job queued", job_label(job))],
    )


def close_fixed(case: dict, outcome: str) -> Transition:
    case["step"] = "closed"
    case["status"] = "fixed"
    case["pendingTask"] = ""
    case["outcome"] = outcome
    return Transition(case, None, [event("Outcome recorded", outcome)])


def close_failing(case: dict, outcome: str) -> Transition:
    case["step"] = "closed"
    case["status"] = "failing"
    case["pendingTask"] = ""
    case["outcome"] = outcome
    return Transition(case, None, [event("Outcome recorded", outcome)])


def require_step(case: dict, step: str) -> None:
    if case.get("step") != step:
        raise ValueError(f"This action is only available during {step}")


def make_job(agent: str, task: str) -> dict:
    return {"agent": agent, "task": task}


def _begin_activity(name: str | None) -> None:
    phrases = {
        "approve": ("Agent 2 · Applying", "Agent 2 · applying the approved repair"),
        "test": ("Agent 3 · Retesting", "Agent 3 · retesting the original problem"),
        "accept": ("Reviewing", "Reviewing the accepted findings"),
        "correction": ("Agent 1 · Investigating", "Agent 1 · reading your correction"),
        "decline": ("Reviewing", "Stopping the repair"),
        "hardware_done": ("Agent 3 · Retesting", "Agent 3 · retesting after the hardware step"),
    }
    phase, text = phrases.get(name or "", ("Working", "Working on the case"))
    reset(phase)
    note(text, phase)


def job_label(job: dict) -> str:
    return f"{job['agent']} {job['task']}"


def event(name: str, detail: str = "") -> dict:
    return {"event": name, "detail": detail}


def settle(session: Session, stop_before: set[str] | None = None) -> None:
    blocked = stop_before or set()
    while session.job is not None and session.job["task"] not in blocked:
        session.run_job()


def open_report(connection, report: str) -> dict:
    reset("Agent 1 · Investigating")
    note("Agent 1 · opening the case and reading the report", "Agent 1 · Investigating")
    session = Session(connection)
    session.open(report)
    with _running(session):
        session.run_job()
    return snapshot(session)


def act(connection, case_id: int, body: dict) -> dict:
    session = Session.resume(connection, case_id)
    name = body.get("event")
    _begin_activity(name)
    with _running(session):
        if name == "test":
            passed = body.get("passed", True)
            if not isinstance(passed, bool):
                raise ValueError("passed must be true or false")
            session.run_job(passed=passed)
            settle(session, {"test"})
        elif name == "correction":
            session.apply_user("correction", {"text": body.get("text") or ""})
            if session.job is not None and session.job["task"] == "investigate":
                session.run_job()
        elif name in {"accept", "approve", "decline", "hardware_done"}:
            session.apply_user(name)
            settle(session, {"test"})
        else:
            raise ValueError("event is not recognised")
    return snapshot(session)


CLEAN_STOP = "Stopped. You stopped this task, so nothing further was changed."


def stop_case(connection, case_id: int) -> dict:
    """Stop the work on this case. A second call leaves the case as the first one did."""
    if get_case(connection, case_id) is None:
        raise ValueError("case not found")
    run = request_stop(case_id)
    if run is not None:
        run.done.wait(timeout=30)
    return snapshot(Session.resume(connection, case_id))


@contextmanager
def _running(session: Session):
    job = session.job or {}
    run = begin(session.case_id, str(job.get("agent") or ""), str(job.get("task") or ""))
    bind_case(session.case_id)
    try:
        yield run
        if run.cancel.is_set():
            _finalize_stop(session, run)
    except TaskStopped:
        _finalize_stop(session, run)
    finally:
        bind_case(None)
        end(session.case_id)
        run.done.set()


def _finalize_stop(session: Session, run) -> None:
    with run.lock:
        if run.settled:
            return
        run.settled = True
    case = session.case
    if session.job:
        run.agent = run.agent or session.job.get("agent") or ""
        run.task = run.task or session.job.get("task") or ""
    if session.job_id is not None:
        complete_job(session.connection, session.job_id, {"stopped": True, "executed": False})
    session.job = None
    session.job_id = None
    case["pendingTask"] = ""
    if run.task in {"investigate", "resolve", "restore", "remove_backup"}:
        case["actionExecuted"] = False
    case["outcome"] = _stop_outcome(case, run)
    if not _approved_unfinished(case, run):
        case["status"] = "stopped"
        case["step"] = "closed"
    elif case.get("step") in {"investigating", "resolving", "testing"}:
        case["step"] = "review"
    case["id"] = session.case_id
    update_case(session.connection, session.case_id, case_payload(case))
    detail = f"{run.agent} {run.task}".strip()
    if not _task_stopped(session.connection, session.case_id):
        add_history(session.connection, session.case_id, "Task stopped", detail)
    note(case["outcome"], "Stopped")


def _approved_unfinished(case: dict, run) -> bool:
    if case.get("approval") != "approved":
        return False
    if run.task not in {"resolve", "restore", "remove_backup"}:
        return False
    return not run.applied


def _stop_outcome(case: dict, run) -> str:
    finished = " ".join(str(run.changed or "").split())
    if finished:
        return f"Stopped. {finished} {_stopped_work(run)}"
    if run.task == "test" and str(case.get("action") or "").strip() and case.get("actionExecuted"):
        return f"Stopped. {str(case.get('action')).strip()} had finished. The retest was stopped."
    return CLEAN_STOP


def _stopped_work(run) -> str:
    if run.task == "test":
        return "The retest was stopped."
    if run.task == "investigate":
        return "The investigation was stopped."
    if run.task == "restore":
        return "The restore was stopped."
    if run.task == "remove_backup":
        return "Removing the backup was stopped."
    return "The rest of this task was stopped."


def _task_stopped(connection, case_id: int) -> bool:
    return any(item.get("event") == "Task stopped" for item in list_history(connection, case_id))


def snapshot(session: Session) -> dict:
    """Return the case, the waiting job, and the jobs and messages already stored for it."""
    saved = get_case(session.connection, session.case_id)
    job = None
    if session.job is not None:
        job = {"agent": session.job["agent"], "task": session.job["task"]}
    case_id = session.case_id
    return {
        "case": saved,
        "job": job,
        "jobs": list_jobs(session.connection, case_id),
        "messages": list_messages(session.connection, case_id),
    }


def case_payload(case: dict) -> dict:
    return {
        "status": case["status"],
        "title": short_text(case.get("report", ""), 48),
        "description": short_text(case.get("report", ""), 110),
        "report": case.get("report", ""),
        "classification": case.get("classification", ""),
        "evidence": list(case.get("evidence") or []),
        "summary": case.get("summary", ""),
        "action": case.get("action", ""),
        "actionDetail": case.get("actionDetail", ""),
        "approval": case.get("approval", ""),
        "advice": case.get("advice", ""),
        "correction": case.get("correction", ""),
        "outcome": case.get("outcome", ""),
        "step": case.get("step", "investigating"),
        "returnCount": case.get("returnCount", 0),
        "kernel": bool(case.get("kernel")),
        "actionExecuted": bool(case.get("actionExecuted", True)),
        "plan": case.get("plan", ""),
        "fallbackPlan": case.get("fallbackPlan", ""),
        "programName": case.get("programName", ""),
        "programVersion": case.get("programVersion", ""),
        "programSource": case.get("programSource", ""),
        "programNames": list(case.get("programNames") or []),
    }


def short_text(text: str, limit: int) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    clipped = clean[:limit].rsplit(" ", 1)[0]
    return f"{clipped}…"

"""Case mailbox the agents use to talk to each other.

OpenCode does not share an MCP connection in the installed build, so each
finished job posts one JSON-RPC message on the case. The message row stores
the job id, and the same text is written to history. A later agent reads the
messages addressed to it before it starts.
"""

from __future__ import annotations

import json
import sqlite3

from store import add_history, now


def deliver(connection: sqlite3.Connection, case_id: int, job_id: int, job: dict, result: dict) -> dict:
    """Post the finished job to the next agent and record it in history."""
    sender = str(job.get("agent") or "")
    recipient = _recipient(sender, result)
    text = _brief(sender, result)
    body = {
        "jsonrpc": "2.0",
        "method": "notifications/message",
        "params": {
            "from": sender,
            "to": recipient,
            "caseId": case_id,
            "jobId": job_id,
            "task": job.get("task", ""),
            "text": text,
            "handoff": _handoff(sender, result),
        },
    }
    cursor = connection.execute(
        """
        INSERT INTO agent_messages (case_id, job_id, sender, recipient, method, body_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (case_id, job_id, sender, recipient, body["method"], json.dumps(body), now()),
    )
    connection.commit()
    add_history(connection, case_id, "Agent message", f"{sender} to {recipient}: {text}")
    return _message_from_id(connection, cursor.lastrowid)


def read_for(connection: sqlite3.Connection, case_id: int, recipient: str) -> list[dict]:
    """Return messages already sent to one agent on this case."""
    rows = connection.execute(
        """
        SELECT * FROM agent_messages
        WHERE case_id = ? AND recipient = ?
        ORDER BY id ASC
        """,
        (case_id, recipient),
    ).fetchall()
    return [_message_from_row(row) for row in rows]


def list_messages(connection: sqlite3.Connection, case_id: int) -> list[dict]:
    rows = connection.execute(
        "SELECT * FROM agent_messages WHERE case_id = ? ORDER BY id ASC",
        (case_id,),
    ).fetchall()
    return [_message_from_row(row) for row in rows]


def _recipient(sender: str, result: dict) -> str:
    if sender == "agent1":
        return "agent2"
    if sender == "agent2":
        return "agent3"
    if sender == "agent3" and not result.get("passed"):
        return "agent2"
    return "orchestrator"


def handoff_from(messages: list[dict], sender: str) -> dict:
    """The newest full packet one agent left for another."""
    for item in reversed(messages or []):
        if item.get("sender") != sender:
            continue
        params = (item.get("body") or {}).get("params") or {}
        found = params.get("handoff")
        if isinstance(found, dict):
            return found
    return {}


def _handoff(sender: str, result: dict) -> dict:
    """End-to-end packet. The next agent reads this after the user confirms."""
    if sender == "agent1":
        return {
            "summary": str(result.get("summary") or ""),
            "classification": str(result.get("classification") or ""),
            "evidence": [str(item) for item in (result.get("evidence") or [])][:8],
            "action": str(result.get("action") or ""),
            "actionDetail": str(result.get("actionDetail") or ""),
            "advice": str(result.get("advice") or ""),
            "programName": str(result.get("programName") or ""),
            "programVersion": str(result.get("programVersion") or ""),
            "programSource": str(result.get("programSource") or ""),
            "programNames": [
                str(item).strip()
                for item in (result.get("programNames") or [])
                if str(item).strip()
            ][:12],
            "logs": [str(item) for item in (result.get("logs") or [])][:8],
            "awaitingConfirmation": True,
        }
    if sender == "agent2":
        return {
            "summary": str(result.get("result") or ""),
            "plan": str(result.get("plan") or ""),
            "fallbackPlan": str(result.get("fallbackPlan") or ""),
            "area": str(result.get("area") or ""),
            "executed": bool(result.get("executed")),
            "selfTest": result.get("selfTest") if isinstance(result.get("selfTest"), dict) else {},
            "awaitingConfirmation": True,
        }
    evidence = result.get("evidence") or result.get("summary") or ""
    if isinstance(evidence, list):
        evidence = " ".join(str(item) for item in evidence)
    return {
        "summary": str(evidence),
        "passed": bool(result.get("passed")),
        "suitable": result.get("suitable", True),
        "failedCheck": str(result.get("failedCheck") or ""),
        "awaitingConfirmation": False,
    }


def _brief(sender: str, result: dict) -> str:
    if sender == "agent1":
        text = result.get("summary") or result.get("classification") or "Investigation finished."
    elif sender == "agent2":
        plan = str(result.get("plan") or "").strip()
        done = result.get("result") or "The repair step finished."
        text = f"{plan} Result: {done}" if plan else done
    else:
        text = result.get("summary") or result.get("evidence") or "The retest finished."
        if isinstance(text, list):
            text = " ".join(str(item) for item in text)
    return " ".join(str(text).split())[:500]


def _message_from_id(connection: sqlite3.Connection, message_id: int) -> dict:
    row = connection.execute("SELECT * FROM agent_messages WHERE id = ?", (message_id,)).fetchone()
    return _message_from_row(row)


def _message_from_row(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "caseId": row["case_id"],
        "jobId": row["job_id"],
        "sender": row["sender"],
        "recipient": row["recipient"],
        "method": row["method"],
        "body": json.loads(row["body_json"]),
        "createdAt": row["created_at"],
    }

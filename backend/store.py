"""SQLite storage for cases and history."""

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _data_dir() -> Path:
    """Use the project data folder, or the writable home set for a packaged app."""
    override = os.environ.get("SYSTEM_HELPER_HOME", "").strip()
    if override:
        path = Path(override)
        path.mkdir(parents=True, exist_ok=True)
        return path
    return ROOT / "data"


DATA_DIR = _data_dir()
DATABASE = DATA_DIR / "system-helper.db"

STATUSES = {"investigating", "waiting", "fixed", "stopped", "failing"}
STEPS = {"investigating", "review", "approval", "resolving", "waiting", "testing", "closed"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    report TEXT NOT NULL DEFAULT '',
    classification TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '[]',
    summary TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT '',
    action_detail TEXT NOT NULL DEFAULT '',
    approval TEXT NOT NULL DEFAULT '',
    advice TEXT NOT NULL DEFAULT '',
    correction TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT '',
    step TEXT NOT NULL DEFAULT 'investigating',
    return_count INTEGER NOT NULL DEFAULT 0,
    kernel INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS agent_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL,
    job_id INTEGER,
    sender TEXT NOT NULL,
    recipient TEXT NOT NULL,
    method TEXT NOT NULL,
    body_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS agent_messages_case_id ON agent_messages(case_id);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL,
    event TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS history_case_id ON history(case_id);
"""

CASE_COLUMNS = {
    "title": "TEXT NOT NULL DEFAULT ''",
    "description": "TEXT NOT NULL DEFAULT ''",
    "classification": "TEXT NOT NULL DEFAULT ''",
    "evidence_json": "TEXT NOT NULL DEFAULT '[]'",
    "summary": "TEXT NOT NULL DEFAULT ''",
    "action": "TEXT NOT NULL DEFAULT ''",
    "action_detail": "TEXT NOT NULL DEFAULT ''",
    "approval": "TEXT NOT NULL DEFAULT ''",
    "advice": "TEXT NOT NULL DEFAULT ''",
    "correction": "TEXT NOT NULL DEFAULT ''",
    "outcome": "TEXT NOT NULL DEFAULT ''",
    "step": "TEXT NOT NULL DEFAULT 'investigating'",
    "return_count": "INTEGER NOT NULL DEFAULT 0",
    "kernel": "INTEGER NOT NULL DEFAULT 0",
    "action_executed": "INTEGER NOT NULL DEFAULT 1",
    "updated_at": "TEXT NOT NULL DEFAULT ''",
    "plan": "TEXT NOT NULL DEFAULT ''",
    "fallback_plan": "TEXT NOT NULL DEFAULT ''",
    "program_name": "TEXT NOT NULL DEFAULT ''",
    "program_version": "TEXT NOT NULL DEFAULT ''",
    "program_source": "TEXT NOT NULL DEFAULT ''",
    "program_names": "TEXT NOT NULL DEFAULT '[]'",
}

CASE_FIELDS = {
    "status": "status",
    "title": "title",
    "description": "description",
    "report": "report",
    "classification": "classification",
    "summary": "summary",
    "action": "action",
    "actionDetail": "action_detail",
    "approval": "approval",
    "advice": "advice",
    "correction": "correction",
    "outcome": "outcome",
    "step": "step",
    "plan": "plan",
    "fallbackPlan": "fallback_plan",
    "programName": "program_name",
    "programVersion": "program_version",
    "programSource": "program_source",
}


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def connect(database: Path | None = None) -> sqlite3.Connection:
    target = Path(database) if database else DATABASE
    target.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(target)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def column_type(connection: sqlite3.Connection, table: str, column: str) -> str | None:
    for row in connection.execute(f"PRAGMA table_info({table})"):
        if row[1] == column:
            return row[2]
    return None


def use_integer_ids(connection: sqlite3.Connection) -> None:
    if column_type(connection, "cases", "id") == "TEXT":
        connection.executescript(
            """
            CREATE TABLE cases_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                status TEXT NOT NULL,
                report TEXT,
                created_at TEXT NOT NULL
            );
            INSERT INTO cases_new (id, status, report, created_at)
            SELECT CAST(id AS INTEGER), status, report, created_at FROM cases;
            DROP TABLE cases;
            ALTER TABLE cases_new RENAME TO cases;
            """
        )
    if column_type(connection, "jobs", "case_id") == "TEXT":
        connection.executescript(
            """
            CREATE TABLE jobs_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                case_id INTEGER,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            INSERT INTO jobs_new (id, case_id, payload_json, status, created_at)
            SELECT id, CAST(case_id AS INTEGER), payload_json, status, created_at FROM jobs;
            DROP TABLE jobs;
            ALTER TABLE jobs_new RENAME TO jobs;
            """
        )


def ensure_case_columns(connection: sqlite3.Connection) -> None:
    existing = {row[1] for row in connection.execute("PRAGMA table_info(cases)")}
    for name, declaration in CASE_COLUMNS.items():
        if name not in existing:
            connection.execute(f"ALTER TABLE cases ADD COLUMN {name} {declaration}")
    connection.execute(
        "UPDATE cases SET updated_at = created_at WHERE updated_at IS NULL OR updated_at = ''"
    )
    connection.execute(
        """
        UPDATE cases
        SET title = substr(replace(report, char(10), ' '), 1, 48)
        WHERE title = '' AND report IS NOT NULL AND report != ''
        """
    )
    connection.execute(
        """
        UPDATE cases
        SET description = report
        WHERE description = '' AND report IS NOT NULL
        """
    )
    connection.execute("UPDATE cases SET report = '' WHERE report IS NULL")
    connection.execute("UPDATE cases SET evidence_json = '[]' WHERE evidence_json IS NULL OR evidence_json = ''")
    connection.execute(
        """
        UPDATE cases
        SET step = 'closed'
        WHERE status IN ('fixed', 'stopped', 'failing') AND step IS NOT 'closed'
        """
    )
    connection.execute(
        """
        UPDATE cases
        SET step = 'waiting'
        WHERE status = 'waiting' AND step NOT IN ('waiting', 'testing')
        """
    )
    connection.execute(
        """
        UPDATE cases
        SET step = 'investigating'
        WHERE step IS NULL OR step = ''
        """
    )
    connection.execute("UPDATE cases SET return_count = 0 WHERE return_count IS NULL")


def prepare(database: Path | None = None) -> dict:
    connection = connect(database)
    try:
        connection.executescript(SCHEMA)
        use_integer_ids(connection)
        ensure_case_columns(connection)
        connection.commit()
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
    finally:
        connection.close()
    return {"ok": True, "database": str(database or DATABASE), "tables": tables}


def checked_step(value: object) -> str:
    if not isinstance(value, str) or value not in STEPS:
        raise ValueError("step is not recognised")
    return value


def checked_count(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("returnCount must be a whole number")
    return value


def text_field(payload: dict, key: str, required: bool = False, limit: int = 4000) -> str | None:
    if key not in payload or payload[key] is None:
        if required:
            raise ValueError(f"{key} is required")
        return None
    if not isinstance(payload[key], str):
        raise ValueError(f"{key} must be text")
    value = payload[key].strip()
    if required and value == "":
        raise ValueError(f"{key} is required")
    if len(value) > limit:
        raise ValueError(f"{key} is too long")
    return value


def stored_names(payload: dict) -> str:
    """JSON list of confirmed program names. A missing field stores an empty list."""
    if "programNames" not in payload or payload["programNames"] is None:
        return "[]"
    value = payload["programNames"]
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return "[]"
        if text.startswith("["):
            try:
                value = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError("programNames must be a list of text") from exc
        else:
            value = [text]
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError("programNames must be a list of text")
    return json.dumps([item.strip() for item in value if item.strip()])


def names_from_row(row: sqlite3.Row) -> list[str]:
    if "program_names" not in row.keys():
        return []
    raw = row["program_names"] or ""
    if not str(raw).strip():
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item).strip() for item in parsed if str(item).strip()]


def evidence_field(payload: dict) -> list[str] | None:
    if "evidence" not in payload or payload["evidence"] is None:
        return None
    value = payload["evidence"]
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError("evidence must be a list of text")
    return value


def case_from_row(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "status": row["status"],
        "title": row["title"],
        "description": row["description"],
        "report": row["report"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "classification": row["classification"],
        "evidence": json.loads(row["evidence_json"] or "[]"),
        "summary": row["summary"],
        "action": row["action"],
        "actionDetail": row["action_detail"],
        "approval": row["approval"],
        "advice": row["advice"],
        "correction": row["correction"],
        "outcome": row["outcome"],
        "step": row["step"] if "step" in row.keys() else "investigating",
        "returnCount": row["return_count"] if "return_count" in row.keys() else 0,
        "kernel": bool(row["kernel"]) if "kernel" in row.keys() else False,
        "actionExecuted": bool(row["action_executed"]) if "action_executed" in row.keys() else True,
        "plan": row["plan"] if "plan" in row.keys() else "",
        "fallbackPlan": row["fallback_plan"] if "fallback_plan" in row.keys() else "",
        "programName": row["program_name"] if "program_name" in row.keys() else "",
        "programVersion": row["program_version"] if "program_version" in row.keys() else "",
        "programSource": row["program_source"] if "program_source" in row.keys() else "",
        "programNames": names_from_row(row),
    }


def history_from_row(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "caseId": row["case_id"],
        "event": row["event"],
        "detail": row["detail"],
        "createdAt": row["created_at"],
    }


def list_cases(connection: sqlite3.Connection) -> list[dict]:
    rows = connection.execute("SELECT * FROM cases ORDER BY id DESC").fetchall()
    return [case_from_row(row) for row in rows]


def get_case(connection: sqlite3.Connection, case_id: int) -> dict | None:
    row = connection.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
    if row is None:
        return None
    return case_from_row(row)


def create_case(connection: sqlite3.Connection, payload: dict) -> dict:
    status = payload.get("status")
    if status not in STATUSES:
        raise ValueError("status is not recognised")
    report = text_field(payload, "report", required=True)
    title = text_field(payload, "title") or report[:48]
    description = text_field(payload, "description")
    if description is None:
        description = report[:110]
    created = now()
    values = {
        "status": status,
        "title": title,
        "description": description,
        "report": report,
        "classification": text_field(payload, "classification") or "",
        "evidence_json": json.dumps(evidence_field(payload) or []),
        "summary": text_field(payload, "summary") or "",
        "action": text_field(payload, "action") or "",
        "action_detail": text_field(payload, "actionDetail") or "",
        "approval": text_field(payload, "approval") or "",
        "advice": text_field(payload, "advice") or "",
        "correction": text_field(payload, "correction") or "",
        "outcome": text_field(payload, "outcome") or "",
        "step": checked_step(payload.get("step") or "investigating"),
        "return_count": checked_count(payload.get("returnCount", 0)),
        "kernel": 1 if payload.get("kernel") else 0,
        "action_executed": 1 if payload.get("actionExecuted", True) else 0,
        "plan": text_field(payload, "plan") or "",
        "fallback_plan": text_field(payload, "fallbackPlan") or "",
        "program_name": text_field(payload, "programName") or "",
        "program_version": text_field(payload, "programVersion") or "",
        "program_source": text_field(payload, "programSource") or "",
        "program_names": stored_names(payload),
        "created_at": created,
        "updated_at": created,
    }
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    cursor = connection.execute(
        f"INSERT INTO cases ({columns}) VALUES ({placeholders})",
        tuple(values.values()),
    )
    connection.commit()
    return get_case(connection, cursor.lastrowid)


def update_case(connection: sqlite3.Connection, case_id: int, payload: dict) -> dict | None:
    current = get_case(connection, case_id)
    if current is None:
        return None
    if "status" in payload and payload["status"] not in STATUSES:
        raise ValueError("status is not recognised")
    if "step" in payload:
        checked_step(payload.get("step"))
    if "returnCount" in payload:
        checked_count(payload.get("returnCount"))
    assignments = []
    values: list = []
    for key, column in CASE_FIELDS.items():
        if key not in payload:
            continue
        text = text_field(payload, key, required=(key == "status"))
        assignments.append(f"{column} = ?")
        values.append(text if text is not None else "")
    if "returnCount" in payload:
        assignments.append("return_count = ?")
        values.append(checked_count(payload.get("returnCount")))
    if "kernel" in payload:
        assignments.append("kernel = ?")
        values.append(1 if payload.get("kernel") else 0)
    if "actionExecuted" in payload:
        assignments.append("action_executed = ?")
        values.append(1 if payload.get("actionExecuted") else 0)
    if "programNames" in payload:
        assignments.append("program_names = ?")
        values.append(stored_names(payload))
    evidence = evidence_field(payload)
    if evidence is not None:
        assignments.append("evidence_json = ?")
        values.append(json.dumps(evidence))
    if not assignments:
        return current
    assignments.append("updated_at = ?")
    values.append(now())
    values.append(case_id)
    connection.execute(
        f"UPDATE cases SET {', '.join(assignments)} WHERE id = ?",
        values,
    )
    connection.commit()
    return get_case(connection, case_id)


def delete_case(connection: sqlite3.Connection, case_id: int) -> bool:
    if get_case(connection, case_id) is None:
        return False
    connection.execute("DELETE FROM history WHERE case_id = ?", (case_id,))
    connection.execute("DELETE FROM jobs WHERE case_id = ?", (case_id,))
    connection.execute("DELETE FROM agent_messages WHERE case_id = ?", (case_id,))
    connection.execute("DELETE FROM cases WHERE id = ?", (case_id,))
    connection.commit()
    return True


def add_history(
    connection: sqlite3.Connection,
    case_id: int,
    event: str,
    detail: str = "",
    created_at: str | None = None,
) -> dict:
    if get_case(connection, case_id) is None:
        raise ValueError("case not found")
    cursor = connection.execute(
        """
        INSERT INTO history (case_id, event, detail, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (case_id, event, detail, created_at or now()),
    )
    connection.commit()
    return get_history(connection, cursor.lastrowid)


# Words that appear in almost every install or uninstall. They do not identify a case.
_GENERIC_WORDS = {
    "install",
    "installed",
    "installing",
    "uninstall",
    "uninstalled",
    "remove",
    "removed",
    "removing",
    "previous",
    "logs",
    "earlier",
    "case",
    "this",
    "that",
    "with",
    "from",
    "computer",
    "program",
    "application",
    "version",
    "source",
    "please",
    "want",
    "need",
    "help",
}


def _case_words(report: str) -> list[str]:
    words = []
    for word in str(report).split():
        cleaned = word.strip(".,?!:;\"'").lower()
        if len(cleaned) > 3 and cleaned not in _GENERIC_WORDS:
            words.append(cleaned)
        if len(words) == 8:
            break
    return words


def _stored_case_text(report: object, summary: object, outcome: object) -> str:
    """The part of a saved case that describes that case, without a copied log chain."""
    parts = []
    for value in (report, summary, outcome):
        text = str(value or "")
        lowered = text.lower()
        cut = len(text)
        for marker in ("previous logs", "earlier case"):
            index = lowered.find(marker)
            if index != -1:
                cut = min(cut, index)
        parts.append(text[:cut])
    return " ".join(parts).lower()


def case_context(connection: sqlite3.Connection, case_id: int, report: str) -> dict:
    """Earlier lines for this case, and older cases that share a specific word.

    A word such as install or remove is not enough. A saved summary that
    already contains a previous-log chain is not matched on that chain.
    """
    history = [
        item for item in list_history(connection, case_id)
        if item.get("event") not in {"Case opened", "Job queued"}
    ]
    words = _case_words(report)
    related = []
    if words:
        rows = connection.execute(
            "SELECT id, report, summary, outcome FROM cases WHERE id != ? ORDER BY id DESC LIMIT 40",
            (case_id,),
        ).fetchall()
        for row in rows:
            blob = _stored_case_text(row["report"], row["summary"], row["outcome"])
            if not any(word in blob for word in words):
                continue
            related.append({
                "id": row["id"],
                "report": row["report"],
                "summary": row["summary"],
                "outcome": row["outcome"],
            })
            if len(related) == 5:
                break
    return {"history": history[-20:], "related": related}


def list_history(connection: sqlite3.Connection, case_id: int | None = None) -> list[dict]:
    if case_id is None:
        rows = connection.execute("SELECT * FROM history ORDER BY id ASC").fetchall()
    else:
        rows = connection.execute(
            "SELECT * FROM history WHERE case_id = ? ORDER BY id ASC",
            (case_id,),
        ).fetchall()
    return [history_from_row(row) for row in rows]


def get_history(connection: sqlite3.Connection, history_id: int) -> dict | None:
    row = connection.execute("SELECT * FROM history WHERE id = ?", (history_id,)).fetchone()
    if row is None:
        return None
    return history_from_row(row)


def create_history(connection: sqlite3.Connection, payload: dict) -> dict:
    case_id = payload.get("caseId")
    if not isinstance(case_id, int):
        raise ValueError("caseId is required")
    event = text_field(payload, "event", required=True, limit=200)
    detail = text_field(payload, "detail") or ""
    return add_history(connection, case_id, event, detail)


def update_history(connection: sqlite3.Connection, history_id: int, payload: dict) -> dict | None:
    current = get_history(connection, history_id)
    if current is None:
        return None
    event = text_field(payload, "event", required=True, limit=200) if "event" in payload else current["event"]
    detail = text_field(payload, "detail") if "detail" in payload else current["detail"]
    connection.execute(
        "UPDATE history SET event = ?, detail = ? WHERE id = ?",
        (event, detail or "", history_id),
    )
    connection.commit()
    return get_history(connection, history_id)


def create_job(connection: sqlite3.Connection, case_id: int, payload: dict, status: str = "queued") -> dict:
    if status not in {"queued", "done"}:
        raise ValueError("job status is not recognised")
    if get_case(connection, case_id) is None:
        raise ValueError("case not found")
    cursor = connection.execute(
        """
        INSERT INTO jobs (case_id, payload_json, status, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (case_id, json.dumps(payload), status, now()),
    )
    connection.commit()
    return get_job(connection, cursor.lastrowid)


def list_jobs(connection: sqlite3.Connection, case_id: int) -> list[dict]:
    rows = connection.execute(
        "SELECT * FROM jobs WHERE case_id = ? ORDER BY id ASC",
        (case_id,),
    ).fetchall()
    return [job_from_row(row) for row in rows]


def get_job(connection: sqlite3.Connection, job_id: int) -> dict | None:
    row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        return None
    return job_from_row(row)


def complete_job(connection: sqlite3.Connection, job_id: int, result: dict) -> dict | None:
    current = get_job(connection, job_id)
    if current is None:
        return None
    payload = dict(current["payload"])
    payload["result"] = result
    connection.execute(
        "UPDATE jobs SET payload_json = ?, status = 'done' WHERE id = ?",
        (json.dumps(payload), job_id),
    )
    connection.commit()
    return get_job(connection, job_id)


def job_from_row(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "caseId": row["case_id"],
        "status": row["status"],
        "payload": json.loads(row["payload_json"]),
        "createdAt": row["created_at"],
    }


def delete_history(connection: sqlite3.Connection, history_id: int) -> bool:
    if get_history(connection, history_id) is None:
        return False
    connection.execute("DELETE FROM history WHERE id = ?", (history_id,))
    connection.commit()
    return True

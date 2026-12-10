"""Local API for cases and history. Binds to this computer only."""

import json
import hmac
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# The Python bundled with the Windows build runs in isolated mode, which
# leaves this folder off the import path.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from activity import snapshot as activity_snapshot
from agent_bus import list_messages
from ai_client import model_choices, select_model
from orchestrator import act, open_report, snapshot, stop_case, Session, use_ai
from tools import execute_tool, list_available_tools

READ_ONLY_TOOLS = {
    "system_info",
    "check_disk_space",
    "check_network",
    "list_processes",
    "web_search",
    "web_browse",
    "program_status",
    "read_kernel_config",
}


def is_authorized(expected: str, supplied: str) -> bool:
    return bool(expected) and hmac.compare_digest(expected, supplied)
from store import (
    connect,
    create_case,
    create_history,
    delete_case,
    delete_history,
    get_case,
    get_history,
    list_cases,
    list_history,
    list_jobs,
    prepare,
    update_case,
    update_history,
)


def watch_parent() -> None:
    parent = os.getppid()

    def loop() -> None:
        while True:
            time.sleep(2)
            if os.getppid() != parent:
                os._exit(0)

    threading.Thread(target=loop, daemon=True).start()


def required_case_id(query: dict) -> int:
    raw_case = query.get("caseId", [None])[0]
    if not raw_case:
        raise ValueError("caseId is required")
    return read_id(raw_case)


def read_id(value: str) -> int:
    if not value.isdigit():
        raise ValueError("id must be an integer")
    return int(value)


def dispatch(method: str, parts: list[str], query: dict, body: dict | None):
    connection = connect()
    try:
        return handle(connection, method, parts, query, body)
    finally:
        connection.close()


def handle(connection, method: str, parts: list[str], query: dict, body: dict | None):
    if parts == ["activity"] and method == "GET":
        return 200, activity_snapshot()
    if parts == ["model"] and method == "GET":
        return 200, model_choices()
    if parts == ["model"] and method == "POST":
        name = (body or {}).get("model")
        if not isinstance(name, str):
            raise ValueError("model is required")
        return 200, select_model(name)
    if parts == ["tools"] and method == "GET":
        return 200, {"tools": list_available_tools(), "ai_configured": use_ai()}
    if parts == ["tools", "execute"] and method == "POST":
        tool_name = (body or {}).get("tool")
        arguments = (body or {}).get("arguments") or {}
        if tool_name not in READ_ONLY_TOOLS:
            return 403, {"error": "Only read-only diagnostic tools are available through this endpoint"}
        if not isinstance(tool_name, str):
            raise ValueError("tool is required")
        return 200, execute_tool(tool_name, arguments)
    if parts == ["orchestrator", "open"] and method == "POST":
        report = (body or {}).get("report")
        if not isinstance(report, str):
            raise ValueError("report is required")
        return 201, open_report(connection, report)
    if len(parts) == 4 and parts[:2] == ["orchestrator", "cases"] and parts[3] == "stop" and method == "POST":
        return 200, stop_case(connection, read_id(parts[2]))
    if len(parts) == 3 and parts[0] == "orchestrator" and parts[1] == "cases" and method == "GET":
        return 200, snapshot(Session.resume(connection, read_id(parts[2])))
    if len(parts) == 3 and parts[0] == "orchestrator" and parts[1] == "cases" and method == "POST":
        return 200, act(connection, read_id(parts[2]), body or {})
    if parts == ["cases"] and method == "GET":
        return 200, list_cases(connection)
    if parts == ["cases"] and method == "POST":
        return 201, create_case(connection, body or {})
    if len(parts) == 2 and parts[0] == "cases" and method == "GET":
        item = get_case(connection, read_id(parts[1]))
        if item is None:
            return 404, {"error": "Case not found"}
        return 200, item
    if len(parts) == 2 and parts[0] == "cases" and method == "PATCH":
        item = update_case(connection, read_id(parts[1]), body or {})
        if item is None:
            return 404, {"error": "Case not found"}
        return 200, item
    if len(parts) == 2 and parts[0] == "cases" and method == "DELETE":
        if not delete_case(connection, read_id(parts[1])):
            return 404, {"error": "Case not found"}
        return 200, {"ok": True}
    if parts == ["jobs"] and method == "GET":
        return 200, list_jobs(connection, required_case_id(query))
    if parts == ["messages"] and method == "GET":
        return 200, list_messages(connection, required_case_id(query))
    if parts == ["history"] and method == "GET":
        raw_case = query.get("caseId", [None])[0]
        case_id = read_id(raw_case) if raw_case else None
        return 200, list_history(connection, case_id)
    if parts == ["history"] and method == "POST":
        return 201, create_history(connection, body or {})
    if len(parts) == 2 and parts[0] == "history" and method == "GET":
        item = get_history(connection, read_id(parts[1]))
        if item is None:
            return 404, {"error": "History entry not found"}
        return 200, item
    if len(parts) == 2 and parts[0] == "history" and method == "PATCH":
        item = update_history(connection, read_id(parts[1]), body or {})
        if item is None:
            return 404, {"error": "History entry not found"}
        return 200, item
    if len(parts) == 2 and parts[0] == "history" and method == "DELETE":
        if not delete_history(connection, read_id(parts[1])):
            return 404, {"error": "History entry not found"}
        return 200, {"ok": True}
    return 404, {"error": "Not found"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_PATCH(self):
        self.route("PATCH")

    def do_DELETE(self):
        self.route("DELETE")

    def route(self, method: str) -> None:
        expected = os.environ.get("SYSTEM_HELPER_API_TOKEN", "")
        supplied = self.headers.get("X-System-Helper-Token", "")
        if not is_authorized(expected, supplied):
            self.send_json(401, {"error": "Unauthorized"})
            return
        parsed = urlparse(self.path)
        parts = [part for part in parsed.path.split("/") if part]
        query = parse_qs(parsed.query)
        try:
            body = self.read_body()
            status, payload = dispatch(method, parts, query, body)
        except ValueError as error:
            status, payload = 400, {"error": str(error)}
        except Exception as error:
            status, payload = 500, {"error": str(error)}
        self.send_json(status, payload)

    def read_body(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length == 0:
            return None
        if length > 1_000_000:
            raise ValueError("Request body is too large")
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except json.JSONDecodeError as error:
            raise ValueError("Request body must be JSON") from error

    def send_json(self, status: int, payload) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def main() -> int:
    info = prepare()
    watch_parent()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    host, port = server.server_address
    print(json.dumps({**info, "url": f"http://{host}:{port}"}), flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

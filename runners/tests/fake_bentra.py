"""A local Bentra for the engine integration test: the job endpoints a runner calls (logs,
secrets, completion), the state backend the engine calls and the stack plan /
inventory endpoints. Everything is kept in memory for the test to read."""
import base64
import gzip
import hashlib
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SUMMARY_KEYS = {"add", "change", "destroy", "replace", "has_changes", "destroy_plan",
                "refresh_only", "base_serial", "base_lineage", "prior_state_empty"}
_RUN = re.compile(r"^/api/v1/runner/runs/(?P<job>[^/]+)/(?P<rest>.*)$")


class FakeBentra:
    def __init__(self):
        self.attempts = {}       # job id -> {"token", "password"}
        self.variables = []
        self.stack_variables = []
        self.state = None        # the stack's current state document
        self.state_writes = 0
        self.lock = None         # the engine's LockInfo while locked
        self.plans = {}          # plan id -> {step, body, sha256, summary, status, job, changes, diff}
        self.inventories = []
        self.completions = {}    # job id -> completion payload
        self.log_messages = []   # (job id, payload)
        self.refused = []        # (method, path, status)
        self.cancelled = set()   # job ids someone cancelled
        self.state_answers = []  # (status, headers) for the next state calls, then as usual
        self.attempt_over = False  # reaped: it can't lock, but its state is still taken
        self.state_down = False  # every state call answers 503
        self._guard = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        self._server.handle_error = lambda *_args: None  # a client that hung up is not news
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def add_attempt(self, job_id):
        self.attempts[job_id] = {"token": f"token-{job_id}", "password": f"state-pw-{job_id}"}
        return self.attempts[job_id]

    def log_text(self):
        """Every log line and event the runner sent, as one string."""
        return json.dumps(self.log_messages)

    def identity(self):
        if self.state is None:
            return None, None
        return self.state["serial"], self.state["lineage"]

    # -- handlers, called under the guard ---------------------------------------------

    def put_plan(self, job, step, body, headers):
        try:
            summary = json.loads(base64.b64decode(headers.get("X-Plan-Summary", "")))
        except ValueError:
            return 400, {"error": "invalid_plan", "message": "summary"}
        both = (summary.get("base_serial") is None) == (summary.get("base_lineage") is None)
        if (not body or hashlib.sha256(body).hexdigest() != headers.get("X-Plan-Sha256")
                or set(summary) != SUMMARY_KEYS or not both or not step or len(step) > 255
                or body[:2] != b"\x1f\x8b"):
            return 400, {"error": "invalid_plan", "message": "refused"}
        for plan_id, plan in self.plans.items():
            if (plan["job"], plan["step"], plan["body"]) == (job, step, body):
                return 201, {"id": plan_id}
        plan_id = f"00000000-0000-4000-8000-{len(self.plans) + 1:012d}"
        self.plans[plan_id] = {"step": step, "body": body, "sha256": headers["X-Plan-Sha256"],
                               "summary": summary, "status": "pending", "job": job,
                               "changes": None, "downloads": 0}
        return 201, {"id": plan_id}

    def get_plan(self, plan_id):
        plan = self.plans.get(plan_id)
        if plan is None:
            return 404, {"error": "not_found"}
        if plan["status"] != "approved":
            return 403, {"error": "plan_not_approved", "message": "Not approved."}
        base = (plan["summary"]["base_serial"], plan["summary"]["base_lineage"])
        if base != self.identity():
            return 403, {"error": "plan_stale", "message": "Stale."}
        plan["downloads"] += 1
        return 200, plan

    def lock_state(self, info):
        if self.lock is not None and self.lock.get("ID") != info.get("ID"):
            return 423, self.lock
        self.lock = info
        return 200, {}

    def write_state(self, lock_id, document):
        if self.lock is not None and self.lock.get("ID") != lock_id:
            return 409, self.lock
        if self.lock is None and not self.attempt_over:
            return 409, {"code": "state_lock_required"}
        if document.get("version") != 4 or not isinstance(document.get("serial"), int):
            return 400, {"error": "invalid_state"}
        if self.state is not None:
            if document["lineage"] != self.state["lineage"] or document["serial"] < self.state["serial"] or (
                    document["serial"] == self.state["serial"] and document != self.state):
                return 409, {"error": "state_rejected"}
        self.state = document
        self.state_writes += 1
        return 200, {}


def _handler(bentra: FakeBentra):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def _answer(self, status, body=None, headers=None):
            data = b"" if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
            if status >= 400:
                bentra.refused.append((self.command, self.path, status))
            self.send_response(status)
            self.send_header("Content-Type", "application/octet-stream" if isinstance(body, bytes)
                             else "application/json")
            self.send_header("Content-Length", str(len(data)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def _body(self):
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def _route(self):
            body = self._body()
            url = urlparse(self.path)
            match = _RUN.match(url.path)
            attempt = bentra.attempts.get(match.group("job")) if match else None
            if attempt is None:
                return self._answer(404, {"error": "not_found"})
            job, rest, query = match.group("job"), match.group("rest"), parse_qs(url.query)
            with bentra._guard:
                if rest.startswith("stack/state/"):
                    return self._state(attempt, rest, query, body)
                if self.headers.get("X-Attempt-Token") != attempt["token"]:
                    return self._answer(401, {"error": "unauthorized"})
                return self._job(job, rest, query, body)

        do_GET = do_POST = do_PUT = do_DELETE = _route

        def _state(self, attempt, rest, query, body):
            expected = base64.b64encode(
                f"{self.path.split('/')[5]}:{attempt['password']}".encode()).decode()
            if self.headers.get("Authorization") != f"Basic {expected}":
                return self._answer(401, {"error": "unauthorized"})
            if bentra.state_down:
                return self._answer(503)
            if bentra.state_answers:
                status, headers = bentra.state_answers.pop(0)
                return self._answer(status, None, headers)
            if rest == "stack/state/lock/":
                if bentra.attempt_over:
                    return self._answer(404, {"error": "not_found"})
                if self.command == "POST":
                    return self._answer(*bentra.lock_state(json.loads(body)))
                bentra.lock = None
                return self._answer(200, {})
            if self.command == "GET":
                return self._answer(204) if bentra.state is None else self._answer(200, bentra.state)
            if self.command == "POST":
                return self._answer(*bentra.write_state((query.get("ID") or [None])[0],
                                                        json.loads(body)))
            return self._answer(405, {"error": "method_not_allowed"})

        def _job(self, job, rest, query, body):
            if rest == "logs/":
                payload = json.loads(body)
                bentra.log_messages.append((job, payload))
                return self._answer(200, {"proceed": True})
            if rest == "cancellation/" and self.command == "GET":
                return self._answer(200, {"cancel": job in bentra.cancelled})
            if rest == "secrets/":
                return self._answer(200, {"ok": True, "variables": bentra.variables,
                                          "stack_variables": bentra.stack_variables})
            if rest == "complete/":
                bentra.completions[job] = json.loads(body)
                bentra.lock = None  # a lock counts only while its attempt runs
                return self._answer(200, {"ok": True})
            if rest == "stack/plans/" and self.command == "PUT":
                return self._answer(*bentra.put_plan(job, (query.get("step") or [""])[0], body,
                                                     self.headers))
            if rest == "stack/inventory/" and self.command == "POST":
                bentra.inventories.append(json.loads(body))
                return self._answer(204)
            diff = re.match(r"^stack/plans/([^/]+)/diff/$", rest)
            if diff and self.command == "PUT":
                if diff.group(1) not in bentra.plans:
                    return self._answer(404, {"error": "not_found"})
                bentra.plans[diff.group(1)]["diff"] = json.loads(gzip.decompress(body))
                return self._answer(204)
            plan = re.match(r"^stack/plans/([^/]+)/(changes/)?$", rest)
            if plan and plan.group(2) and self.command == "POST":
                if plan.group(1) not in bentra.plans:
                    return self._answer(404, {"error": "not_found"})
                bentra.plans[plan.group(1)]["changes"] = json.loads(body)["resources"]
                return self._answer(204)
            if plan and self.command == "GET":
                status, found = bentra.get_plan(plan.group(1))
                if status != 200:
                    return self._answer(status, found)
                return self._answer(200, found["body"], {"X-Plan-Sha256": found["sha256"]})
            return self._answer(404, {"error": "not_found"})

    return Handler

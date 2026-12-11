import json
import os
import re
import sys
from urllib.parse import parse_qs, urlparse

import pytest
import requests

GATEWAY_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT_DIR = os.path.dirname(GATEWAY_DIR)  # contains shared/
for p in (ROOT_DIR, GATEWAY_DIR):
    if p in sys.path:
        sys.path.remove(p)
    sys.path.insert(0, p)
# Other services also have top-level "app"/"models" modules; make sure we import the gateway's.
for name in ("app", "models", "policy"):
    mod = sys.modules.get(name)
    if mod is not None and not str(getattr(mod, "__file__", "")).startswith(GATEWAY_DIR):
        del sys.modules[name]

from shared.auth import INTERNAL_SERVICE_TOKEN  # noqa: E402

SERVICE_URLS = {
    "core_hr": "http://core_hr.test",
    "talent": "http://talent.test",
    "analytics": "http://analytics.test",
    "ai": "http://ai.test",
}

# Mirrors core_hr/seed.py: departments 1 Executive, 2 HR, 3 Engineering, 4 Sales.
EMPLOYEES = [
    {"id": 1, "first_name": "Ayse", "last_name": "Yilmaz", "department_id": 1, "manager_id": None},
    {"id": 2, "first_name": "Mehmet", "last_name": "Demir", "department_id": 2, "manager_id": 1},
    {"id": 4, "first_name": "Can", "last_name": "Ozturk", "department_id": 3, "manager_id": 1},
    {"id": 5, "first_name": "Elif", "last_name": "Arslan", "department_id": 3, "manager_id": 4},
    {"id": 6, "first_name": "Burak", "last_name": "Celik", "department_id": 3, "manager_id": 4},
    {"id": 9, "first_name": "Deniz", "last_name": "Koc", "department_id": 4, "manager_id": 1},
    {"id": 10, "first_name": "Ahmet", "last_name": "Polat", "department_id": 4, "manager_id": 9},
]
LEAVE_REQUESTS = {
    100: {"id": 100, "employee_id": 6, "status": "pending", "leave_type": "annual", "days": 3},
    101: {"id": 101, "employee_id": 10, "status": "pending", "leave_type": "annual", "days": 1},
    102: {"id": 102, "employee_id": 4, "status": "pending", "leave_type": "sick", "days": 1},
}


class FakeResponse:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self._data = data
        self.content = json.dumps(data).encode()
        self.headers = {"Content-Type": "application/json"}

    @property
    def ok(self):
        return self.status_code < 400

    def json(self):
        return self._data


class FakeBackend:
    """Stands in for the internal services; enforces X-Internal-Token like the real ones."""

    def __init__(self):
        self.calls = []
        self.down = set()

    def last(self, service=None, path_prefix=None):
        for c in reversed(self.calls):
            if (service is None or c["service"] == service) and \
                    (path_prefix is None or c["path"].startswith(path_prefix)):
                return c
        return None

    def __call__(self, method, url, json=None, headers=None, timeout=None, **kw):
        u = urlparse(url)
        service = u.netloc.split(".")[0]
        query = {k: v[0] for k, v in parse_qs(u.query).items()}
        call = {"service": service, "method": method, "path": u.path, "query": query,
                "json": json, "headers": dict(headers or {}), "timeout": timeout}
        self.calls.append(call)
        if service in self.down:
            raise requests.ConnectionError(f"{service} is down")
        if (headers or {}).get("X-Internal-Token") != INTERNAL_SERVICE_TOKEN:
            return FakeResponse(401, {"error": "Invalid or missing internal service token"})
        return self.route(service, method, u.path, query, json or {})

    def route(self, service, method, path, query, body):
        if path == "/health":
            return FakeResponse(200, {"status": "ok"})
        if service == "core_hr":
            if path == "/employees" and method == "GET":
                rows = [dict(e) for e in EMPLOYEES]
                for key in ("manager_id", "department_id"):
                    if key in query:
                        rows = [e for e in rows if str(e[key]) == query[key]]
                return FakeResponse(200, rows)
            if path == "/employees" and method == "POST":
                return FakeResponse(201, {"id": 99, **body})
            m = re.match(r"^/employees/(\d+)$", path)
            if m and method == "GET":
                emp = next((e for e in EMPLOYEES if e["id"] == int(m.group(1))), None)
                return FakeResponse(200, emp) if emp else FakeResponse(404, {"error": "Employee not found"})
            m = re.match(r"^/leave/balances/(\d+)$", path)
            if m:
                return FakeResponse(200, [{"employee_id": int(m.group(1)), "leave_type": "annual",
                                           "entitled_days": 20, "used_days": 5, "remaining_days": 15},
                                          {"employee_id": int(m.group(1)), "leave_type": "sick",
                                           "entitled_days": 10, "used_days": 0, "remaining_days": 10}])
            if path == "/payslips":
                rows = [{"id": 1, "employee_id": 5, "net_salary": 1}, {"id": 2, "employee_id": 6, "net_salary": 2}]
                if "employee_id" in query:
                    rows = [r for r in rows if str(r["employee_id"]) == query["employee_id"]]
                return FakeResponse(200, rows)
            if path == "/leave/requests" and method == "GET":
                return FakeResponse(200, list(LEAVE_REQUESTS.values()))
            if path == "/leave/requests" and method == "POST":
                return FakeResponse(201, {"id": 200, **body})
            m = re.match(r"^/leave/requests/(\d+)(?:/(approve|reject|cancel))?$", path)
            if m:
                req = LEAVE_REQUESTS.get(int(m.group(1)))
                if req is None:
                    return FakeResponse(404, {"error": "Leave request not found"})
                if m.group(2):
                    return FakeResponse(200, {**req, "status": m.group(2) + "d", "decided_by": body.get("decided_by")})
                return FakeResponse(200, req)
            if path == "/departments":
                return FakeResponse(201 if method == "POST" else 200,
                                    {"id": 7, **body} if method == "POST" else [{"id": 1, "name": "Executive"}])
        if service == "talent" and path == "/requisitions":
            return FakeResponse(200, [{"id": 1, "title": "Backend Engineer"}])
        if service == "ai" and path == "/copilot/ask":
            return FakeResponse(200, {"id": 1, "answer": "ok", "source": "rule_based", "response_time_ms": 1,
                                      "echo": body})
        return FakeResponse(404, {"error": "Not found"})


@pytest.fixture
def backend(monkeypatch):
    fake = FakeBackend()
    monkeypatch.setattr("shared.models.requests.request", fake)
    return fake


@pytest.fixture
def make_app(tmp_path):
    def _make(**overrides):
        import app as gateway_app
        cfg = {"TESTING": True, "DB_PATH": str(tmp_path / "gateway_test.db"), "START_EVENT_BUS": False,
               "PROXY_GET_RETRIES": 0, "SERVICE_URLS": dict(SERVICE_URLS)}
        cfg.update(overrides)
        return gateway_app.create_app(cfg)
    return _make


@pytest.fixture
def app(make_app):
    return make_app()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def db_path(app):
    return app.config["DB_PATH"]


def login(client, username, password):
    return client.post("/api/auth/login", json={"username": username, "password": password})


def auth(client, username, password):
    resp = login(client, username, password)
    assert resp.status_code == 200, resp.get_json()
    return {"Authorization": f"Bearer {resp.get_json()['token']}"}


@pytest.fixture
def as_user(client):
    """as_user('employee1') -> auth headers for a seeded demo account."""
    passwords = {"admin": "admin123", "exec1": "exec123", "hr_user": "hr123",
                 "manager1": "mgr123", "employee1": "emp123"}
    return lambda username: auth(client, username, passwords[username])

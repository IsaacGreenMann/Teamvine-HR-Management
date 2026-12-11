"""core_hr tests. Run from teamvine/core_hr:  python -m pytest tests -v"""
import os
import sqlite3
import sys
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
CORE_HR_DIR = os.path.dirname(HERE)
ROOT = os.path.dirname(CORE_HR_DIR)
for p in (ROOT, CORE_HR_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from shared.auth import INTERNAL_SERVICE_TOKEN, decrypt_field  # noqa: E402
import models  # noqa: E402
import app as app_module  # noqa: E402

TOKEN = {"X-Internal-Token": INTERNAL_SERVICE_TOKEN}
HR = {**TOKEN, "X-User-Role": "hr"}


class FakeBus:
    def __init__(self):
        self.events = []

    def publish(self, event_type, data, event_id=None):
        self.events.append((event_type, data))
        return "0-0"

    def types(self):
        return [t for t, _ in self.events]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = str(tmp_path / "core_hr_test.db")
    monkeypatch.setattr(models, "DB_PATH", db_file)
    models.init_db()
    bus = FakeBus()
    monkeypatch.setattr(app_module, "bus", bus)
    app_module.app.config["TESTING"] = True
    c = app_module.app.test_client()
    c.bus = bus
    c.db_file = db_file
    return c


def make_employee(client, email="jane@example.com", salary=10000, **extra):
    payload = {"first_name": "Jane", "last_name": "Doe", "email": email,
               "national_id": "12345678901", "hire_date": "2025-01-01",
               "contract": {"salary": salary, "start_date": "2025-01-01"}}
    payload.update(extra)
    r = client.post("/employees", json=payload, headers=HR)
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def wait_run(client, run_id, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        run = client.get(f"/payroll/runs/{run_id}", headers=TOKEN).get_json()
        if run["status"] in ("completed", "failed"):
            return run
        time.sleep(0.05)
    raise AssertionError("payroll run did not finish")


# --------------------------------------------------------------------------
def test_requires_internal_token(client):
    assert client.get("/employees").status_code == 401
    assert client.get("/employees", headers={"X-Internal-Token": "bad"}).status_code == 401
    assert client.get("/health").status_code == 200


def test_create_employee(client):
    emp = make_employee(client)
    assert emp["id"] and emp["status"] == "active"
    assert emp["national_id"] == "12345678901"            # HR sees decrypted value
    assert "national_id_encrypted" not in emp
    assert "employee.created" in client.bus.types()

    # unauthorised role gets masked national id
    r = client.get(f"/employees/{emp['id']}", headers=TOKEN).get_json()
    assert r["national_id"] == "*******8901"

    # duplicate email -> 409, missing fields -> 400
    assert client.post("/employees", json={"first_name": "A", "last_name": "B",
                                           "email": "jane@example.com"}, headers=TOKEN).status_code == 409
    assert client.post("/employees", json={"first_name": "A"}, headers=TOKEN).status_code == 400
    assert client.post("/employees", json={"first_name": "A", "last_name": "B", "email": "x@y.com",
                                           "employment_type": "slave"}, headers=TOKEN).status_code == 400


def test_update_employee(client):
    emp = make_employee(client)
    d1 = client.post("/departments", json={"name": "Engineering"}, headers=TOKEN).get_json()
    r = client.put(f"/employees/{emp['id']}", json={"phone": "+90 555", "department_id": d1["id"]}, headers=HR)
    assert r.status_code == 200
    body = r.get_json()
    assert body["phone"] == "+90 555" and body["department_id"] == d1["id"]
    assert body["department_name"] == "Engineering"
    assert "employee.updated" in client.bus.types()
    hist = client.get(f"/employees/{emp['id']}/job-history", headers=TOKEN).get_json()
    assert len(hist) == 2 and hist[0]["end_date"] is not None

    # terminate -> employee.terminated
    r = client.put(f"/employees/{emp['id']}", json={"status": "terminated"}, headers=HR)
    assert r.get_json()["termination_date"]
    assert "employee.terminated" in client.bus.types()
    assert client.put("/employees/9999", json={"phone": "1"}, headers=TOKEN).status_code == 404


def test_leave_request_workflow(client):
    emp = make_employee(client)
    eid = emp["id"]

    def balance(leave_type="annual"):
        rows = client.get(f"/leave/balances/{eid}?year=2026", headers=TOKEN).get_json()
        return next(b for b in rows if b["leave_type"] == leave_type)

    assert balance()["used_days"] == 0

    # Mon 2026-03-02 .. Tue 2026-03-03 -> 2 working days
    r = client.post("/leave/requests", headers=TOKEN, json={
        "employee_id": eid, "leave_type": "annual", "start_date": "2026-03-02", "end_date": "2026-03-03"})
    assert r.status_code == 201
    req = r.get_json()
    assert req["status"] == "pending" and req["days"] == 2
    assert "leave.requested" in client.bus.types()

    # overlapping request rejected
    assert client.post("/leave/requests", headers=TOKEN, json={
        "employee_id": eid, "leave_type": "annual", "start_date": "2026-03-03",
        "end_date": "2026-03-04"}).status_code == 409

    # approve -> balance consumed; second approve is idempotent
    r = client.put(f"/leave/requests/{req['id']}/approve", headers=TOKEN, json={"decided_by": 1})
    assert r.status_code == 200 and r.get_json()["status"] == "approved"
    assert balance()["used_days"] == 2 and balance()["remaining_days"] == 18
    assert client.put(f"/leave/requests/{req['id']}/approve", headers=TOKEN).status_code == 200
    assert balance()["used_days"] == 2
    assert client.put(f"/leave/requests/{req['id']}/reject", headers=TOKEN).status_code == 409

    # reject does not touch balance
    req2 = client.post("/leave/requests", headers=TOKEN, json={
        "employee_id": eid, "leave_type": "annual", "start_date": "2026-04-06",
        "end_date": "2026-04-07"}).get_json()
    r = client.put(f"/leave/requests/{req2['id']}/reject", headers=TOKEN, json={"comment": "busy"})
    assert r.get_json()["status"] == "rejected" and balance()["used_days"] == 2

    # leave.decided event handler (workflow service) updates request + balance, idempotently
    req3 = client.post("/leave/requests", headers=TOKEN, json={
        "employee_id": eid, "leave_type": "annual", "start_date": "2026-05-04",
        "end_date": "2026-05-04"}).get_json()
    for _ in range(2):
        app_module.on_leave_decided({"request_id": req3["id"], "decision": "approved", "decided_by": 7})
    assert balance()["used_days"] == 3
    got = client.get(f"/leave/requests/{req3['id']}", headers=TOKEN).get_json()
    assert got["status"] == "approved" and got["decided_by"] == 7

    # insufficient balance
    assert client.post("/leave/requests", headers=TOKEN, json={
        "employee_id": eid, "leave_type": "annual", "start_date": "2026-06-01",
        "end_date": "2026-09-30"}).status_code == 400

    # list filter
    lst = client.get(f"/leave/requests?employee_id={eid}&status=approved", headers=TOKEN).get_json()
    assert len(lst) == 2


def test_payroll_run_idempotent(client):
    make_employee(client)
    make_employee(client, email="john@example.com", salary=20000)

    r1 = client.post("/payroll/run", json={"run_key": "2026-01"}, headers=TOKEN)
    assert r1.status_code == 202
    run = wait_run(client, r1.get_json()["id"])
    assert run["status"] == "completed" and run["employee_count"] == 2

    r2 = client.post("/payroll/run", json={"run_key": "2026-01"}, headers=TOKEN)
    assert r2.status_code == 200 and r2.get_json()["idempotent"] is True
    assert r2.get_json()["id"] == run["id"]

    assert len(client.get("/payroll/runs", headers=TOKEN).get_json()) == 1
    slips = client.get(f"/payroll/payslips?run_id={run['id']}", headers=TOKEN).get_json()
    assert len(slips) == 2
    assert client.post("/payroll/run", json={"run_key": "bad"}, headers=TOKEN).status_code == 400
    assert "payroll.completed" in client.bus.types()


def test_payroll_calculation_correct(client):
    emp = make_employee(client, salary=10000)
    r = client.post("/payroll/run", headers=TOKEN, json={
        "run_key": "2026-02", "bonuses": {str(emp["id"]): 500}})
    run = wait_run(client, r.get_json()["id"])
    assert run["status"] == "completed"

    slip = client.get(f"/payroll/payslips?employee_id={emp['id']}", headers=HR).get_json()[0]
    assert slip["gross_salary"] == 10000
    assert slip["tax"] == 1500            # 15%
    assert slip["social_security"] == 1400  # 14%
    assert slip["bonus"] == 500
    assert slip["net_salary"] == 7600     # 10000 - 1500 - 1400 + 500
    assert slip["currency"] == "TRY"
    assert slip["iban"].startswith("TR")
    assert run["total_gross"] == 10000 and run["total_net"] == 7600

    # IBAN masked without privileged role
    masked = client.get(f"/payroll/payslips?employee_id={emp['id']}", headers=TOKEN).get_json()[0]
    assert masked["iban"].startswith("*") and masked["iban"] != slip["iban"]

    # rolled back runs can be re-run
    assert client.post(f"/payroll/runs/{run['id']}/rollback", headers=TOKEN).get_json()["status"] == "rolled_back"
    r = client.post("/payroll/run", json={"run_key": "2026-02"}, headers=TOKEN)
    assert r.status_code == 202
    assert wait_run(client, r.get_json()["id"])["status"] == "completed"


def test_sensitive_fields_encrypted_at_rest(client):
    emp = make_employee(client, salary=12345.50)
    r = client.post("/payroll/run", json={"run_key": "2026-03", "ibans": {str(emp["id"]): "TR120006200000000000012345"}},
                    headers=TOKEN)
    wait_run(client, r.get_json()["id"])

    conn = sqlite3.connect(client.db_file)
    nid_enc = conn.execute("SELECT national_id_encrypted FROM employees WHERE id=?", (emp["id"],)).fetchone()[0]
    sal_enc = conn.execute("SELECT salary_encrypted FROM contracts WHERE employee_id=?", (emp["id"],)).fetchone()[0]
    iban_enc = conn.execute("SELECT iban_encrypted FROM payslips WHERE employee_id=?", (emp["id"],)).fetchone()[0]
    raw_dump = "".join(str(v) for row in conn.execute("SELECT * FROM employees") for v in row)
    conn.close()

    assert nid_enc and "12345678901" not in nid_enc and "12345678901" not in raw_dump
    assert "12345.5" not in sal_enc
    assert "TR1200062" not in iban_enc
    assert decrypt_field(nid_enc) == "12345678901"
    assert float(decrypt_field(sal_enc)) == 12345.50
    assert decrypt_field(iban_enc) == "TR120006200000000000012345"

    # salary visible only to authorised roles
    c = client.get(f"/employees/{emp['id']}/contracts", headers=HR).get_json()[0]
    assert c["salary"] == 12345.50 and "salary_encrypted" not in c
    assert client.get(f"/employees/{emp['id']}/contracts", headers=TOKEN).get_json()[0]["salary"] is None

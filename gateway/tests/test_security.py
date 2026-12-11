"""SEC-1..5: authentication, lockout, RBAC + data scope, rate limiting, audit chain, internal token."""
import hashlib
import sqlite3
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from flask import Flask, jsonify

from conftest import login
from shared.auth import INTERNAL_SERVICE_TOKEN, JWT_SECRET, require_internal_token
from shared.models import ServiceClient

import models


# ------------------------------------------------------------------ authentication
def test_login_success(client):
    resp = login(client, "admin", "admin123")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["token_type"] == "Bearer" and data["token"]
    assert data["user"]["role"] == "admin"
    assert "password_hash" not in data["user"]
    claims = jwt.decode(data["token"], JWT_SECRET, algorithms=["HS256"])
    assert claims["sub"] == str(data["user"]["id"]) and claims["role"] == "admin"

    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {data['token']}"})
    assert me.status_code == 200
    assert me.get_json()["user"]["username"] == "admin"


def test_login_wrong_password(client):
    resp = login(client, "admin", "wrong-password")
    assert resp.status_code == 401
    assert resp.get_json()["error"] == "Invalid username or password"
    assert "token" not in resp.get_json()
    # unknown users get the exact same answer (no username enumeration)
    unknown = login(client, "nobody", "whatever")
    assert unknown.status_code == 401
    assert unknown.get_json() == resp.get_json()


def test_account_lockout_after_5_failures(client, db_path):
    for _ in range(4):
        assert login(client, "employee1", "bad").status_code == 401
    fifth = login(client, "employee1", "bad")
    assert fifth.status_code == 423
    assert fifth.get_json()["locked"] is True
    assert "15 minute" in fifth.get_json()["error"]

    # even the correct password is refused while locked
    assert login(client, "employee1", "emp123").status_code == 423
    user = models.get_user_by_username("employee1", db_path)
    assert user["failed_attempts"] == 5
    assert models.lock_remaining_seconds(user) > 14 * 60

    # once the 15-minute window passes, a correct login succeeds and resets the counter
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE users SET locked_until = ? WHERE username = 'employee1'", (past,))
    conn.commit()
    conn.close()
    assert login(client, "employee1", "emp123").status_code == 200
    user = models.get_user_by_username("employee1", db_path)
    assert user["failed_attempts"] == 0 and user["locked_until"] is None


def test_successful_login_resets_failed_attempts(client, db_path):
    for _ in range(3):
        login(client, "manager1", "bad")
    assert login(client, "manager1", "mgr123").status_code == 200
    assert models.get_user_by_username("manager1", db_path)["failed_attempts"] == 0


def test_unauthenticated_request_rejected(client, backend):
    assert client.get("/api/employees").status_code == 401
    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/employees", headers={"Authorization": "Bearer not-a-jwt"}).status_code == 401

    expired = jwt.encode({"sub": "1", "role": "admin", "username": "admin",
                          "exp": datetime.now(timezone.utc) - timedelta(minutes=1)}, JWT_SECRET, algorithm="HS256")
    resp = client.get("/api/employees", headers={"Authorization": f"Bearer {expired}"})
    assert resp.status_code == 401 and resp.get_json()["error"] == "Token expired"

    forged = jwt.encode({"sub": "1", "role": "admin", "username": "admin",
                         "exp": datetime.now(timezone.utc) + timedelta(hours=1)}, "attacker-key", algorithm="HS256")
    assert client.get("/api/employees", headers={"Authorization": f"Bearer {forged}"}).status_code == 401
    assert backend.calls == []  # nothing reached an internal service

    # HTML pages redirect to login; public endpoints stay open
    page = client.get("/dashboard")
    assert page.status_code == 302 and "/login" in page.headers["Location"]
    assert client.get("/login").status_code == 200
    assert client.get("/health").status_code == 200


def test_logout_revokes_token(client, as_user):
    headers = as_user("employee1")
    assert client.get("/api/auth/me", headers=headers).status_code == 200
    assert client.post("/api/auth/logout", headers=headers).status_code == 200
    resp = client.get("/api/auth/me", headers=headers)
    assert resp.status_code == 401 and "revoked" in resp.get_json()["error"]


def test_disabled_account_cannot_use_existing_token(client, as_user, db_path, app):
    headers = as_user("employee1")
    models.set_active_by_employee(6, False, db_path)
    app.extensions["gateway"].active_cache.clear()
    assert client.get("/api/auth/me", headers=headers).status_code == 401
    assert login(client, "employee1", "emp123").status_code == 403


# ------------------------------------------------------------------ RBAC + data scope
def test_role_required_for_privileged_routes(client, backend, as_user):
    emp = as_user("employee1")
    assert client.post("/api/employees", json={"first_name": "X"}, headers=emp).status_code == 403
    assert client.get("/api/analytics/dashboard", headers=emp).status_code == 403
    assert client.post("/api/payroll/run", json={}, headers=emp).status_code == 403
    assert client.get("/api/requisitions", headers=emp).status_code == 403
    assert client.get("/api/audit", headers=emp).status_code == 403
    assert backend.calls == []

    hr = as_user("hr_user")
    assert client.post("/api/employees", json={"first_name": "X"}, headers=hr).status_code == 201
    assert client.post("/api/analytics/scenario", json={}, headers=hr).status_code == 403


def test_employee_cannot_see_other_employees(client, backend, as_user):
    h = as_user("employee1")  # employee 6
    assert client.get("/api/employees/6", headers=h).status_code == 200
    assert client.get("/api/employees/5", headers=h).status_code == 403
    assert client.get("/api/employees/5/contracts", headers=h).status_code == 403
    assert client.get("/api/leave/balance?employee_id=5", headers=h).status_code == 403

    listing = client.get("/api/employees", headers=h).get_json()
    assert [e["id"] for e in listing] == [6]

    assert client.get("/api/payslips?employee_id=5", headers=h).status_code == 403
    own = client.get("/api/payslips", headers=h)
    assert own.status_code == 200 and all(p["employee_id"] == 6 for p in own.get_json())
    assert backend.last("core_hr", "/payslips")["query"]["employee_id"] == "6"

    # self-service writes are always for the caller, whatever the body says
    client.post("/api/leave/request", json={"employee_id": 5, "leave_type": "annual",
                                            "start_date": "2026-12-20", "end_date": "2026-12-21"}, headers=h)
    assert backend.last("core_hr", "/leave/requests")["json"]["employee_id"] == 6


def test_manager_sees_only_their_team(client, backend, as_user):
    h = as_user("manager1")  # employee 4, reports: 5, 6
    ids = {e["id"] for e in client.get("/api/employees", headers=h).get_json()}
    assert ids == {4, 5, 6}
    assert client.get("/api/employees/5", headers=h).status_code == 200
    assert client.get("/api/employees/10", headers=h).status_code == 403

    leave = client.get("/api/leave/requests", headers=h).get_json()
    assert {r["employee_id"] for r in leave} <= {4, 5, 6}

    ok = client.put("/api/leave/requests/100", json={"decision": "approve"}, headers=h)
    assert ok.status_code == 200
    assert backend.last("core_hr", "/leave/requests/100/approve")["json"]["decided_by"] == 4
    assert client.put("/api/leave/requests/101", json={"decision": "approve"}, headers=h).status_code == 403
    own = client.put("/api/leave/requests/102", json={"decision": "approve"}, headers=h)
    assert own.status_code == 403 and "own" in own.get_json()["error"]


def test_hr_sees_assigned_departments(client, backend, as_user):
    h = as_user("hr_user")  # scope: departments 2, 3, 4, 5
    ids = {e["id"] for e in client.get("/api/employees", headers=h).get_json()}
    assert 1 not in ids and {2, 4, 5, 6, 9, 10} <= ids
    assert client.get("/api/employees/1", headers=h).status_code == 403
    assert client.get("/api/employees/10", headers=h).status_code == 200

    ex = as_user("exec1")
    assert {e["id"] for e in client.get("/api/employees", headers=ex).get_json()} >= {1, 2, 10}


# ------------------------------------------------------------------ rate limiting
def test_rate_limiting_returns_429(client, as_user):
    h = as_user("employee1")
    statuses = [client.get("/api/auth/me", headers=h).status_code for _ in range(121)]
    assert statuses[:120] == [200] * 120
    assert statuses[120] == 429
    resp = client.get("/api/auth/me", headers=h)
    assert resp.status_code == 429
    assert resp.get_json()["error"].startswith("Rate limit exceeded")
    assert resp.headers["Retry-After"] == "60"
    # limits are per user: another account is unaffected
    assert client.get("/api/auth/me", headers=as_user("manager1")).status_code == 200


def test_rate_limit_applies_to_anonymous_login_attempts(make_app):
    c = make_app(RATE_LIMIT_MAX=3).test_client()
    codes = [login(c, "x", "y").status_code for _ in range(4)]
    assert codes == [401, 401, 401, 429]


# ------------------------------------------------------------------ audit log
def test_audit_log_hash_chain_integrity(client, backend, as_user, db_path):
    hr = as_user("hr_user")
    client.post("/api/departments", json={"name": "Research"}, headers=hr)          # CREATE
    client.get("/api/employees/2", headers=hr)                                     # READ national_id
    login(client, "hr_user", "wrong")                                              # LOGIN_FAILED

    entries = models.list_audit(limit=100, db_path=db_path)[::-1]
    actions = [e["action"] for e in entries]
    assert {"LOGIN", "CREATE", "READ", "LOGIN_FAILED"} <= set(actions)
    assert entries[0]["previous_hash"] is None
    for prev, cur in zip(entries, entries[1:]):
        assert cur["previous_hash"] == prev["entry_hash"]
    first = entries[0]
    material = "".join("" if v is None else str(v) for v in (
        first["previous_hash"], first["timestamp"], first["user_id"], first["action"],
        first["resource"], first["resource_id"], first["details"]))
    assert first["entry_hash"] == hashlib.sha256(material.encode()).hexdigest()

    assert models.verify_audit_chain(db_path)["valid"] is True
    admin = as_user("admin")
    assert client.get("/api/audit/verify", headers=admin).get_json()["valid"] is True

    # append-only: the database refuses updates and deletes
    conn = sqlite3.connect(db_path)
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE audit_log SET action = 'X' WHERE id = 1")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM audit_log WHERE id = 1")

    # bypassing the trigger still gets detected by the hash chain
    conn.execute("DROP TRIGGER audit_log_no_update")
    target = entries[1]["id"]
    conn.execute("UPDATE audit_log SET details = '{\"forged\": true}' WHERE id = ?", (target,))
    conn.commit()
    conn.close()
    result = models.verify_audit_chain(db_path)
    assert result["valid"] is False and result["first_invalid_id"] == target


def test_access_denied_is_audited(client, backend, as_user, db_path):
    client.get("/api/employees/5", headers=as_user("employee1"))
    denied = models.list_audit(action="ACCESS_DENIED", db_path=db_path)
    assert denied and denied[0]["resource"] == "employees" and denied[0]["resource_id"] == "5"


# ------------------------------------------------------------------ internal service token
def test_internal_service_token_required(client, backend, as_user):
    # 1) the gateway attaches the internal token + verified user context to every proxied call
    client.get("/api/employees/6", headers=as_user("employee1"))
    call = backend.last("core_hr", "/employees/6")
    assert call["headers"]["X-Internal-Token"] == INTERNAL_SERVICE_TOKEN
    assert call["headers"]["X-User-Role"] == "employee"
    assert call["headers"]["X-Employee-Id"] == "6"
    assert call["headers"]["X-Department-Scope"] == "3"
    assert call["headers"]["X-User-Id"].isdigit()
    assert call["timeout"] == 3

    # 2) services reject calls without the token (shared decorator used by every service)
    svc = Flask("svc")

    @svc.get("/internal")
    @require_internal_token
    def internal():
        return jsonify({"ok": True})

    c = svc.test_client()
    assert c.get("/internal").status_code == 401
    assert c.get("/internal", headers={"X-Internal-Token": "wrong"}).status_code == 401
    assert c.get("/internal", headers={"X-Internal-Token": INTERNAL_SERVICE_TOKEN}).status_code == 200

    # 3) a client with the wrong token is refused by the (fake) service
    bad = ServiceClient("http://core_hr.test", "not-the-token")
    assert bad.get("/employees", retries=0).status_code == 401


def test_client_cannot_spoof_user_context_headers(client, backend, as_user):
    h = dict(as_user("employee1"))
    h.update({"X-User-Role": "admin", "X-Employee-Id": "1", "X-Internal-Token": "x"})
    client.get("/api/employees/6", headers=h)
    call = backend.last("core_hr", "/employees/6")
    assert call["headers"]["X-User-Role"] == "employee"
    assert call["headers"]["X-Employee-Id"] == "6"
    assert call["headers"]["X-Internal-Token"] == INTERNAL_SERVICE_TOKEN

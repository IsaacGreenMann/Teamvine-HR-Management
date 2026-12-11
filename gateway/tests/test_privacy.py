"""PRV: privacy protections enforced or relied upon by the gateway."""
import json

from shared.auth import decrypt_field, encrypt_field, pseudonymize

import models


def test_passwords_stored_as_bcrypt_hashes(app, db_path):
    user = models.get_user_by_username("admin", db_path)
    assert user["password_hash"].startswith("$2")
    assert "admin123" not in user["password_hash"]


def test_sensitive_fields_encrypted_at_rest():
    token = encrypt_field("12345678901")
    assert token != "12345678901" and "12345678901" not in token
    assert decrypt_field(token) == "12345678901"


def test_analytics_uses_pseudonyms():
    p = pseudonymize(42)
    assert p == pseudonymize(42) and p != pseudonymize(43)
    assert "42" not in p and len(p) == 64


def test_copilot_only_uses_own_data(client, backend, as_user):
    h = as_user("employee1")  # employee 6
    client.post("/api/copilot/ask", headers=h, json={
        "question": "How many vacation days do I have?",
        "employee_id": 5, "user_id": 999,
        "user_context": {"employee_id": 5, "name": "Elif Arslan", "leave_balance": 99},
    })
    sent = backend.last("ai", "/copilot/ask")["json"]
    assert sent["employee_id"] == 6
    assert sent["user_id"] != 999
    assert sent["user_context"]["employee_id"] == 6
    assert sent["user_context"]["name"] == "Burak Celik"
    assert sent["user_context"]["annual_leave_remaining"] == 15
    fetched = {c["path"] for c in backend.calls if c["service"] == "core_hr"}
    assert fetched == {"/employees/6", "/leave/balances/6"}


def test_sensitive_reads_are_audited(client, backend, as_user, db_path):
    client.get("/api/payslips", headers=as_user("employee1"))
    reads = models.list_audit(action="READ", db_path=db_path)
    assert reads and json.loads(reads[0]["details"])["sensitive"] == "payslips"


def test_audit_log_never_stores_request_bodies(client, backend, as_user, db_path):
    client.post("/api/employees", headers=as_user("hr_user"), json={
        "first_name": "New", "last_name": "Hire", "email": "n@teamvine.com",
        "national_id": "98765432109", "salary": 123456})
    entry = models.list_audit(action="CREATE", db_path=db_path)[0]
    assert entry["resource"] == "employees" and entry["resource_id"] == "99"
    assert "98765432109" not in entry["details"] and "123456" not in entry["details"]

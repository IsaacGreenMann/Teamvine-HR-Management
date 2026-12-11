"""REL: bulkheads, circuit breakers, health endpoint and idempotent event consumers."""
import models


def test_service_health_endpoint_is_public(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["service"] == "gateway" and data["db"] is True
    assert set(data["circuits"]) == {"core_hr", "talent", "analytics", "ai"}


def test_service_down_returns_503_only_for_that_module(client, backend, as_user):
    h = as_user("hr_user")
    backend.down.add("talent")
    resp = client.get("/api/requisitions", headers=h)
    assert resp.status_code == 503
    body = resp.get_json()
    assert body["service"] == "talent" and body["module"] == "Talent Management"
    assert "temporarily unavailable" in body["error"]
    # other modules keep working
    assert client.get("/api/departments", headers=h).status_code == 200
    assert client.post("/api/copilot/ask", json={"question": "hi"}, headers=h).status_code == 200


def test_circuit_opens_after_repeated_failures(client, backend, as_user, app):
    h = as_user("hr_user")
    backend.down.add("talent")
    for _ in range(5):
        assert client.get("/api/requisitions", headers=h).status_code == 503
    calls_before = len(backend.calls)
    resp = client.get("/api/requisitions", headers=h)
    assert resp.status_code == 503 and resp.get_json()["reason"] == "circuit_open"
    assert len(backend.calls) == calls_before  # fail fast: the service was not called
    assert app.extensions["gateway"].clients["core_hr"].breaker.state == "closed"


def test_writes_are_not_retried(make_app, backend):
    app = make_app(PROXY_GET_RETRIES=2)
    c = app.test_client()
    h = {"Authorization": "Bearer " + c.post("/api/auth/login", json={"username": "hr_user", "password": "hr123"}).get_json()["token"]}
    backend.down.add("core_hr")
    c.post("/api/departments", json={"name": "X"}, headers=h)
    assert len([x for x in backend.calls if x["path"] == "/departments"]) == 1


def test_employee_created_event_creates_user_idempotently(app, db_path):
    import app as gateway_app
    st = app.extensions["gateway"]
    event = {"employee_id": 50, "email": "new.person@teamvine.com", "department_id": 3}
    gateway_app.handle_employee_created(st, event, "evt-1")
    gateway_app.handle_employee_created(st, event, "evt-1")  # redelivery
    users = models.find_users_by_employee(50, db_path)
    assert len(users) == 1
    assert users[0]["username"] == "new.person" and users[0]["role"] == "employee"


def test_employee_terminated_event_disables_user(client, app, db_path):
    import app as gateway_app
    st = app.extensions["gateway"]
    gateway_app.handle_employee_terminated(st, {"employee_id": 6}, "evt-2")
    gateway_app.handle_employee_terminated(st, {"employee_id": 6}, "evt-2")
    assert not models.get_user_by_username("employee1", db_path)["is_active"]
    assert client.post("/api/auth/login", json={"username": "employee1", "password": "emp123"}).status_code == 403
    assert len(models.list_audit(action="UPDATE", db_path=db_path)) == 1
    assert models.verify_audit_chain(db_path)["valid"]

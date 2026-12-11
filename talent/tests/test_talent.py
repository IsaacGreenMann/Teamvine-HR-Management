import os
import sys
import tempfile

_TALENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT = os.path.dirname(_TALENT)
for p in (_TALENT, _ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

# Point the service at a throwaway DB before importing the app module
os.environ["TALENT_DB_PATH"] = os.path.join(tempfile.mkdtemp(), "talent_import.db")

import pytest  # noqa: E402

import app as talent_app  # noqa: E402
import models  # noqa: E402
from shared.auth import INTERNAL_SERVICE_TOKEN  # noqa: E402

HEADERS = {"X-Internal-Token": INTERNAL_SERVICE_TOKEN}


class FakeBus:
    def __init__(self):
        self.events = []

    def publish(self, event_type, data, event_id=None):
        self.events.append((event_type, data))
        return "0-1"

    def of_type(self, t):
        return [d for et, d in self.events if et == t]


@pytest.fixture
def bus(monkeypatch):
    fake = FakeBus()
    monkeypatch.setattr(talent_app, "bus", fake)
    return fake


@pytest.fixture
def client(tmp_path, monkeypatch, bus):
    monkeypatch.setattr(models, "DB_PATH", str(tmp_path / "talent.db"))
    models.init_db()
    talent_app.app.config["TESTING"] = True
    with talent_app.app.test_client() as c:
        yield c


def make_requisition(client, **overrides):
    payload = {
        "title": "Backend Engineer",
        "department_id": 1,
        "position_id": 10,
        "description": "Build services",
        "required_skills": ["Python", "Flask", "SQL", "Docker"],
        "preferred_skills": ["Redis"],
        "min_experience_years": 2,
        "employment_type": "full_time",
        "status": "open",
        "created_by": 7,
    }
    payload.update(overrides)
    return client.post("/requisitions", json=payload, headers=HEADERS)


def make_candidate(client, **overrides):
    payload = {
        "first_name": "Ada",
        "last_name": "Lovelace",
        "email": "ada@example.com",
        "phone": "555-0100",
        "cv_text": "Senior engineer with Python and Flask experience. Wrote SQL daily.",
        "skills": ["python", "flask"],
        "experience_years": 5,
        "source": "linkedin",
    }
    payload.update(overrides)
    return client.post("/candidates", json=payload, headers=HEADERS)


def test_auth_required(client):
    # /health is public for Docker healthchecks; all other routes require the token
    assert client.get("/health").status_code == 200
    assert client.get("/requisitions").status_code == 401
    assert client.get("/requisitions", headers=HEADERS).status_code == 200


def test_create_requisition(client):
    resp = make_requisition(client)
    assert resp.status_code == 201
    body = resp.get_json()
    assert body["id"] >= 1
    assert body["title"] == "Backend Engineer"
    assert body["status"] == "open"
    assert body["required_skills"] == ["Python", "Flask", "SQL", "Docker"]
    assert body["min_experience_years"] == 2

    got = client.get(f"/requisitions/{body['id']}", headers=HEADERS)
    assert got.status_code == 200 and got.get_json()["title"] == "Backend Engineer"

    # validation
    assert client.post("/requisitions", json={"description": "x"}, headers=HEADERS).status_code == 400
    assert make_requisition(client, status="bogus").status_code == 400

    # update + close
    upd = client.put(f"/requisitions/{body['id']}", json={"status": "cancelled"}, headers=HEADERS)
    assert upd.status_code == 200
    assert upd.get_json()["closed_at"] is not None


def test_cv_screening_match_score(client):
    req = make_requisition(client).get_json()
    cand = make_candidate(client).get_json()

    resp = client.post(f"/candidates/{cand['id']}/screen",
                       json={"requisition_id": req["id"]}, headers=HEADERS)
    assert resp.status_code == 200
    result = resp.get_json()
    # Python, Flask (skills) and SQL (cv_text) match; Docker is missing -> 3/4
    assert result["match_score"] == 75.0
    assert sorted(result["matched_skills"]) == ["Flask", "Python", "SQL"]
    assert result["missing_skills"] == ["Docker"]
    assert result["meets_min_experience"] is True

    app_row = client.get(f"/applications/{result['application_id']}", headers=HEADERS).get_json()
    assert app_row["cv_match_score"] == 75.0
    assert app_row["stage"] == "screened"


def test_screen_function_edge_cases():
    r = talent_app.screen_cv("python, c++, node.js", [], "I know C++ and Node.js.", [])
    assert r["match_score"] == 66.67
    assert talent_app.screen_cv([], [], "", [])["match_score"] == 100.0
    assert talent_app.screen_cv(["machine learning"], [], "learning machine", [])["match_score"] == 100.0


def test_hire_publishes_event(client, bus):
    req = make_requisition(client).get_json()
    cand = make_candidate(client).get_json()
    aid = client.post("/applications", json={"candidate_id": cand["id"],
                                             "requisition_id": req["id"]},
                      headers=HEADERS).get_json()["id"]
    resp = client.put(f"/applications/{aid}", json={"stage": "hired"}, headers=HEADERS)
    assert resp.status_code == 200
    events = bus.of_type("candidate.hired")
    assert len(events) == 1
    assert events[0]["candidate_id"] == cand["id"]
    assert events[0]["email"] == "ada@example.com"
    assert events[0]["department_id"] == 1
    # idempotent: second PUT with same stage does not republish
    client.put(f"/applications/{aid}", json={"stage": "hired"}, headers=HEADERS)
    assert len(bus.of_type("candidate.hired")) == 1
    assert client.put(f"/applications/{aid}", json={"stage": "nope"},
                      headers=HEADERS).status_code == 400


def test_onboarding_checklist_created_on_hire(client, bus):
    # Hire a candidate -> talent publishes candidate.hired
    req = make_requisition(client).get_json()
    cand = make_candidate(client).get_json()
    aid = client.post("/applications", json={"candidate_id": cand["id"],
                                             "requisition_id": req["id"]},
                      headers=HEADERS).get_json()["id"]
    client.put(f"/applications/{aid}", json={"stage": "hired"}, headers=HEADERS)
    assert bus.of_type("candidate.hired")

    # HR service creates the employee and emits employee.created -> checklist generated
    talent_app.handle_employee_created(
        {"employee_id": 42, "start_date": "2026-01-05"}, "evt-1")

    resp = client.get("/onboarding/42", headers=HEADERS)
    assert resp.status_code == 200
    data = resp.get_json()
    tasks = " | ".join(t["task"].lower() for t in data["tasks"])
    for kw in ("it access", "desk", "orientation", "paperwork"):
        assert kw in tasks
    assert data["total"] == 4 and data["completed"] == 0
    assert all(t["due_date"] for t in data["tasks"])

    # Duplicate event delivery must not duplicate tasks
    talent_app.handle_employee_created({"employee_id": 42}, "evt-1")
    assert client.get("/onboarding/42", headers=HEADERS).get_json()["total"] == 4

    # Completing a task updates progress
    task_id = data["tasks"][0]["id"]
    assert client.put(f"/onboarding/tasks/{task_id}", json={"completed": True},
                      headers=HEADERS).status_code == 200
    assert client.get("/onboarding/42", headers=HEADERS).get_json()["progress_percent"] == 25.0

    # Offboarding checklist on termination
    talent_app.handle_employee_terminated({"employee_id": 42}, "evt-2")
    off = client.get("/onboarding/42?type=offboarding", headers=HEADERS).get_json()
    assert off["total"] >= 4
    assert any("exit interview" in t["task"].lower() for t in off["tasks"])


def test_performance_review_submission(client, bus):
    payload = {
        "employee_id": 42,
        "reviewer_id": 5,
        "review_period": "2026-H1",
        "type": "manager",
        "kpi_scores": {"delivery": 4, "quality": 5},
        "okr_progress": {"O1": 0.8},
        "overall_rating": 4.5,
        "strengths": "Ownership",
        "areas_for_improvement": "Delegation",
        "comments": "Great half",
        "status": "draft",
    }
    resp = client.post("/performance", json=payload, headers=HEADERS)
    assert resp.status_code == 201
    review = resp.get_json()
    assert review["kpi_scores"] == {"delivery": 4, "quality": 5}
    assert review["status"] == "draft"
    assert not bus.of_type("performance.submitted")

    # submit the draft -> event published
    sub = client.put(f"/performance/{review['id']}", json={"status": "submitted"},
                     headers=HEADERS)
    assert sub.status_code == 200 and sub.get_json()["submitted_at"]
    events = bus.of_type("performance.submitted")
    assert len(events) == 1
    assert events[0]["employee_id"] == 42 and events[0]["overall_rating"] == 4.5

    # direct submission on create
    resp2 = client.post("/performance", json={**payload, "type": "self", "status": "submitted"},
                        headers=HEADERS)
    assert resp2.status_code == 201
    assert len(bus.of_type("performance.submitted")) == 2

    listed = client.get("/performance?employee_id=42", headers=HEADERS).get_json()
    assert len(listed) == 2
    assert client.post("/performance", json={**payload, "overall_rating": 9},
                       headers=HEADERS).status_code == 400


def test_candidate_anonymization(client):
    cand = make_candidate(client, anonymize_after="2000-01-01T00:00:00Z").get_json()
    fresh = make_candidate(client, email="bob@example.com", first_name="Bob",
                           anonymize_after="2999-01-01T00:00:00Z").get_json()
    got = client.get(f"/candidates/{cand['id']}", headers=HEADERS).get_json()
    assert got["anonymized"] == 1
    assert got["email"].startswith("anonymized-") and got["phone"] is None
    assert got["cv_text"] is None and got["skills"] == []
    assert client.get(f"/candidates/{fresh['id']}", headers=HEADERS).get_json()["first_name"] == "Bob"

    # periodic job path
    make_candidate(client, email="c@example.com", anonymize_after="2001-01-01T00:00:00Z")
    assert talent_app.anonymize_expired_candidates() == 1


def test_interviews_training_and_talent_planning(client, bus):
    req = make_requisition(client).get_json()
    cand = make_candidate(client).get_json()
    aid = client.post("/applications", json={"candidate_id": cand["id"],
                                             "requisition_id": req["id"]},
                      headers=HEADERS).get_json()["id"]
    iv = client.post("/interviews", json={"application_id": aid, "interviewer_id": 3,
                                          "scheduled_at": "2026-02-01T10:00:00Z",
                                          "type": "technical"}, headers=HEADERS)
    assert iv.status_code == 201
    assert client.get(f"/applications/{aid}", headers=HEADERS).get_json()["stage"] == "interview_scheduled"
    assert client.post("/interviews", json={"application_id": aid, "rating": 7},
                       headers=HEADERS).status_code == 400
    assert len(client.get(f"/interviews?application_id={aid}", headers=HEADERS).get_json()) == 1

    prog = client.post("/training", json={"title": "Security 101", "duration_hours": 2,
                                          "mandatory": True}, headers=HEADERS).get_json()
    enr = client.post(f"/training/{prog['id']}/enroll", json={"employee_id": 42}, headers=HEADERS)
    assert enr.status_code == 201
    assert client.post(f"/training/{prog['id']}/enroll", json={"employee_id": 42},
                       headers=HEADERS).status_code == 409
    done = client.post(f"/training/{prog['id']}/complete",
                       json={"employee_id": 42, "score": 95}, headers=HEADERS)
    assert done.status_code == 200 and done.get_json()["status"] == "completed"
    assert bus.of_type("training.completed")[0]["employee_id"] == 42

    assert client.post("/competencies", json={"name": "Leadership",
                                              "proficiency_levels": ["basic", "advanced"]},
                       headers=HEADERS).status_code == 201
    assert client.get("/competencies", headers=HEADERS).get_json()[0]["proficiency_levels"] == ["basic", "advanced"]
    assert client.post("/career-paths", json={"name": "Eng -> Lead", "from_position_id": 1,
                                              "to_position_id": 2,
                                              "required_competencies": [1]},
                       headers=HEADERS).status_code == 201
    assert client.post("/succession", json={"position_id": 2, "incumbent_id": 5,
                                            "successor_id": 42, "readiness": "ready_now"},
                       headers=HEADERS).status_code == 201
    assert len(client.get("/succession", headers=HEADERS).get_json()) == 1

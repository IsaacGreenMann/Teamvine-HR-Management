import os
import sys
import tempfile

import pytest
import requests

AI_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT_DIR = os.path.dirname(AI_DIR)  # teamvine/ (contains shared/)
for p in (AI_DIR, ROOT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

# Use a throwaway database before the app module is imported.
_TMP = tempfile.mkdtemp(prefix="teamvine-ai-test-")
os.environ["AI_DB_PATH"] = os.path.join(_TMP, "ai.db")

import app as ai_app  # noqa: E402
import models  # noqa: E402
from shared.auth import INTERNAL_SERVICE_TOKEN  # noqa: E402

HEADERS = {"X-Internal-Token": INTERNAL_SERVICE_TOKEN}


class FakeBus:
    def __init__(self):
        self.events = []

    def publish(self, event_type, data, event_id=None):
        self.events.append((event_type, data))
        return "1-0"


@pytest.fixture(autouse=True)
def fresh_env(tmp_path, monkeypatch):
    monkeypatch.setattr(models, "DB_PATH", str(tmp_path / "ai.db"))
    models.init_db()
    fake = FakeBus()
    monkeypatch.setattr(ai_app, "bus", fake)

    def no_ollama(*a, **kw):
        raise requests.ConnectionError("ollama down")

    monkeypatch.setattr(ai_app.requests, "post", no_ollama)
    return fake


@pytest.fixture
def client():
    ai_app.app.config["TESTING"] = True
    return ai_app.app.test_client()


def test_requires_internal_token(client):
    assert client.get("/workflows").status_code == 401
    assert client.get("/health").status_code == 200


def test_copilot_fallback(client):
    # Ollama is down -> keyword rules
    r = client.post("/copilot/ask", headers=HEADERS, json={
        "user_id": 1, "employee_id": 10,
        "question": "What is my sick leave policy?"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["source"] == "rule_based"
    assert "sick" in body["answer"].lower()

    r = client.post("/copilot/ask", headers=HEADERS, json={
        "user_id": 1, "employee_id": 10, "question": "Where can I see my payslip?",
        "user_context": {"employee_id": 10, "leave_balance": 12}})
    assert r.get_json()["source"] == "rule_based"
    assert "payslip" in r.get_json()["answer"].lower()

    r = client.post("/copilot/ask", headers=HEADERS, json={
        "user_id": 1, "employee_id": 10, "question": "How many days do I have?",
        "user_context": {"employee_id": 10, "leave_balance": 12}})
    assert "12 days" in r.get_json()["answer"]

    # Another employee's context must be ignored
    r = client.post("/copilot/ask", headers=HEADERS, json={
        "user_id": 1, "employee_id": 10, "question": "What is my leave balance?",
        "user_context": {"employee_id": 99, "leave_balance": 77}})
    assert "77" not in r.get_json()["answer"]

    # Unknown topic -> generic fallback
    r = client.post("/copilot/ask", headers=HEADERS, json={
        "user_id": 1, "employee_id": 10, "question": "What is the meaning of life?"})
    assert r.get_json()["source"] == "fallback"

    # Conversations are logged
    hist = client.get("/copilot/history?user_id=1", headers=HEADERS).get_json()
    assert len(hist) == 5
    assert {h["source"] for h in hist} == {"rule_based", "fallback"}


def test_copilot_uses_llm_when_available(client, monkeypatch):
    class Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"response": "You have 20 days."}

    captured = {}

    def fake_post(url, json=None, timeout=None):
        captured.update(url=url, json=json, timeout=timeout)
        return Resp()

    monkeypatch.setattr(ai_app.requests, "post", fake_post)
    r = client.post("/copilot/ask", headers=HEADERS, json={
        "user_id": 1, "employee_id": 10, "question": "leave balance?",
        "user_context": {"employee_id": 10, "name": "Ada", "salary": 99999}})
    assert r.get_json()["source"] == "llm"
    assert captured["url"].endswith("/api/generate")
    assert captured["timeout"] == 10
    assert "Ada" in captured["json"]["prompt"]
    assert "99999" not in captured["json"]["prompt"]  # non-whitelisted field


def test_workflow_creation(client, fresh_env):
    # Manual creation
    r = client.post("/workflows", headers=HEADERS, json={
        "type": "expense_approval", "requester_id": 5, "target_id": 1,
        "data": {"amount": 100}})
    assert r.status_code == 201
    wf = r.get_json()
    assert wf["status"] == "pending" and len(wf["steps"]) >= 1

    # Event-driven creation (idempotent), long leave -> manager + HR
    leave = {"leave_id": 42, "employee_id": 7, "days": 8, "leave_type": "annual"}
    wf_id = ai_app.on_leave_requested(leave, "evt-1")
    assert ai_app.on_leave_requested(leave, "evt-1") == wf_id
    wf = client.get(f"/workflows/{wf_id}", headers=HEADERS).get_json()
    assert wf["type"] == "leave_approval"
    assert wf["requester_id"] == 7 and wf["target_id"] == 42
    assert [s["approver_role"] for s in wf["steps"]] == ["manager", "hr"]

    # Manager approves -> in_progress, no event yet
    r = client.put(f"/workflows/{wf_id}/decide", headers=HEADERS,
                   json={"decision": "approve", "comment": "ok", "decided_by": 3})
    assert r.get_json()["status"] == "in_progress"
    assert fresh_env.events == []

    # HR approves -> approved + leave.decided
    r = client.put(f"/workflows/{wf_id}/decide", headers=HEADERS,
                   json={"decision": "approve", "decided_by": 4,
                         "step_id": wf["steps"][1]["id"]})
    assert r.get_json()["status"] == "approved"
    assert fresh_env.events[-1][0] == "leave.decided"
    assert fresh_env.events[-1][1]["decision"] == "approved"
    assert fresh_env.events[-1][1]["leave_id"] == 42

    # Already finished
    r = client.put(f"/workflows/{wf_id}/decide", headers=HEADERS,
                   json={"decision": "reject"})
    assert r.status_code == 409

    # Short leave rejected by manager -> single step, leave.decided rejected
    wf_id = ai_app.on_leave_requested({"leave_id": 43, "employee_id": 7, "days": 2})
    r = client.put(f"/workflows/{wf_id}/decide", headers=HEADERS,
                   json={"decision": "reject", "comment": "busy"})
    assert r.get_json()["status"] == "rejected"
    assert fresh_env.events[-1][1]["decision"] == "rejected"


def test_survey_sentiment(client, fresh_env):
    assert ai_app.analyze_sentiment("I love this great supportive team") > 0.5
    assert ai_app.analyze_sentiment("terrible, stressful and unfair") < -0.5
    assert ai_app.analyze_sentiment("it was not good") < 0
    assert ai_app.analyze_sentiment("the cafeteria opens at nine") == 0

    r = client.post("/surveys", headers=HEADERS, json={
        "title": "Engagement Q4", "status": "active", "is_anonymous": True,
        "questions": [{"id": "q1", "text": "How do you feel?"}]})
    assert r.status_code == 201
    sid = r.get_json()["id"]

    r = client.post(f"/surveys/{sid}/respond", headers=HEADERS, json={
        "respondent_id": 11, "answers": {"q1": "Great, supportive and motivating"}})
    assert r.status_code == 201
    assert r.get_json()["sentiment_score"] > 0
    assert "11" != r.get_json()["respondent_pseudonym"]

    r = client.post(f"/surveys/{sid}/respond", headers=HEADERS, json={
        "respondent_id": 12, "answers": {"q1": "Stressful, unfair and exhausting"}})
    assert -1 <= r.get_json()["sentiment_score"] < 0

    # Duplicate response rejected
    r = client.post(f"/surveys/{sid}/respond", headers=HEADERS, json={
        "respondent_id": 11, "answers": {"q1": "good"}})
    assert r.status_code == 409

    events = [e for e in fresh_env.events if e[0] == "survey.completed"]
    assert len(events) == 2
    assert "respondent_id" not in events[0][1]

    # Inactive survey rejects responses
    draft = client.post("/surveys", headers=HEADERS,
                        json={"title": "Draft"}).get_json()["id"]
    r = client.post(f"/surveys/{draft}/respond", headers=HEADERS,
                    json={"respondent_id": 1, "answers": {"q": "good"}})
    assert r.status_code == 409


def test_recommendation_requires_approval(client):
    # Client cannot force an auto-approved recommendation
    r = client.post("/recommendations", headers=HEADERS, json={
        "type": "development", "target_id": 8, "status": "approved",
        "recommendation": "Enroll in leadership course",
        "reasoning": "High potential", "confidence": 0.82})
    assert r.status_code == 201
    rec = r.get_json()
    assert rec["status"] == "pending"

    # Reviewing requires a human reviewer
    r = client.put(f"/recommendations/{rec['id']}", headers=HEADERS,
                   json={"decision": "approve"})
    assert r.status_code == 400
    assert client.get("/recommendations?status=pending",
                      headers=HEADERS).get_json()[0]["status"] == "pending"

    r = client.put(f"/recommendations/{rec['id']}", headers=HEADERS,
                   json={"decision": "approve", "reviewer_id": 2, "comment": "ok"})
    assert r.status_code == 200
    assert r.get_json()["status"] == "approved"
    assert r.get_json()["reviewed_by"] == 2

    # Decisions are final
    r = client.put(f"/recommendations/{rec['id']}", headers=HEADERS,
                   json={"decision": "reject", "reviewer_id": 2})
    assert r.status_code == 409

    # Invalid type rejected
    r = client.post("/recommendations", headers=HEADERS, json={
        "type": "bogus", "recommendation": "x"})
    assert r.status_code == 400


def test_recognitions(client):
    r = client.post("/recognitions", headers=HEADERS, json={
        "giver_id": 1, "receiver_id": 2, "message": "Great job!", "points": 10})
    assert r.status_code == 201
    r = client.post("/recognitions", headers=HEADERS, json={
        "giver_id": 1, "receiver_id": 1, "message": "me"})
    assert r.status_code == 400
    lst = client.get("/recognitions?receiver_id=2", headers=HEADERS).get_json()
    assert len(lst) == 1 and lst[0]["points"] == 10

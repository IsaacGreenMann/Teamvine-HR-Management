import random

import pytest

import models
from shared.auth import pseudonymize
from shared.models import get_db


def seed(db_path, dept, n, start=0, **overrides):
    """Insert n active employees through the real event pipeline."""
    import app as analytics_app
    models.init_db(db_path)
    for i in range(start, start + n):
        analytics_app.process_event(db_path, "employee.created", {
            "employee_id": 100000 + i,
            "department_code": dept,
            "position_level": overrides.get("position_level", "L2"),
            "age": overrides.get("age", 30),
            "annual_salary": overrides.get("annual_salary", 60000),
        }, f"seed-{dept}-{i}")
    return range(start, start + n)


def set_facts(db_path, pseudonym, **fields):
    conn = get_db(db_path)
    try:
        models.upsert_fact(conn, pseudonym, fields)
        conn.commit()
    finally:
        conn.close()


def test_dashboard_kpis(client, headers, db_path):
    seed(db_path, "ENG", 8)
    for i in range(8):
        set_facts(db_path, pseudonymize(100000 + i), absence_days=5,
                  overtime_hours=10, performance_rating=4.0, training_hours=20)
    # 2 leavers within the window -> turnover 2 / (8 + 2)
    for i in (50, 51):
        seed(db_path, "ENG", 1, start=i)
        set_facts(db_path, pseudonymize(100000 + i), is_terminated=1,
                  termination_reason="resignation")

    assert client.get("/analytics/dashboard").status_code == 401  # internal token required
    assert client.get("/health").get_json()["status"] == "healthy"

    data = client.get("/analytics/dashboard", headers=headers).get_json()
    assert data["headcount"]["total"] == 8
    assert data["headcount"]["by_department"][0]["count"] == 8
    assert data["turnover"]["rate_pct"] == 20.0
    assert data["absenteeism"]["avg_absence_days"] == 5.0
    assert data["absenteeism"]["absenteeism_rate_pct"] == pytest.approx(5 / 260 * 100, abs=0.01)
    assert data["recruitment_performance"] == {"available": False}
    # salary 60000 -> band C (62500 midpoint) * 1.25 overhead * 8 people
    assert data["labor_costs"]["estimated_annual_cost"] == pytest.approx(62500 * 1.25 * 8)
    assert data["productivity"]["avg_performance_rating"] == 4.0
    assert data["productivity"]["avg_training_hours"] == 20.0

    fc = client.get("/analytics/forecast", headers=headers).get_json()
    assert len(fc["forecast"]) == 12
    assert fc["forecast"][0]["headcount"] == pytest.approx(8, abs=0.01)


def test_attrition_prediction(client, headers, db_path):
    rnd = random.Random(7)
    leavers, stayers = [], []
    seed(db_path, "ENG", 60)
    for i in range(60):
        p = pseudonymize(100000 + i)
        if i < 20:  # leavers: short tenure, low rating, high absence/overtime
            set_facts(db_path, p, is_terminated=1, tenure_months=rnd.uniform(1, 10),
                      performance_rating=rnd.uniform(1, 2.5), absence_days=rnd.uniform(10, 20),
                      overtime_hours=rnd.uniform(40, 80), training_hours=rnd.uniform(0, 5))
            leavers.append(p)
        else:
            set_facts(db_path, p, tenure_months=rnd.uniform(36, 120),
                      performance_rating=rnd.uniform(3.5, 5), absence_days=rnd.uniform(0, 4),
                      overtime_hours=rnd.uniform(0, 15), training_hours=rnd.uniform(20, 50))
            stayers.append(p)
    # Two active employees who *look like* leavers
    seed(db_path, "ENG", 2, start=500)
    risky = [pseudonymize(100500), pseudonymize(100501)]
    for p in risky:
        set_facts(db_path, p, tenure_months=4, performance_rating=1.5, absence_days=15,
                  overtime_hours=60, training_hours=2)

    data = client.get("/analytics/attrition", headers=headers).get_json()
    assert data["model"]["type"] == "logistic_regression"
    assert data["model"]["train_accuracy"] > 0.9
    scores = {p["pseudonym"]: p["risk_score"] for p in data["predictions"]}
    assert set(scores) == set(stayers) | set(risky)  # only active employees scored
    assert all(0.0 <= s <= 1.0 for s in scores.values())
    assert min(scores[p] for p in risky) > max(scores[p] for p in stayers)
    assert data["predictions"][0]["pseudonym"] in risky  # sorted by risk desc


def test_scenario_simulation(client, headers, db_path):
    seed(db_path, "ENG", 10)  # 10 people, band C (62500) -> baseline cost 10*62500*1.25
    base_cost = 10 * 62500 * 1.25

    r = client.post("/analytics/scenario", headers=headers, json={
        "name": "Hire 5", "type": "hiring", "parameters": {"hires": 5}})
    assert r.status_code == 201
    out = r.get_json()["projected_impact"]
    assert out["headcount_after"] == 15
    assert out["annual_cost_delta"] == pytest.approx(5 * 62500 * 1.25)
    assert out["projected_annual_labor_cost"] == pytest.approx(base_cost + 5 * 62500 * 1.25)

    r = client.post("/analytics/scenario", headers=headers, json={
        "name": "Cut 20%", "type": "restructuring",
        "parameters": {"reduction_pct": 20, "severance_months": 3}})
    out = r.get_json()["projected_impact"]
    assert out["positions_eliminated"] == 2
    assert out["annual_savings"] == pytest.approx(2 * 62500 * 1.25)
    assert out["severance_cost"] == pytest.approx(2 * 62500 / 12 * 3)

    r = client.post("/analytics/scenario", headers=headers, json={
        "name": "Raise 4%", "type": "compensation", "parameters": {"raise_pct": 4}})
    assert r.get_json()["projected_impact"]["annual_cost_increase"] == pytest.approx(
        10 * 62500 * 0.04 * 1.25)

    r = client.post("/analytics/scenario", headers=headers, json={
        "name": "Attrition 15%", "type": "attrition", "parameters": {"target_rate_pct": 15}})
    assert r.get_json()["projected_impact"]["projected_leavers_per_year"] == pytest.approx(1.5)

    # validation
    assert client.post("/analytics/scenario", headers=headers, json={
        "name": "bad", "type": "magic", "parameters": {}}).status_code == 400
    assert client.post("/analytics/scenario", headers=headers, json={
        "name": "bad", "type": "hiring", "parameters": {}}).status_code == 400

    stored = client.get("/analytics/scenarios", headers=headers).get_json()["scenarios"]
    assert len(stored) == 4 and stored[-1]["name"] == "Hire 5"


def test_analytics_uses_pseudonyms(db_path):
    import app as analytics_app
    models.init_db(db_path)
    raw_id = 987654321
    events = [
        ("employee.created", {"employee_id": raw_id, "department_code": "HR",
                              "hire_date": "2022-01-15", "date_of_birth": "1990-05-01"}),
        ("performance.submitted", {"employee_id": raw_id, "rating": 4.5}),
        ("training.completed", {"employee_id": raw_id, "hours": 8}),
        ("payroll.completed", {"employee_id": raw_id, "annual_salary": 80000}),
    ]
    for i, (etype, data) in enumerate(events):
        assert analytics_app.process_event(db_path, etype, data, f"evt-{raw_id}-{i}")
    # duplicate delivery is idempotent (training hours not double counted)
    assert not analytics_app.process_event(db_path, "training.completed",
                                           {"employee_id": raw_id, "hours": 8},
                                           f"evt-{raw_id}-2")

    conn = get_db(db_path)
    try:
        rows = conn.execute("SELECT * FROM employee_facts").fetchall()
        assert len(rows) == 1
        row = dict(rows[0])
        assert row["pseudonym"] == pseudonymize(raw_id)
        assert row["pseudonym"] != str(raw_id)
        assert row["performance_rating"] == 4.5
        assert row["training_hours"] == 8
        assert row["salary_band"] == "D"
        assert row["age_bracket"] in ("25-34", "35-44")
        assert "employee_id" not in row
        cols = [c[1] for c in conn.execute("PRAGMA table_info(employee_facts)")]
        assert "employee_id" not in cols
        dump = "\n".join(conn.iterdump())
        assert str(raw_id) not in dump  # raw id absent from the entire database
    finally:
        conn.close()


def test_small_group_suppression(client, headers, db_path):
    seed(db_path, "ENG", 6)
    seed(db_path, "LEG", 4, start=6)  # < 5 -> must be suppressed
    for i in range(4):
        set_facts(db_path, pseudonymize(100000 + i), absence_days=30)  # ENG
    for i in range(6, 10):  # LEG
        set_facts(db_path, pseudonymize(100000 + i), absence_days=99, performance_rating=1)

    data = client.get("/analytics/dashboard", headers=headers).get_json()
    assert data["headcount"]["total"] == 10
    for section in ("headcount", "turnover", "absenteeism", "labor_costs", "productivity"):
        groups = {g["group"]: g for g in data[section]["by_department"]}
        assert groups["LEG"] == {"group": "LEG", "suppressed": True}
        assert groups["ENG"]["suppressed"] is False
    assert "99" not in str(data["absenteeism"]["by_department"])

    # whole-organisation suppression when fewer than 5 employees exist
    tiny_db = db_path + ".tiny"
    seed(tiny_db, "ENG", 3)
    import app as analytics_app
    tiny = analytics_app.create_app(tiny_db).test_client()
    t = tiny.get("/analytics/dashboard", headers=headers).get_json()
    for section in ("headcount", "turnover", "absenteeism", "labor_costs", "productivity"):
        assert t[section] == {"suppressed": True}
    assert tiny.get("/analytics/forecast", headers=headers).get_json()["suppressed"] is True

    # skill gaps with small populations are suppressed too
    r = client.post("/analytics/skills", headers=headers, json={"skill_gaps": [
        {"department_code": "ENG", "skill": "python", "required_level": 4,
         "current_level": 2.5, "employee_count": 6},
        {"department_code": "LEG", "skill": "contracts", "required_level": 4,
         "current_level": 1, "employee_count": 3}]})
    assert r.status_code == 201
    skills = {s["skill"]: s for s in
              client.get("/analytics/skills", headers=headers).get_json()["skill_gaps"]}
    assert skills["python"]["gap"] == 1.5 and skills["python"]["suppressed"] is False
    assert skills["contracts"] == {"department_code": "LEG", "skill": "contracts",
                                   "suppressed": True}

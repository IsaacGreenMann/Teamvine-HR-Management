"""Teamvine HRM - Talent microservice (recruitment, onboarding, performance, learning)."""
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

# Allow `from shared...` when run locally (Docker sets PYTHONPATH=/app)
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from flask import Flask, jsonify, request  # noqa: E402
from flask_cors import CORS  # noqa: E402

import models  # noqa: E402
from shared.auth import require_internal_token  # noqa: E402
from shared.events import EventBus  # noqa: E402

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("talent")

PORT = 5002
SERVICE_NAME = "talent"
ANONYMIZE_INTERVAL_SECONDS = int(os.environ.get("ANONYMIZE_INTERVAL_SECONDS", "3600"))

app = Flask(__name__)
CORS(app)

bus = EventBus(consumer_group="talent")

REQ_STATUSES = ("draft", "open", "in_progress", "filled", "cancelled")
APP_STAGES = ("applied", "screened", "interview_scheduled", "interviewed",
              "offered", "hired", "rejected")
INTERVIEW_TYPES = ("phone", "video", "onsite", "technical")
REVIEW_TYPES = ("self", "manager", "peer", "360")
REVIEW_STATUSES = ("draft", "submitted", "acknowledged")
READINESS = ("ready_now", "ready_1_2_years", "ready_3_5_years")
RISK = ("low", "medium", "high")


# --------------------------------------------------------------------------
# Generic helpers
# --------------------------------------------------------------------------
def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def err(message, status=400):
    return jsonify({"error": message}), status


def body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def publish(event_type: str, data: dict):
    """Publish an event; never let an event-bus failure break the request."""
    try:
        return bus.publish(event_type, data)
    except Exception as e:  # pragma: no cover - defensive
        logger.error("publish %s failed: %s", event_type, e)
        return None


def to_list(value):
    """Normalise a skills-like value (list or comma/newline separated string) to list[str]."""
    if value is None:
        return []
    if isinstance(value, str):
        value = [v for v in re.split(r"[,;\n]", value)]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(v).strip() for v in value if str(v).strip()]


def dumps(value) -> str:
    return json.dumps(value)


def insert_row(conn, table, data, columns):
    cols = [c for c in columns if c in data]
    sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"
    cur = conn.execute(sql, [data[c] for c in cols])
    return cur.lastrowid


def update_row(conn, table, row_id, data, columns):
    cols = [c for c in columns if c in data]
    if not cols:
        return
    sql = f"UPDATE {table} SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ?"
    conn.execute(sql, [data[c] for c in cols] + [row_id])


def fetch_one(conn, table, row_id):
    return models.decode_row(
        table, conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone()
    )


def fetch_all(conn, table, where="", params=(), order="id"):
    sql = f"SELECT * FROM {table} {where} ORDER BY {order}"
    return models.decode_rows(table, conn.execute(sql, params).fetchall())


def filters_from_args(allowed):
    """Build WHERE clause from query args limited to `allowed` columns."""
    clauses, params = [], []
    for col in allowed:
        val = request.args.get(col)
        if val is not None and val != "":
            clauses.append(f"{col} = ?")
            params.append(val)
    return (("WHERE " + " AND ".join(clauses)) if clauses else ""), params


# --------------------------------------------------------------------------
# CV screening
# --------------------------------------------------------------------------
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9+#.\-]*")


def tokenize(text) -> set:
    """Lower-case tokenisation preserving tech tokens like c++, c#, node.js."""
    if not text:
        return set()
    tokens = set()
    for t in _TOKEN_RE.findall(str(text).lower()):
        t = t.rstrip(".-")
        if t:
            tokens.add(t)
    return tokens


def screen_cv(required_skills, preferred_skills, cv_text, candidate_skills):
    """
    Compute overlap between requisition skills and the candidate's CV text / skills.
    A required skill (possibly multi-word) matches when all of its tokens appear in
    the candidate token set. match_score = matched / required * 100.
    """
    required = to_list(required_skills)
    preferred = to_list(preferred_skills)
    cand_tokens = tokenize(cv_text) | tokenize(" ".join(to_list(candidate_skills)))

    def split(skills):
        matched, missing = [], []
        for s in skills:
            toks = tokenize(s)
            (matched if toks and toks <= cand_tokens else missing).append(s)
        return matched, missing

    matched, missing = split(required)
    pmatched, pmissing = split(preferred)
    score = round(len(matched) / len(required) * 100, 2) if required else 100.0
    pscore = round(len(pmatched) / len(preferred) * 100, 2) if preferred else None
    return {
        "match_score": score,
        "match_percentage": score,
        "matched_skills": matched,
        "missing_skills": missing,
        "preferred_match_score": pscore,
        "preferred_matched_skills": pmatched,
    }


# --------------------------------------------------------------------------
# Candidate data retention (GDPR-style anonymisation)
# --------------------------------------------------------------------------
def anonymize_expired_candidates(conn=None) -> int:
    """Clear PII for candidates whose anonymize_after date has passed."""
    own = conn is None
    conn = conn or models.get_conn()
    try:
        rows = conn.execute(
            "SELECT id FROM candidates WHERE anonymized = 0 AND anonymize_after IS NOT NULL "
            "AND anonymize_after != '' AND anonymize_after <= ?",
            (now_iso(),),
        ).fetchall()
        for r in rows:
            cid = r["id"]
            conn.execute(
                "UPDATE candidates SET first_name = 'Anonymized', last_name = 'Candidate', "
                "email = ?, phone = NULL, cv_text = NULL, skills = '[]', anonymized = 1 "
                "WHERE id = ?",
                (f"anonymized-{cid}@anonymized.invalid", cid),
            )
        if rows:
            conn.commit()
            logger.info("Anonymized %d expired candidates", len(rows))
        return len(rows)
    finally:
        if own:
            conn.close()


def _anonymizer_loop():
    while True:
        try:
            anonymize_expired_candidates()
        except Exception as e:
            logger.error("Anonymizer error: %s", e)
        time.sleep(ANONYMIZE_INTERVAL_SECONDS)


# --------------------------------------------------------------------------
# Health
# --------------------------------------------------------------------------
@app.route("/health")
def health():
    """Public health check for Docker/orchestration (no internal token required)."""
    return jsonify({"status": "healthy", "service": SERVICE_NAME, "port": PORT})


# --------------------------------------------------------------------------
# Job requisitions
# --------------------------------------------------------------------------
REQ_COLS = ["title", "department_id", "position_id", "description", "required_skills",
            "preferred_skills", "min_experience_years", "employment_type", "status",
            "created_by", "created_at", "closed_at"]


def _prep_requisition(data, partial=False):
    out = {k: data[k] for k in REQ_COLS if k in data and k not in ("created_at",)}
    for f in ("required_skills", "preferred_skills"):
        if f in data:
            out[f] = dumps(to_list(data[f]))
    return out


@app.route("/requisitions", methods=["GET"])
@require_internal_token
def list_requisitions():
    where, params = filters_from_args(["status", "department_id", "position_id",
                                       "employment_type", "created_by"])
    with models.get_conn() as conn:
        return jsonify(fetch_all(conn, "job_requisitions", where, params, "id DESC"))


@app.route("/requisitions", methods=["POST"])
@require_internal_token
def create_requisition():
    data = body()
    if not str(data.get("title", "")).strip():
        return err("title is required")
    status = data.get("status", "draft")
    if status not in REQ_STATUSES:
        return err(f"status must be one of {REQ_STATUSES}")
    row = _prep_requisition(data)
    row.setdefault("status", "draft")
    if row["status"] in ("filled", "cancelled"):
        row["closed_at"] = now_iso()
    conn = models.get_conn()
    try:
        rid = insert_row(conn, "job_requisitions", row, REQ_COLS)
        conn.commit()
        return jsonify(fetch_one(conn, "job_requisitions", rid)), 201
    finally:
        conn.close()


@app.route("/requisitions/<int:rid>", methods=["GET"])
@require_internal_token
def get_requisition(rid):
    with models.get_conn() as conn:
        row = fetch_one(conn, "job_requisitions", rid)
        if not row:
            return err("Requisition not found", 404)
        return jsonify(row)


@app.route("/requisitions/<int:rid>", methods=["PUT"])
@require_internal_token
def update_requisition(rid):
    data = body()
    if "status" in data and data["status"] not in REQ_STATUSES:
        return err(f"status must be one of {REQ_STATUSES}")
    if "title" in data and not str(data["title"]).strip():
        return err("title cannot be empty")
    conn = models.get_conn()
    try:
        existing = fetch_one(conn, "job_requisitions", rid)
        if not existing:
            return err("Requisition not found", 404)
        row = _prep_requisition(data)
        if row.get("status") in ("filled", "cancelled") and not existing["closed_at"]:
            row["closed_at"] = now_iso()
        elif row.get("status") in ("draft", "open", "in_progress"):
            row["closed_at"] = None
        update_row(conn, "job_requisitions", rid, row, REQ_COLS)
        conn.commit()
        return jsonify(fetch_one(conn, "job_requisitions", rid))
    finally:
        conn.close()


@app.route("/requisitions/<int:rid>", methods=["DELETE"])
@require_internal_token
def delete_requisition(rid):
    """Hard delete drafts without applications; otherwise cancel (keeps history)."""
    conn = models.get_conn()
    try:
        existing = fetch_one(conn, "job_requisitions", rid)
        if not existing:
            return err("Requisition not found", 404)
        n_apps = conn.execute(
            "SELECT COUNT(*) FROM applications WHERE requisition_id = ?", (rid,)
        ).fetchone()[0]
        if existing["status"] == "draft" and n_apps == 0:
            conn.execute("DELETE FROM job_requisitions WHERE id = ?", (rid,))
            conn.commit()
            return jsonify({"deleted": True, "id": rid})
        conn.execute(
            "UPDATE job_requisitions SET status = 'cancelled', closed_at = ? WHERE id = ?",
            (now_iso(), rid),
        )
        conn.commit()
        return jsonify({"deleted": False, "cancelled": True,
                        "requisition": fetch_one(conn, "job_requisitions", rid)})
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Candidates
# --------------------------------------------------------------------------
CAND_COLS = ["first_name", "last_name", "email", "phone", "cv_text", "skills",
             "experience_years", "source", "status", "applied_at", "anonymize_after"]
DEFAULT_RETENTION_DAYS = int(os.environ.get("CANDIDATE_RETENTION_DAYS", "365"))


def _prep_candidate(data):
    out = {k: data[k] for k in CAND_COLS if k in data}
    if "skills" in data:
        out["skills"] = dumps(to_list(data["skills"]))
    if "email" in out and out["email"]:
        out["email"] = str(out["email"]).strip().lower()
    return out


@app.route("/candidates", methods=["GET"])
@require_internal_token
def list_candidates():
    where, params = filters_from_args(["status", "source", "email"])
    conn = models.get_conn()
    try:
        anonymize_expired_candidates(conn)
        return jsonify(fetch_all(conn, "candidates", where, params, "id DESC"))
    finally:
        conn.close()


@app.route("/candidates", methods=["POST"])
@require_internal_token
def create_candidate():
    data = body()
    for f in ("first_name", "last_name", "email"):
        if not str(data.get(f, "")).strip():
            return err(f"{f} is required")
    row = _prep_candidate(data)
    row.setdefault("anonymize_after",
                   (datetime.now(timezone.utc) + timedelta(days=DEFAULT_RETENTION_DAYS))
                   .strftime("%Y-%m-%dT%H:%M:%SZ"))
    conn = models.get_conn()
    try:
        if conn.execute("SELECT 1 FROM candidates WHERE email = ?",
                        (row["email"],)).fetchone():
            return err("A candidate with this email already exists", 409)
        cid = insert_row(conn, "candidates", row, CAND_COLS)
        req_id = data.get("requisition_id")
        if req_id is not None:
            if not fetch_one(conn, "job_requisitions", req_id):
                conn.rollback()
                return err("Requisition not found", 404)
            conn.execute(
                "INSERT INTO applications (candidate_id, requisition_id) VALUES (?, ?)",
                (cid, req_id),
            )
        conn.commit()
        return jsonify(fetch_one(conn, "candidates", cid)), 201
    finally:
        conn.close()


@app.route("/candidates/<int:cid>", methods=["GET"])
@require_internal_token
def get_candidate(cid):
    conn = models.get_conn()
    try:
        anonymize_expired_candidates(conn)
        row = fetch_one(conn, "candidates", cid)
        if not row:
            return err("Candidate not found", 404)
        row["applications"] = fetch_all(conn, "applications", "WHERE candidate_id = ?", (cid,))
        return jsonify(row)
    finally:
        conn.close()


@app.route("/candidates/<int:cid>", methods=["PUT"])
@require_internal_token
def update_candidate(cid):
    data = body()
    conn = models.get_conn()
    try:
        anonymize_expired_candidates(conn)
        existing = fetch_one(conn, "candidates", cid)
        if not existing:
            return err("Candidate not found", 404)
        if existing["anonymized"]:
            return err("Candidate has been anonymized and can no longer be modified", 409)
        row = _prep_candidate(data)
        if "email" in row and row["email"] != existing["email"] and conn.execute(
                "SELECT 1 FROM candidates WHERE email = ? AND id != ?",
                (row["email"], cid)).fetchone():
            return err("A candidate with this email already exists", 409)
        update_row(conn, "candidates", cid, row, CAND_COLS)
        conn.commit()
        return jsonify(fetch_one(conn, "candidates", cid))
    finally:
        conn.close()


@app.route("/candidates/<int:cid>", methods=["DELETE"])
@require_internal_token
def delete_candidate(cid):
    conn = models.get_conn()
    try:
        if not fetch_one(conn, "candidates", cid):
            return err("Candidate not found", 404)
        conn.execute("DELETE FROM candidates WHERE id = ?", (cid,))
        conn.commit()
        return jsonify({"deleted": True, "id": cid})
    finally:
        conn.close()


@app.route("/candidates/<int:cid>/screen", methods=["POST"])
@require_internal_token
def screen_candidate(cid):
    """Match candidate CV/skills against a requisition's required skills."""
    data = body()
    req_id = data.get("requisition_id")
    if req_id is None:
        return err("requisition_id is required")
    conn = models.get_conn()
    try:
        anonymize_expired_candidates(conn)
        cand = fetch_one(conn, "candidates", cid)
        if not cand:
            return err("Candidate not found", 404)
        if cand["anonymized"]:
            return err("Candidate has been anonymized; cannot screen", 409)
        req = fetch_one(conn, "job_requisitions", req_id)
        if not req:
            return err("Requisition not found", 404)

        result = screen_cv(req["required_skills"], req["preferred_skills"],
                           cand["cv_text"], cand["skills"])
        result["meets_min_experience"] = (
            (cand["experience_years"] or 0) >= (req["min_experience_years"] or 0)
        )
        result["candidate_id"] = cid
        result["requisition_id"] = req_id

        now = now_iso()
        app_row = conn.execute(
            "SELECT * FROM applications WHERE candidate_id = ? AND requisition_id = ?",
            (cid, req_id),
        ).fetchone()
        if app_row:
            new_stage = "screened" if app_row["stage"] == "applied" else app_row["stage"]
            conn.execute(
                "UPDATE applications SET cv_match_score = ?, stage = ?, updated_at = ? "
                "WHERE id = ?",
                (result["match_score"], new_stage, now, app_row["id"]),
            )
            app_id = app_row["id"]
        else:
            app_id = conn.execute(
                "INSERT INTO applications (candidate_id, requisition_id, stage, "
                "cv_match_score, created_at, updated_at) VALUES (?, ?, 'screened', ?, ?, ?)",
                (cid, req_id, result["match_score"], now, now),
            ).lastrowid
        conn.commit()
        result["application_id"] = app_id
        return jsonify(result)
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Applications
# --------------------------------------------------------------------------
@app.route("/applications", methods=["GET"])
@require_internal_token
def list_applications():
    where, params = filters_from_args(["candidate_id", "requisition_id", "stage"])
    with models.get_conn() as conn:
        return jsonify(fetch_all(conn, "applications", where, params, "id DESC"))


@app.route("/applications", methods=["POST"])
@require_internal_token
def create_application():
    data = body()
    cid, rid = data.get("candidate_id"), data.get("requisition_id")
    if cid is None or rid is None:
        return err("candidate_id and requisition_id are required")
    conn = models.get_conn()
    try:
        if not fetch_one(conn, "candidates", cid):
            return err("Candidate not found", 404)
        if not fetch_one(conn, "job_requisitions", rid):
            return err("Requisition not found", 404)
        if conn.execute("SELECT 1 FROM applications WHERE candidate_id=? AND requisition_id=?",
                        (cid, rid)).fetchone():
            return err("Application already exists", 409)
        aid = conn.execute(
            "INSERT INTO applications (candidate_id, requisition_id, notes) VALUES (?, ?, ?)",
            (cid, rid, data.get("notes")),
        ).lastrowid
        conn.commit()
        return jsonify(fetch_one(conn, "applications", aid)), 201
    finally:
        conn.close()


@app.route("/applications/<int:aid>", methods=["GET"])
@require_internal_token
def get_application(aid):
    with models.get_conn() as conn:
        row = fetch_one(conn, "applications", aid)
        if not row:
            return err("Application not found", 404)
        row["interviews"] = fetch_all(conn, "interviews", "WHERE application_id = ?", (aid,))
        return jsonify(row)


@app.route("/applications/<int:aid>", methods=["PUT"])
@require_internal_token
def update_application(aid):
    data = body()
    if "stage" in data and data["stage"] not in APP_STAGES:
        return err(f"stage must be one of {APP_STAGES}")
    conn = models.get_conn()
    try:
        existing = fetch_one(conn, "applications", aid)
        if not existing:
            return err("Application not found", 404)
        sets, params = [], []
        for col in ("stage", "notes", "cv_match_score"):
            if col in data:
                sets.append(f"{col} = ?")
                params.append(data[col])
        sets.append("updated_at = ?")
        params.append(now_iso())
        conn.execute(f"UPDATE applications SET {', '.join(sets)} WHERE id = ?",
                     params + [aid])

        newly_hired = data.get("stage") == "hired" and existing["stage"] != "hired"
        event = None
        if newly_hired:
            cand = fetch_one(conn, "candidates", existing["candidate_id"])
            req = fetch_one(conn, "job_requisitions", existing["requisition_id"])
            conn.execute("UPDATE candidates SET status = 'hired', anonymize_after = NULL "
                         "WHERE id = ?", (existing["candidate_id"],))
            conn.execute("UPDATE job_requisitions SET status = 'filled', closed_at = ? "
                         "WHERE id = ?", (now_iso(), existing["requisition_id"]))
            event = {
                "application_id": aid,
                "candidate_id": cand["id"],
                "requisition_id": req["id"],
                "first_name": cand["first_name"],
                "last_name": cand["last_name"],
                "email": cand["email"],
                "phone": cand["phone"],
                "title": req["title"],
                "department_id": req["department_id"],
                "position_id": req["position_id"],
                "employment_type": req["employment_type"],
                "start_date": data.get("start_date"),
                "hired_at": now_iso(),
            }
        elif data.get("stage") == "rejected":
            pass
        conn.commit()
        result = fetch_one(conn, "applications", aid)
    finally:
        conn.close()
    if event:
        publish("candidate.hired", event)
    return jsonify(result)


# --------------------------------------------------------------------------
# Interviews
# --------------------------------------------------------------------------
INTERVIEW_COLS = ["application_id", "interviewer_id", "scheduled_at", "duration_minutes",
                  "type", "feedback", "rating", "status"]


def _valid_rating(r):
    return r is None or (isinstance(r, int) and not isinstance(r, bool) and 1 <= r <= 5)


@app.route("/interviews", methods=["GET"])
@require_internal_token
def list_interviews():
    where, params = filters_from_args(["application_id", "interviewer_id", "status", "type"])
    with models.get_conn() as conn:
        return jsonify(fetch_all(conn, "interviews", where, params, "scheduled_at"))


@app.route("/interviews", methods=["POST"])
@require_internal_token
def create_interview():
    data = body()
    if data.get("application_id") is None:
        return err("application_id is required")
    if data.get("type", "video") not in INTERVIEW_TYPES:
        return err(f"type must be one of {INTERVIEW_TYPES}")
    if not _valid_rating(data.get("rating")):
        return err("rating must be an integer between 1 and 5")
    conn = models.get_conn()
    try:
        application = fetch_one(conn, "applications", data["application_id"])
        if not application:
            return err("Application not found", 404)
        row = {k: data[k] for k in INTERVIEW_COLS if k in data}
        iid = insert_row(conn, "interviews", row, INTERVIEW_COLS)
        if application["stage"] in ("applied", "screened"):
            conn.execute("UPDATE applications SET stage = 'interview_scheduled', "
                         "updated_at = ? WHERE id = ?", (now_iso(), application["id"]))
        conn.commit()
        return jsonify(fetch_one(conn, "interviews", iid)), 201
    finally:
        conn.close()


@app.route("/interviews/<int:iid>", methods=["GET"])
@require_internal_token
def get_interview(iid):
    with models.get_conn() as conn:
        row = fetch_one(conn, "interviews", iid)
        return jsonify(row) if row else err("Interview not found", 404)


@app.route("/interviews/<int:iid>", methods=["PUT"])
@require_internal_token
def update_interview(iid):
    data = body()
    if "type" in data and data["type"] not in INTERVIEW_TYPES:
        return err(f"type must be one of {INTERVIEW_TYPES}")
    if not _valid_rating(data.get("rating")):
        return err("rating must be an integer between 1 and 5")
    data.pop("application_id", None)
    conn = models.get_conn()
    try:
        existing = fetch_one(conn, "interviews", iid)
        if not existing:
            return err("Interview not found", 404)
        update_row(conn, "interviews", iid, data, INTERVIEW_COLS)
        if data.get("status") == "completed":
            conn.execute("UPDATE applications SET stage = 'interviewed', updated_at = ? "
                         "WHERE id = ? AND stage IN ('applied','screened','interview_scheduled')",
                         (now_iso(), existing["application_id"]))
        conn.commit()
        return jsonify(fetch_one(conn, "interviews", iid))
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Onboarding / offboarding
# --------------------------------------------------------------------------
ONBOARDING_TEMPLATE = [
    # (task, department, assigned_to, due offset days)
    ("IT access setup (accounts, email, VPN)", "IT", "it_support", 0),
    ("Desk and equipment assignment", "Facilities", "facilities", 0),
    ("Orientation session", "HR", "hr_onboarding", 1),
    ("Paperwork completion (contract, tax and bank forms)", "HR", "hr_admin", 3),
]

OFFBOARDING_TEMPLATE = [
    ("Revoke IT access and disable accounts", "IT", "it_support", 0),
    ("Return equipment and access badge", "Facilities", "facilities", 0),
    ("Knowledge transfer and handover", "Management", "manager", 5),
    ("Exit interview", "HR", "hr_onboarding", 3),
    ("Final paperwork and clearance", "HR", "hr_admin", 5),
]


def _parse_date(value):
    if not value:
        return datetime.now(timezone.utc).date()
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except ValueError:
        return datetime.now(timezone.utc).date()


def create_checklist(employee_id, checklist_type, template, start_date=None):
    """Create checklist tasks for an employee. Idempotent per (employee, type)."""
    base = _parse_date(start_date)
    conn = models.get_conn()
    try:
        if conn.execute(
            "SELECT 1 FROM onboarding_checklists WHERE employee_id = ? AND checklist_type = ?",
            (employee_id, checklist_type),
        ).fetchone():
            return []
        for task, dept, assignee, offset in template:
            conn.execute(
                "INSERT INTO onboarding_checklists (employee_id, checklist_type, task, "
                "department, assigned_to, due_date) VALUES (?, ?, ?, ?, ?, ?)",
                (employee_id, checklist_type, task, dept, assignee,
                 (base + timedelta(days=offset)).isoformat()),
            )
        conn.commit()
        return fetch_all(conn, "onboarding_checklists",
                         "WHERE employee_id = ? AND checklist_type = ?",
                         (employee_id, checklist_type))
    finally:
        conn.close()


def _employee_id_from(data):
    return data.get("employee_id", data.get("id"))


def handle_employee_created(data, event_id=None):
    emp_id = _employee_id_from(data or {})
    if emp_id is None:
        logger.warning("employee.created without employee_id: %s", data)
        return
    create_checklist(emp_id, "onboarding", ONBOARDING_TEMPLATE,
                     data.get("start_date") or data.get("hire_date"))


def handle_employee_terminated(data, event_id=None):
    emp_id = _employee_id_from(data or {})
    if emp_id is None:
        logger.warning("employee.terminated without employee_id: %s", data)
        return
    create_checklist(emp_id, "offboarding", OFFBOARDING_TEMPLATE,
                     data.get("termination_date") or data.get("last_working_day"))


bus.on("employee.created", handle_employee_created)
bus.on("employee.terminated", handle_employee_terminated)


@app.route("/onboarding/<int:employee_id>", methods=["GET"])
@require_internal_token
def get_onboarding(employee_id):
    ctype = request.args.get("type")
    where, params = "WHERE employee_id = ?", [employee_id]
    if ctype:
        where += " AND checklist_type = ?"
        params.append(ctype)
    with models.get_conn() as conn:
        tasks = fetch_all(conn, "onboarding_checklists", where, params)
    for t in tasks:
        t["completed"] = bool(t["completed"])
    done = sum(1 for t in tasks if t["completed"])
    return jsonify({
        "employee_id": employee_id,
        "tasks": tasks,
        "total": len(tasks),
        "completed": done,
        "progress_percent": round(done / len(tasks) * 100, 2) if tasks else 0.0,
    })


@app.route("/onboarding/<int:employee_id>", methods=["POST"])
@require_internal_token
def create_onboarding(employee_id):
    """Manually generate a checklist (type: onboarding | offboarding)."""
    data = body()
    ctype = data.get("type", "onboarding")
    if ctype not in ("onboarding", "offboarding"):
        return err("type must be onboarding or offboarding")
    template = ONBOARDING_TEMPLATE if ctype == "onboarding" else OFFBOARDING_TEMPLATE
    tasks = create_checklist(employee_id, ctype, template, data.get("start_date"))
    return jsonify({"employee_id": employee_id, "created": len(tasks), "tasks": tasks}), (
        201 if tasks else 200)


@app.route("/onboarding/tasks/<int:task_id>", methods=["PUT"])
@require_internal_token
def update_onboarding_task(task_id):
    data = body()
    conn = models.get_conn()
    try:
        row = fetch_one(conn, "onboarding_checklists", task_id)
        if not row:
            return err("Task not found", 404)
        completed = bool(data.get("completed", True))
        conn.execute(
            "UPDATE onboarding_checklists SET completed = ?, completed_at = ? WHERE id = ?",
            (1 if completed else 0, now_iso() if completed else None, task_id),
        )
        conn.commit()
        out = fetch_one(conn, "onboarding_checklists", task_id)
        out["completed"] = bool(out["completed"])
        return jsonify(out)
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Performance reviews
# --------------------------------------------------------------------------
REVIEW_COLS = ["employee_id", "reviewer_id", "review_period", "type", "kpi_scores",
               "okr_progress", "overall_rating", "strengths", "areas_for_improvement",
               "comments", "status", "submitted_at"]


def _validate_review(data):
    if "type" in data and data["type"] not in REVIEW_TYPES:
        return f"type must be one of {REVIEW_TYPES}"
    if "status" in data and data["status"] not in REVIEW_STATUSES:
        return f"status must be one of {REVIEW_STATUSES}"
    r = data.get("overall_rating")
    if r is not None and (isinstance(r, bool) or not isinstance(r, (int, float))
                          or not 1 <= r <= 5):
        return "overall_rating must be a number between 1 and 5"
    for f in ("kpi_scores", "okr_progress"):
        if f in data and not isinstance(data[f], (dict, list)):
            return f"{f} must be a JSON object or list"
    return None


def _prep_review(data):
    out = {k: data[k] for k in REVIEW_COLS if k in data and k != "submitted_at"}
    for f in ("kpi_scores", "okr_progress"):
        if f in out:
            out[f] = dumps(out[f])
    return out


def _review_event(review):
    return {
        "review_id": review["id"],
        "employee_id": review["employee_id"],
        "reviewer_id": review["reviewer_id"],
        "review_period": review["review_period"],
        "type": review["type"],
        "overall_rating": review["overall_rating"],
        "submitted_at": review["submitted_at"],
    }


@app.route("/performance", methods=["GET"])
@require_internal_token
def list_reviews():
    where, params = filters_from_args(["employee_id", "reviewer_id", "type", "status",
                                       "review_period"])
    with models.get_conn() as conn:
        return jsonify(fetch_all(conn, "performance_reviews", where, params, "id DESC"))


@app.route("/performance", methods=["POST"])
@require_internal_token
def create_review():
    data = body()
    if data.get("employee_id") is None:
        return err("employee_id is required")
    msg = _validate_review(data)
    if msg:
        return err(msg)
    row = _prep_review(data)
    submitted = row.get("status") == "submitted"
    if submitted:
        row["submitted_at"] = now_iso()
    conn = models.get_conn()
    try:
        rid = insert_row(conn, "performance_reviews", row, REVIEW_COLS)
        conn.commit()
        review = fetch_one(conn, "performance_reviews", rid)
    finally:
        conn.close()
    if submitted:
        publish("performance.submitted", _review_event(review))
    return jsonify(review), 201


@app.route("/performance/<int:rid>", methods=["GET"])
@require_internal_token
def get_review(rid):
    with models.get_conn() as conn:
        row = fetch_one(conn, "performance_reviews", rid)
        return jsonify(row) if row else err("Review not found", 404)


@app.route("/performance/<int:rid>", methods=["PUT"])
@require_internal_token
def update_review(rid):
    data = body()
    msg = _validate_review(data)
    if msg:
        return err(msg)
    conn = models.get_conn()
    try:
        existing = fetch_one(conn, "performance_reviews", rid)
        if not existing:
            return err("Review not found", 404)
        row = _prep_review(data)
        row.pop("employee_id", None)
        newly_submitted = row.get("status") == "submitted" and existing["status"] == "draft"
        if newly_submitted:
            row["submitted_at"] = now_iso()
        update_row(conn, "performance_reviews", rid, row, REVIEW_COLS)
        conn.commit()
        review = fetch_one(conn, "performance_reviews", rid)
    finally:
        conn.close()
    if newly_submitted:
        publish("performance.submitted", _review_event(review))
    return jsonify(review)


# --------------------------------------------------------------------------
# Training
# --------------------------------------------------------------------------
PROGRAM_COLS = ["title", "description", "category", "provider", "duration_hours", "mandatory"]


@app.route("/training", methods=["GET"])
@require_internal_token
def list_training():
    where, params = filters_from_args(["category", "provider", "mandatory"])
    with models.get_conn() as conn:
        return jsonify(fetch_all(conn, "training_programs", where, params))


@app.route("/training", methods=["POST"])
@require_internal_token
def create_training():
    data = body()
    if not str(data.get("title", "")).strip():
        return err("title is required")
    row = {k: data[k] for k in PROGRAM_COLS if k in data}
    if "mandatory" in row:
        row["mandatory"] = 1 if row["mandatory"] else 0
    conn = models.get_conn()
    try:
        pid = insert_row(conn, "training_programs", row, PROGRAM_COLS)
        conn.commit()
        return jsonify(fetch_one(conn, "training_programs", pid)), 201
    finally:
        conn.close()


@app.route("/training/<int:pid>", methods=["GET"])
@require_internal_token
def get_training(pid):
    with models.get_conn() as conn:
        row = fetch_one(conn, "training_programs", pid)
        if not row:
            return err("Training program not found", 404)
        row["enrollments"] = fetch_all(conn, "employee_trainings", "WHERE program_id = ?",
                                       (pid,))
        return jsonify(row)


@app.route("/training/<int:pid>/enroll", methods=["POST"])
@require_internal_token
def enroll_training(pid):
    data = body()
    emp_id = data.get("employee_id")
    if emp_id is None:
        return err("employee_id is required")
    conn = models.get_conn()
    try:
        if not fetch_one(conn, "training_programs", pid):
            return err("Training program not found", 404)
        if conn.execute("SELECT 1 FROM employee_trainings WHERE employee_id = ? "
                        "AND program_id = ?", (emp_id, pid)).fetchone():
            return err("Employee already enrolled in this program", 409)
        eid = conn.execute(
            "INSERT INTO employee_trainings (employee_id, program_id) VALUES (?, ?)",
            (emp_id, pid),
        ).lastrowid
        conn.commit()
        return jsonify(fetch_one(conn, "employee_trainings", eid)), 201
    finally:
        conn.close()


def _complete_enrollment(conn, enrollment, score=None):
    program = fetch_one(conn, "training_programs", enrollment["program_id"])
    completed_at = now_iso()
    conn.execute(
        "UPDATE employee_trainings SET status = 'completed', completed_at = ?, score = ? "
        "WHERE id = ?", (completed_at, score, enrollment["id"]))
    conn.commit()
    return {
        "enrollment_id": enrollment["id"],
        "employee_id": enrollment["employee_id"],
        "program_id": enrollment["program_id"],
        "title": program["title"] if program else None,
        "category": program["category"] if program else None,
        "duration_hours": program["duration_hours"] if program else None,
        "mandatory": bool(program["mandatory"]) if program else False,
        "score": score,
        "completed_at": completed_at,
    }


@app.route("/training/<int:pid>/complete", methods=["POST"])
@require_internal_token
def complete_training(pid):
    data = body()
    emp_id = data.get("employee_id")
    if emp_id is None:
        return err("employee_id is required")
    conn = models.get_conn()
    try:
        enr = models.row_to_dict(
            conn.execute("SELECT * FROM employee_trainings WHERE employee_id = ? "
                         "AND program_id = ?", (emp_id, pid)).fetchone())
        if not enr:
            return err("Enrollment not found", 404)
        if enr["status"] == "completed":
            return err("Training already completed", 409)
        event = _complete_enrollment(conn, enr, data.get("score"))
        result = fetch_one(conn, "employee_trainings", enr["id"])
    finally:
        conn.close()
    publish("training.completed", event)
    return jsonify(result)


@app.route("/training/enrollments", methods=["GET"])
@require_internal_token
def list_enrollments():
    where, params = filters_from_args(["employee_id", "program_id", "status"])
    with models.get_conn() as conn:
        return jsonify(fetch_all(conn, "employee_trainings", where, params))


# --------------------------------------------------------------------------
# Competencies, career paths, succession plans
# --------------------------------------------------------------------------
COMP_COLS = ["name", "description", "category", "proficiency_levels"]
PATH_COLS = ["name", "description", "from_position_id", "to_position_id",
             "required_competencies", "required_training", "typical_years"]
SUCC_COLS = ["position_id", "incumbent_id", "successor_id", "readiness", "risk_of_loss",
             "notes", "status"]


@app.route("/competencies", methods=["GET"])
@require_internal_token
def list_competencies():
    where, params = filters_from_args(["category", "name"])
    with models.get_conn() as conn:
        return jsonify(fetch_all(conn, "competencies", where, params))


@app.route("/competencies", methods=["POST"])
@require_internal_token
def create_competency():
    data = body()
    if not str(data.get("name", "")).strip():
        return err("name is required")
    row = {k: data[k] for k in COMP_COLS if k in data}
    if "proficiency_levels" in row:
        row["proficiency_levels"] = dumps(row["proficiency_levels"])
    conn = models.get_conn()
    try:
        if conn.execute("SELECT 1 FROM competencies WHERE name = ?",
                        (row["name"],)).fetchone():
            return err("Competency already exists", 409)
        cid = insert_row(conn, "competencies", row, COMP_COLS)
        conn.commit()
        return jsonify(fetch_one(conn, "competencies", cid)), 201
    finally:
        conn.close()


@app.route("/career-paths", methods=["GET"])
@require_internal_token
def list_career_paths():
    where, params = filters_from_args(["from_position_id", "to_position_id"])
    with models.get_conn() as conn:
        return jsonify(fetch_all(conn, "career_paths", where, params))


@app.route("/career-paths", methods=["POST"])
@require_internal_token
def create_career_path():
    data = body()
    if not str(data.get("name", "")).strip():
        return err("name is required")
    row = {k: data[k] for k in PATH_COLS if k in data}
    for f in ("required_competencies", "required_training"):
        if f in row:
            row[f] = dumps(row[f])
    conn = models.get_conn()
    try:
        pid = insert_row(conn, "career_paths", row, PATH_COLS)
        conn.commit()
        return jsonify(fetch_one(conn, "career_paths", pid)), 201
    finally:
        conn.close()


@app.route("/succession", methods=["GET"])
@require_internal_token
def list_succession():
    where, params = filters_from_args(["position_id", "incumbent_id", "successor_id",
                                       "readiness", "risk_of_loss", "status"])
    with models.get_conn() as conn:
        return jsonify(fetch_all(conn, "succession_plans", where, params))


@app.route("/succession", methods=["POST"])
@require_internal_token
def create_succession():
    data = body()
    if data.get("position_id") is None:
        return err("position_id is required")
    if data.get("readiness", "ready_1_2_years") not in READINESS:
        return err(f"readiness must be one of {READINESS}")
    if data.get("risk_of_loss", "low") not in RISK:
        return err(f"risk_of_loss must be one of {RISK}")
    row = {k: data[k] for k in SUCC_COLS if k in data}
    conn = models.get_conn()
    try:
        sid = insert_row(conn, "succession_plans", row, SUCC_COLS)
        conn.commit()
        return jsonify(fetch_one(conn, "succession_plans", sid)), 201
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Error handlers & startup
# --------------------------------------------------------------------------
@app.errorhandler(404)
def _not_found(_e):
    return jsonify({"error": "Not found"}), 404


@app.errorhandler(405)
def _method_not_allowed(_e):
    return jsonify({"error": "Method not allowed"}), 405


@app.errorhandler(Exception)
def _unhandled(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return jsonify({"error": e.description}), e.code
    logger.exception("Unhandled error: %s", e)
    return jsonify({"error": "Internal server error"}), 500


def _bus_loop():
    """Connect to Redis (retrying) and start consuming subscribed events."""
    while not bus.connect():
        time.sleep(3)
    bus.flush_pending()
    bus.start_consuming("talent-worker-1")


def start_background():
    threading.Thread(target=_anonymizer_loop, daemon=True, name="anonymizer").start()
    threading.Thread(target=_bus_loop, daemon=True, name="eventbus").start()


models.init_db()
try:
    from shared.seedutil import load_local_seed
    load_local_seed(__file__).seed_if_empty()
except Exception as e:  # pragma: no cover
    logger.warning("talent seed skipped: %s", e)

if __name__ == "__main__":
    start_background()
    app.run(host="0.0.0.0", port=PORT, debug=False, threaded=True)

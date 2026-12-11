"""Teamvine core_hr microservice (employees, leave, attendance, payroll, benefits...). Port 5001."""
import calendar
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

from flask import Flask, jsonify, request
from flask_cors import CORS

from shared.auth import encrypt_field, decrypt_field, require_internal_token
from shared.events import EventBus
from shared.models import db_cursor, row_to_dict, rows_to_list

import models
from models import init_db

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("core_hr")

app = Flask(__name__)
CORS(app)

PORT = int(os.environ.get("PORT", 5001))
TAX_RATE = Decimal("0.15")
SS_RATE = Decimal("0.14")

EMPLOYMENT_TYPES = ("full_time", "part_time", "contract")
EMPLOYEE_STATUSES = ("active", "on_leave", "terminated")
ATTENDANCE_STATUSES = ("present", "absent", "late", "remote", "half_day")
DEFAULT_ENTITLEMENTS = {"annual": 20, "sick": 10, "personal": 5}
LEAVE_TYPES = ("annual", "sick", "personal", "maternity", "paternity", "unpaid")
PRIVILEGED_ROLES = ("hr", "admin")                      # may see national id / iban
SALARY_ROLES = ("hr", "admin", "executive")             # may see salaries

EMPLOYEE_FIELDS = ("first_name", "last_name", "email", "phone", "date_of_birth", "address",
                   "hire_date", "termination_date", "employment_type", "department_id",
                   "position_id", "manager_id", "status")

# Event bus (consumer group = core_hr). Tests may replace this with a stub.
bus = EventBus(consumer_group="core_hr")


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------
def db():
    return db_cursor(models.DB_PATH)


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def err(msg, code=400):
    return jsonify({"error": msg}), code


def body():
    return request.get_json(silent=True) or {}


def parse_date(value, field):
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        raise ValueError(f"{field} must be YYYY-MM-DD")


def caller_role():
    return (request.headers.get("X-User-Role") or "").lower()


def caller_employee_id():
    v = request.headers.get("X-Employee-Id")
    return int(v) if v and v.isdigit() else None


def can_see_sensitive(employee_id=None):
    if caller_role() in PRIVILEGED_ROLES:
        return True
    return employee_id is not None and caller_employee_id() == employee_id


def can_see_salary(employee_id=None):
    if caller_role() in SALARY_ROLES:
        return True
    return employee_id is not None and caller_employee_id() == employee_id


def mask(value):
    if not value:
        return None
    return "*" * max(len(value) - 4, 0) + value[-4:]


def safe_decrypt(token):
    try:
        return decrypt_field(token) if token else None
    except Exception:
        return None


def paging():
    try:
        limit = min(int(request.args.get("limit", 100)), 500)
        offset = max(int(request.args.get("offset", 0)), 0)
    except ValueError:
        limit, offset = 100, 0
    return limit, offset


def money(x) -> Decimal:
    return Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def publish_event(event_type, data):
    """Publish never breaks the request path."""
    try:
        bus.publish(event_type, data)
    except Exception as e:  # pragma: no cover
        logger.error("publish %s failed: %s", event_type, e)


def serialize_employee(row):
    d = row_to_dict(row)
    nid = safe_decrypt(d.pop("national_id_encrypted", None))
    d["national_id"] = nid if can_see_sensitive(d["id"]) else mask(nid)
    return d


EMPLOYEE_SELECT = """
    SELECT e.*, d.name AS department_name, p.title AS position_title,
           TRIM(COALESCE(m.first_name,'') || ' ' || COALESCE(m.last_name,'')) AS manager_name
    FROM employees e
    LEFT JOIN departments d ON d.id = e.department_id
    LEFT JOIN positions  p ON p.id = e.position_id
    LEFT JOIN employees  m ON m.id = e.manager_id
"""


def get_employee_row(cur, emp_id):
    return cur.execute(EMPLOYEE_SELECT + " WHERE e.id = ?", (emp_id,)).fetchone()


def employee_exists(cur, emp_id):
    return cur.execute("SELECT 1 FROM employees WHERE id=?", (emp_id,)).fetchone() is not None


def serialize_contract(row):
    d = row_to_dict(row)
    sal = safe_decrypt(d.pop("salary_encrypted", None))
    d["salary"] = float(sal) if (sal is not None and can_see_salary(d["employee_id"])) else None
    return d


def ensure_balance(cur, emp_id, leave_type, year):
    cur.execute(
        "INSERT OR IGNORE INTO leave_balances (employee_id, leave_type, year, entitled_days) VALUES (?,?,?,?)",
        (emp_id, leave_type, year, DEFAULT_ENTITLEMENTS.get(leave_type, 0)))
    return cur.execute(
        "SELECT * FROM leave_balances WHERE employee_id=? AND leave_type=? AND year=?",
        (emp_id, leave_type, year)).fetchone()


def weekdays_between(start: date, end: date) -> int:
    n, d = 0, start
    while d <= end:
        if d.weekday() < 5:
            n += 1
        d += timedelta(days=1)
    return n


def insert_contract(cur, emp_id, c):
    """c: dict with salary (plain), start_date, ..."""
    cur.execute(
        """INSERT INTO contracts (employee_id, contract_type, start_date, end_date, salary_encrypted,
                                  currency, benefits_package, document_path)
           VALUES (?,?,?,?,?,?,?,?)""",
        (emp_id, c.get("contract_type") or "permanent", c["start_date"], c.get("end_date"),
         encrypt_field(str(c["salary"])), c.get("currency") or "TRY",
         c.get("benefits_package"), c.get("document_path")))
    return cur.lastrowid


def insert_employee(cur, d):
    """Insert employee (+ initial job history, leave balances, optional contract). Returns id."""
    nid = d.get("national_id")
    cur.execute(
        """INSERT INTO employees (first_name,last_name,email,phone,date_of_birth,national_id_encrypted,
               address,hire_date,termination_date,employment_type,department_id,position_id,manager_id,status)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (d["first_name"], d["last_name"], d["email"], d.get("phone"), d.get("date_of_birth"),
         encrypt_field(str(nid)) if nid else None, d.get("address"), d["hire_date"],
         d.get("termination_date"), d.get("employment_type") or "full_time",
         d.get("department_id"), d.get("position_id"), d.get("manager_id"), d.get("status") or "active"))
    emp_id = cur.lastrowid
    title = None
    if d.get("position_id"):
        r = cur.execute("SELECT title FROM positions WHERE id=?", (d["position_id"],)).fetchone()
        title = r["title"] if r else None
    cur.execute(
        """INSERT INTO job_history (employee_id, position_id, department_id, title, start_date, change_reason)
           VALUES (?,?,?,?,?, 'hired')""",
        (emp_id, d.get("position_id"), d.get("department_id"), title, d["hire_date"]))
    year = date.today().year
    for lt in DEFAULT_ENTITLEMENTS:
        ensure_balance(cur, emp_id, lt, year)
    contract = d.get("contract")
    if contract and contract.get("salary") is not None:
        contract.setdefault("start_date", d["hire_date"])
        insert_contract(cur, emp_id, contract)
    return emp_id


def event_payload(row):
    d = row_to_dict(row)
    return {k: d.get(k) for k in ("id", "first_name", "last_name", "email", "department_id",
                                   "position_id", "manager_id", "employment_type", "status",
                                   "hire_date", "termination_date")} | {"employee_id": d["id"]}


# ----------------------------------------------------------------------------
# Error handlers / health
# ----------------------------------------------------------------------------
@app.errorhandler(sqlite3.IntegrityError)
def handle_integrity(e):
    return err(f"Constraint violation: {e}", 409)


@app.errorhandler(404)
def handle_404(e):
    return err("Not found", 404)


@app.errorhandler(405)
def handle_405(e):
    return err("Method not allowed", 405)


@app.errorhandler(Exception)
def handle_500(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return err(e.description, e.code)
    logger.exception("Unhandled error")
    return err("Internal server error", 500)


@app.route("/health")
def health():
    ok = True
    try:
        with db() as cur:
            cur.execute("SELECT 1")
    except Exception:
        ok = False
    return jsonify({"status": "ok" if ok else "degraded", "service": "core_hr", "db": ok}), (200 if ok else 503)


# ----------------------------------------------------------------------------
# Employees
# ----------------------------------------------------------------------------
@app.route("/employees", methods=["GET"])
@require_internal_token
def list_employees():
    limit, offset = paging()
    where, params = [], []
    for col in ("department_id", "status", "manager_id", "position_id", "employment_type"):
        v = request.args.get(col)
        if v:
            where.append(f"e.{col} = ?")
            params.append(v)
    q = request.args.get("q")
    if q:
        where.append("(e.first_name LIKE ? OR e.last_name LIKE ? OR e.email LIKE ?)")
        params += [f"%{q}%"] * 3
    sql = EMPLOYEE_SELECT + (" WHERE " + " AND ".join(where) if where else "") + \
        " ORDER BY e.id LIMIT ? OFFSET ?"
    with db() as cur:
        rows = cur.execute(sql, params + [limit, offset]).fetchall()
    return jsonify([serialize_employee(r) for r in rows])


@app.route("/employees", methods=["POST"])
@require_internal_token
def create_employee():
    d = body()
    for f in ("first_name", "last_name", "email"):
        if not d.get(f):
            return err(f"{f} is required")
    if "@" not in d["email"]:
        return err("email is invalid")
    d["hire_date"] = d.get("hire_date") or date.today().isoformat()
    try:
        parse_date(d["hire_date"], "hire_date")
        if d.get("date_of_birth"):
            parse_date(d["date_of_birth"], "date_of_birth")
    except ValueError as e:
        return err(str(e))
    if d.get("employment_type", "full_time") not in EMPLOYMENT_TYPES:
        return err(f"employment_type must be one of {EMPLOYMENT_TYPES}")
    if d.get("status", "active") not in EMPLOYEE_STATUSES:
        return err(f"status must be one of {EMPLOYEE_STATUSES}")
    if "salary" in d and not d.get("contract"):
        d["contract"] = {"salary": d["salary"]}
    if d.get("contract"):
        try:
            Decimal(str(d["contract"].get("salary")))
        except Exception:
            return err("contract.salary must be numeric")

    with db() as cur:
        emp_id = insert_employee(cur, d)
        row = get_employee_row(cur, emp_id)
    publish_event("employee.created", event_payload(row))
    return jsonify(serialize_employee(row)), 201


@app.route("/employees/<int:emp_id>", methods=["GET"])
@require_internal_token
def get_employee(emp_id):
    with db() as cur:
        row = get_employee_row(cur, emp_id)
    if not row:
        return err("Employee not found", 404)
    return jsonify(serialize_employee(row))


@app.route("/employees/<int:emp_id>", methods=["PUT", "PATCH"])
@require_internal_token
def update_employee(emp_id):
    d = body()
    if not d:
        return err("No fields provided")
    with db() as cur:
        old = cur.execute("SELECT * FROM employees WHERE id=?", (emp_id,)).fetchone()
        if not old:
            return err("Employee not found", 404)
        sets, params, changed = [], [], []
        for f in EMPLOYEE_FIELDS:
            if f in d and d[f] != old[f]:
                sets.append(f"{f}=?")
                params.append(d[f])
                changed.append(f)
        if "national_id" in d:
            sets.append("national_id_encrypted=?")
            params.append(encrypt_field(str(d["national_id"])) if d["national_id"] else None)
            changed.append("national_id")
        try:
            for f in ("hire_date", "termination_date", "date_of_birth"):
                if d.get(f):
                    parse_date(d[f], f)
        except ValueError as e:
            return err(str(e))
        if d.get("employment_type", old["employment_type"]) not in EMPLOYMENT_TYPES:
            return err(f"employment_type must be one of {EMPLOYMENT_TYPES}")
        new_status = d.get("status", old["status"])
        if new_status not in EMPLOYEE_STATUSES:
            return err(f"status must be one of {EMPLOYEE_STATUSES}")
        if d.get("manager_id") == emp_id:
            return err("An employee cannot be their own manager")
        terminating = new_status == "terminated" and old["status"] != "terminated"
        if terminating and not d.get("termination_date") and not old["termination_date"]:
            sets.append("termination_date=?")
            params.append(date.today().isoformat())
        if sets:
            sets.append("updated_at=?")
            params.append(now_iso())
            cur.execute(f"UPDATE employees SET {', '.join(sets)} WHERE id=?", params + [emp_id])
        # job history on department / position change
        if ("department_id" in changed or "position_id" in changed) and not terminating:
            today = date.today().isoformat()
            cur.execute("UPDATE job_history SET end_date=? WHERE employee_id=? AND end_date IS NULL",
                        (today, emp_id))
            pid = d.get("position_id", old["position_id"])
            title = None
            if pid:
                r = cur.execute("SELECT title FROM positions WHERE id=?", (pid,)).fetchone()
                title = r["title"] if r else None
            cur.execute(
                """INSERT INTO job_history (employee_id, position_id, department_id, title, start_date, change_reason)
                   VALUES (?,?,?,?,?,?)""",
                (emp_id, pid, d.get("department_id", old["department_id"]), title, today,
                 d.get("change_reason") or "transfer/promotion"))
        row = get_employee_row(cur, emp_id)

    payload = event_payload(row) | {"changed_fields": changed}
    publish_event("employee.terminated" if terminating else "employee.updated", payload)
    return jsonify(serialize_employee(row))


@app.route("/employees/<int:emp_id>", methods=["DELETE"])
@app.route("/employees/<int:emp_id>/terminate", methods=["POST"])
@require_internal_token
def terminate_employee(emp_id):
    """Soft delete: mark terminated (HR records are retained)."""
    d = body()
    term_date = d.get("termination_date") or date.today().isoformat()
    try:
        parse_date(term_date, "termination_date")
    except ValueError as e:
        return err(str(e))
    with db() as cur:
        old = cur.execute("SELECT status FROM employees WHERE id=?", (emp_id,)).fetchone()
        if not old:
            return err("Employee not found", 404)
        already = old["status"] == "terminated"
        if not already:
            cur.execute("UPDATE employees SET status='terminated', termination_date=?, updated_at=? WHERE id=?",
                        (term_date, now_iso(), emp_id))
            cur.execute("UPDATE job_history SET end_date=? WHERE employee_id=? AND end_date IS NULL",
                        (term_date, emp_id))
            cur.execute("UPDATE departments SET head_id=NULL WHERE head_id=?", (emp_id,))
        row = get_employee_row(cur, emp_id)
    if not already:
        publish_event("employee.terminated", event_payload(row) | {"reason": d.get("reason")})
    return jsonify(serialize_employee(row))


# ----------------------------------------------------------------------------
# Departments / positions
# ----------------------------------------------------------------------------
@app.route("/departments", methods=["GET"])
@require_internal_token
def list_departments():
    with db() as cur:
        rows = cur.execute(
            """SELECT d.*, (SELECT COUNT(*) FROM employees e WHERE e.department_id=d.id AND e.status!='terminated')
                          AS employee_count
               FROM departments d ORDER BY d.id""").fetchall()
    return jsonify(rows_to_list(rows))


@app.route("/departments", methods=["POST"])
@require_internal_token
def create_department():
    d = body()
    if not d.get("name"):
        return err("name is required")
    with db() as cur:
        cur.execute("INSERT INTO departments (name, parent_id, head_id) VALUES (?,?,?)",
                    (d["name"], d.get("parent_id"), d.get("head_id")))
        row = cur.execute("SELECT * FROM departments WHERE id=?", (cur.lastrowid,)).fetchone()
    return jsonify(row_to_dict(row)), 201


@app.route("/departments/<int:dept_id>", methods=["GET"])
@require_internal_token
def get_department(dept_id):
    with db() as cur:
        row = cur.execute("SELECT * FROM departments WHERE id=?", (dept_id,)).fetchone()
        if not row:
            return err("Department not found", 404)
        res = row_to_dict(row)
        res["employees"] = rows_to_list(cur.execute(
            "SELECT id, first_name, last_name, email, position_id, status FROM employees WHERE department_id=?",
            (dept_id,)).fetchall())
    return jsonify(res)


@app.route("/departments/<int:dept_id>", methods=["PUT"])
@require_internal_token
def update_department(dept_id):
    d = body()
    with db() as cur:
        if not cur.execute("SELECT 1 FROM departments WHERE id=?", (dept_id,)).fetchone():
            return err("Department not found", 404)
        if d.get("parent_id") == dept_id:
            return err("Department cannot be its own parent")
        sets = [f"{f}=?" for f in ("name", "parent_id", "head_id") if f in d]
        if sets:
            cur.execute(f"UPDATE departments SET {', '.join(sets)} WHERE id=?",
                        [d[f] for f in ("name", "parent_id", "head_id") if f in d] + [dept_id])
        row = cur.execute("SELECT * FROM departments WHERE id=?", (dept_id,)).fetchone()
    return jsonify(row_to_dict(row))


@app.route("/departments/<int:dept_id>", methods=["DELETE"])
@require_internal_token
def delete_department(dept_id):
    with db() as cur:
        if not cur.execute("SELECT 1 FROM departments WHERE id=?", (dept_id,)).fetchone():
            return err("Department not found", 404)
        for tbl in ("employees", "positions"):
            if cur.execute(f"SELECT 1 FROM {tbl} WHERE department_id=?", (dept_id,)).fetchone():
                return err(f"Department still referenced by {tbl}", 409)
        if cur.execute("SELECT 1 FROM departments WHERE parent_id=?", (dept_id,)).fetchone():
            return err("Department has child departments", 409)
        cur.execute("DELETE FROM departments WHERE id=?", (dept_id,))
    return jsonify({"deleted": dept_id})


@app.route("/positions", methods=["GET"])
@require_internal_token
def list_positions():
    sql, params = "SELECT * FROM positions", []
    if request.args.get("department_id"):
        sql += " WHERE department_id=?"
        params.append(request.args["department_id"])
    with db() as cur:
        rows = cur.execute(sql + " ORDER BY id", params).fetchall()
    return jsonify(rows_to_list(rows))


@app.route("/positions", methods=["POST"])
@require_internal_token
def create_position():
    d = body()
    if not d.get("title"):
        return err("title is required")
    with db() as cur:
        cur.execute("INSERT INTO positions (title, department_id, level, headcount_budget) VALUES (?,?,?,?)",
                    (d["title"], d.get("department_id"), d.get("level"), d.get("headcount_budget", 1)))
        row = cur.execute("SELECT * FROM positions WHERE id=?", (cur.lastrowid,)).fetchone()
    return jsonify(row_to_dict(row)), 201


@app.route("/positions/<int:pos_id>", methods=["GET"])
@require_internal_token
def get_position(pos_id):
    with db() as cur:
        row = cur.execute("SELECT * FROM positions WHERE id=?", (pos_id,)).fetchone()
        if not row:
            return err("Position not found", 404)
        res = row_to_dict(row)
        res["filled"] = cur.execute(
            "SELECT COUNT(*) FROM employees WHERE position_id=? AND status!='terminated'", (pos_id,)).fetchone()[0]
    return jsonify(res)


@app.route("/positions/<int:pos_id>", methods=["PUT"])
@require_internal_token
def update_position(pos_id):
    d = body()
    fields = [f for f in ("title", "department_id", "level", "headcount_budget") if f in d]
    with db() as cur:
        if not cur.execute("SELECT 1 FROM positions WHERE id=?", (pos_id,)).fetchone():
            return err("Position not found", 404)
        if fields:
            cur.execute(f"UPDATE positions SET {', '.join(f + '=?' for f in fields)} WHERE id=?",
                        [d[f] for f in fields] + [pos_id])
        row = cur.execute("SELECT * FROM positions WHERE id=?", (pos_id,)).fetchone()
    return jsonify(row_to_dict(row))


@app.route("/positions/<int:pos_id>", methods=["DELETE"])
@require_internal_token
def delete_position(pos_id):
    with db() as cur:
        if not cur.execute("SELECT 1 FROM positions WHERE id=?", (pos_id,)).fetchone():
            return err("Position not found", 404)
        if cur.execute("SELECT 1 FROM employees WHERE position_id=?", (pos_id,)).fetchone():
            return err("Position still held by employees", 409)
        cur.execute("DELETE FROM positions WHERE id=?", (pos_id,))
    return jsonify({"deleted": pos_id})


# ----------------------------------------------------------------------------
# Contracts / job history / qualifications
# ----------------------------------------------------------------------------
@app.route("/employees/<int:emp_id>/contracts", methods=["GET"])
@require_internal_token
def list_contracts(emp_id):
    with db() as cur:
        if not employee_exists(cur, emp_id):
            return err("Employee not found", 404)
        rows = cur.execute("SELECT * FROM contracts WHERE employee_id=? ORDER BY start_date DESC, id DESC",
                           (emp_id,)).fetchall()
    return jsonify([serialize_contract(r) for r in rows])


@app.route("/employees/<int:emp_id>/contracts", methods=["POST"])
@require_internal_token
def create_contract(emp_id):
    d = body()
    if d.get("salary") is None or not d.get("start_date"):
        return err("salary and start_date are required")
    try:
        parse_date(d["start_date"], "start_date")
        if d.get("end_date"):
            if parse_date(d["end_date"], "end_date") < parse_date(d["start_date"], "start_date"):
                return err("end_date must be after start_date")
        if Decimal(str(d["salary"])) < 0:
            return err("salary must be >= 0")
    except ValueError as e:
        return err(str(e))
    except Exception:
        return err("salary must be numeric")
    with db() as cur:
        if not employee_exists(cur, emp_id):
            return err("Employee not found", 404)
        cid = insert_contract(cur, emp_id, d)
        row = cur.execute("SELECT * FROM contracts WHERE id=?", (cid,)).fetchone()
    return jsonify(serialize_contract(row)), 201


@app.route("/contracts/<int:cid>", methods=["GET"])
@require_internal_token
def get_contract(cid):
    with db() as cur:
        row = cur.execute("SELECT * FROM contracts WHERE id=?", (cid,)).fetchone()
    if not row:
        return err("Contract not found", 404)
    return jsonify(serialize_contract(row))


@app.route("/contracts/<int:cid>", methods=["PUT"])
@require_internal_token
def update_contract(cid):
    d = body()
    with db() as cur:
        if not cur.execute("SELECT 1 FROM contracts WHERE id=?", (cid,)).fetchone():
            return err("Contract not found", 404)
        sets, params = [], []
        for f in ("contract_type", "start_date", "end_date", "currency", "benefits_package", "document_path"):
            if f in d:
                sets.append(f"{f}=?")
                params.append(d[f])
        if d.get("salary") is not None:
            try:
                Decimal(str(d["salary"]))
            except Exception:
                return err("salary must be numeric")
            sets.append("salary_encrypted=?")
            params.append(encrypt_field(str(d["salary"])))
        if sets:
            cur.execute(f"UPDATE contracts SET {', '.join(sets)} WHERE id=?", params + [cid])
        row = cur.execute("SELECT * FROM contracts WHERE id=?", (cid,)).fetchone()
    return jsonify(serialize_contract(row))


@app.route("/employees/<int:emp_id>/job-history", methods=["GET"])
@require_internal_token
def list_job_history(emp_id):
    with db() as cur:
        if not employee_exists(cur, emp_id):
            return err("Employee not found", 404)
        rows = cur.execute("SELECT * FROM job_history WHERE employee_id=? ORDER BY start_date, id",
                           (emp_id,)).fetchall()
    return jsonify(rows_to_list(rows))


@app.route("/employees/<int:emp_id>/job-history", methods=["POST"])
@require_internal_token
def add_job_history(emp_id):
    d = body()
    if not d.get("start_date"):
        return err("start_date is required")
    try:
        parse_date(d["start_date"], "start_date")
    except ValueError as e:
        return err(str(e))
    with db() as cur:
        if not employee_exists(cur, emp_id):
            return err("Employee not found", 404)
        cur.execute(
            """INSERT INTO job_history (employee_id, position_id, department_id, title, start_date, end_date, change_reason)
               VALUES (?,?,?,?,?,?,?)""",
            (emp_id, d.get("position_id"), d.get("department_id"), d.get("title"), d["start_date"],
             d.get("end_date"), d.get("change_reason")))
        row = cur.execute("SELECT * FROM job_history WHERE id=?", (cur.lastrowid,)).fetchone()
    return jsonify(row_to_dict(row)), 201


@app.route("/employees/<int:emp_id>/qualifications", methods=["GET"])
@require_internal_token
def list_qualifications(emp_id):
    with db() as cur:
        if not employee_exists(cur, emp_id):
            return err("Employee not found", 404)
        rows = cur.execute("SELECT * FROM qualifications WHERE employee_id=? ORDER BY id", (emp_id,)).fetchall()
    return jsonify(rows_to_list(rows))


@app.route("/employees/<int:emp_id>/qualifications", methods=["POST"])
@require_internal_token
def add_qualification(emp_id):
    d = body()
    if not d.get("title"):
        return err("title is required")
    with db() as cur:
        if not employee_exists(cur, emp_id):
            return err("Employee not found", 404)
        cur.execute(
            """INSERT INTO qualifications (employee_id, type, title, institution, issue_date, expiry_date)
               VALUES (?,?,?,?,?,?)""",
            (emp_id, d.get("type") or "certification", d["title"], d.get("institution"),
             d.get("issue_date"), d.get("expiry_date")))
        row = cur.execute("SELECT * FROM qualifications WHERE id=?", (cur.lastrowid,)).fetchone()
    return jsonify(row_to_dict(row)), 201


@app.route("/qualifications/<int:qid>", methods=["DELETE"])
@require_internal_token
def delete_qualification(qid):
    with db() as cur:
        cur.execute("DELETE FROM qualifications WHERE id=?", (qid,))
        if cur.rowcount == 0:
            return err("Qualification not found", 404)
    return jsonify({"deleted": qid})


# ----------------------------------------------------------------------------
# Attendance
# ----------------------------------------------------------------------------
@app.route("/attendance", methods=["GET"])
@require_internal_token
def list_attendance():
    where, params = [], []
    if request.args.get("employee_id"):
        where.append("employee_id=?")
        params.append(request.args["employee_id"])
    if request.args.get("from"):
        where.append("date>=?")
        params.append(request.args["from"])
    if request.args.get("to"):
        where.append("date<=?")
        params.append(request.args["to"])
    if request.args.get("status"):
        where.append("status=?")
        params.append(request.args["status"])
    limit, offset = paging()
    sql = "SELECT * FROM attendance" + (" WHERE " + " AND ".join(where) if where else "") + \
        " ORDER BY date DESC, employee_id LIMIT ? OFFSET ?"
    with db() as cur:
        rows = cur.execute(sql, params + [limit, offset]).fetchall()
    return jsonify(rows_to_list(rows))


@app.route("/attendance", methods=["POST"])
@require_internal_token
def record_attendance():
    d = body()
    if not d.get("employee_id"):
        return err("employee_id is required")
    d["date"] = d.get("date") or date.today().isoformat()
    status = d.get("status", "present")
    if status not in ATTENDANCE_STATUSES:
        return err(f"status must be one of {ATTENDANCE_STATUSES}")
    try:
        parse_date(d["date"], "date")
    except ValueError as e:
        return err(str(e))
    with db() as cur:
        if not employee_exists(cur, d["employee_id"]):
            return err("Employee not found", 404)
        cur.execute(
            """INSERT INTO attendance (employee_id, date, check_in, check_out, status, notes)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(employee_id, date) DO UPDATE SET
                   check_in=COALESCE(excluded.check_in, check_in),
                   check_out=COALESCE(excluded.check_out, check_out),
                   status=excluded.status,
                   notes=COALESCE(excluded.notes, notes)""",
            (d["employee_id"], d["date"], d.get("check_in"), d.get("check_out"), status, d.get("notes")))
        row = cur.execute("SELECT * FROM attendance WHERE employee_id=? AND date=?",
                          (d["employee_id"], d["date"])).fetchone()
    return jsonify(row_to_dict(row)), 201


# ----------------------------------------------------------------------------
# Leave
# ----------------------------------------------------------------------------
@app.route("/leave/balances/<int:emp_id>", methods=["GET"])
@app.route("/employees/<int:emp_id>/leave-balances", methods=["GET"])
@require_internal_token
def leave_balances(emp_id):
    try:
        year = int(request.args.get("year", date.today().year))
    except ValueError:
        return err("year must be an integer")
    with db() as cur:
        if not employee_exists(cur, emp_id):
            return err("Employee not found", 404)
        for lt in DEFAULT_ENTITLEMENTS:
            ensure_balance(cur, emp_id, lt, year)
        rows = cur.execute("SELECT * FROM leave_balances WHERE employee_id=? AND year=? ORDER BY leave_type",
                           (emp_id, year)).fetchall()
    out = rows_to_list(rows)
    for r in out:
        r["remaining_days"] = r["entitled_days"] - r["used_days"]
    return jsonify(out)


@app.route("/leave/requests", methods=["POST"])
@require_internal_token
def create_leave_request():
    d = body()
    for f in ("employee_id", "leave_type", "start_date", "end_date"):
        if not d.get(f):
            return err(f"{f} is required")
    if d["leave_type"] not in LEAVE_TYPES:
        return err(f"leave_type must be one of {LEAVE_TYPES}")
    try:
        start, end = parse_date(d["start_date"], "start_date"), parse_date(d["end_date"], "end_date")
    except ValueError as e:
        return err(str(e))
    if end < start:
        return err("end_date must be on/after start_date")
    if start.year != end.year:
        return err("Leave request cannot span multiple years; submit separately")
    days = float(d["days"]) if d.get("days") else float(weekdays_between(start, end))
    if days <= 0:
        return err("Leave must include at least one working day")

    with db() as cur:
        emp = cur.execute("SELECT status, manager_id FROM employees WHERE id=?", (d["employee_id"],)).fetchone()
        if not emp:
            return err("Employee not found", 404)
        if emp["status"] == "terminated":
            return err("Terminated employee cannot request leave", 400)
        overlap = cur.execute(
            """SELECT id FROM leave_requests WHERE employee_id=? AND status IN ('pending','approved')
               AND start_date<=? AND end_date>=?""", (d["employee_id"], d["end_date"], d["start_date"])).fetchone()
        if overlap:
            return err(f"Overlaps with leave request {overlap['id']}", 409)
        if d["leave_type"] != "unpaid":
            bal = ensure_balance(cur, d["employee_id"], d["leave_type"], start.year)
            pending = cur.execute(
                """SELECT COALESCE(SUM(days),0) FROM leave_requests WHERE employee_id=? AND leave_type=?
                   AND status='pending' AND substr(start_date,1,4)=?""",
                (d["employee_id"], d["leave_type"], str(start.year))).fetchone()[0]
            available = bal["entitled_days"] - bal["used_days"] - pending
            if days > available:
                return err(f"Insufficient {d['leave_type']} leave balance (available {available}, requested {days})", 400)
        cur.execute(
            """INSERT INTO leave_requests (employee_id, leave_type, start_date, end_date, days, reason)
               VALUES (?,?,?,?,?,?)""",
            (d["employee_id"], d["leave_type"], d["start_date"], d["end_date"], days, d.get("reason")))
        rid = cur.lastrowid
        row = cur.execute("SELECT * FROM leave_requests WHERE id=?", (rid,)).fetchone()
        manager_id = emp["manager_id"]
    res = row_to_dict(row)
    publish_event("leave.requested", {
        "request_id": rid, "leave_request_id": rid, "employee_id": res["employee_id"],
        "manager_id": manager_id, "leave_type": res["leave_type"], "start_date": res["start_date"],
        "end_date": res["end_date"], "days": res["days"], "reason": res["reason"]})
    return jsonify(res), 201


@app.route("/leave/requests", methods=["GET"])
@require_internal_token
def list_leave_requests():
    where, params = [], []
    for col in ("employee_id", "status", "leave_type"):
        if request.args.get(col):
            where.append(f"lr.{col}=?")
            params.append(request.args[col])
    if request.args.get("manager_id"):
        where.append("e.manager_id=?")
        params.append(request.args["manager_id"])
    limit, offset = paging()
    sql = """SELECT lr.*, e.first_name, e.last_name, e.manager_id
             FROM leave_requests lr JOIN employees e ON e.id = lr.employee_id""" + \
        (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY lr.id DESC LIMIT ? OFFSET ?"
    with db() as cur:
        rows = cur.execute(sql, params + [limit, offset]).fetchall()
    return jsonify(rows_to_list(rows))


@app.route("/leave/requests/<int:rid>", methods=["GET"])
@require_internal_token
def get_leave_request(rid):
    with db() as cur:
        row = cur.execute("SELECT * FROM leave_requests WHERE id=?", (rid,)).fetchone()
    if not row:
        return err("Leave request not found", 404)
    return jsonify(row_to_dict(row))


def apply_leave_decision(request_id, decision, decided_by=None, comment=None):
    """Shared by REST endpoints and the leave.decided event handler. Idempotent.
    Returns (payload_dict, http_status)."""
    if decision not in ("approved", "rejected", "cancelled"):
        return {"error": "decision must be approved/rejected/cancelled"}, 400
    with db() as cur:
        row = cur.execute("SELECT * FROM leave_requests WHERE id=?", (request_id,)).fetchone()
        if not row:
            return {"error": "Leave request not found"}, 404
        if row["status"] == decision:
            return row_to_dict(row) | {"idempotent": True}, 200
        if row["status"] != "pending":
            return {"error": f"Request already {row['status']}"}, 409
        year = int(row["start_date"][:4])
        if decision == "approved" and row["leave_type"] != "unpaid":
            bal = ensure_balance(cur, row["employee_id"], row["leave_type"], year)
            if bal["entitled_days"] - bal["used_days"] < row["days"]:
                return {"error": "Insufficient leave balance"}, 400
        cur.execute(
            """UPDATE leave_requests SET status=?, decided_by=?, decided_at=?, decision_comment=?
               WHERE id=? AND status='pending'""",
            (decision, decided_by, now_iso(), comment, request_id))
        if cur.rowcount == 0:
            return {"error": "Request already decided"}, 409
        if decision == "approved":
            ensure_balance(cur, row["employee_id"], row["leave_type"], year)
            cur.execute(
                """UPDATE leave_balances SET used_days = used_days + ?
                   WHERE employee_id=? AND leave_type=? AND year=?""",
                (row["days"], row["employee_id"], row["leave_type"], year))
        out = cur.execute("SELECT * FROM leave_requests WHERE id=?", (request_id,)).fetchone()
    return row_to_dict(out), 200


@app.route("/leave/requests/<int:rid>/approve", methods=["PUT", "POST"])
@require_internal_token
def approve_leave(rid):
    d = body()
    res, code = apply_leave_decision(rid, "approved", d.get("decided_by"), d.get("comment"))
    return jsonify(res), code


@app.route("/leave/requests/<int:rid>/reject", methods=["PUT", "POST"])
@require_internal_token
def reject_leave(rid):
    d = body()
    res, code = apply_leave_decision(rid, "rejected", d.get("decided_by"), d.get("comment"))
    return jsonify(res), code


@app.route("/leave/requests/<int:rid>/cancel", methods=["PUT", "POST"])
@require_internal_token
def cancel_leave(rid):
    d = body()
    res, code = apply_leave_decision(rid, "cancelled", d.get("decided_by"), d.get("comment"))
    return jsonify(res), code


# ----------------------------------------------------------------------------
# Payroll
# ----------------------------------------------------------------------------
def fake_iban(emp_id):
    return f"TR33" + "00062" + "0" + f"{emp_id:016d}"


def compute_payslip(gross, bonus=0):
    gross, bonus = money(gross), money(bonus)
    tax = money(gross * TAX_RATE)
    ss = money(gross * SS_RATE)
    net = gross - tax - ss + bonus
    return gross, tax, ss, bonus, net


def run_payroll_job(run_id, period_start, period_end, bonuses, default_bonus, ibans):
    """Background worker: all payslips are written in ONE transaction (all-or-nothing)."""
    try:
        with db() as cur:
            cur.execute("UPDATE payroll_runs SET status='running', started_at=?, error_message=NULL WHERE id=?",
                        (now_iso(), run_id))
        total_gross = total_net = Decimal("0")
        count = 0
        skipped = []
        with db() as cur:
            cur.execute("DELETE FROM payslips WHERE payroll_run_id=?", (run_id,))
            emps = cur.execute(
                """SELECT id FROM employees WHERE status IN ('active','on_leave')
                   AND hire_date <= ? AND (termination_date IS NULL OR termination_date >= ?)
                   ORDER BY id""", (period_end, period_start)).fetchall()
            for e in emps:
                eid = e["id"]
                c = cur.execute(
                    """SELECT * FROM contracts WHERE employee_id=? AND start_date<=?
                       AND (end_date IS NULL OR end_date>=?) ORDER BY start_date DESC, id DESC LIMIT 1""",
                    (eid, period_end, period_start)).fetchone()
                if not c:
                    skipped.append(eid)
                    continue
                gross, tax, ss, bonus, net = compute_payslip(
                    decrypt_field(c["salary_encrypted"]),
                    bonuses.get(str(eid), default_bonus))
                iban = ibans.get(str(eid)) or fake_iban(eid)
                cur.execute(
                    """INSERT INTO payslips (payroll_run_id, employee_id, gross_salary, tax, social_security,
                                             bonus, net_salary, currency, iban_encrypted)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (run_id, eid, float(gross), float(tax), float(ss), float(bonus), float(net),
                     c["currency"], encrypt_field(iban)))
                total_gross += gross
                total_net += net
                count += 1
            note = f"Skipped (no active contract): {skipped}" if skipped else None
            cur.execute(
                """UPDATE payroll_runs SET status='completed', employee_count=?, total_gross=?, total_net=?,
                       completed_at=?, error_message=? WHERE id=?""",
                (count, float(total_gross), float(total_net), now_iso(), note, run_id))
            run = row_to_dict(cur.execute("SELECT * FROM payroll_runs WHERE id=?", (run_id,)).fetchone())
        publish_event("payroll.completed", {
            "run_id": run_id, "run_key": run["run_key"], "period_start": period_start,
            "period_end": period_end, "employee_count": count,
            "total_gross": float(total_gross), "total_net": float(total_net)})
        logger.info("Payroll %s completed: %d payslips", run["run_key"], count)
    except Exception as e:
        logger.exception("Payroll run %s failed", run_id)
        try:
            with db() as cur:
                cur.execute("UPDATE payroll_runs SET status='failed', error_message=?, completed_at=? WHERE id=?",
                            (str(e), now_iso(), run_id))
        except Exception:
            logger.exception("Could not mark payroll run failed")


@app.route("/payroll/run", methods=["POST"])
@require_internal_token
def start_payroll():
    d = body()
    run_key = d.get("run_key") or date.today().strftime("%Y-%m")
    m = re.fullmatch(r"(\d{4})-(0[1-9]|1[0-2])", str(run_key))
    if not m:
        return err("run_key must be YYYY-MM")
    year, month = int(m.group(1)), int(m.group(2))
    period_start = date(year, month, 1).isoformat()
    period_end = date(year, month, calendar.monthrange(year, month)[1]).isoformat()
    try:
        default_bonus = money(d.get("default_bonus", 0))
        bonuses = {str(k): money(v) for k, v in (d.get("bonuses") or {}).items()}
    except Exception:
        return err("bonus amounts must be numeric")
    ibans = {str(k): v for k, v in (d.get("ibans") or {}).items()}

    start_job = False
    with db() as cur:
        existing = cur.execute("SELECT * FROM payroll_runs WHERE run_key=?", (run_key,)).fetchone()
        if existing and existing["status"] in ("failed", "rolled_back"):
            cur.execute("UPDATE payroll_runs SET status='pending', error_message=NULL, completed_at=NULL WHERE id=?",
                        (existing["id"],))
            run_id, start_job = existing["id"], True
        elif existing:
            res = row_to_dict(existing) | {"idempotent": True}
            return jsonify(res), 200            # idempotent: same run_key never double-pays
        else:
            try:
                cur.execute(
                    "INSERT INTO payroll_runs (run_key, period_start, period_end, status, initiated_by) VALUES (?,?,?,'pending',?)",
                    (run_key, period_start, period_end, d.get("initiated_by") or request.headers.get("X-User-Id")))
                run_id, start_job = cur.lastrowid, True
            except sqlite3.IntegrityError:      # lost a race with a concurrent identical request
                existing = cur.execute("SELECT * FROM payroll_runs WHERE run_key=?", (run_key,)).fetchone()
                return jsonify(row_to_dict(existing) | {"idempotent": True}), 200
        row = cur.execute("SELECT * FROM payroll_runs WHERE id=?", (run_id,)).fetchone()
    if start_job:
        threading.Thread(
            target=run_payroll_job,
            args=(run_id, period_start, period_end,
                  {k: v for k, v in bonuses.items()}, default_bonus, ibans),
            daemon=True, name=f"payroll-{run_key}").start()
    return jsonify(row_to_dict(row) | {"idempotent": False}), 202


@app.route("/payroll/runs", methods=["GET"])
@require_internal_token
def list_payroll_runs():
    sql, params = "SELECT * FROM payroll_runs", []
    if request.args.get("status"):
        sql += " WHERE status=?"
        params.append(request.args["status"])
    with db() as cur:
        rows = cur.execute(sql + " ORDER BY run_key DESC", params).fetchall()
    return jsonify(rows_to_list(rows))


@app.route("/payroll/runs/<int:run_id>", methods=["GET"])
@require_internal_token
def get_payroll_run(run_id):
    with db() as cur:
        row = cur.execute("SELECT * FROM payroll_runs WHERE id=?", (run_id,)).fetchone()
    if not row:
        return err("Payroll run not found", 404)
    return jsonify(row_to_dict(row))


@app.route("/payroll/runs/<int:run_id>/rollback", methods=["POST"])
@require_internal_token
def rollback_payroll(run_id):
    with db() as cur:
        row = cur.execute("SELECT * FROM payroll_runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            return err("Payroll run not found", 404)
        if row["status"] not in ("completed", "failed"):
            return err(f"Cannot roll back a run in status {row['status']}", 409)
        cur.execute("DELETE FROM payslips WHERE payroll_run_id=?", (run_id,))
        cur.execute("UPDATE payroll_runs SET status='rolled_back', employee_count=0, total_gross=0, total_net=0 WHERE id=?",
                    (run_id,))
        row = cur.execute("SELECT * FROM payroll_runs WHERE id=?", (run_id,)).fetchone()
    return jsonify(row_to_dict(row))


def serialize_payslip(row):
    d = row_to_dict(row)
    iban = safe_decrypt(d.pop("iban_encrypted", None))
    d["iban"] = iban if can_see_sensitive(d["employee_id"]) else mask(iban)
    return d


@app.route("/payroll/payslips", methods=["GET"])
@app.route("/payslips", methods=["GET"])
@require_internal_token
def list_payslips():
    where, params = [], []
    for arg, col in (("employee_id", "employee_id"), ("run_id", "payroll_run_id")):
        if request.args.get(arg):
            where.append(f"{col}=?")
            params.append(request.args[arg])
    if request.args.get("run_key"):
        where.append("payroll_run_id=(SELECT id FROM payroll_runs WHERE run_key=?)")
        params.append(request.args["run_key"])
    limit, offset = paging()
    sql = "SELECT * FROM payslips" + (" WHERE " + " AND ".join(where) if where else "") + \
        " ORDER BY payroll_run_id DESC, employee_id LIMIT ? OFFSET ?"
    with db() as cur:
        rows = cur.execute(sql, params + [limit, offset]).fetchall()
    return jsonify([serialize_payslip(r) for r in rows])


@app.route("/payroll/runs/<int:run_id>/payslips", methods=["GET"])
@require_internal_token
def run_payslips(run_id):
    with db() as cur:
        rows = cur.execute("SELECT * FROM payslips WHERE payroll_run_id=? ORDER BY employee_id", (run_id,)).fetchall()
    return jsonify([serialize_payslip(r) for r in rows])


@app.route("/payroll/payslips/<int:pid>", methods=["GET"])
@require_internal_token
def get_payslip(pid):
    with db() as cur:
        row = cur.execute("SELECT * FROM payslips WHERE id=?", (pid,)).fetchone()
    if not row:
        return err("Payslip not found", 404)
    return jsonify(serialize_payslip(row))


# ----------------------------------------------------------------------------
# Benefits
# ----------------------------------------------------------------------------
@app.route("/benefits", methods=["GET"])
@require_internal_token
def list_benefits():
    with db() as cur:
        rows = cur.execute("SELECT * FROM benefits ORDER BY id").fetchall()
    return jsonify(rows_to_list(rows))


@app.route("/benefits", methods=["POST"])
@require_internal_token
def create_benefit():
    d = body()
    if not d.get("name"):
        return err("name is required")
    with db() as cur:
        cur.execute("INSERT INTO benefits (name, description, category, monthly_cost) VALUES (?,?,?,?)",
                    (d["name"], d.get("description"), d.get("category"), d.get("monthly_cost", 0)))
        row = cur.execute("SELECT * FROM benefits WHERE id=?", (cur.lastrowid,)).fetchone()
    return jsonify(row_to_dict(row)), 201


@app.route("/employees/<int:emp_id>/benefits", methods=["GET"])
@require_internal_token
def employee_benefits(emp_id):
    with db() as cur:
        if not employee_exists(cur, emp_id):
            return err("Employee not found", 404)
        rows = cur.execute(
            """SELECT b.*, eb.enrolled_at, eb.status AS enrollment_status
               FROM employee_benefits eb JOIN benefits b ON b.id=eb.benefit_id
               WHERE eb.employee_id=? ORDER BY b.id""", (emp_id,)).fetchall()
    return jsonify(rows_to_list(rows))


@app.route("/employees/<int:emp_id>/benefits", methods=["POST"])
@require_internal_token
def enroll_benefit(emp_id):
    d = body()
    if not d.get("benefit_id"):
        return err("benefit_id is required")
    with db() as cur:
        if not employee_exists(cur, emp_id):
            return err("Employee not found", 404)
        if not cur.execute("SELECT 1 FROM benefits WHERE id=?", (d["benefit_id"],)).fetchone():
            return err("Benefit not found", 404)
        cur.execute(
            """INSERT INTO employee_benefits (employee_id, benefit_id) VALUES (?,?)
               ON CONFLICT(employee_id, benefit_id) DO UPDATE SET status='active'""",
            (emp_id, d["benefit_id"]))
        row = cur.execute("SELECT * FROM employee_benefits WHERE employee_id=? AND benefit_id=?",
                          (emp_id, d["benefit_id"])).fetchone()
    return jsonify(row_to_dict(row)), 201


@app.route("/employees/<int:emp_id>/benefits/<int:benefit_id>", methods=["DELETE"])
@require_internal_token
def unenroll_benefit(emp_id, benefit_id):
    with db() as cur:
        cur.execute("DELETE FROM employee_benefits WHERE employee_id=? AND benefit_id=?", (emp_id, benefit_id))
        if cur.rowcount == 0:
            return err("Enrollment not found", 404)
    return jsonify({"deleted": True})


# ----------------------------------------------------------------------------
# Documents
# ----------------------------------------------------------------------------
@app.route("/documents", methods=["GET"])
@require_internal_token
def list_documents():
    where, params = [], []
    for col in ("employee_id", "doc_type"):
        if request.args.get(col):
            where.append(f"{col}=?")
            params.append(request.args[col])
    with db() as cur:
        rows = cur.execute("SELECT * FROM documents" + (" WHERE " + " AND ".join(where) if where else "") +
                           " ORDER BY id DESC", params).fetchall()
    return jsonify(rows_to_list(rows))


@app.route("/documents", methods=["POST"])
@app.route("/employees/<int:emp_id>/documents", methods=["POST"])
@require_internal_token
def create_document(emp_id=None):
    d = body()
    emp_id = emp_id or d.get("employee_id")
    if not emp_id or not d.get("title"):
        return err("employee_id and title are required")
    with db() as cur:
        if not employee_exists(cur, emp_id):
            return err("Employee not found", 404)
        cur.execute(
            "INSERT INTO documents (employee_id, doc_type, title, file_path, uploaded_by) VALUES (?,?,?,?,?)",
            (emp_id, d.get("doc_type") or "other", d["title"], d.get("file_path"),
             d.get("uploaded_by") or request.headers.get("X-User-Id")))
        row = cur.execute("SELECT * FROM documents WHERE id=?", (cur.lastrowid,)).fetchone()
    return jsonify(row_to_dict(row)), 201


@app.route("/employees/<int:emp_id>/documents", methods=["GET"])
@require_internal_token
def employee_documents(emp_id):
    with db() as cur:
        rows = cur.execute("SELECT * FROM documents WHERE employee_id=? ORDER BY id DESC", (emp_id,)).fetchall()
    return jsonify(rows_to_list(rows))


# ----------------------------------------------------------------------------
# Event handlers (must be idempotent: delivery is at-least-once)
# ----------------------------------------------------------------------------
def on_leave_decided(data, event_id=None):
    """leave.decided {request_id, decision|status: approved|rejected, decided_by, comment}"""
    rid = data.get("request_id") or data.get("leave_request_id")
    decision = (data.get("decision") or data.get("status") or "").lower()
    decision = {"approve": "approved", "reject": "rejected"}.get(decision, decision)
    if not rid or decision not in ("approved", "rejected"):
        logger.warning("Ignoring malformed leave.decided: %s", data)
        return
    res, code = apply_leave_decision(int(rid), decision, data.get("decided_by") or data.get("approver_id"),
                                     data.get("comment"))
    logger.info("leave.decided request=%s -> %s (%s)", rid, decision, code)


def on_candidate_hired(data, event_id=None):
    """candidate.hired {first_name,last_name,email,...,salary} -> create employee (idempotent by email)."""
    email = data.get("email")
    first, last = data.get("first_name"), data.get("last_name")
    if not (email and first and last):
        name = (data.get("name") or data.get("full_name") or "").split(" ", 1)
        first = first or (name[0] if name and name[0] else None)
        last = last or (name[1] if len(name) > 1 else None)
    if not (email and first and last):
        logger.warning("Ignoring malformed candidate.hired: %s", data)
        return
    with db() as cur:
        if cur.execute("SELECT 1 FROM employees WHERE email=?", (email,)).fetchone():
            logger.info("candidate.hired: %s already exists, skipping", email)
            return
        emp = {
            "first_name": first, "last_name": last, "email": email, "phone": data.get("phone"),
            "hire_date": data.get("hire_date") or data.get("start_date") or date.today().isoformat(),
            "employment_type": data.get("employment_type") if data.get("employment_type") in EMPLOYMENT_TYPES else "full_time",
            "department_id": data.get("department_id"), "position_id": data.get("position_id"),
            "manager_id": data.get("manager_id"), "status": "active",
        }
        for fk, tbl in (("department_id", "departments"), ("position_id", "positions"), ("manager_id", "employees")):
            if emp[fk] and not cur.execute(f"SELECT 1 FROM {tbl} WHERE id=?", (emp[fk],)).fetchone():
                emp[fk] = None
        salary = data.get("salary") or data.get("offered_salary")
        if salary:
            emp["contract"] = {"salary": salary, "start_date": emp["hire_date"],
                               "currency": data.get("currency") or "TRY"}
        emp_id = insert_employee(cur, emp)
        row = get_employee_row(cur, emp_id)
    publish_event("employee.created", event_payload(row) | {"source": "candidate.hired",
                                                              "candidate_id": data.get("candidate_id")})
    logger.info("candidate.hired -> employee %s created", emp_id)


bus.on("leave.decided", on_leave_decided)
bus.on("candidate.hired", on_candidate_hired)


# ----------------------------------------------------------------------------
# Startup
# ----------------------------------------------------------------------------
def _event_bus_worker():
    """Connect to Redis (retrying until available), then start consuming."""
    while True:
        if bus.connect():
            bus.flush_pending()
            bus.start_consuming("core_hr-worker-1")
            return
        time.sleep(3)


def startup():
    init_db()
    if os.environ.get("AUTO_SEED", "true").lower() != "false":
        try:
            from shared.seedutil import load_local_seed
            seed = load_local_seed(__file__)
            seed.seed_if_empty()
            seed.ensure_demo_payroll()
        except Exception:
            logger.exception("Seeding failed")
    threading.Thread(target=_event_bus_worker, daemon=True, name="eventbus-init").start()


if __name__ == "__main__":
    startup()
    app.run(host="0.0.0.0", port=PORT, threaded=True)

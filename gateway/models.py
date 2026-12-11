"""Gateway persistence: user accounts (IAM) and the append-only, hash-chained audit log."""
import hashlib
import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone

from shared.auth import hash_password, check_password
from shared.models import get_db, row_to_dict, rows_to_list

logger = logging.getLogger("gateway.models")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("GATEWAY_DB_PATH", os.path.join(BASE_DIR, "data", "gateway.db"))

MAX_FAILED_ATTEMPTS = 5
LOCKOUT_MINUTES = 15
TS_FORMAT = "%Y-%m-%d %H:%M:%S"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('employee', 'manager', 'hr', 'executive', 'admin')),
    department_scope TEXT,
    is_active BOOLEAN DEFAULT 1,
    failed_attempts INTEGER DEFAULT 0,
    locked_until DATETIME,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
    user_id INTEGER,
    action TEXT NOT NULL,
    resource TEXT NOT NULL,
    resource_id TEXT,
    details TEXT,
    ip_address TEXT,
    previous_hash TEXT,
    entry_hash TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_users_employee ON users(employee_id);
CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_log(user_id);
CREATE INDEX IF NOT EXISTS idx_audit_resource ON audit_log(resource, resource_id);

-- SEC: the audit log is append-only; the database itself rejects edits and deletes.
CREATE TRIGGER IF NOT EXISTS audit_log_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_log_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
"""

# Demo accounts are linked to the employees created by core_hr/seed.py
# (1 Ayse Yilmaz CEO, 2 Mehmet Demir HR Manager, 4 Can Ozturk Eng. Manager, 6 Burak Celik Engineer).
# Departments: 1 Executive, 2 HR, 3 Engineering, 4 Marketing, 5 Sales, 6 Finance.
DEMO_USERS = [
    # username, password, role, employee_id, department_scope
    ("exec1", "exec123", "executive", 1, None),
    ("hr_user", "hr123", "hr", 2, [2, 3, 4, 5, 6]),
    ("manager1", "mgr123", "manager", 4, [3]),
    ("employee1", "emp123", "employee", 6, [3]),
]

_audit_lock = threading.Lock()


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _connect(db_path=None):
    return get_db(db_path or DB_PATH)


def init_db(db_path=None):
    path = db_path or DB_PATH
    conn = _connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()
    return path


# ----------------------------------------------------------------------------- users
def _parse_scope(raw):
    if raw in (None, ""):
        return []
    if isinstance(raw, list):
        return raw
    try:
        val = json.loads(raw)
        return val if isinstance(val, list) else [val]
    except (TypeError, ValueError):
        return [int(x) for x in str(raw).split(",") if x.strip().isdigit()]


def serialize_user(row):
    """Public representation of a user (never includes the password hash)."""
    if row is None:
        return None
    d = row_to_dict(row)
    d.pop("password_hash", None)
    d["department_scope"] = _parse_scope(d.get("department_scope"))
    d["is_active"] = bool(d.get("is_active"))
    return d


def get_user_by_username(username, db_path=None):
    conn = _connect(db_path)
    try:
        return conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    finally:
        conn.close()


def get_user_by_id(user_id, db_path=None):
    conn = _connect(db_path)
    try:
        return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    finally:
        conn.close()


def list_users(db_path=None):
    conn = _connect(db_path)
    try:
        return [serialize_user(r) for r in conn.execute("SELECT * FROM users ORDER BY id").fetchall()]
    finally:
        conn.close()


def count_users(db_path=None):
    conn = _connect(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    finally:
        conn.close()


def create_user(username, password, role, employee_id=None, department_scope=None, db_path=None):
    conn = _connect(db_path)
    try:
        cur = conn.execute(
            "INSERT INTO users (employee_id, username, password_hash, role, department_scope) "
            "VALUES (?, ?, ?, ?, ?)",
            (employee_id, username, hash_password(password), role,
             json.dumps(department_scope) if department_scope else None))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def update_user(user_id, fields, db_path=None):
    allowed = {"role", "is_active", "department_scope", "employee_id"}
    sets, params = [], []
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k == "department_scope":
            v = json.dumps(_parse_scope(v)) if v else None
        if k == "is_active":
            v = 1 if v else 0
        sets.append(f"{k} = ?")
        params.append(v)
    if "password" in fields and fields["password"]:
        sets.append("password_hash = ?")
        params.append(hash_password(fields["password"]))
    if not sets:
        return False
    sets.append("updated_at = ?")
    params.append(utcnow().strftime(TS_FORMAT))
    conn = _connect(db_path)
    try:
        cur = conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE id = ?", params + [user_id])
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def find_users_by_employee(employee_id, db_path=None):
    conn = _connect(db_path)
    try:
        return conn.execute("SELECT * FROM users WHERE employee_id = ?", (employee_id,)).fetchall()
    finally:
        conn.close()


def set_active_by_employee(employee_id, active, db_path=None):
    """Enable/disable every account linked to an employee. Returns affected user ids."""
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id FROM users WHERE employee_id = ? AND is_active = ?",
            (employee_id, 0 if active else 1)).fetchall()
        ids = [r["id"] for r in rows]
        if ids:
            conn.execute(
                f"UPDATE users SET is_active = ?, updated_at = ? WHERE id IN ({','.join('?' * len(ids))})",
                [1 if active else 0, utcnow().strftime(TS_FORMAT)] + ids)
            conn.commit()
        return ids
    finally:
        conn.close()


# ----------------------------------------------------------------------------- lockout
def _parse_ts(value):
    if not value:
        return None
    for fmt in (TS_FORMAT, "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(str(value), fmt)
        except ValueError:
            continue
    return None


def lock_remaining_seconds(user_row):
    """Seconds until the account unlocks (0 if not locked)."""
    until = _parse_ts(user_row["locked_until"]) if user_row else None
    if until is None:
        return 0
    remaining = (until - utcnow()).total_seconds()
    return int(remaining) if remaining > 0 else 0


def register_failed_login(user_id, db_path=None):
    """Increment the failure counter; lock for 15 minutes on the 5th failure.
    Returns (failed_attempts, locked: bool)."""
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT failed_attempts, locked_until FROM users WHERE id = ?",
                           (user_id,)).fetchone()
        attempts = (row["failed_attempts"] or 0) + 1
        locked = attempts >= MAX_FAILED_ATTEMPTS
        locked_until = (utcnow() + timedelta(minutes=LOCKOUT_MINUTES)).strftime(TS_FORMAT) if locked else None
        conn.execute(
            "UPDATE users SET failed_attempts = ?, locked_until = ?, updated_at = ? WHERE id = ?",
            (attempts, locked_until, utcnow().strftime(TS_FORMAT), user_id))
        conn.commit()
        return attempts, locked
    finally:
        conn.close()


def reset_failed_logins(user_id, db_path=None):
    conn = _connect(db_path)
    try:
        conn.execute("UPDATE users SET failed_attempts = 0, locked_until = NULL WHERE id = ?", (user_id,))
        conn.commit()
    finally:
        conn.close()


# ----------------------------------------------------------------------------- seeding
def seed_default_users(db_path=None, include_demo=True):
    """Create admin/admin123 (+ demo accounts) when the users table is empty."""
    if count_users(db_path) > 0:
        return False
    create_user("admin", "admin123", "admin", db_path=db_path)
    if include_demo:
        for username, password, role, emp_id, scope in DEMO_USERS:
            create_user(username, password, role, emp_id, scope, db_path=db_path)
    logger.info("Seeded default gateway users")
    return True


# ----------------------------------------------------------------------------- audit log
def compute_entry_hash(previous_hash, timestamp, user_id, action, resource, resource_id, details):
    """entry_hash = sha256(prev_hash + timestamp + user_id + action + resource + resource_id + details)"""
    parts = [previous_hash, timestamp, user_id, action, resource, resource_id, details]
    material = "".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def append_audit(action, resource, user_id=None, resource_id=None, details=None,
                 ip_address=None, db_path=None):
    """Append one entry, chaining it to the previous entry's hash. Returns the new entry."""
    if details is not None and not isinstance(details, str):
        details = json.dumps(details, sort_keys=True, default=str)
    resource_id = None if resource_id is None else str(resource_id)
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
    with _audit_lock:
        conn = _connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            last = conn.execute("SELECT entry_hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
            prev = last["entry_hash"] if last else None
            entry_hash = compute_entry_hash(prev, timestamp, user_id, action, resource, resource_id, details)
            cur = conn.execute(
                "INSERT INTO audit_log (timestamp, user_id, action, resource, resource_id, details, "
                "ip_address, previous_hash, entry_hash) VALUES (?,?,?,?,?,?,?,?,?)",
                (timestamp, user_id, action, resource, resource_id, details, ip_address, prev, entry_hash))
            conn.commit()
            return {"id": cur.lastrowid, "timestamp": timestamp, "previous_hash": prev,
                    "entry_hash": entry_hash}
        finally:
            conn.close()


def verify_audit_chain(db_path=None):
    """Recompute every hash in order. Returns {"valid", "entries", "first_invalid_id", "reason"}."""
    conn = _connect(db_path)
    try:
        rows = conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()
    finally:
        conn.close()
    prev = None
    for r in rows:
        if r["previous_hash"] != prev:
            return {"valid": False, "entries": len(rows), "first_invalid_id": r["id"],
                    "reason": "previous_hash does not match preceding entry"}
        expected = compute_entry_hash(prev, r["timestamp"], r["user_id"], r["action"], r["resource"],
                                      r["resource_id"], r["details"])
        if expected != r["entry_hash"]:
            return {"valid": False, "entries": len(rows), "first_invalid_id": r["id"],
                    "reason": "entry_hash mismatch (entry was modified)"}
        prev = r["entry_hash"]
    return {"valid": True, "entries": len(rows), "first_invalid_id": None, "reason": None}


def list_audit(limit=100, offset=0, user_id=None, action=None, db_path=None):
    where, params = [], []
    if user_id is not None:
        where.append("user_id = ?")
        params.append(user_id)
    if action:
        where.append("action = ?")
        params.append(action)
    sql = "SELECT * FROM audit_log" + (" WHERE " + " AND ".join(where) if where else "") + \
        " ORDER BY id DESC LIMIT ? OFFSET ?"
    conn = _connect(db_path)
    try:
        return rows_to_list(conn.execute(sql, params + [limit, offset]).fetchall())
    finally:
        conn.close()


def password_matches(password, user_row):
    try:
        return check_password(password, user_row["password_hash"])
    except (ValueError, TypeError):
        return False

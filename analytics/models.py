"""Analytics service data layer (SQLite: data/analytics.db).

PRIVACY: this database NEVER stores raw employee ids. Every employee is
identified exclusively by ``pseudonym`` (HMAC-SHA256 from shared.auth).
"""
import os
import hashlib
from datetime import datetime, timezone

from shared.models import get_db, row_to_dict, rows_to_list  # noqa: F401  (re-exported)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB_PATH = os.environ.get(
    "ANALYTICS_DB_PATH", os.path.join(BASE_DIR, "data", "analytics.db")
)

FACT_COLUMNS = (
    "department_code", "position_level", "tenure_months", "age_bracket",
    "performance_rating", "training_hours", "absence_days", "overtime_hours",
    "salary_band", "is_terminated", "termination_reason",
)
ADDITIVE_COLUMNS = ("training_hours", "absence_days", "overtime_hours")

SCHEMA = """
CREATE TABLE IF NOT EXISTS employee_facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pseudonym TEXT NOT NULL,
    department_code TEXT,
    position_level TEXT,
    tenure_months REAL DEFAULT 0,
    age_bracket TEXT,
    performance_rating REAL,
    training_hours REAL DEFAULT 0,
    absence_days REAL DEFAULT 0,
    overtime_hours REAL DEFAULT 0,
    salary_band TEXT,
    is_terminated INTEGER DEFAULT 0,
    termination_reason TEXT,
    snapshot_date TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (pseudonym, snapshot_date)
);
CREATE INDEX IF NOT EXISTS idx_facts_pseudonym ON employee_facts (pseudonym);
CREATE INDEX IF NOT EXISTS idx_facts_snapshot ON employee_facts (snapshot_date);

CREATE TABLE IF NOT EXISTS workforce_forecasts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    generated_at TEXT NOT NULL,
    target_month TEXT NOT NULL,
    metric TEXT NOT NULL,
    value REAL,
    method TEXT
);

CREATE TABLE IF NOT EXISTS attrition_predictions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pseudonym TEXT NOT NULL,
    risk_score REAL NOT NULL,
    risk_level TEXT,
    model_version TEXT,
    predicted_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attr_pseudonym ON attrition_predictions (pseudonym);

CREATE TABLE IF NOT EXISTS skill_gaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    department_code TEXT NOT NULL,
    skill TEXT NOT NULL,
    required_level REAL,
    current_level REAL,
    gap REAL,
    employee_count INTEGER DEFAULT 0,
    updated_at TEXT NOT NULL,
    UNIQUE (department_code, skill)
);

CREATE TABLE IF NOT EXISTS scenarios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    parameters TEXT NOT NULL,
    baseline TEXT,
    results TEXT,
    created_at TEXT NOT NULL
);

-- Idempotency log for event handlers (hashed ids only).
CREATE TABLE IF NOT EXISTS processed_events (
    event_hash TEXT PRIMARY KEY,
    processed_at TEXT NOT NULL
);
"""


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def month_start(dt=None) -> str:
    dt = dt or datetime.now(timezone.utc)
    return f"{dt.year:04d}-{dt.month:02d}-01"


def init_db(db_path: str = None):
    """Create schema; returns the db path used."""
    db_path = db_path or DEFAULT_DB_PATH
    conn = get_db(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()
    return db_path


# ---------------------------------------------------------------- facts

def latest_rows(conn, as_of: str = None) -> list:
    """Latest fact row per pseudonym (optionally at/before ``as_of``)."""
    where = "WHERE snapshot_date <= ?" if as_of else ""
    params = (as_of,) if as_of else ()
    rows = conn.execute(
        f"""SELECT f.* FROM employee_facts f
            JOIN (SELECT pseudonym, MAX(snapshot_date) md FROM employee_facts
                  {where} GROUP BY pseudonym) m
              ON f.pseudonym = m.pseudonym AND f.snapshot_date = m.md""",
        params,
    ).fetchall()
    return rows_to_list(rows)


def upsert_fact(conn, pseudonym: str, fields: dict = None, add: dict = None,
                snapshot_date: str = None) -> None:
    """Upsert the fact row for ``pseudonym`` in the given monthly snapshot.

    ``fields`` overwrite columns; ``add`` increments additive columns.
    A new monthly snapshot is seeded from the pseudonym's previous snapshot.
    Updates to an already-terminated employee are applied to the terminating
    snapshot in place (so leavers are not carried into later months).
    """
    fields = {k: v for k, v in (fields or {}).items() if k in FACT_COLUMNS}
    add = {k: v for k, v in (add or {}).items() if k in ADDITIVE_COLUMNS}
    snapshot_date = snapshot_date or month_start()
    now = utcnow_iso()

    prior = conn.execute(
        """SELECT * FROM employee_facts WHERE pseudonym = ?
           ORDER BY snapshot_date DESC LIMIT 1""",
        (pseudonym,),
    ).fetchone()

    if prior is not None and prior["snapshot_date"] == snapshot_date:
        target_date = snapshot_date
    elif prior is not None and prior["is_terminated"]:
        target_date = prior["snapshot_date"]  # update leaver in place
    else:
        target_date = snapshot_date
        seed = {c: prior[c] for c in FACT_COLUMNS} if prior is not None else {}
        seed.setdefault("is_terminated", 0)
        cols = ["pseudonym", "snapshot_date", "updated_at"] + list(seed.keys())
        vals = [pseudonym, snapshot_date, now] + list(seed.values())
        conn.execute(
            f"INSERT INTO employee_facts ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))})",
            vals,
        )

    sets, params = ["updated_at = ?"], [now]
    for col, val in fields.items():
        sets.append(f"{col} = ?")
        params.append(val)
    for col, val in add.items():
        sets.append(f"{col} = COALESCE({col}, 0) + ?")
        params.append(float(val))
    params += [pseudonym, target_date]
    conn.execute(
        f"UPDATE employee_facts SET {', '.join(sets)} "
        f"WHERE pseudonym = ? AND snapshot_date = ?",
        params,
    )


# ---------------------------------------------------------------- events

def mark_event_processed(conn, event_id: str) -> bool:
    """Return True if event is new (and record it); False if duplicate.

    The event id is hashed so no upstream identifier is persisted verbatim.
    """
    h = hashlib.sha256(str(event_id).encode()).hexdigest()
    cur = conn.execute(
        "INSERT OR IGNORE INTO processed_events (event_hash, processed_at) VALUES (?, ?)",
        (h, utcnow_iso()),
    )
    return cur.rowcount == 1

"""core_hr database schema (SQLite). DB path: data/core_hr.db"""
import os

from shared.models import get_db

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Overridable via env (used by tests / docker volumes). Read at call time via DB_PATH.
DB_PATH = os.environ.get("CORE_HR_DB", os.path.join(BASE_DIR, "data", "core_hr.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS departments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    parent_id   INTEGER REFERENCES departments(id),
    head_id     INTEGER REFERENCES employees(id),
    created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS positions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    title            TEXT NOT NULL,
    department_id    INTEGER REFERENCES departments(id),
    level            TEXT,
    headcount_budget INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS employees (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    first_name            TEXT NOT NULL,
    last_name             TEXT NOT NULL,
    email                 TEXT NOT NULL UNIQUE,
    phone                 TEXT,
    date_of_birth         TEXT,
    national_id_encrypted TEXT,
    address               TEXT,
    hire_date             TEXT NOT NULL,
    termination_date      TEXT,
    employment_type       TEXT NOT NULL DEFAULT 'full_time'
                          CHECK (employment_type IN ('full_time','part_time','contract')),
    department_id         INTEGER REFERENCES departments(id),
    position_id           INTEGER REFERENCES positions(id),
    manager_id            INTEGER REFERENCES employees(id),
    status                TEXT NOT NULL DEFAULT 'active'
                          CHECK (status IN ('active','on_leave','terminated')),
    created_at            TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at            TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS contracts (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id       INTEGER NOT NULL REFERENCES employees(id),
    contract_type     TEXT NOT NULL DEFAULT 'permanent',
    start_date        TEXT NOT NULL,
    end_date          TEXT,
    salary_encrypted  TEXT NOT NULL,
    currency          TEXT NOT NULL DEFAULT 'TRY',
    benefits_package  TEXT,
    document_path     TEXT,
    created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS job_history (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id    INTEGER NOT NULL REFERENCES employees(id),
    position_id    INTEGER REFERENCES positions(id),
    department_id  INTEGER REFERENCES departments(id),
    title          TEXT,
    start_date     TEXT NOT NULL,
    end_date       TEXT,
    change_reason  TEXT,
    created_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS qualifications (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id  INTEGER NOT NULL REFERENCES employees(id),
    type         TEXT NOT NULL DEFAULT 'certification',
    title        TEXT NOT NULL,
    institution  TEXT,
    issue_date   TEXT,
    expiry_date  TEXT,
    created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS attendance (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id  INTEGER NOT NULL REFERENCES employees(id),
    date         TEXT NOT NULL,
    check_in     TEXT,
    check_out    TEXT,
    status       TEXT NOT NULL DEFAULT 'present'
                 CHECK (status IN ('present','absent','late','remote','half_day')),
    notes        TEXT,
    created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (employee_id, date)
);

CREATE TABLE IF NOT EXISTS leave_balances (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id    INTEGER NOT NULL REFERENCES employees(id),
    leave_type     TEXT NOT NULL,
    year           INTEGER NOT NULL,
    entitled_days  REAL NOT NULL DEFAULT 0,
    used_days      REAL NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (employee_id, leave_type, year)
);

CREATE TABLE IF NOT EXISTS leave_requests (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id       INTEGER NOT NULL REFERENCES employees(id),
    leave_type        TEXT NOT NULL,
    start_date        TEXT NOT NULL,
    end_date          TEXT NOT NULL,
    days              REAL NOT NULL,
    reason            TEXT,
    status            TEXT NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending','approved','rejected','cancelled')),
    decided_by        INTEGER,
    decided_at        TEXT,
    decision_comment  TEXT,
    created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS payroll_runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    run_key        TEXT NOT NULL UNIQUE,          -- YYYY-MM (idempotency key)
    period_start   TEXT NOT NULL,
    period_end     TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending','running','completed','failed','rolled_back')),
    employee_count INTEGER NOT NULL DEFAULT 0,
    total_gross    REAL NOT NULL DEFAULT 0,
    total_net      REAL NOT NULL DEFAULT 0,
    initiated_by   TEXT,
    error_message  TEXT,
    started_at     TEXT,
    completed_at   TEXT,
    created_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS payslips (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    payroll_run_id    INTEGER NOT NULL REFERENCES payroll_runs(id),
    employee_id       INTEGER NOT NULL REFERENCES employees(id),
    gross_salary      REAL NOT NULL,
    tax               REAL NOT NULL,
    social_security   REAL NOT NULL,
    bonus             REAL NOT NULL DEFAULT 0,
    net_salary        REAL NOT NULL,
    currency          TEXT NOT NULL DEFAULT 'TRY',
    iban_encrypted    TEXT,
    created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (payroll_run_id, employee_id)
);

CREATE TABLE IF NOT EXISTS benefits (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT NOT NULL UNIQUE,
    description      TEXT,
    category         TEXT,
    monthly_cost     REAL NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS employee_benefits (
    employee_id  INTEGER NOT NULL REFERENCES employees(id),
    benefit_id   INTEGER NOT NULL REFERENCES benefits(id),
    enrolled_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    status       TEXT NOT NULL DEFAULT 'active',
    PRIMARY KEY (employee_id, benefit_id)
);

CREATE TABLE IF NOT EXISTS documents (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id  INTEGER NOT NULL REFERENCES employees(id),
    doc_type     TEXT NOT NULL DEFAULT 'other',
    title        TEXT NOT NULL,
    file_path    TEXT,
    uploaded_by  TEXT,
    created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_emp_dept      ON employees(department_id);
CREATE INDEX IF NOT EXISTS idx_emp_manager   ON employees(manager_id);
CREATE INDEX IF NOT EXISTS idx_emp_status    ON employees(status);
CREATE INDEX IF NOT EXISTS idx_contract_emp  ON contracts(employee_id);
CREATE INDEX IF NOT EXISTS idx_att_emp_date  ON attendance(employee_id, date);
CREATE INDEX IF NOT EXISTS idx_leave_emp     ON leave_requests(employee_id, status);
CREATE INDEX IF NOT EXISTS idx_payslip_emp   ON payslips(employee_id);
CREATE INDEX IF NOT EXISTS idx_docs_emp      ON documents(employee_id);
"""


def init_db(db_path: str = None):
    """Create all tables (idempotent)."""
    path = db_path or DB_PATH
    conn = get_db(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()

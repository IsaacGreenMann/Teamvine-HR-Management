"""Talent service database layer (SQLite at data/talent.db)."""
import json
import os

from shared.models import get_db, row_to_dict, rows_to_list  # noqa: F401

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("TALENT_DB_PATH", os.path.join(BASE_DIR, "data", "talent.db"))

# Columns stored as JSON text, per table
JSON_FIELDS = {
    "job_requisitions": ("required_skills", "preferred_skills"),
    "candidates": ("skills",),
    "performance_reviews": ("kpi_scores", "okr_progress"),
    "competencies": ("proficiency_levels",),
    "career_paths": ("required_competencies", "required_training"),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS job_requisitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    department_id INTEGER,
    position_id INTEGER,
    description TEXT,
    required_skills TEXT NOT NULL DEFAULT '[]',
    preferred_skills TEXT NOT NULL DEFAULT '[]',
    min_experience_years REAL NOT NULL DEFAULT 0,
    employment_type TEXT NOT NULL DEFAULT 'full_time',
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft','open','in_progress','filled','cancelled')),
    created_by INTEGER,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    first_name TEXT,
    last_name TEXT,
    email TEXT UNIQUE,
    phone TEXT,
    cv_text TEXT,
    skills TEXT NOT NULL DEFAULT '[]',
    experience_years REAL NOT NULL DEFAULT 0,
    source TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    anonymize_after TEXT,
    anonymized INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    requisition_id INTEGER NOT NULL REFERENCES job_requisitions(id) ON DELETE CASCADE,
    stage TEXT NOT NULL DEFAULT 'applied'
        CHECK (stage IN ('applied','screened','interview_scheduled','interviewed',
                         'offered','hired','rejected')),
    cv_match_score REAL,
    notes TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE (candidate_id, requisition_id)
);

CREATE TABLE IF NOT EXISTS interviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    interviewer_id INTEGER,
    scheduled_at TEXT,
    duration_minutes INTEGER NOT NULL DEFAULT 60,
    type TEXT NOT NULL DEFAULT 'video'
        CHECK (type IN ('phone','video','onsite','technical')),
    feedback TEXT,
    rating INTEGER CHECK (rating IS NULL OR (rating BETWEEN 1 AND 5)),
    status TEXT NOT NULL DEFAULT 'scheduled'
);

CREATE TABLE IF NOT EXISTS onboarding_checklists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL,
    checklist_type TEXT NOT NULL DEFAULT 'onboarding',
    task TEXT NOT NULL,
    department TEXT,
    assigned_to TEXT,
    due_date TEXT,
    completed INTEGER NOT NULL DEFAULT 0,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_onboarding_employee ON onboarding_checklists(employee_id);

CREATE TABLE IF NOT EXISTS performance_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL,
    reviewer_id INTEGER,
    review_period TEXT,
    type TEXT NOT NULL DEFAULT 'manager'
        CHECK (type IN ('self','manager','peer','360')),
    kpi_scores TEXT NOT NULL DEFAULT '{}',
    okr_progress TEXT NOT NULL DEFAULT '{}',
    overall_rating REAL,
    strengths TEXT,
    areas_for_improvement TEXT,
    comments TEXT,
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft','submitted','acknowledged')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    submitted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_reviews_employee ON performance_reviews(employee_id);

CREATE TABLE IF NOT EXISTS training_programs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT,
    category TEXT,
    provider TEXT,
    duration_hours REAL NOT NULL DEFAULT 0,
    mandatory INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS employee_trainings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL,
    program_id INTEGER NOT NULL REFERENCES training_programs(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'enrolled'
        CHECK (status IN ('enrolled','in_progress','completed','cancelled')),
    enrolled_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    completed_at TEXT,
    score REAL,
    UNIQUE (employee_id, program_id)
);

CREATE TABLE IF NOT EXISTS competencies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT,
    category TEXT,
    proficiency_levels TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS career_paths (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT,
    from_position_id INTEGER,
    to_position_id INTEGER,
    required_competencies TEXT NOT NULL DEFAULT '[]',
    required_training TEXT NOT NULL DEFAULT '[]',
    typical_years REAL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS succession_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id INTEGER NOT NULL,
    incumbent_id INTEGER,
    successor_id INTEGER,
    readiness TEXT NOT NULL DEFAULT 'ready_1_2_years'
        CHECK (readiness IN ('ready_now','ready_1_2_years','ready_3_5_years')),
    risk_of_loss TEXT NOT NULL DEFAULT 'low'
        CHECK (risk_of_loss IN ('low','medium','high')),
    notes TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
"""


def get_conn():
    """Open a connection to the talent database (path resolved at call time)."""
    return get_db(DB_PATH)


def init_db():
    conn = get_conn()
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def decode_row(table: str, row):
    """Convert a sqlite row to dict, decoding JSON columns."""
    d = row_to_dict(row)
    if d is None:
        return None
    for f in JSON_FIELDS.get(table, ()):
        raw = d.get(f)
        if isinstance(raw, str):
            try:
                d[f] = json.loads(raw)
            except ValueError:
                d[f] = [] if raw == "" else raw
    return d


def decode_rows(table: str, rows):
    return [decode_row(table, r) for r in rows]

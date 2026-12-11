"""Seed pseudonymized employee facts so analytics dashboards work without waiting for events."""
import logging
import os
from datetime import date, timedelta

from shared.auth import pseudonymize
from shared.models import db_cursor

import models

logger = logging.getLogger(__name__)

# Enough rows (>=5 per major dept group) so small-group suppression does not hide everything.
FACTS = [
    # Engineering
    (6, "Engineering", "Mid", 36, "25-30", 4.2, 16, 2, 10, "band_C", 0),
    (5, "Engineering", "Senior", 58, "30-35", 4.6, 24, 1, 5, "band_B", 0),
    (7, "Engineering", "Mid", 28, "25-30", 3.8, 12, 3, 8, "band_C", 0),
    (8, "Engineering", "Mid", 18, "20-25", 3.5, 8, 4, 2, "band_D", 0),
    (16, "Engineering", "Senior", 70, "35-40", 4.4, 20, 1, 12, "band_B", 0),
    (17, "Engineering", "Mid", 40, "30-35", 3.9, 10, 2, 6, "band_C", 0),
    (18, "Engineering", "Mid", 12, "25-30", 3.6, 6, 1, 4, "band_C", 0),
    (22, "Engineering", "Mid", 24, "25-30", 3.7, 8, 2, 3, "band_C", 0),
    (25, "Engineering", "Mid", 48, "30-35", 4.1, 14, 1, 7, "band_C", 0),
    # Marketing
    (13, "Marketing", "Manager", 48, "35-40", 4.3, 10, 1, 4, "band_B", 0),
    (14, "Marketing", "Mid", 36, "30-35", 4.0, 8, 2, 3, "band_C", 0),
    (15, "Marketing", "Junior", 12, "20-25", 3.4, 4, 3, 1, "band_D", 0),
    (23, "Marketing", "Mid", 20, "25-30", 3.8, 6, 1, 2, "band_C", 0),
    (101, "Marketing", "Mid", 30, "30-35", 3.9, 5, 2, 2, "band_C", 0),  # synthetic for k>=5
    # Sales
    (9, "Sales", "Manager", 60, "35-40", 4.1, 6, 1, 5, "band_B", 0),
    (10, "Sales", "Junior", 24, "25-30", 3.5, 4, 5, 8, "band_D", 0),
    (20, "Sales", "Junior", 10, "20-25", 3.2, 2, 2, 4, "band_D", 0),
    (24, "Sales", "Junior", 40, "30-35", 3.7, 4, 3, 6, "band_D", 0),
    (102, "Sales", "Junior", 18, "25-30", 3.3, 3, 4, 5, "band_D", 0),
    # HR
    (2, "Human Resources", "Manager", 72, "40-45", 4.5, 12, 1, 2, "band_B", 0),
    (3, "Human Resources", "Mid", 36, "30-35", 4.0, 10, 2, 1, "band_C", 0),
    (19, "Human Resources", "Mid", 24, "25-30", 3.8, 8, 1, 1, "band_C", 0),
    (103, "Human Resources", "Mid", 18, "25-30", 3.6, 6, 2, 1, "band_C", 0),
    (104, "Human Resources", "Junior", 12, "20-25", 3.4, 4, 1, 0, "band_D", 0),
    # Finance
    (11, "Finance", "Manager", 84, "40-45", 4.4, 8, 1, 2, "band_B", 0),
    (12, "Finance", "Mid", 24, "25-30", 3.7, 4, 2, 3, "band_C", 0),
    (21, "Finance", "Mid", 30, "30-35", 3.9, 6, 1, 2, "band_C", 0),
    (105, "Finance", "Mid", 16, "25-30", 3.5, 4, 3, 1, "band_C", 0),
    (106, "Finance", "Junior", 8, "20-25", 3.2, 2, 2, 1, "band_D", 0),
    # Terminated examples for attrition model
    (201, "Engineering", "Mid", 14, "25-30", 2.8, 2, 12, 25, "band_C", 1),
    (202, "Sales", "Junior", 10, "20-25", 2.5, 0, 15, 20, "band_D", 1),
    (203, "Marketing", "Junior", 8, "20-25", 2.9, 1, 10, 15, "band_D", 1),
    (204, "Engineering", "Mid", 20, "25-30", 3.0, 4, 8, 18, "band_C", 1),
]


def seed_if_empty(db_path=None):
    path = db_path or os.environ.get("ANALYTICS_DB_PATH") or models.DEFAULT_DB_PATH
    with db_cursor(path) as cur:
        if cur.execute("SELECT COUNT(*) FROM employee_facts").fetchone()[0] > 0:
            return False

        snap = date.today().replace(day=1).isoformat()
        now = models.utcnow_iso()
        for emp_id, dept, level, tenure, age, perf, train, absence, ot, band, term in FACTS:
            cur.execute(
                """INSERT INTO employee_facts
                   (pseudonym, department_code, position_level, tenure_months, age_bracket,
                    performance_rating, training_hours, absence_days, overtime_hours,
                    salary_band, is_terminated, termination_reason, snapshot_date, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    pseudonymize(emp_id),
                    dept,
                    level,
                    tenure,
                    age,
                    perf,
                    train,
                    absence,
                    ot,
                    band,
                    term,
                    "resignation" if term else None,
                    snap,
                    now,
                ),
            )

        # Prior month snapshot for forecasting
        prior = (date.today().replace(day=1) - timedelta(days=1)).replace(day=1).isoformat()
        for emp_id, dept, level, tenure, age, perf, train, absence, ot, band, term in FACTS[:20]:
            if term:
                continue
            cur.execute(
                """INSERT INTO employee_facts
                   (pseudonym, department_code, position_level, tenure_months, age_bracket,
                    performance_rating, training_hours, absence_days, overtime_hours,
                    salary_band, is_terminated, snapshot_date, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,0,?,?)""",
                (
                    pseudonymize(emp_id),
                    dept,
                    level,
                    max(0, tenure - 1),
                    age,
                    perf,
                    max(0, train - 2),
                    absence,
                    ot,
                    band,
                    prior,
                    now,
                ),
            )

        skills = [
            ("Engineering", "Python", 4.0, 3.2, 0.8, 9),
            ("Engineering", "System Design", 3.5, 2.5, 1.0, 9),
            ("Marketing", "SEO", 4.0, 3.0, 1.0, 5),
            ("Sales", "CRM", 4.0, 3.4, 0.6, 5),
            ("Human Resources", "Labor Law", 4.0, 3.5, 0.5, 5),
        ]
        for dept, skill, req, cur_lvl, gap, cnt in skills:
            cur.execute(
                """INSERT INTO skill_gaps
                   (department_code, skill, required_level, current_level, gap, employee_count, updated_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (dept, skill, req, cur_lvl, gap, cnt, now),
            )

    logger.info("analytics seeded with %d fact rows (+ prior month)", len(FACTS))
    return True

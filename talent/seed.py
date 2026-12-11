"""Demo seed data for talent service (matches talent/models.py schema)."""
import json
import logging
from datetime import date, timedelta

import models
from shared.models import db_cursor

logger = logging.getLogger(__name__)


def seed_if_empty():
    with db_cursor(models.DB_PATH) as cur:
        if cur.execute("SELECT COUNT(*) FROM job_requisitions").fetchone()[0] > 0:
            return False

        # department_id: 3 Engineering, 4 Marketing, 5 Sales (core_hr seed)
        reqs = [
            (
                "Senior Backend Engineer",
                3,
                5,
                "Build scalable APIs for Teamvine HRM.",
                ["python", "flask", "postgresql", "redis", "docker"],
                ["kubernetes", "aws"],
                4,
                "full_time",
                "open",
                2,
            ),
            (
                "Marketing Specialist",
                4,
                9,
                "Drive campaigns and employer branding.",
                ["marketing", "content", "seo", "analytics"],
                ["figma", "hubspot"],
                2,
                "full_time",
                "open",
                2,
            ),
            (
                "Sales Representative",
                5,
                12,
                "Grow enterprise HR software accounts.",
                ["sales", "crm", "negotiation"],
                ["saas", "turkish"],
                1,
                "full_time",
                "open",
                2,
            ),
        ]
        req_ids = []
        for title, dept, pos, desc, req_sk, pref, exp, etype, status, created_by in reqs:
            cur.execute(
                """INSERT INTO job_requisitions
                   (title, department_id, position_id, description, required_skills,
                    preferred_skills, min_experience_years, employment_type, status, created_by)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    title,
                    dept,
                    pos,
                    desc,
                    json.dumps(req_sk),
                    json.dumps(pref),
                    exp,
                    etype,
                    status,
                    created_by,
                ),
            )
            req_ids.append(cur.lastrowid)

        candidates = [
            (
                "Ali",
                "Vural",
                "ali.vural@gmail.com",
                "Python Flask developer with Redis and Docker experience. Built microservices for 5 years.",
                ["python", "flask", "redis", "docker", "sql"],
                5,
                "linkedin",
            ),
            (
                "Ece",
                "Tan",
                "ece.tan@gmail.com",
                "Marketing professional specializing in SEO, content strategy and analytics dashboards.",
                ["marketing", "seo", "content", "analytics", "hubspot"],
                3,
                "website",
            ),
            (
                "Murat",
                "Sen",
                "murat.sen@gmail.com",
                "Enterprise SaaS sales with CRM expertise and strong negotiation skills.",
                ["sales", "crm", "negotiation", "saas"],
                4,
                "referral",
            ),
            (
                "Derya",
                "Ak",
                "derya.ak@gmail.com",
                "Junior Python developer familiar with Flask basics.",
                ["python", "flask"],
                1,
                "website",
            ),
            (
                "Berk",
                "Yaman",
                "berk.yaman@gmail.com",
                "Full-stack engineer: Python, React, PostgreSQL, Kubernetes.",
                ["python", "react", "postgresql", "kubernetes", "docker"],
                6,
                "linkedin",
            ),
        ]
        cand_ids = []
        anon_date = (date.today() + timedelta(days=365)).isoformat()
        for fn, ln, email, cv, skills, exp, source in candidates:
            cur.execute(
                """INSERT INTO candidates
                   (first_name, last_name, email, phone, cv_text, skills, experience_years,
                    source, status, anonymize_after)
                   VALUES (?,?,?,?,?,?,?,?, 'new', ?)""",
                (
                    fn,
                    ln,
                    email,
                    "+90 532 000 0000",
                    cv,
                    json.dumps(skills),
                    exp,
                    source,
                    anon_date,
                ),
            )
            cand_ids.append(cur.lastrowid)

        apps = [
            (cand_ids[0], req_ids[0], "screened", 80.0),
            (cand_ids[3], req_ids[0], "applied", None),
            (cand_ids[4], req_ids[0], "interview_scheduled", 75.0),
            (cand_ids[1], req_ids[1], "screened", 90.0),
            (cand_ids[2], req_ids[2], "interviewed", 85.0),
        ]
        app_ids = []
        for cid, rid, stage, score in apps:
            cur.execute(
                """INSERT INTO applications (candidate_id, requisition_id, stage, cv_match_score)
                   VALUES (?,?,?,?)""",
                (cid, rid, stage, score),
            )
            app_ids.append(cur.lastrowid)

        cur.execute(
            """INSERT INTO interviews (application_id, interviewer_id, scheduled_at,
                   duration_minutes, type, status)
               VALUES (?, 4, ?, 60, 'technical', 'scheduled')""",
            (app_ids[2], (date.today() + timedelta(days=3)).isoformat() + "T10:00:00Z"),
        )
        cur.execute(
            """INSERT INTO interviews (application_id, interviewer_id, scheduled_at,
                   duration_minutes, type, feedback, rating, status)
               VALUES (?, 9, ?, 45, 'video', 'Strong closer, good culture fit', 4, 'completed')""",
            (app_ids[4], (date.today() - timedelta(days=2)).isoformat() + "T14:00:00Z"),
        )

        programs = [
            ("Secure Coding Essentials", "OWASP and secure Flask practices", "technical", 8, "Internal", 1),
            ("People Management 101", "Fundamentals for new managers", "soft_skills", 12, "External", 0),
            ("KVKK Compliance", "Data privacy for HR systems", "compliance", 4, "Internal", 1),
            ("Advanced Python", "Async, typing, packaging", "technical", 16, "Coursera", 0),
        ]
        prog_ids = []
        for title, desc, cat, hours, provider, mandatory in programs:
            cur.execute(
                """INSERT INTO training_programs
                   (title, description, category, duration_hours, provider, mandatory)
                   VALUES (?,?,?,?,?,?)""",
                (title, desc, cat, hours, provider, mandatory),
            )
            prog_ids.append(cur.lastrowid)

        for emp_id in (4, 5, 6, 7, 16):
            cur.execute(
                """INSERT INTO employee_trainings (employee_id, program_id, status, score, completed_at)
                   VALUES (?, ?, 'completed', 88, ?)""",
                (emp_id, prog_ids[0], date.today().isoformat()),
            )
            cur.execute(
                """INSERT INTO employee_trainings (employee_id, program_id, status)
                   VALUES (?, ?, 'enrolled')""",
                (emp_id, prog_ids[2]),
            )

        cur.execute(
            """INSERT INTO performance_reviews
               (employee_id, reviewer_id, review_period, type, kpi_scores, okr_progress,
                overall_rating, strengths, areas_for_improvement, comments, status, submitted_at)
               VALUES (6, 4, '2026-H1', 'manager', ?, ?, 4.2,
                       'Reliable delivery', 'System design depth', 'Strong mid-year review',
                       'submitted', ?)""",
            (
                json.dumps({"delivery": 4.5, "quality": 4.0, "collaboration": 4.0}),
                json.dumps({"ship_core_hr": 80, "reduce_bugs": 60}),
                date.today().isoformat(),
            ),
        )
        cur.execute(
            """INSERT INTO performance_reviews
               (employee_id, reviewer_id, review_period, type, kpi_scores, okr_progress,
                overall_rating, strengths, comments, status, submitted_at)
               VALUES (5, 4, '2026-H1', 'manager', ?, ?, 4.6,
                       'Technical leadership', 'Mentor of the team', 'submitted', ?)""",
            (
                json.dumps({"delivery": 4.5, "quality": 4.8, "leadership": 4.5}),
                json.dumps({"architecture_refactor": 90}),
                date.today().isoformat(),
            ),
        )

        for name, desc, cat in [
            ("Python", "Backend development", "technical"),
            ("System Design", "Architecture skills", "technical"),
            ("Leadership", "People leadership", "soft_skills"),
            ("SEO", "Search engine optimization", "marketing"),
            ("Sales", "B2B sales", "business"),
        ]:
            cur.execute(
                """INSERT INTO competencies (name, description, category, proficiency_levels)
                   VALUES (?,?,?,?)""",
                (name, desc, cat, json.dumps(["beginner", "intermediate", "advanced", "expert"])),
            )

        cur.execute(
            """INSERT INTO career_paths
               (name, description, from_position_id, to_position_id, required_competencies,
                required_training, typical_years)
               VALUES (?,?,?,?,?,?,?)""",
            (
                "Engineer to Senior",
                "Path from Software Engineer to Senior Software Engineer",
                6,
                5,
                json.dumps(["Python", "System Design"]),
                json.dumps(["Advanced Python"]),
                2.0,
            ),
        )
        cur.execute(
            """INSERT INTO career_paths
               (name, description, from_position_id, to_position_id, required_competencies,
                required_training, typical_years)
               VALUES (?,?,?,?,?,?,?)""",
            (
                "Senior to Manager",
                "Path from Senior Engineer to Engineering Manager",
                5,
                4,
                json.dumps(["Leadership", "System Design"]),
                json.dumps(["People Management 101"]),
                3.0,
            ),
        )

        cur.execute(
            """INSERT INTO succession_plans
               (position_id, incumbent_id, successor_id, readiness, risk_of_loss, notes)
               VALUES (4, 4, 5, 'ready_1_2_years', 'medium', 'Primary successor for Eng Manager')"""
        )
        cur.execute(
            """INSERT INTO succession_plans
               (position_id, incumbent_id, successor_id, readiness, risk_of_loss, notes)
               VALUES (2, 2, 3, 'ready_now', 'low', 'HR Manager backup')"""
        )

        for task, dept in [
            ("Provision laptop & accounts", "IT"),
            ("Assign desk", "Facilities"),
            ("Orientation session", "HR"),
            ("Sign paperwork", "HR"),
        ]:
            cur.execute(
                """INSERT INTO onboarding_checklists
                   (employee_id, checklist_type, task, department, due_date, completed)
                   VALUES (18, 'onboarding', ?, ?, ?, 0)""",
                (task, dept, (date.today() + timedelta(days=7)).isoformat()),
            )

    logger.info("talent seeded with demo data")
    return True

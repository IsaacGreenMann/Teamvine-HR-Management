"""Demo seed data for AI service (surveys, recommendations, recognitions)."""
import json
import logging
from datetime import date, timedelta

from shared.models import db_cursor

import models

logger = logging.getLogger(__name__)


def seed_if_empty():
    with db_cursor(models.DB_PATH) as cur:
        if cur.execute("SELECT COUNT(*) FROM surveys").fetchone()[0] > 0:
            return False

        questions = [
            {"id": 1, "text": "How satisfied are you with your role?", "type": "rating"},
            {"id": 2, "text": "Do you feel supported by your manager?", "type": "rating"},
            {"id": 3, "text": "What could we improve?", "type": "text"},
        ]
        cur.execute(
            """INSERT INTO surveys (title, description, questions, is_anonymous, status,
                   start_date, end_date, created_by)
               VALUES (?,?,?,1,'active',?,?,2)""",
            (
                "Q1 Employee Engagement",
                "Quarterly pulse survey",
                json.dumps(questions),
                date.today().isoformat(),
                (date.today() + timedelta(days=30)).isoformat(),
            ),
        )
        survey_id = cur.lastrowid

        responses = [
            ("anon_a1", {"1": 5, "2": 4, "3": "Great teamwork and supportive culture"}, 0.7),
            ("anon_a2", {"1": 3, "2": 3, "3": "Need better tools and less overtime"}, -0.2),
            ("anon_a3", {"1": 4, "2": 5, "3": "Happy with benefits and leave policy"}, 0.6),
            ("anon_a4", {"1": 2, "2": 2, "3": "Frustrated with workload and unclear goals"}, -0.6),
            ("anon_a5", {"1": 4, "2": 4, "3": "Good collaboration across teams"}, 0.5),
        ]
        for pseudo, answers, sentiment in responses:
            cur.execute(
                """INSERT INTO survey_responses
                   (survey_id, respondent_pseudonym, answers, sentiment_score)
                   VALUES (?,?,?,?)""",
                (survey_id, pseudo, json.dumps(answers), sentiment),
            )

        cur.execute(
            """INSERT INTO recognitions (giver_id, receiver_id, category, message, points)
               VALUES (4, 5, 'leadership', 'Excellent mentoring on the architecture redesign', 10)"""
        )
        cur.execute(
            """INSERT INTO recognitions (giver_id, receiver_id, category, message, points)
               VALUES (2, 6, 'teamwork', 'Helped HR automate leave reminders', 5)"""
        )
        cur.execute(
            """INSERT INTO recognitions (giver_id, receiver_id, category, message, points)
               VALUES (5, 7, 'innovation', 'Proposed a smart CV screening improvement', 8)"""
        )

        cur.execute(
            """INSERT INTO ai_recommendations
               (type, target_id, recommendation, reasoning, confidence, status)
               VALUES ('recruitment', 1,
                       'Interview Ali Vural next — strong Flask/Redis match',
                       'CV match score 80%+ against Senior Backend Engineer requisition',
                       0.82, 'pending')"""
        )
        cur.execute(
            """INSERT INTO ai_recommendations
               (type, target_id, recommendation, reasoning, confidence, status)
               VALUES ('development', 6,
                       'Enroll Burak Celik in Advanced Python and System Design mentoring',
                       'Competency gap on system design; high potential career path',
                       0.75, 'pending')"""
        )
        cur.execute(
            """INSERT INTO ai_recommendations
               (type, target_id, recommendation, reasoning, confidence, status)
               VALUES ('talent_match', 5,
                       'Consider Elif Arslan for Engineering Manager succession track',
                       'Strong performance and leadership signals',
                       0.7, 'pending')"""
        )

    logger.info("ai seeded with surveys, recognitions, recommendations")
    return True

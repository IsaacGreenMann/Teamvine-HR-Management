"""Teamvine AI service (port 5004): copilot, workflows, surveys, recognitions,
recommendations.

Design notes
- All endpoints are internal (X-Internal-Token); the API gateway handles JWT.
- The copilot only ever uses data about the asking user in prompts.
- AI recommendations are advisory: they are created as 'pending' and are never
  applied automatically; only an explicit human decision changes their status.
"""
import logging
import os
import re
import time
from datetime import datetime, timezone

import requests
from flask import Flask, jsonify, request
from flask_cors import CORS

import models
from models import connection, dumps, loads
from shared.auth import pseudonymize, require_internal_token
from shared.events import EventBus
from shared.models import row_to_dict, rows_to_list

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("teamvine.ai")

PORT = int(os.environ.get("PORT", 5004))
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://host.docker.internal:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "tinyllama")  # e.g. tinyllama | phi
OLLAMA_TIMEOUT = 10  # seconds
MAX_QUESTION_LEN = 1000
HR_APPROVAL_DAYS_THRESHOLD = 5  # leave longer than this also needs HR approval
MIN_ANONYMOUS_RESULTS = 3  # don't reveal aggregates of fewer responses

app = Flask(__name__)
CORS(app)

bus = EventBus(consumer_group="ai")

# --------------------------------------------------------------------------
# Company policies (rule-based copilot knowledge base)
# --------------------------------------------------------------------------
COMPANY_POLICIES = {
    "leave_balance": {
        "keywords": ["leave balance", "remaining leave", "leave days", "days off",
                     "how many days", "days left", "leave left", "time off balance"],
        "answer": ("Full-time employees receive 20 days of paid annual leave per year, "
                   "accrued monthly. You can check your current leave balance under "
                   "'My Leave' in the Teamvine portal. Unused days up to 5 may be "
                   "carried over into the next calendar year."),
    },
    "vacation_days": {
        "keywords": ["vacation days", "vacation", "annual leave", "paid time off",
                     "pto", "request leave", "request time off", "take leave"],
        "answer": ("Annual leave is 20 working days per year (25 after 5 years of "
                   "service). Submit a leave request in the portal at least 5 working "
                   "days in advance; your manager (and HR for leave longer than "
                   "5 days) must approve it."),
    },
    "sick_leave": {
        "keywords": ["sick leave", "sick day", "sick days", "medical leave",
                     "illness", "doctor", "unwell", "sick"],
        "answer": ("Employees get 10 paid sick days per year. Notify your manager as "
                   "early as possible on the first day of absence. A medical report "
                   "is required for absences longer than 2 consecutive days."),
    },
    "payroll": {
        "keywords": ["payroll", "payslip", "pay slip", "salary", "paycheck",
                     "pay day", "payday", "wage", "net pay", "deduction"],
        "answer": ("Salaries are paid on the last working day of each month by bank "
                   "transfer. Your payslip is available in the portal under "
                   "'Payroll > Payslips' on the payment day. For discrepancies "
                   "contact payroll@teamvine.example within 10 working days."),
    },
    "benefits": {
        "keywords": ["benefit", "benefits", "health insurance", "insurance",
                     "pension", "retirement", "meal card", "gym", "bonus"],
        "answer": ("Teamvine benefits include private health insurance (employee and "
                   "dependants), a meal allowance, a pension contribution plan and an "
                   "annual performance bonus. Enrolment details are under "
                   "'Benefits' in the portal or via the HR team."),
    },
    "holiday_policy": {
        "keywords": ["holiday policy", "public holiday", "public holidays",
                     "holidays", "holiday", "bank holiday", "company holiday",
                     "office closed"],
        "answer": ("Teamvine observes all national public holidays, plus company "
                   "closure between 25 December and 1 January. If a public holiday "
                   "falls on a weekend, no compensatory day is granted unless "
                   "stated by HR."),
    },
    "remote_work": {
        "keywords": ["remote work", "work from home", "wfh", "hybrid", "remote",
                     "telework"],
        "answer": ("Eligible roles may work remotely up to 2 days per week with "
                   "manager approval. Core hours are 10:00-16:00 and you must be "
                   "reachable on company chat."),
    },
    "parental_leave": {
        "keywords": ["maternity", "paternity", "parental leave", "parental",
                     "newborn", "adoption"],
        "answer": ("Maternity leave is 16 weeks, paternity leave is 2 weeks and "
                   "adoption leave follows the same entitlements. Please notify HR "
                   "at least 8 weeks in advance where possible."),
    },
    "training": {
        "keywords": ["training", "learning", "course", "certification",
                     "development budget", "conference"],
        "answer": ("Each employee has an annual learning budget of 1,000 and up to "
                   "5 paid training days. Agree the course with your manager, then "
                   "submit it through the 'Development' section of the portal."),
    },
    "expenses": {
        "keywords": ["expense", "expenses", "reimbursement", "reimburse",
                     "travel claim", "business trip"],
        "answer": ("Submit expense claims with receipts within 30 days. Approved "
                   "claims are reimbursed with the next payroll run."),
    },
}

FALLBACK_ANSWER = (
    "I'm sorry, I couldn't find an answer to that question. I can help with leave "
    "balance, vacation and sick leave, payroll and payslips, benefits and holiday "
    "policy. For anything else please contact HR at hr@teamvine.example."
)

# Only these fields of the asking user's own context may reach the LLM prompt.
ALLOWED_CONTEXT_FIELDS = (
    "name", "department", "position", "hire_date", "manager_name",
    "leave_balance", "annual_leave_remaining", "sick_leave_remaining",
)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def error(message, status=400):
    return jsonify({"error": message}), status


def publish_event(event_type, data):
    """Publish an event; never let a bus outage break an HTTP request."""
    try:
        return bus.publish(event_type, data)
    except Exception as e:  # pragma: no cover - defensive
        logger.error("Event publish failed (%s): %s", event_type, e)
        return None


def body():
    return request.get_json(silent=True) or {}


def page_args():
    try:
        limit = max(1, min(int(request.args.get("limit", 100)), 500))
        offset = max(0, int(request.args.get("offset", 0)))
    except ValueError:
        limit, offset = 100, 0
    return limit, offset


def build_where(filters):
    """filters: list of (column, value); skips None values."""
    clauses, params = [], []
    for col, val in filters:
        if val is not None and val != "":
            clauses.append(f"{col} = ?")
            params.append(val)
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


# --------------------------------------------------------------------------
# Health
# --------------------------------------------------------------------------
@app.route("/health")
def health():
    return jsonify({"status": "healthy", "service": "ai", "port": PORT})


# --------------------------------------------------------------------------
# Copilot
# --------------------------------------------------------------------------
def rule_based_answer(question, user_context=None):
    """Return (answer, topic) using keyword matching, or (None, None)."""
    q = question.lower()
    best_topic, best_score = None, 0
    for topic, policy in COMPANY_POLICIES.items():
        score = 0
        for kw in policy["keywords"]:
            if re.search(r"(?<![a-z])" + re.escape(kw) + r"(?![a-z])", q):
                score += len(kw)  # longer (more specific) phrases weigh more
        if score > best_score:
            best_topic, best_score = topic, score
    if not best_topic:
        return None, None

    answer = COMPANY_POLICIES[best_topic]["answer"]
    ctx = user_context or {}
    if best_topic in ("leave_balance", "vacation_days"):
        bal = ctx.get("leave_balance", ctx.get("annual_leave_remaining"))
        if bal is not None:
            answer += f" Your current leave balance is {bal} days."
    elif best_topic == "sick_leave" and ctx.get("sick_leave_remaining") is not None:
        answer += f" You have {ctx['sick_leave_remaining']} sick days remaining."
    return answer, best_topic


def sanitize_context(user_context, employee_id):
    """Keep only whitelisted fields, and only if the context is the asker's own."""
    if not isinstance(user_context, dict):
        return {}
    ctx_emp = user_context.get("employee_id")
    if ctx_emp is not None and employee_id is not None and str(ctx_emp) != str(employee_id):
        logger.warning("Ignoring user_context belonging to a different employee")
        return {}
    return {k: user_context[k] for k in ALLOWED_CONTEXT_FIELDS if k in user_context}


def build_prompt(question, context):
    policies = "\n".join(
        f"- {name.replace('_', ' ').title()}: {p['answer']}"
        for name, p in COMPANY_POLICIES.items()
    )
    own = "\n".join(f"- {k}: {v}" for k, v in context.items()) or "- (none provided)"
    return (
        "You are Teamvine's HR assistant. Answer briefly and only using the company "
        "policies and the asking employee's own information below. If unsure, say "
        "you don't know and suggest contacting HR. Never reveal other employees' "
        "data.\n\nCompany policies:\n" + policies +
        "\n\nAsking employee's own information:\n" + own +
        "\n\nQuestion: " + question + "\nAnswer:"
    )


def ask_ollama(prompt):
    """Call Ollama; return answer text or None on any failure."""
    try:
        resp = requests.post(
            f"{OLLAMA_URL.rstrip('/')}/api/generate",
            json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False},
            timeout=OLLAMA_TIMEOUT,
        )
        if resp.status_code != 200:
            logger.warning("Ollama returned HTTP %s", resp.status_code)
            return None
        text = (resp.json().get("response") or "").strip()
        return text or None
    except Exception as e:
        logger.info("Ollama unavailable (%s); using rule-based fallback", e)
        return None


@app.route("/copilot/ask", methods=["POST"])
@require_internal_token
def copilot_ask():
    data = body()
    user_id = data.get("user_id")
    employee_id = data.get("employee_id")
    question = (data.get("question") or "").strip()
    if user_id is None:
        return error("user_id is required")
    if not question:
        return error("question is required")
    question = question[:MAX_QUESTION_LEN]

    started = time.time()
    context = sanitize_context(data.get("user_context"), employee_id)

    answer = ask_ollama(build_prompt(question, context))
    source = "llm"
    if answer is None:
        answer, _topic = rule_based_answer(question, context)
        source = "rule_based"
        if answer is None:
            answer, source = FALLBACK_ANSWER, "fallback"
    elapsed_ms = int((time.time() - started) * 1000)

    with connection() as conn:
        cur = conn.execute(
            "INSERT INTO copilot_conversations "
            "(user_id, employee_id, question, answer, source, response_time_ms) "
            "VALUES (?,?,?,?,?,?)",
            (user_id, employee_id, question, answer, source, elapsed_ms),
        )
        conv_id = cur.lastrowid

    return jsonify({
        "id": conv_id, "answer": answer, "source": source,
        "response_time_ms": elapsed_ms,
    })


@app.route("/copilot/history", methods=["GET"])
@require_internal_token
def copilot_history():
    user_id = request.args.get("user_id")
    if user_id is None:
        return error("user_id is required")
    limit, offset = page_args()
    with connection() as conn:
        rows = conn.execute(
            "SELECT * FROM copilot_conversations WHERE user_id = ? "
            "ORDER BY id DESC LIMIT ? OFFSET ?", (user_id, limit, offset)).fetchall()
    return jsonify(rows_to_list(rows))


# --------------------------------------------------------------------------
# Workflows
# --------------------------------------------------------------------------
def default_steps(wf_type, wf_data):
    if wf_type == "leave_approval":
        steps = [{"name": "Manager approval", "approver_role": "manager",
                  "approver_id": wf_data.get("manager_id")}]
        try:
            days = float(wf_data.get("days") or 0)
        except (TypeError, ValueError):
            days = 0
        if days > HR_APPROVAL_DAYS_THRESHOLD:
            steps.append({"name": "HR approval", "approver_role": "hr",
                          "approver_id": None})
        return steps
    return [{"name": "Manager approval", "approver_role": "manager",
             "approver_id": None}]


def create_workflow(wf_type, requester_id, target_id, wf_data, steps=None):
    steps = steps or default_steps(wf_type, wf_data)
    with connection() as conn:
        cur = conn.execute(
            "INSERT INTO workflows (type, requester_id, target_id, current_step, "
            "status, data) VALUES (?,?,?,?,?,?)",
            (wf_type, requester_id, target_id, 1, "pending", dumps(wf_data)),
        )
        wf_id = cur.lastrowid
        for idx, s in enumerate(steps, start=1):
            conn.execute(
                "INSERT INTO workflow_steps (workflow_id, step_order, name, "
                "approver_role, approver_id) VALUES (?,?,?,?,?)",
                (wf_id, idx, s.get("name") or f"Step {idx}",
                 s.get("approver_role"), s.get("approver_id")),
            )
    return wf_id


def load_workflow(conn, wf_id):
    wf = row_to_dict(conn.execute(
        "SELECT * FROM workflows WHERE id = ?", (wf_id,)).fetchone())
    if wf is None:
        return None
    wf["data"] = loads(wf["data"], {})
    wf["steps"] = rows_to_list(conn.execute(
        "SELECT * FROM workflow_steps WHERE workflow_id = ? ORDER BY step_order",
        (wf_id,)).fetchall())
    return wf


@app.route("/workflows", methods=["GET"])
@require_internal_token
def list_workflows():
    where, params = build_where([
        ("type", request.args.get("type")),
        ("status", request.args.get("status")),
        ("requester_id", request.args.get("requester_id")),
        ("target_id", request.args.get("target_id")),
    ])
    limit, offset = page_args()
    with connection() as conn:
        rows = conn.execute(
            f"SELECT id FROM workflows{where} ORDER BY id DESC LIMIT ? OFFSET ?",
            params + [limit, offset]).fetchall()
        result = [load_workflow(conn, r["id"]) for r in rows]
    role = request.args.get("approver_role")
    if role:  # workflows whose *current* step is waiting on this role
        result = [w for w in result if w["status"] in ("pending", "in_progress") and any(
            s["step_order"] == w["current_step"] and s["approver_role"] == role
            for s in w["steps"])]
    return jsonify(result)


@app.route("/workflows/<int:wf_id>", methods=["GET"])
@require_internal_token
def get_workflow(wf_id):
    with connection() as conn:
        wf = load_workflow(conn, wf_id)
    if wf is None:
        return error("Workflow not found", 404)
    return jsonify(wf)


@app.route("/workflows", methods=["POST"])
@require_internal_token
def post_workflow():
    data = body()
    wf_type = (data.get("type") or "").strip()
    if not wf_type:
        return error("type is required")
    wf_data = data.get("data") or {}
    if not isinstance(wf_data, dict):
        return error("data must be an object")
    steps = data.get("steps")
    if steps is not None and (not isinstance(steps, list) or not steps
                              or not all(isinstance(s, dict) for s in steps)):
        return error("steps must be a non-empty list of objects")
    wf_id = create_workflow(wf_type, data.get("requester_id"),
                            data.get("target_id"), wf_data, steps)
    with connection() as conn:
        wf = load_workflow(conn, wf_id)
    return jsonify(wf), 201


DECISIONS = {"approve": "approved", "approved": "approved",
             "reject": "rejected", "rejected": "rejected"}


@app.route("/workflows/<int:wf_id>/decide", methods=["PUT"])
@require_internal_token
def decide_workflow(wf_id):
    data = body()
    decision = DECISIONS.get(str(data.get("decision", "")).lower())
    if not decision:
        return error("decision must be 'approve' or 'reject'")
    comment = data.get("comment")
    decided_by = data.get("decided_by")
    step_id = data.get("step_id")

    final_event = None
    with connection() as conn:
        wf = load_workflow(conn, wf_id)
        if wf is None:
            return error("Workflow not found", 404)
        if wf["status"] not in ("pending", "in_progress"):
            return error(f"Workflow already {wf['status']}", 409)

        current = next((s for s in wf["steps"]
                        if s["step_order"] == wf["current_step"]), None)
        if current is None or current["status"] != "pending":
            return error("No pending step to decide", 409)
        if step_id is not None:
            target = next((s for s in wf["steps"] if str(s["id"]) == str(step_id)), None)
            if target is None:
                return error("Step not found in this workflow", 404)
            if target["id"] != current["id"]:
                return error("Step is not the current step", 409)

        ts = now_iso()
        conn.execute(
            "UPDATE workflow_steps SET status = ?, comment = ?, decided_by = ?, "
            "decided_at = ? WHERE id = ?",
            (decision, comment, decided_by, ts, current["id"]))

        if decision == "rejected":
            new_status, new_step = "rejected", wf["current_step"]
            for s in wf["steps"]:
                if s["step_order"] > wf["current_step"]:
                    conn.execute("UPDATE workflow_steps SET status = 'skipped' "
                                 "WHERE id = ?", (s["id"],))
        else:
            nxt = next((s for s in wf["steps"]
                        if s["step_order"] > wf["current_step"]), None)
            if nxt:
                new_status, new_step = "in_progress", nxt["step_order"]
            else:
                new_status, new_step = "approved", wf["current_step"]

        conn.execute("UPDATE workflows SET status = ?, current_step = ?, "
                     "updated_at = ? WHERE id = ?", (new_status, new_step, ts, wf_id))

        if new_status in ("approved", "rejected") and wf["type"] == "leave_approval":
            wd = wf["data"]
            final_event = {
                "workflow_id": wf_id,
                "leave_id": wf["target_id"],
                "employee_id": wf["requester_id"],
                "decision": new_status,
                "decided_by": decided_by,
                "comment": comment,
                "leave_type": wd.get("leave_type"),
                "start_date": wd.get("start_date"),
                "end_date": wd.get("end_date"),
                "days": wd.get("days"),
            }
        result = load_workflow(conn, wf_id)

    if final_event:
        publish_event("leave.decided", final_event)
    return jsonify(result)


def on_leave_requested(data, event_id=None):
    """Event handler (idempotent): leave.requested -> leave_approval workflow."""
    leave_id = data.get("leave_id", data.get("id", data.get("request_id")))
    if leave_id is None:
        logger.warning("leave.requested without leave id ignored: %s", data)
        return None
    with connection() as conn:
        existing = conn.execute(
            "SELECT id FROM workflows WHERE type = 'leave_approval' AND target_id = ?",
            (leave_id,)).fetchone()
    if existing:
        return existing["id"]
    requester = data.get("employee_id", data.get("requester_id"))
    wf_id = create_workflow("leave_approval", requester, leave_id, data)
    logger.info("Created leave_approval workflow %s for leave %s", wf_id, leave_id)
    return wf_id


# --------------------------------------------------------------------------
# Surveys & sentiment analysis
# --------------------------------------------------------------------------
POSITIVE_WORDS = {
    "good", "great", "excellent", "amazing", "awesome", "fantastic", "wonderful",
    "happy", "satisfied", "love", "like", "enjoy", "enjoyable", "supportive",
    "helpful", "positive", "motivated", "motivating", "productive", "fair",
    "friendly", "collaborative", "recommend", "appreciate", "appreciated",
    "valued", "respect", "respected", "growth", "flexible", "inspiring",
    "engaged", "proud", "comfortable", "balanced", "best", "better", "improved",
    "success", "successful", "thrilled", "grateful",
}
NEGATIVE_WORDS = {
    "bad", "poor", "terrible", "awful", "horrible", "unhappy", "dissatisfied",
    "hate", "dislike", "stress", "stressed", "stressful", "overworked", "burnout",
    "toxic", "unfair", "unsupportive", "negative", "demotivated", "unproductive",
    "frustrated", "frustrating", "disappointed", "disappointing", "worse", "worst",
    "underpaid", "ignored", "disrespected", "micromanaged", "boring", "anxious",
    "exhausted", "angry", "conflict", "unclear", "lack", "problem", "problems",
    "difficult", "quit",
}
NEGATIONS = {"not", "no", "never", "hardly", "without", "isn't", "wasn't",
             "don't", "doesn't", "didn't", "can't", "cannot", "won't", "aren't"}


def analyze_sentiment(text):
    """Keyword sentiment in [-1, 1]; 0 when no sentiment words are found.

    A negation word immediately before a sentiment word flips its polarity.
    """
    tokens = re.findall(r"[a-z]+(?:'[a-z]+)?", (text or "").lower())
    pos = neg = 0
    for i, tok in enumerate(tokens):
        polarity = 1 if tok in POSITIVE_WORDS else -1 if tok in NEGATIVE_WORDS else 0
        if not polarity:
            continue
        if i > 0 and tokens[i - 1] in NEGATIONS:
            polarity = -polarity
        if polarity > 0:
            pos += 1
        else:
            neg += 1
    total = pos + neg
    if total == 0:
        return 0.0
    return round(max(-1.0, min(1.0, (pos - neg) / total)), 4)


def score_answers(answers):
    """Average sentiment over free-text answers and 1-5 rating answers."""
    scores = []

    def visit(value):
        if isinstance(value, bool):
            return
        if isinstance(value, (int, float)):
            if 1 <= value <= 5:  # rating scale -> -1..1
                scores.append((value - 3) / 2)
        elif isinstance(value, str):
            if re.search(r"[a-zA-Z]", value):
                s = analyze_sentiment(value)
                if s != 0.0:
                    scores.append(s)
        elif isinstance(value, list):
            for v in value:
                visit(v)
        elif isinstance(value, dict):
            for v in value.values():
                visit(v)

    visit(answers)
    if not scores:
        return 0.0
    return round(max(-1.0, min(1.0, sum(scores) / len(scores))), 4)


def survey_to_dict(row):
    d = row_to_dict(row)
    d["questions"] = loads(d["questions"], [])
    d["is_anonymous"] = bool(d["is_anonymous"])
    return d


@app.route("/surveys", methods=["GET"])
@require_internal_token
def list_surveys():
    where, params = build_where([("status", request.args.get("status"))])
    with connection() as conn:
        rows = conn.execute(f"SELECT * FROM surveys{where} ORDER BY id DESC",
                            params).fetchall()
    return jsonify([survey_to_dict(r) for r in rows])


@app.route("/surveys/<int:survey_id>", methods=["GET"])
@require_internal_token
def get_survey(survey_id):
    with connection() as conn:
        row = conn.execute("SELECT * FROM surveys WHERE id = ?", (survey_id,)).fetchone()
    if row is None:
        return error("Survey not found", 404)
    return jsonify(survey_to_dict(row))


@app.route("/surveys", methods=["POST"])
@require_internal_token
def create_survey():
    data = body()
    title = (data.get("title") or "").strip()
    if not title:
        return error("title is required")
    questions = data.get("questions") or []
    if not isinstance(questions, list):
        return error("questions must be a list")
    status = data.get("status", "draft")
    if status not in models.SURVEY_STATUSES:
        return error("status must be one of: " + ", ".join(models.SURVEY_STATUSES))
    with connection() as conn:
        cur = conn.execute(
            "INSERT INTO surveys (title, description, questions, is_anonymous, "
            "status, start_date, end_date, created_by) VALUES (?,?,?,?,?,?,?,?)",
            (title, data.get("description"), dumps(questions),
             1 if data.get("is_anonymous", True) else 0, status,
             data.get("start_date"), data.get("end_date"), data.get("created_by")))
        row = conn.execute("SELECT * FROM surveys WHERE id = ?",
                           (cur.lastrowid,)).fetchone()
    return jsonify(survey_to_dict(row)), 201


@app.route("/surveys/<int:survey_id>/status", methods=["PUT"])
@require_internal_token
def update_survey_status(survey_id):
    status = body().get("status")
    if status not in models.SURVEY_STATUSES:
        return error("status must be one of: " + ", ".join(models.SURVEY_STATUSES))
    with connection() as conn:
        cur = conn.execute("UPDATE surveys SET status = ? WHERE id = ?",
                           (status, survey_id))
        if cur.rowcount == 0:
            return error("Survey not found", 404)
        row = conn.execute("SELECT * FROM surveys WHERE id = ?", (survey_id,)).fetchone()
    return jsonify(survey_to_dict(row))


@app.route("/surveys/<int:survey_id>/respond", methods=["POST"])
@require_internal_token
def respond_survey(survey_id):
    data = body()
    respondent = data.get("respondent_id", data.get("employee_id", data.get("user_id")))
    answers = data.get("answers")
    if respondent is None:
        return error("respondent_id is required")
    if not isinstance(answers, (dict, list)) or not answers:
        return error("answers are required")

    with connection() as conn:
        survey = conn.execute("SELECT * FROM surveys WHERE id = ?",
                              (survey_id,)).fetchone()
        if survey is None:
            return error("Survey not found", 404)
        if survey["status"] != "active":
            return error("Survey is not active", 409)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if (survey["start_date"] and today < survey["start_date"][:10]) or \
                (survey["end_date"] and today > survey["end_date"][:10]):
            return error("Survey is outside its open period", 409)

        pseudonym = pseudonymize(f"survey:{survey_id}:{respondent}")
        score = score_answers(answers)
        try:
            cur = conn.execute(
                "INSERT INTO survey_responses (survey_id, respondent_pseudonym, "
                "answers, sentiment_score) VALUES (?,?,?,?)",
                (survey_id, pseudonym, dumps(answers), score))
        except Exception as e:
            if "UNIQUE" in str(e).upper():
                return error("Respondent has already completed this survey", 409)
            raise
        response_id = cur.lastrowid
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM survey_responses WHERE survey_id = ?",
            (survey_id,)).fetchone()["c"]

    # The event carries only the pseudonym, never the respondent's identity.
    publish_event("survey.completed", {
        "survey_id": survey_id, "response_id": response_id,
        "respondent_pseudonym": pseudonym, "sentiment_score": score,
        "response_count": count,
    })
    return jsonify({"id": response_id, "survey_id": survey_id,
                    "respondent_pseudonym": pseudonym,
                    "sentiment_score": score}), 201


@app.route("/surveys/<int:survey_id>/results", methods=["GET"])
@require_internal_token
def survey_results(survey_id):
    with connection() as conn:
        survey = conn.execute("SELECT * FROM surveys WHERE id = ?",
                              (survey_id,)).fetchone()
        if survey is None:
            return error("Survey not found", 404)
        scores = [r["sentiment_score"] for r in conn.execute(
            "SELECT sentiment_score FROM survey_responses WHERE survey_id = ?",
            (survey_id,)).fetchall()]
    n = len(scores)
    out = {"survey_id": survey_id, "response_count": n}
    if survey["is_anonymous"] and 0 < n < MIN_ANONYMOUS_RESULTS:
        out["note"] = (f"Aggregates withheld until at least {MIN_ANONYMOUS_RESULTS} "
                       "responses to protect anonymity")
        return jsonify(out)
    out["average_sentiment"] = round(sum(scores) / n, 4) if n else None
    out["distribution"] = {
        "positive": sum(1 for s in scores if s > 0.1),
        "neutral": sum(1 for s in scores if -0.1 <= s <= 0.1),
        "negative": sum(1 for s in scores if s < -0.1),
    }
    return jsonify(out)


# --------------------------------------------------------------------------
# Recognitions
# --------------------------------------------------------------------------
@app.route("/recognitions", methods=["GET"])
@require_internal_token
def list_recognitions():
    where, params = build_where([
        ("receiver_id", request.args.get("receiver_id")),
        ("giver_id", request.args.get("giver_id")),
        ("category", request.args.get("category")),
    ])
    limit, offset = page_args()
    with connection() as conn:
        rows = conn.execute(
            f"SELECT * FROM recognitions{where} ORDER BY id DESC LIMIT ? OFFSET ?",
            params + [limit, offset]).fetchall()
    return jsonify(rows_to_list(rows))


@app.route("/recognitions", methods=["POST"])
@require_internal_token
def create_recognition():
    data = body()
    giver, receiver = data.get("giver_id"), data.get("receiver_id")
    message = (data.get("message") or "").strip()
    if giver is None or receiver is None or not message:
        return error("giver_id, receiver_id and message are required")
    if str(giver) == str(receiver):
        return error("You cannot recognize yourself")
    try:
        points = int(data.get("points", 0))
    except (TypeError, ValueError):
        return error("points must be an integer")
    if points < 0:
        return error("points must be non-negative")
    with connection() as conn:
        cur = conn.execute(
            "INSERT INTO recognitions (giver_id, receiver_id, category, message, "
            "points) VALUES (?,?,?,?,?)",
            (giver, receiver, data.get("category"), message, points))
        row = conn.execute("SELECT * FROM recognitions WHERE id = ?",
                           (cur.lastrowid,)).fetchone()
    return jsonify(row_to_dict(row)), 201


# --------------------------------------------------------------------------
# AI recommendations (human-in-the-loop; never auto-applied)
# --------------------------------------------------------------------------
@app.route("/recommendations", methods=["GET"])
@require_internal_token
def list_recommendations():
    where, params = build_where([
        ("type", request.args.get("type")),
        ("status", request.args.get("status")),
        ("target_id", request.args.get("target_id")),
    ])
    limit, offset = page_args()
    with connection() as conn:
        rows = conn.execute(
            f"SELECT * FROM ai_recommendations{where} ORDER BY id DESC "
            "LIMIT ? OFFSET ?", params + [limit, offset]).fetchall()
    return jsonify(rows_to_list(rows))


@app.route("/recommendations", methods=["POST"])
@require_internal_token
def create_recommendation():
    """Record a model/engine-generated suggestion. Always starts as 'pending'."""
    data = body()
    rec_type = data.get("type")
    text = (data.get("recommendation") or "").strip()
    if rec_type not in models.RECOMMENDATION_TYPES:
        return error("type must be one of: " + ", ".join(models.RECOMMENDATION_TYPES))
    if not text:
        return error("recommendation is required")
    try:
        confidence = float(data.get("confidence", 0))
    except (TypeError, ValueError):
        return error("confidence must be a number")
    if not 0 <= confidence <= 1:
        return error("confidence must be between 0 and 1")
    with connection() as conn:
        # any client-supplied status is deliberately ignored
        cur = conn.execute(
            "INSERT INTO ai_recommendations (type, target_id, recommendation, "
            "reasoning, confidence, status) VALUES (?,?,?,?,?, 'pending')",
            (rec_type, data.get("target_id"), text, data.get("reasoning"), confidence))
        row = conn.execute("SELECT * FROM ai_recommendations WHERE id = ?",
                           (cur.lastrowid,)).fetchone()
    return jsonify(row_to_dict(row)), 201


@app.route("/recommendations/<int:rec_id>", methods=["PUT"])
@require_internal_token
def decide_recommendation(rec_id):
    data = body()
    decision = DECISIONS.get(str(data.get("decision", data.get("status", ""))).lower())
    if not decision:
        return error("decision must be 'approve' or 'reject'")
    reviewer = data.get("reviewer_id", data.get("decided_by"))
    if reviewer is None:
        return error("reviewer_id is required: a human must review recommendations")
    with connection() as conn:
        row = conn.execute("SELECT * FROM ai_recommendations WHERE id = ?",
                           (rec_id,)).fetchone()
        if row is None:
            return error("Recommendation not found", 404)
        if row["status"] != "pending":
            return error(f"Recommendation already {row['status']}", 409)
        conn.execute(
            "UPDATE ai_recommendations SET status = ?, reviewed_by = ?, "
            "review_comment = ?, reviewed_at = ? WHERE id = ?",
            (decision, reviewer, data.get("comment"), now_iso(), rec_id))
        row = conn.execute("SELECT * FROM ai_recommendations WHERE id = ?",
                           (rec_id,)).fetchone()
    return jsonify(row_to_dict(row))


# --------------------------------------------------------------------------
# Startup
# --------------------------------------------------------------------------
models.init_db()
try:
    from shared.seedutil import load_local_seed
    load_local_seed(__file__).seed_if_empty()
except Exception as e:  # pragma: no cover
    logger.warning("ai seed skipped: %s", e)

bus.on("leave.requested", on_leave_requested)


def start_event_consumer():
    """Connect to Redis and start consuming; the API keeps working if Redis is down."""
    if bus.connect():
        bus.start_consuming("ai-worker-1")
    else:
        logger.warning("Redis unavailable; event consumption disabled")


if __name__ == "__main__":
    start_event_consumer()
    app.run(host="0.0.0.0", port=PORT)

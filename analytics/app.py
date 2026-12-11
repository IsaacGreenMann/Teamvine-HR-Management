"""Teamvine HRM - Analytics microservice (port 5003).

Privacy design
--------------
* Employees are only ever identified by ``pseudonym`` (HMAC-SHA256 through
  ``shared.auth.pseudonymize``); raw employee ids are never persisted.
* Every group aggregate with fewer than ``MIN_GROUP_SIZE`` (5) members is
  replaced by ``{"suppressed": true}``.
"""
import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timezone, date

import numpy as np
from flask import Flask, jsonify, request, g
from flask_cors import CORS

from shared.auth import pseudonymize, require_internal_token, INTERNAL_SERVICE_TOKEN
from shared.events import EventBus
from shared.models import get_db, row_to_dict, rows_to_list, ServiceClient

import models

logger = logging.getLogger("analytics")

PORT = 5003
MIN_GROUP_SIZE = 5
OVERHEAD_FACTOR = 1.25            # benefits / employer-cost loading on salary
WORKING_DAYS_PER_YEAR = 260
WORKING_HOURS_PER_YEAR = 2080
OVERTIME_PREMIUM = 1.5
REPLACEMENT_COST_RATIO = 0.5      # cost of replacing a leaver, as share of annual salary
DEFAULT_AVG_SALARY = 60000.0
FORECAST_MONTHS = 12

# Salary bands -> annual midpoint estimate used for labor-cost estimates.
SALARY_BAND_MIDPOINTS = {
    "A": 30000.0, "B": 45000.0, "C": 62500.0,
    "D": 87500.0, "E": 125000.0, "F": 175000.0,
}
SALARY_BAND_LIMITS = [(30000, "A"), (50000, "B"), (75000, "C"),
                      (100000, "D"), (150000, "E")]  # above last -> "F"

SCENARIO_TYPES = ("hiring", "restructuring", "compensation", "attrition")
ATTRITION_FEATURES = ["tenure_months", "performance_rating", "absence_days",
                      "overtime_hours", "training_hours"]


# ================================================================ helpers

def salary_to_band(annual_salary) -> str:
    for limit, band in SALARY_BAND_LIMITS:
        if annual_salary < limit:
            return band
    return "F"


def band_annual_salary(band) -> float:
    if band is None:
        return None
    return SALARY_BAND_MIDPOINTS.get(str(band).upper())


def age_to_bracket(age) -> str:
    age = int(age)
    if age < 25:
        return "18-24"
    if age < 35:
        return "25-34"
    if age < 45:
        return "35-44"
    if age < 55:
        return "45-54"
    return "55+"


def _parse_date(value):
    if not value:
        return None
    if isinstance(value, (datetime, date)):
        return value if isinstance(value, date) else value.date()
    try:
        return datetime.fromisoformat(str(value)[:10]).date()
    except ValueError:
        return None


def months_between(start, end) -> float:
    return max(0.0, (end - start).days / 30.4375)


def add_months(month_str: str, n: int) -> str:
    y, m, _ = (int(p) for p in month_str.split("-"))
    idx = y * 12 + (m - 1) + n
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}-01"


def month_range(first: str, last: str) -> list:
    out, cur = [], first
    while cur <= last:
        out.append(cur)
        cur = add_months(cur, 1)
    return out


def _mean(values):
    vals = [v for v in values if v is not None]
    return round(sum(vals) / len(vals), 2) if vals else None


def _num(value, default=None):
    try:
        if value is None or isinstance(value, bool):
            return default
        f = float(value)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def annual_salary_of(row) -> float:
    return band_annual_salary(row.get("salary_band")) or None


def active_rows(rows):
    return [r for r in rows if not r["is_terminated"]]


# ================================================================ metrics

def current_state(conn):
    """Return (latest_month, active_rows, leavers_in_last_12_months)."""
    rows = models.latest_rows(conn)
    if not rows:
        return None, [], []
    latest_month = max(r["snapshot_date"] for r in rows)
    cutoff = add_months(latest_month, -11)
    active = active_rows(rows)
    leavers = [r for r in rows if r["is_terminated"] and r["snapshot_date"] >= cutoff]
    return latest_month, active, leavers


def avg_salary_estimate(active) -> float:
    sal = [annual_salary_of(r) for r in active]
    sal = [s for s in sal if s]
    return sum(sal) / len(sal) if sal else None


def labor_cost_annual(active, fallback_salary=None) -> float:
    fb = fallback_salary or avg_salary_estimate(active) or DEFAULT_AVG_SALARY
    return sum((annual_salary_of(r) or fb) for r in active) * OVERHEAD_FACTOR


def turnover_rate(active_n, leavers_n):
    denom = active_n + leavers_n
    return round(100.0 * leavers_n / denom, 2) if denom else 0.0


def group_by(rows, key):
    groups = {}
    for r in rows:
        groups.setdefault(r.get(key) or "unknown", []).append(r)
    return groups


def grouped(active, leavers, key, metric_fn):
    """Apply metric_fn per group; suppress groups with < MIN_GROUP_SIZE people."""
    a_groups, l_groups = group_by(active, key), group_by(leavers, key)
    out = []
    for name in sorted(set(a_groups) | set(l_groups)):
        a, l = a_groups.get(name, []), l_groups.get(name, [])
        if len(a) + len(l) < MIN_GROUP_SIZE or len(a) < MIN_GROUP_SIZE:
            out.append({"group": name, "suppressed": True})
        else:
            out.append({"group": name, "suppressed": False, **metric_fn(a, l)})
    return out


def fetch_recruitment_metrics():
    """Optional: recruitment KPIs from the recruitment service, if configured."""
    url = os.environ.get("RECRUITMENT_SERVICE_URL")
    if not url:
        return {"available": False}
    try:
        client = ServiceClient(url, INTERNAL_SERVICE_TOKEN, timeout=2)
        resp = client.get("/recruitment/metrics", retries=0)
        if resp.status_code == 200:
            return {"available": True, **resp.json()}
    except Exception as exc:  # circuit open, network error, bad json ...
        logger.warning("recruitment metrics unavailable: %s", exc)
    return {"available": False}


def build_dashboard(conn):
    month, active, leavers = current_state(conn)
    n = len(active)
    overall_suppressed = n < MIN_GROUP_SIZE
    sup = {"suppressed": True}

    result = {"snapshot_date": month, "min_group_size": MIN_GROUP_SIZE}

    # --- headcount
    if overall_suppressed:
        result["headcount"] = dict(sup)
    else:
        def count_only(a, l):
            return {"count": len(a)}
        result["headcount"] = {
            "suppressed": False,
            "total": n,
            "by_department": grouped(active, [], "department_code", count_only),
            "by_position_level": grouped(active, [], "position_level", count_only),
            "by_age_bracket": grouped(active, [], "age_bracket", count_only),
        }

    # --- turnover
    if overall_suppressed:
        result["turnover"] = dict(sup)
    else:
        lv = len(leavers)
        reasons = {}
        for r in leavers:
            reasons[r.get("termination_reason") or "unspecified"] = \
                reasons.get(r.get("termination_reason") or "unspecified", 0) + 1
        result["turnover"] = {
            "suppressed": False,
            "period_months": 12,
            "rate_pct": turnover_rate(n, lv),
            "leavers": lv if lv >= MIN_GROUP_SIZE or lv == 0 else None,
            "leavers_suppressed": 0 < lv < MIN_GROUP_SIZE,
            "reasons": {k: v for k, v in reasons.items() if v >= MIN_GROUP_SIZE},
            "by_department": grouped(
                active, leavers, "department_code",
                lambda a, l: {"rate_pct": turnover_rate(len(a), len(l))}),
        }

    # --- absenteeism
    def absence_metrics(a, l):
        total = sum((r["absence_days"] or 0) for r in a)
        return {
            "avg_absence_days": round(total / len(a), 2),
            "absenteeism_rate_pct": round(100.0 * total / (len(a) * WORKING_DAYS_PER_YEAR), 2),
        }

    if overall_suppressed:
        result["absenteeism"] = dict(sup)
    else:
        result["absenteeism"] = {
            "suppressed": False,
            **absence_metrics(active, []),
            "by_department": grouped(active, [], "department_code", absence_metrics),
        }

    # --- recruitment performance (only if available)
    result["recruitment_performance"] = fetch_recruitment_metrics()

    # --- labor costs (estimate from salary bands)
    fb = avg_salary_estimate(active)

    def cost_metrics(a, l):
        annual = labor_cost_annual(a, fb)
        return {
            "estimated_annual_cost": round(annual, 2),
            "estimated_monthly_cost": round(annual / 12, 2),
            "avg_cost_per_employee": round(annual / len(a), 2),
        }

    if overall_suppressed:
        result["labor_costs"] = dict(sup)
    else:
        base_salary = fb or DEFAULT_AVG_SALARY
        ot_hours = sum((r["overtime_hours"] or 0) for r in active)
        ot_cost = ot_hours * (base_salary / WORKING_HOURS_PER_YEAR) * OVERTIME_PREMIUM
        result["labor_costs"] = {
            "suppressed": False,
            "currency": "estimate",
            **cost_metrics(active, []),
            "overtime_cost_estimate": round(ot_cost, 2),
            "by_department": grouped(active, [], "department_code", cost_metrics),
        }

    # --- productivity KPIs
    def prod_metrics(a, l):
        return {
            "avg_performance_rating": _mean([r["performance_rating"] for r in a]),
            "avg_training_hours": _mean([r["training_hours"] or 0 for r in a]),
            "avg_overtime_hours": _mean([r["overtime_hours"] or 0 for r in a]),
        }

    if overall_suppressed:
        result["productivity"] = dict(sup)
    else:
        rated = [r for r in active if r["performance_rating"] is not None]
        result["productivity"] = {
            "suppressed": False,
            **prod_metrics(active, []),
            "high_performer_pct": round(
                100.0 * sum(1 for r in rated if r["performance_rating"] >= 4) / len(rated), 2
            ) if len(rated) >= MIN_GROUP_SIZE else None,
            "by_department": grouped(active, [], "department_code", prod_metrics),
        }
    return result


# ================================================================ forecast

def build_forecast(conn):
    rows = conn.execute(
        "SELECT MIN(snapshot_date) lo, MAX(snapshot_date) hi FROM employee_facts"
    ).fetchone()
    if rows["lo"] is None:
        return {"suppressed": False, "history": [], "forecast": [],
                "method": "insufficient_data", "history_points": 0}

    history = []
    all_rows = models.latest_rows(conn)
    fb = avg_salary_estimate(active_rows(all_rows))
    for month in month_range(rows["lo"], rows["hi"]):
        state = models.latest_rows(conn, as_of=month)
        act = active_rows(state)
        leavers = [r for r in state if r["is_terminated"] and r["snapshot_date"] == month]
        history.append({
            "month": month,
            "headcount": len(act),
            "labor_cost_monthly": round(labor_cost_annual(act, fb) / 12, 2),
            "attrition_rate_pct": turnover_rate(len(act), len(leavers)),
        })

    if history[-1]["headcount"] < MIN_GROUP_SIZE:
        return {"suppressed": True, "history_points": len(history)}

    window = history[-12:]
    x = np.arange(len(window), dtype=float)
    method = "linear_extrapolation" if len(window) >= 2 else "flat_baseline"
    forecast = []
    series = {}
    for metric in ("headcount", "labor_cost_monthly", "attrition_rate_pct"):
        y = np.array([h[metric] for h in window], dtype=float)
        if len(window) >= 2:
            slope, intercept = np.polyfit(x, y, 1)
        else:
            slope, intercept = 0.0, float(y[-1])
        series[metric] = (float(slope), float(intercept))

    last_month = history[-1]["month"]
    for k in range(1, FORECAST_MONTHS + 1):
        xi = len(window) - 1 + k
        point = {"month": add_months(last_month, k)}
        for metric, (slope, intercept) in series.items():
            val = max(0.0, slope * xi + intercept)
            if metric == "attrition_rate_pct":
                val = min(val, 100.0)
            point[metric] = round(val, 2)
        forecast.append(point)

    now = models.utcnow_iso()
    conn.execute("DELETE FROM workforce_forecasts")
    for p in forecast:
        for metric in series:
            conn.execute(
                "INSERT INTO workforce_forecasts (generated_at, target_month, metric, value, method) "
                "VALUES (?, ?, ?, ?, ?)", (now, p["month"], metric, p[metric], method))
    conn.commit()

    return {
        "suppressed": False, "method": method, "history_points": len(history),
        "horizon_months": FORECAST_MONTHS, "history": history, "forecast": forecast,
        "trend_per_month": {m: round(s[0], 4) for m, s in series.items()},
    }


# ================================================================ attrition

def _feature_matrix(rows):
    return np.array([
        [
            _num(r["tenure_months"], 0.0),
            _num(r["performance_rating"], 3.0),
            _num(r["absence_days"], 0.0),
            _num(r["overtime_hours"], 0.0),
            _num(r["training_hours"], 0.0),
        ] for r in rows
    ], dtype=float)


def _risk_level(score):
    return "high" if score >= 0.66 else "medium" if score >= 0.33 else "low"


def _heuristic_risk(X):
    """Rule-of-thumb logistic score used when there is too little labelled data."""
    tenure, rating, absence, overtime, training = X.T
    z = (-1.5 - 0.02 * tenure - 0.4 * (rating - 3.0) + 0.15 * absence
         + 0.03 * overtime - 0.02 * training)
    return 1.0 / (1.0 + np.exp(-z))


def build_attrition(conn):
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    rows = models.latest_rows(conn)
    if not rows:
        return {"model": {"type": "none", "n_samples": 0}, "predictions": []}
    X = _feature_matrix(rows)
    y = np.array([1 if r["is_terminated"] else 0 for r in rows])
    pos, neg = int(y.sum()), int(len(y) - y.sum())

    info = {"features": ATTRITION_FEATURES, "n_samples": len(rows),
            "n_terminated": pos, "n_active": neg}
    active_idx = [i for i, r in enumerate(rows) if not r["is_terminated"]]
    if not active_idx:
        info["type"] = "none"
        return {"model": info, "predictions": []}

    if len(rows) >= 10 and min(pos, neg) >= 2:
        clf = make_pipeline(StandardScaler(),
                            LogisticRegression(class_weight="balanced", max_iter=1000))
        clf.fit(X, y)
        probs = clf.predict_proba(X[active_idx])[:, 1]
        lr = clf.named_steps["logisticregression"]
        info.update({
            "type": "logistic_regression",
            "train_accuracy": round(float(clf.score(X, y)), 4),
            "coefficients": {f: round(float(c), 4)
                             for f, c in zip(ATTRITION_FEATURES, lr.coef_[0])},
        })
    else:
        probs = _heuristic_risk(X[active_idx])
        info.update({"type": "heuristic_fallback",
                     "reason": "insufficient labelled data (need >=10 rows, >=2 per class)"})

    now = models.utcnow_iso()
    preds = []
    conn.execute("DELETE FROM attrition_predictions")
    for i, p in zip(active_idx, probs):
        score = round(float(p), 4)
        level = _risk_level(score)
        preds.append({"pseudonym": rows[i]["pseudonym"], "risk_score": score,
                      "risk_level": level})
        conn.execute(
            "INSERT INTO attrition_predictions (pseudonym, risk_score, risk_level, "
            "model_version, predicted_at) VALUES (?, ?, ?, ?, ?)",
            (rows[i]["pseudonym"], score, level, info["type"], now))
    conn.commit()
    preds.sort(key=lambda p: p["risk_score"], reverse=True)
    return {"model": info, "predictions": preds}


# ================================================================ scenarios

class ScenarioError(ValueError):
    pass


def _pct(params, key, default=None, lo=0.0, hi=100.0, required=False):
    val = _num(params.get(key), None)
    if val is None:
        if required:
            raise ScenarioError(f"parameter '{key}' is required and must be numeric")
        return default
    if not lo <= val <= hi:
        raise ScenarioError(f"parameter '{key}' must be between {lo} and {hi}")
    return val


def _nonneg(params, key, default=None, required=False):
    val = _num(params.get(key), None)
    if val is None:
        if required:
            raise ScenarioError(f"parameter '{key}' is required and must be numeric")
        return default
    if val < 0:
        raise ScenarioError(f"parameter '{key}' must be >= 0")
    return val


def compute_scenario(stype, params, base):
    """Simple-math projections. ``base``: headcount, avg_salary, attrition_rate_pct."""
    n, sal, rate = base["headcount"], base["avg_salary"], base["attrition_rate_pct"]
    cost = n * sal * OVERHEAD_FACTOR
    replace = sal * REPLACEMENT_COST_RATIO

    if stype == "hiring":
        hires = _nonneg(params, "hires", required=True)
        hire_salary = _nonneg(params, "avg_salary", sal)
        months = _nonneg(params, "months", 12.0)
        recruit_cost = hires * hire_salary * 0.15
        annual_delta = hires * hire_salary * OVERHEAD_FACTOR
        return {
            "headcount_after": round(n + hires, 2),
            "annual_cost_delta": round(annual_delta, 2),
            "cost_over_period": round(annual_delta * months / 12.0, 2),
            "recruitment_cost": round(recruit_cost, 2),
            "projected_annual_labor_cost": round(cost + annual_delta, 2),
            "cost_increase_pct": round(100.0 * annual_delta / cost, 2) if cost else None,
        }

    if stype == "restructuring":
        if "headcount_reduction" in params:
            elim = _nonneg(params, "headcount_reduction", required=True)
        else:
            elim = n * _pct(params, "reduction_pct", required=True) / 100.0
        if elim > n:
            raise ScenarioError("reduction exceeds current headcount")
        sev_months = _nonneg(params, "severance_months", 3.0)
        savings = elim * sal * OVERHEAD_FACTOR
        severance = elim * sal / 12.0 * sev_months
        return {
            "positions_eliminated": round(elim, 2),
            "headcount_after": round(n - elim, 2),
            "annual_savings": round(savings, 2),
            "severance_cost": round(severance, 2),
            "net_first_year_savings": round(savings - severance, 2),
            "payback_months": round(severance / (savings / 12.0), 2) if savings else None,
            "projected_annual_labor_cost": round(cost - savings, 2),
        }

    if stype == "compensation":
        raise_pct = _pct(params, "raise_pct", lo=0.0, hi=100.0, required=True)
        affected_pct = _pct(params, "affected_pct", default=100.0)
        affected = n * affected_pct / 100.0
        increase = affected * sal * raise_pct / 100.0 * OVERHEAD_FACTOR
        # Assumption: each 1% raise lowers attrition by 0.5pp, max 60% of current rate.
        reduction_pp = min(raise_pct * 0.5, rate * 0.6)
        avoided = n * reduction_pp / 100.0
        retention_savings = avoided * replace
        return {
            "employees_affected": round(affected, 2),
            "annual_cost_increase": round(increase, 2),
            "projected_annual_labor_cost": round(cost + increase, 2),
            "attrition_reduction_pp": round(reduction_pp, 2),
            "projected_attrition_rate_pct": round(rate - reduction_pp, 2),
            "avoided_leavers": round(avoided, 2),
            "retention_savings": round(retention_savings, 2),
            "net_annual_cost": round(increase - retention_savings, 2),
        }

    if stype == "attrition":
        if "target_rate_pct" in params:
            target = _pct(params, "target_rate_pct", required=True)
        else:
            change = _num(params.get("change_pct"), None)  # relative change, e.g. -20
            if change is None or change < -100:
                raise ScenarioError("provide 'target_rate_pct' or relative 'change_pct' (>= -100)")
            target = min(100.0, rate * (1 + change / 100.0))
        cur_leavers, new_leavers = n * rate / 100.0, n * target / 100.0
        delta = new_leavers - cur_leavers
        return {
            "current_attrition_rate_pct": round(rate, 2),
            "projected_attrition_rate_pct": round(target, 2),
            "current_leavers_per_year": round(cur_leavers, 2),
            "projected_leavers_per_year": round(new_leavers, 2),
            "headcount_after_12m_without_backfill": round(n - new_leavers, 2),
            "replacement_cost_delta": round(delta * replace, 2),
            "projected_replacement_cost": round(new_leavers * replace, 2),
        }
    raise ScenarioError(f"type must be one of {', '.join(SCENARIO_TYPES)}")


def scenario_baseline(conn, params):
    _, active, leavers = current_state(conn)
    n = len(active)
    override_n = _nonneg(params, "baseline_headcount", None)
    override_sal = _nonneg(params, "baseline_avg_salary", None)
    override_rate = _pct(params, "baseline_attrition_rate_pct", None)
    if n < MIN_GROUP_SIZE and override_n is None:
        raise ScenarioError(
            f"insufficient data: fewer than {MIN_GROUP_SIZE} active employees; "
            "supply 'baseline_headcount' (and optionally 'baseline_avg_salary') in parameters")
    return {
        "headcount": override_n if override_n is not None else n,
        "avg_salary": override_sal or avg_salary_estimate(active) or DEFAULT_AVG_SALARY,
        "attrition_rate_pct": override_rate if override_rate is not None
        else turnover_rate(n, len(leavers)),
        "source": "override" if override_n is not None else "employee_facts",
    }


# ================================================================ events

def _employee_pseudonym(data):
    emp_id = data.get("employee_id", data.get("id"))
    if emp_id is None or emp_id == "":
        return None
    return pseudonymize(emp_id)  # raw id is discarded right here


def _facts_from_employee_event(data, terminated=False):
    f = {}
    dept = data.get("department_code") or data.get("department")
    if dept:
        f["department_code"] = str(dept)
    if data.get("position_level") or data.get("level"):
        f["position_level"] = str(data.get("position_level") or data.get("level"))
    today = datetime.now(timezone.utc).date()
    hire = _parse_date(data.get("hire_date"))
    if hire:
        end = _parse_date(data.get("termination_date")) if terminated else None
        f["tenure_months"] = round(months_between(hire, end or today), 2)
    elif data.get("tenure_months") is not None:
        f["tenure_months"] = _num(data.get("tenure_months"), 0.0)
    if data.get("age") is not None and _num(data.get("age")) is not None:
        f["age_bracket"] = age_to_bracket(_num(data.get("age")))
    else:
        dob = _parse_date(data.get("date_of_birth") or data.get("birth_date"))
        if dob:
            f["age_bracket"] = age_to_bracket((today - dob).days // 365.25)
    if data.get("age_bracket"):
        f["age_bracket"] = str(data["age_bracket"])
    band = data.get("salary_band")
    sal = _num(data.get("annual_salary", data.get("salary")))
    if band:
        f["salary_band"] = str(band).upper()
    elif sal:
        f["salary_band"] = salary_to_band(sal)
    return f


def handle_employee_event(conn, etype, data):
    pseud = _employee_pseudonym(data)
    if pseud is None:
        return
    terminated = etype == "employee.terminated"
    fields = _facts_from_employee_event(data, terminated)
    if etype == "employee.created":
        fields["is_terminated"] = 0
    if terminated:
        fields["is_terminated"] = 1
        fields["termination_reason"] = str(
            data.get("termination_reason") or data.get("reason") or "unspecified")
    models.upsert_fact(conn, pseud, fields)


def handle_payroll_event(conn, data):
    items = data.get("employees") if isinstance(data.get("employees"), list) else [data]
    for item in items:
        pseud = _employee_pseudonym(item)
        if pseud is None:
            continue
        fields, add = {}, {}
        if item.get("salary_band"):
            fields["salary_band"] = str(item["salary_band"]).upper()
        else:
            annual = _num(item.get("annual_salary"))
            if annual is None:
                monthly = _num(item.get("gross_salary", item.get("base_salary",
                                                                  item.get("gross_pay"))))
                annual = monthly * 12 if monthly else None
            if annual:
                fields["salary_band"] = salary_to_band(annual)
        for col in ("overtime_hours", "absence_days"):
            v = _num(item.get(col))
            if v:
                add[col] = v
        if fields or add:
            models.upsert_fact(conn, pseud, fields, add)


def handle_performance_event(conn, data):
    pseud = _employee_pseudonym(data)
    rating = _num(data.get("rating", data.get("performance_rating",
                                              data.get("overall_rating"))))
    if pseud is None or rating is None:
        return
    models.upsert_fact(conn, pseud, {"performance_rating": rating})


def handle_training_event(conn, data):
    pseud = _employee_pseudonym(data)
    hours = _num(data.get("hours", data.get("training_hours", data.get("duration_hours"))))
    if pseud is None or not hours:
        return
    models.upsert_fact(conn, pseud, add={"training_hours": hours})


EVENT_HANDLERS = {
    "employee.created": lambda c, d: handle_employee_event(c, "employee.created", d),
    "employee.updated": lambda c, d: handle_employee_event(c, "employee.updated", d),
    "employee.terminated": lambda c, d: handle_employee_event(c, "employee.terminated", d),
    "payroll.completed": handle_payroll_event,
    "performance.submitted": handle_performance_event,
    "training.completed": handle_training_event,
    # survey.completed: optional; engagement data is aggregate-only and not used yet.
    "survey.completed": lambda c, d: None,
}


def process_event(db_path, event_type, data, event_id):
    """Idempotently apply one event (duplicate event ids are ignored)."""
    handler = EVENT_HANDLERS.get(event_type)
    if handler is None:
        return False
    conn = get_db(db_path)
    try:
        if not models.mark_event_processed(conn, f"{event_type}:{event_id}"):
            return False
        handler(conn, data or {})
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def setup_event_bus(db_path) -> EventBus:
    bus = EventBus(consumer_group="analytics")
    for etype in EVENT_HANDLERS:
        bus.on(etype, lambda data, event_id, _t=etype: process_event(db_path, _t, data, event_id))
    return bus


def start_event_bus(db_path):
    """Connect + consume in the background; retries until Redis is reachable."""
    bus = setup_event_bus(db_path)

    def _run():
        while not bus.connect():
            time.sleep(5)
        bus.start_consuming("analytics-worker-1")

    threading.Thread(target=_run, daemon=True, name="analytics-eventbus").start()
    return bus


# ================================================================ app

def create_app(db_path: str = None) -> Flask:
    app = Flask(__name__)
    CORS(app)
    app.config["DB_PATH"] = models.init_db(db_path)
    # Demo seed belongs on the runtime database only. Tests pass an explicit path
    # and expect an empty schema they populate themselves.
    if db_path is None:
        try:
            from shared.seedutil import load_local_seed
            load_local_seed(__file__).seed_if_empty(app.config["DB_PATH"])
        except Exception as e:  # pragma: no cover
            logging.getLogger("analytics").warning("analytics seed skipped: %s", e)

    def db():
        return get_db(app.config["DB_PATH"])

    @app.get("/health")
    def health():
        return jsonify({"status": "healthy", "service": "analytics", "port": PORT})

    @app.get("/analytics/dashboard")
    @require_internal_token
    def dashboard():
        conn = db()
        try:
            return jsonify(build_dashboard(conn))
        finally:
            conn.close()

    @app.get("/analytics/forecast")
    @require_internal_token
    def forecast():
        conn = db()
        try:
            return jsonify(build_forecast(conn))
        finally:
            conn.close()

    @app.get("/analytics/attrition")
    @require_internal_token
    def attrition():
        conn = db()
        try:
            return jsonify(build_attrition(conn))
        finally:
            conn.close()

    @app.get("/analytics/skills")
    @require_internal_token
    def skills():
        dept = request.args.get("department")
        conn = db()
        try:
            q, p = "SELECT * FROM skill_gaps", ()
            if dept:
                q, p = q + " WHERE department_code = ?", (dept,)
            items = []
            for r in rows_to_list(conn.execute(q + " ORDER BY gap DESC", p).fetchall()):
                if (r["employee_count"] or 0) < MIN_GROUP_SIZE:
                    items.append({"department_code": r["department_code"],
                                  "skill": r["skill"], "suppressed": True})
                else:
                    items.append({**r, "suppressed": False})
            return jsonify({"skill_gaps": items, "min_group_size": MIN_GROUP_SIZE})
        finally:
            conn.close()

    @app.post("/analytics/skills")
    @require_internal_token
    def upsert_skills():
        """Ingest aggregate skill-gap data: {"skill_gaps": [{department_code, skill,
        required_level, current_level, employee_count}]}"""
        body = request.get_json(silent=True) or {}
        items = body.get("skill_gaps")
        if not isinstance(items, list) or not items:
            return jsonify({"error": "'skill_gaps' must be a non-empty list"}), 400
        conn = db()
        try:
            for it in items:
                dept, skill = it.get("department_code"), it.get("skill")
                req, cur = _num(it.get("required_level")), _num(it.get("current_level"))
                if not dept or not skill or req is None or cur is None:
                    return jsonify({"error": "each item needs department_code, skill, "
                                             "required_level, current_level"}), 400
                conn.execute(
                    """INSERT INTO skill_gaps (department_code, skill, required_level,
                       current_level, gap, employee_count, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(department_code, skill) DO UPDATE SET
                       required_level=excluded.required_level,
                       current_level=excluded.current_level, gap=excluded.gap,
                       employee_count=excluded.employee_count,
                       updated_at=excluded.updated_at""",
                    (dept, skill, req, cur, round(req - cur, 2),
                     int(_num(it.get("employee_count"), 0)), models.utcnow_iso()))
            conn.commit()
            return jsonify({"status": "ok", "count": len(items)}), 201
        finally:
            conn.close()

    @app.post("/analytics/scenario")
    @require_internal_token
    def scenario():
        body = request.get_json(silent=True) or {}
        name, stype = body.get("name"), body.get("type")
        params = body.get("parameters") or {}
        if not name or not isinstance(name, str):
            return jsonify({"error": "'name' is required"}), 400
        if stype not in SCENARIO_TYPES:
            return jsonify({"error": f"'type' must be one of {list(SCENARIO_TYPES)}"}), 400
        if not isinstance(params, dict):
            return jsonify({"error": "'parameters' must be an object"}), 400
        conn = db()
        try:
            try:
                base = scenario_baseline(conn, params)
                results = compute_scenario(stype, params, base)
            except ScenarioError as exc:
                return jsonify({"error": str(exc)}), 400
            cur = conn.execute(
                "INSERT INTO scenarios (name, type, parameters, baseline, results, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (name, stype, json.dumps(params), json.dumps(base),
                 json.dumps(results), models.utcnow_iso()))
            conn.commit()
            return jsonify({"id": cur.lastrowid, "name": name, "type": stype,
                            "parameters": params, "baseline": base,
                            "projected_impact": results}), 201
        finally:
            conn.close()

    @app.get("/analytics/scenarios")
    @require_internal_token
    def list_scenarios():
        conn = db()
        try:
            out = []
            for r in rows_to_list(conn.execute(
                    "SELECT * FROM scenarios ORDER BY id DESC").fetchall()):
                for k in ("parameters", "baseline", "results"):
                    r[k] = json.loads(r[k]) if r[k] else None
                out.append(r)
            return jsonify({"scenarios": out})
        finally:
            conn.close()

    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    flask_app = create_app()
    start_event_bus(flask_app.config["DB_PATH"])
    flask_app.run(host="0.0.0.0", port=PORT)

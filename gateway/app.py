"""Teamvine API gateway (port 8080) — the only public entry point.

Responsibilities: JWT authentication, login/lockout, rate limiting, role + data-scope
enforcement, proxying to internal services (with X-Internal-Token and user context
headers), per-module bulkheads/circuit breakers, hash-chained audit log, web UI.
"""
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from urllib.parse import urlencode

import jwt
import requests
from flask import (Blueprint, Flask, Response, current_app, flash, g, jsonify, redirect,
                   render_template, request, url_for)
from flask_cors import CORS

from shared.auth import (INTERNAL_SERVICE_TOKEN, JWT_EXPIRY_HOURS, JWT_SECRET, ROLES, create_token,
                         decode_token, hash_password)
from shared.events import EventBus
from shared.models import CircuitOpenError, RateLimiter, ServiceClient

import models
import policy
from policy import BadRequest, Forbidden, UserContext, has_role

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("gateway")

PORT = int(os.environ.get("PORT", 8080))
TOKEN_COOKIE = "tv_token"

SERVICES = {
    "core_hr": {"url": os.environ.get("CORE_HR_URL", "http://core_hr:5001"), "label": "Core HR"},
    "talent": {"url": os.environ.get("TALENT_URL", "http://talent:5002"), "label": "Talent Management"},
    "analytics": {"url": os.environ.get("ANALYTICS_URL", "http://analytics:5003"), "label": "Workforce Analytics"},
    "ai": {"url": os.environ.get("AI_URL", "http://ai:5004"), "label": "AI & Automation"},
}

# Public path prefix -> internal service. Upstream path = request path without "/api".
ROUTE_PREFIXES = [
    # Core HR
    ("/api/employees", "core_hr"), ("/api/departments", "core_hr"), ("/api/positions", "core_hr"),
    ("/api/contracts", "core_hr"), ("/api/qualifications", "core_hr"), ("/api/attendance", "core_hr"),
    ("/api/leave", "core_hr"), ("/api/payroll", "core_hr"), ("/api/payslips", "core_hr"),
    ("/api/benefits", "core_hr"), ("/api/documents", "core_hr"),
    # Talent
    ("/api/requisitions", "talent"), ("/api/candidates", "talent"), ("/api/applications", "talent"),
    ("/api/interviews", "talent"), ("/api/onboarding", "talent"), ("/api/performance", "talent"),
    ("/api/training", "talent"), ("/api/competencies", "talent"), ("/api/career-paths", "talent"),
    ("/api/succession", "talent"),
    # Analytics
    ("/api/analytics", "analytics"),
    # AI
    ("/api/copilot", "ai"), ("/api/workflows", "ai"), ("/api/surveys", "ai"),
    ("/api/recognitions", "ai"), ("/api/recommendations", "ai"),
]

PUBLIC_PATHS = {"/login", "/logout", "/health", "/api/auth/login", "/favicon.ico"}

DASHBOARDS = {  # view -> (template, minimum role)
    "employee": ("dashboard_employee.html", "employee"),
    "manager": ("dashboard_manager.html", "manager"),
    "hr": ("dashboard_hr.html", "hr"),
    "executive": ("dashboard_executive.html", "executive"),
}
HOME_VIEW = {"employee": "employee", "manager": "manager", "hr": "hr",
             "executive": "executive", "admin": "executive"}

WRITE_ACTIONS = {"POST": "CREATE", "PUT": "UPDATE", "PATCH": "UPDATE", "DELETE": "DELETE"}

DEFAULT_CONFIG = {
    "DB_PATH": models.DB_PATH,
    "SERVICE_URLS": {name: s["url"] for name, s in SERVICES.items()},
    "SERVICE_TIMEOUT": float(os.environ.get("SERVICE_TIMEOUT", 3)),
    "PROXY_GET_RETRIES": 2,
    "BULKHEAD_MAX_CONCURRENT": int(os.environ.get("BULKHEAD_MAX_CONCURRENT", 25)),
    "RATE_LIMIT_MAX": int(os.environ.get("RATE_LIMIT_MAX", 120)),
    "RATE_LIMIT_WINDOW": int(os.environ.get("RATE_LIMIT_WINDOW", 60)),
    "SEED_USERS": True,
    "SEED_DEMO_USERS": os.environ.get("SEED_DEMO_USERS", "true").lower() == "true",
    "AUTO_CREATE_USERS": os.environ.get("AUTO_CREATE_USERS", "true").lower() == "true",
    "NEW_USER_PASSWORD": os.environ.get("NEW_USER_DEFAULT_PASSWORD", "Welcome123!"),
    "START_EVENT_BUS": os.environ.get("START_EVENT_BUS", "true").lower() == "true",
    "COOKIE_SECURE": os.environ.get("COOKIE_SECURE", "false").lower() == "true",
    "CORS_ORIGINS": os.environ.get("CORS_ORIGINS", "*"),
}


class ServiceUnavailable(Exception):
    def __init__(self, service, reason):
        super().__init__(f"{service}: {reason}")
        self.service = service
        self.reason = reason


class AuthError(Exception):
    pass


class GatewayState:
    """Per-app runtime state: service clients (one circuit breaker each), bulkheads, limiter."""

    def __init__(self, config):
        self.config = config
        self.db_path = config["DB_PATH"]
        self.clients = {name: ServiceClient(url, INTERNAL_SERVICE_TOKEN, timeout=config["SERVICE_TIMEOUT"])
                        for name, url in config["SERVICE_URLS"].items()}
        self.bulkheads = {name: threading.BoundedSemaphore(config["BULKHEAD_MAX_CONCURRENT"])
                          for name in self.clients}
        self.limiter = RateLimiter(max_requests=config["RATE_LIMIT_MAX"],
                                   window_seconds=config["RATE_LIMIT_WINDOW"])
        self.revoked_tokens = {}       # sha256(token) -> exp (logout denylist)
        self.active_cache = {}         # user_id -> (checked_at, is_active)
        self.scope_cache = {}          # (user_id, role, scope) -> (computed_at, set)
        self.lock = threading.Lock()
        self.bus = None
        self._dummy_hash = None

    def dummy_hash(self):
        if self._dummy_hash is None:
            self._dummy_hash = hash_password(uuid.uuid4().hex)
        return self._dummy_hash


def state() -> GatewayState:
    return current_app.extensions["gateway"]


def audit(action, resource, resource_id=None, details=None, user_id=None, st=None):
    st = st or state()
    if user_id is None and g.get("ctx") is not None:
        user_id = g.ctx.user_id
    try:
        ip = request.remote_addr if request else None
    except RuntimeError:
        ip = None
    try:
        models.append_audit(action, resource, user_id=user_id, resource_id=resource_id,
                            details=details, ip_address=ip, db_path=st.db_path)
    except Exception:
        logger.exception("Failed to write audit entry %s %s", action, resource)


def client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    return fwd.split(",")[0].strip() if fwd else (request.remote_addr or "unknown")


def token_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


# ============================================================================ service calls
def resolve_service(path):
    for prefix, service in ROUTE_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return service
    return None


def call_service(service, method, path, ctx=None, json_data=None, retries=None):
    """Call an internal service through its bulkhead + circuit breaker (3s timeout)."""
    st = state()
    sem = st.bulkheads[service]
    if not sem.acquire(blocking=False):
        raise ServiceUnavailable(service, "busy")
    headers = ctx.headers() if ctx else {}
    headers["X-Request-Id"] = g.get("request_id") or uuid.uuid4().hex
    headers["X-Forwarded-For"] = client_ip()
    if retries is None:
        retries = st.config["PROXY_GET_RETRIES"] if method == "GET" else 0  # never replay writes
    try:
        return st.clients[service].request(method, path, json_data=json_data, retries=retries,
                                           headers=headers)
    except CircuitOpenError:
        raise ServiceUnavailable(service, "circuit_open")
    except requests.Timeout:
        raise ServiceUnavailable(service, "timeout")
    except requests.RequestException:
        raise ServiceUnavailable(service, "unreachable")
    finally:
        sem.release()


def unavailable_response(err: ServiceUnavailable):
    label = SERVICES.get(err.service, {}).get("label", err.service)
    reasons = {"circuit_open": "circuit breaker is open after repeated failures",
               "timeout": "the service did not respond within the timeout",
               "unreachable": "the service is unreachable",
               "busy": "too many concurrent requests to this module"}
    resp = jsonify({
        "error": f"The {label} module is temporarily unavailable. Other modules keep working.",
        "service": err.service, "module": label, "reason": err.reason,
        "detail": reasons.get(err.reason, err.reason),
    })
    resp.status_code = 503
    resp.headers["Retry-After"] = "30"
    return resp


def visible_employee_ids(ctx: UserContext):
    """Employee ids the caller may access; None = unrestricted (executive/admin/unscoped HR)."""
    if ctx.role in ("executive", "admin"):
        return None
    if ctx.role == "hr" and not ctx.department_scope:
        return None
    own = {ctx.employee_id} if ctx.employee_id is not None else set()
    if ctx.role == "employee":
        return own
    st = state()
    key = (ctx.user_id, ctx.role, tuple(ctx.department_scope or []))
    cached = st.scope_cache.get(key)
    if cached and time.time() - cached[0] < 30:
        return cached[1]
    ids = set(own)
    try:
        if ctx.role == "manager" and ctx.employee_id is not None:
            r = call_service("core_hr", "GET", f"/employees?manager_id={ctx.employee_id}&limit=500",
                             ctx, retries=0)
            if r.ok:
                ids |= {e["id"] for e in r.json()}
        elif ctx.role == "hr":
            scope = {int(d) for d in ctx.department_scope}
            r = call_service("core_hr", "GET", "/employees?limit=500", ctx, retries=0)
            if r.ok:
                ids |= {e["id"] for e in r.json() if e.get("department_id") in scope}
    except (ServiceUnavailable, ValueError) as e:
        logger.warning("Could not resolve data scope for user %s (%s); restricting to own data",
                       ctx.user_id, e)
        return ids
    st.scope_cache[key] = (time.time(), ids)
    return ids


def build_copilot_context(ctx: UserContext):
    """Only the asking user's own data is sent to the copilot (PRV)."""
    if ctx.employee_id is None:
        return {}
    out = {"employee_id": ctx.employee_id}
    try:
        r = call_service("core_hr", "GET", f"/employees/{ctx.employee_id}", ctx, retries=0)
        if r.ok:
            e = r.json()
            out.update({"name": f"{e.get('first_name', '')} {e.get('last_name', '')}".strip(),
                        "department": e.get("department_name"), "position": e.get("position_title"),
                        "hire_date": e.get("hire_date"), "manager_name": e.get("manager_name")})
        r = call_service("core_hr", "GET", f"/leave/balances/{ctx.employee_id}", ctx, retries=0)
        if r.ok:
            for b in r.json():
                remaining = b.get("remaining_days")
                if b.get("leave_type") == "annual":
                    out["annual_leave_remaining"] = remaining
                    out["leave_balance"] = remaining
                elif b.get("leave_type") == "sick":
                    out["sick_leave_remaining"] = remaining
    except ServiceUnavailable:
        pass
    return {k: v for k, v in out.items() if v not in (None, "")}


# ============================================================================ blueprint
bp = Blueprint("gateway", __name__)


def _authenticate(token):
    st = state()
    with st.lock:
        if token_digest(token) in st.revoked_tokens:
            raise AuthError("Token has been revoked")
    try:
        payload = decode_token(token)
    except jwt.ExpiredSignatureError:
        raise AuthError("Token expired")
    except jwt.InvalidTokenError:
        raise AuthError("Invalid token")
    try:
        user_id = int(payload["sub"])
    except (KeyError, TypeError, ValueError):
        raise AuthError("Invalid token")
    cached = st.active_cache.get(user_id)
    if cached and time.time() - cached[0] < 15:
        active = cached[1]
    else:
        row = models.get_user_by_id(user_id, st.db_path)
        active = bool(row and row["is_active"])
        st.active_cache[user_id] = (time.time(), active)
    if not active:
        raise AuthError("Account is disabled")
    emp = payload.get("employee_id")
    return UserContext(user_id=user_id, username=payload.get("username", ""), role=payload.get("role", ""),
                       employee_id=int(emp) if emp not in (None, "") else None,
                       department_scope=[int(d) for d in payload.get("department_scope") or []])


@bp.before_app_request
def gateway_middleware():
    g.ctx = None
    g.token = None
    g.request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex
    g.started = time.perf_counter()
    path = request.path
    if request.method == "OPTIONS" or path.startswith("/static/") or path == "/health":
        return None
    is_api = path.startswith("/api/")

    auth_header = request.headers.get("Authorization", "")
    token = auth_header[7:].strip() if auth_header.startswith("Bearer ") else None
    if token is None and not is_api:
        token = request.cookies.get(TOKEN_COOKIE)   # page navigation only; APIs need the header
    auth_error = None
    if token:
        try:
            g.ctx = _authenticate(token)
            g.token = token
        except AuthError as e:
            auth_error = str(e)

    # SEC: sliding-window rate limit per user (or per IP before login)
    key = f"user:{g.ctx.user_id}" if g.ctx else f"ip:{client_ip()}"
    if not state().limiter.is_allowed(key):
        cfg = state().config
        msg = f"Rate limit exceeded: max {cfg['RATE_LIMIT_MAX']} requests per {cfg['RATE_LIMIT_WINDOW']}s"
        resp = jsonify({"error": msg}) if is_api else Response(msg, mimetype="text/plain")
        resp.status_code = 429
        resp.headers["Retry-After"] = str(cfg["RATE_LIMIT_WINDOW"])
        return resp

    if path in PUBLIC_PATHS:
        return None
    if g.ctx is None:
        if is_api:
            return jsonify({"error": auth_error or "Authentication required"}), 401
        return redirect(url_for("gateway.login_page", next=path))
    return None


@bp.after_app_request
def add_timing(resp):
    started = g.get("started")
    if started is not None:
        resp.headers["X-Response-Time-Ms"] = f"{(time.perf_counter() - started) * 1000:.1f}"
    if g.get("request_id"):
        resp.headers["X-Request-Id"] = g.request_id
    return resp


@bp.app_context_processor
def inject_user():
    ctx = g.get("ctx")
    return {"user": ctx, "has_role": has_role,
            "home_view": HOME_VIEW.get(ctx.role, "employee") if ctx else None}


# ---------------------------------------------------------------------------- health
@bp.get("/health")
def health():
    st = state()
    db_ok = True
    try:
        models.count_users(st.db_path)
    except Exception:
        db_ok = False
    circuits = {name: c.breaker.state for name, c in st.clients.items()}
    return jsonify({"status": "ok" if db_ok else "degraded", "service": "gateway", "db": db_ok,
                    "circuits": circuits}), (200 if db_ok else 503)


# ---------------------------------------------------------------------------- auth API
def _user_payload(row):
    user = models.serialize_user(row)
    user["dashboard"] = f"/dashboard/{HOME_VIEW.get(user['role'], 'employee')}"
    return user


def _locked_response(seconds):
    minutes = max(1, math.ceil(seconds / 60))
    return jsonify({"error": f"Account locked after {models.MAX_FAILED_ATTEMPTS} failed login attempts. "
                             f"Try again in {minutes} minute(s).",
                    "locked": True, "retry_after_seconds": seconds}), 423


@bp.post("/api/auth/login")
def login():
    st = state()
    data = request.get_json(silent=True) or request.form or {}
    username = str(data.get("username") or "").strip()
    password = str(data.get("password") or "")
    if not username or not password:
        return jsonify({"error": "username and password are required"}), 400

    user = models.get_user_by_username(username, st.db_path)
    if user is None:
        models.password_matches(password, {"password_hash": st.dummy_hash()})  # equalize timing
        audit("LOGIN_FAILED", "auth", details={"username": username, "reason": "unknown_user"})
        return jsonify({"error": "Invalid username or password"}), 401

    remaining = models.lock_remaining_seconds(user)
    if remaining:
        audit("LOGIN_BLOCKED", "auth", user["id"], {"reason": "account_locked"}, user_id=user["id"])
        return _locked_response(remaining)
    if user["locked_until"]:       # lock expired: start counting again
        models.reset_failed_logins(user["id"], st.db_path)

    if not models.password_matches(password, user):
        attempts, locked = models.register_failed_login(user["id"], st.db_path)
        if locked:
            audit("ACCOUNT_LOCKED", "auth", user["id"], {"failed_attempts": attempts}, user_id=user["id"])
            return _locked_response(models.LOCKOUT_MINUTES * 60)
        audit("LOGIN_FAILED", "auth", user["id"], {"failed_attempts": attempts}, user_id=user["id"])
        return jsonify({"error": "Invalid username or password"}), 401

    if not user["is_active"]:
        audit("LOGIN_FAILED", "auth", user["id"], {"reason": "account_disabled"}, user_id=user["id"])
        return jsonify({"error": "Account is disabled. Please contact HR."}), 403

    models.reset_failed_logins(user["id"], st.db_path)
    scope = models.serialize_user(user)["department_scope"]
    token = create_token(str(user["id"]), user["username"], user["role"], user["employee_id"], scope)
    audit("LOGIN", "auth", user["id"], {"username": user["username"]}, user_id=user["id"])
    resp = jsonify({"token": token, "token_type": "Bearer", "expires_in": JWT_EXPIRY_HOURS * 3600,
                    "user": _user_payload(user)})
    resp.set_cookie(TOKEN_COOKIE, token, max_age=JWT_EXPIRY_HOURS * 3600, httponly=True,
                    samesite="Lax", secure=st.config["COOKIE_SECURE"])
    return resp


@bp.post("/api/auth/logout")
def logout():
    st = state()
    try:
        exp = jwt.decode(g.token, JWT_SECRET, algorithms=["HS256"]).get("exp", 0)
    except jwt.InvalidTokenError:
        exp = 0
    with st.lock:
        now = time.time()
        st.revoked_tokens = {k: v for k, v in st.revoked_tokens.items() if v > now}
        st.revoked_tokens[token_digest(g.token)] = exp or now + JWT_EXPIRY_HOURS * 3600
    audit("LOGOUT", "auth", g.ctx.user_id)
    resp = jsonify({"message": "Logged out"})
    resp.delete_cookie(TOKEN_COOKIE)
    return resp


@bp.get("/api/auth/me")
def me():
    row = models.get_user_by_id(g.ctx.user_id, state().db_path)
    if row is None:
        return jsonify({"error": "User not found"}), 404
    return jsonify({"user": _user_payload(row)})


# ---------------------------------------------------------------------------- gateway-local APIs
def _require(min_role):
    if not has_role(g.ctx.role, min_role):
        audit("ACCESS_DENIED", request.path.strip("/"), details={"method": request.method,
                                                                  "required_role": min_role})
        return jsonify({"error": f"Insufficient permissions: requires {min_role} role"}), 403
    return None


@bp.get("/api/system/status")
def system_status():
    out = {}
    for name, svc in SERVICES.items():
        client = state().clients[name]
        try:
            r = requests.get(f"{client.base_url}/health", timeout=1.5,
                             headers={"X-Internal-Token": INTERNAL_SERVICE_TOKEN})
            status = "up" if r.ok else "degraded"
        except requests.RequestException:
            status = "down"
        out[name] = {"label": svc["label"], "status": status, "circuit": client.breaker.state}
    return jsonify({"gateway": "up", "modules": out})


@bp.get("/api/directory")
def directory():
    """Colleague directory with non-sensitive fields only (used e.g. for recognitions)."""
    try:
        r = call_service("core_hr", "GET", "/employees?status=active&limit=500", g.ctx)
    except ServiceUnavailable as e:
        return unavailable_response(e)
    if not r.ok:
        return Response(r.content, status=r.status_code, content_type="application/json")
    return jsonify([{"id": e["id"], "name": f"{e.get('first_name', '')} {e.get('last_name', '')}".strip(),
                     "department_name": e.get("department_name"), "position_title": e.get("position_title")}
                    for e in r.json()])


@bp.get("/api/audit")
def audit_list():
    denied = _require("admin")
    if denied:
        return denied
    try:
        limit = min(int(request.args.get("limit", 100)), 500)
        offset = max(int(request.args.get("offset", 0)), 0)
    except ValueError:
        limit, offset = 100, 0
    return jsonify(models.list_audit(limit, offset, request.args.get("user_id"),
                                     request.args.get("action"), state().db_path))


@bp.get("/api/audit/verify")
def audit_verify():
    denied = _require("admin")
    if denied:
        return denied
    return jsonify(models.verify_audit_chain(state().db_path))


@bp.get("/api/users")
def users_list():
    denied = _require("admin")
    if denied:
        return denied
    users = models.list_users(state().db_path)
    for u in users:
        u["locked"] = bool(models.lock_remaining_seconds(u))
    return jsonify(users)


@bp.put("/api/users/<int:user_id>")
def users_update(user_id):
    denied = _require("admin")
    if denied:
        return denied
    data = request.get_json(silent=True) or {}
    if "role" in data and data["role"] not in ROLES:
        return jsonify({"error": f"role must be one of {', '.join(ROLES)}"}), 400
    if not models.update_user(user_id, data, state().db_path):
        return jsonify({"error": "User not found or nothing to update"}), 404
    state().active_cache.pop(user_id, None)
    audit("UPDATE", "users", user_id, {"fields": sorted(k for k in data if k != "password")})
    return jsonify(models.serialize_user(models.get_user_by_id(user_id, state().db_path)))


@bp.post("/api/users/<int:user_id>/unlock")
def users_unlock(user_id):
    denied = _require("admin")
    if denied:
        return denied
    if models.get_user_by_id(user_id, state().db_path) is None:
        return jsonify({"error": "User not found"}), 404
    models.reset_failed_logins(user_id, state().db_path)
    audit("UPDATE", "users/unlock", user_id)
    return jsonify({"unlocked": True, "id": user_id})


# ---------------------------------------------------------------------------- generic proxy
def rewrite_alias(ctx, path, method, query, body):
    """Friendly public routes -> canonical routes understood by the services."""
    if path == "/api/leave/balance" and method == "GET":
        emp = query.pop("employee_id", None) or ctx.employee_id
        try:
            return f"/api/leave/balances/{int(emp)}", method, query, body
        except (TypeError, ValueError):
            raise BadRequest("employee_id is required")
    if path == "/api/leave/request" and method == "POST":
        return "/api/leave/requests", method, query, body
    m = re.match(r"^/api/leave/requests/(\d+)$", path)
    if m and method in ("PUT", "PATCH"):
        b = body if isinstance(body, dict) else {}
        decision = str(b.get("decision") or b.get("status") or b.get("action") or "").lower()
        action = {"approve": "approve", "approved": "approve", "reject": "reject", "rejected": "reject",
                  "cancel": "cancel", "cancelled": "cancel"}.get(decision)
        if not action:
            raise BadRequest("decision must be one of approve, reject, cancel")
        return f"/api/leave/requests/{m.group(1)}/{action}", "PUT", query, b
    return path, method, query, body


@bp.route("/api/<path:subpath>", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def api_proxy(subpath):
    ctx = g.ctx
    path = "/api/" + subpath.strip("/")
    method = request.method
    query = request.args.to_dict(flat=True)
    body = request.get_json(silent=True) if method in policy.WRITE else None
    if method in ("POST", "PUT", "PATCH") and body is None:
        body = {}

    try:
        path, method, query, body = rewrite_alias(ctx, path, method, query, body)
    except BadRequest as e:
        return jsonify({"error": str(e)}), 400

    service = resolve_service(path)
    if service is None:
        return jsonify({"error": f"Unknown API route: {path}"}), 404

    min_role = policy.required_role(method, path)
    if not has_role(ctx.role, min_role):
        audit("ACCESS_DENIED", *policy.audit_resource(path),
              details={"method": method, "path": path, "required_role": min_role})
        return jsonify({"error": f"Insufficient permissions: requires {min_role} role or higher"}), 403

    scope_holder = {}

    def visible():
        if "ids" not in scope_holder:
            scope_holder["ids"] = visible_employee_ids(ctx)
        return scope_holder["ids"]

    resource, resource_id = policy.audit_resource(path)
    try:
        query, body = policy.prepare_request(ctx, method, path, query, body, visible)
        if path == "/api/copilot/ask" and isinstance(body, dict):
            body["user_context"] = build_copilot_context(ctx)

        if method in policy.WRITE:
            for rx, fetch_tmpl, svc in policy.PREFETCH_WRITES:
                m = rx.match(path)
                if m:
                    existing = call_service(svc, "GET", fetch_tmpl.format(id=m.group(1)), ctx)
                    if existing.status_code == 404:
                        return Response(existing.content, status=404, content_type="application/json")
                    if existing.ok:
                        policy.check_prefetched(ctx, path, existing.json(), visible())

        # Newly created employees must be visible immediately (scope is cached ~30s).
        if method in policy.WRITE and path.startswith("/api/employees"):
            state().scope_cache.clear()

        upstream = path[len("/api"):] + ("?" + urlencode(query) if query else "")
        resp = call_service(service, method, upstream, ctx, json_data=body)

        content_type = resp.headers.get("Content-Type", "application/json")
        payload = resp.content
        if method == "GET" and resp.ok and policy.scoped_read_key(path) and "json" in content_type:
            try:
                data = resp.json()
            except ValueError:
                data = None
            if data is not None:
                payload = json.dumps(policy.filter_response(path, data, visible()))
    except Forbidden as e:
        audit("ACCESS_DENIED", resource, resource_id, {"method": method, "path": path, "reason": str(e)})
        return jsonify({"error": str(e)}), 403
    except BadRequest as e:
        return jsonify({"error": str(e)}), 400
    except ServiceUnavailable as e:
        if method in policy.WRITE:
            audit(WRITE_ACTIONS[method], resource, resource_id,
                  {"method": method, "path": path, "status": 503, "service": service})
        return unavailable_response(e)

    # SEC: audit every write and every read of salary / national id / payslip data
    if method in policy.WRITE:
        rid = resource_id
        if rid is None and resp.ok:
            try:
                rid = (resp.json() or {}).get("id")
            except ValueError:
                rid = None
        audit(WRITE_ACTIONS[method], resource, rid,
              {"method": method, "path": path, "status": resp.status_code, "service": service})
    elif resp.ok:
        label = policy.sensitive_read_label(path)
        if label:
            audit("READ", resource, resource_id,
                  {"path": path, "sensitive": label, "status": resp.status_code,
                   "query": {k: v for k, v in query.items() if k != "q"}})

    out = Response(payload, status=resp.status_code, content_type=content_type)
    out.headers["X-Served-By"] = service
    return out


# ---------------------------------------------------------------------------- pages
@bp.get("/")
def index():
    return redirect(url_for("gateway.dashboard"))


@bp.get("/login")
def login_page():
    return render_template("login.html")


@bp.get("/logout")
def logout_page():
    resp = redirect(url_for("gateway.login_page"))
    resp.delete_cookie(TOKEN_COOKIE)
    return resp


@bp.get("/dashboard")
def dashboard():
    return redirect(url_for("gateway.dashboard_view", view=HOME_VIEW.get(g.ctx.role, "employee")))


@bp.get("/dashboard/<view>")
def dashboard_view(view):
    if view not in DASHBOARDS:
        return redirect(url_for("gateway.dashboard"))
    template, min_role = DASHBOARDS[view]
    if not has_role(g.ctx.role, min_role):
        flash(f"The {view} dashboard requires the {min_role} role.", "warning")
        return redirect(url_for("gateway.dashboard"))
    return render_template(template, view=view, view_role=min_role)


# ============================================================================ events
def handle_employee_created(st: GatewayState, data, event_id=None):
    """employee.created -> create a login for the new employee (idempotent)."""
    if not st.config["AUTO_CREATE_USERS"]:
        return
    emp_id = data.get("employee_id") or data.get("id")
    if emp_id is None or models.find_users_by_employee(emp_id, st.db_path):
        return
    email = (data.get("email") or "").lower()
    base = email.split("@")[0] if email else f"{data.get('first_name', '')}.{data.get('last_name', '')}"
    base = re.sub(r"[^a-z0-9._-]", "", base.lower()).strip(".") or f"emp{emp_id}"
    username = base if models.get_user_by_username(base, st.db_path) is None else f"{base}{emp_id}"
    scope = [data["department_id"]] if data.get("department_id") else None
    try:
        uid = models.create_user(username, st.config["NEW_USER_PASSWORD"], "employee", emp_id, scope,
                                 db_path=st.db_path)
    except sqlite3.IntegrityError:
        return
    models.append_audit("CREATE", "users", resource_id=uid,
                        details={"employee_id": emp_id, "username": username, "source": "employee.created",
                                 "event_id": event_id}, db_path=st.db_path)
    logger.info("Created user %s for employee %s", username, emp_id)


def handle_employee_terminated(st: GatewayState, data, event_id=None):
    """employee.terminated -> disable the employee's login(s) (idempotent)."""
    emp_id = data.get("employee_id") or data.get("id")
    if emp_id is None:
        return
    for uid in models.set_active_by_employee(emp_id, False, st.db_path):
        st.active_cache.pop(uid, None)
        models.append_audit("UPDATE", "users/disable", resource_id=uid,
                            details={"employee_id": emp_id, "source": "employee.terminated",
                                     "event_id": event_id}, db_path=st.db_path)
        logger.info("Disabled user %s (employee %s terminated)", uid, emp_id)


def start_event_bus(st: GatewayState):
    bus = EventBus(consumer_group="gateway")
    bus.on("employee.created", lambda data, eid: handle_employee_created(st, data, eid))
    bus.on("employee.terminated", lambda data, eid: handle_employee_terminated(st, data, eid))

    def _run():
        while not bus.connect():
            time.sleep(5)
        bus.start_consuming("gateway-worker-1")

    threading.Thread(target=_run, daemon=True, name="gateway-eventbus").start()
    st.bus = bus
    return bus


# ============================================================================ app factory
def create_app(config=None):
    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.config.update(DEFAULT_CONFIG)
    app.config.update(config or {})
    app.secret_key = os.environ.get("GATEWAY_SECRET_KEY", JWT_SECRET)
    CORS(app, resources={r"/api/*": {"origins": app.config["CORS_ORIGINS"]}},
         allow_headers=["Authorization", "Content-Type"],
         expose_headers=["X-Response-Time-Ms", "X-Served-By", "Retry-After"])

    models.init_db(app.config["DB_PATH"])
    if app.config["SEED_USERS"]:
        models.seed_default_users(app.config["DB_PATH"], include_demo=app.config["SEED_DEMO_USERS"])

    st = GatewayState(app.config)
    app.extensions["gateway"] = st
    app.register_blueprint(bp)

    @app.errorhandler(404)
    def not_found(e):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Not found"}), 404
        return redirect(url_for("gateway.dashboard"))

    @app.errorhandler(405)
    def method_not_allowed(e):
        return jsonify({"error": "Method not allowed"}), 405

    @app.errorhandler(500)
    def server_error(e):
        logger.exception("Unhandled gateway error")
        return jsonify({"error": "Internal server error"}), 500

    if app.config["START_EVENT_BUS"] and not app.config.get("TESTING"):
        start_event_bus(st)
    return app


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=PORT, threaded=True)

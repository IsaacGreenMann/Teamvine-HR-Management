"""Gateway access policy: role-based route rules, data-scope checks and identity injection.

Internal services trust the gateway (X-Internal-Token), so every role and data-scope
decision for end users is made here, before and after a request is proxied.
"""
import re
from dataclasses import dataclass, field

from shared.auth import ROLE_HIERARCHY


class Forbidden(Exception):
    pass


class BadRequest(Exception):
    pass


@dataclass
class UserContext:
    user_id: int
    username: str
    role: str
    employee_id: int = None
    department_scope: list = field(default_factory=list)

    @property
    def level(self):
        return ROLE_HIERARCHY.get(self.role, 0)

    def headers(self):
        """User context forwarded to internal services."""
        return {
            "X-User-Id": str(self.user_id),
            "X-User-Role": self.role,
            "X-Username": self.username,
            "X-Employee-Id": "" if self.employee_id is None else str(self.employee_id),
            "X-Department-Scope": ",".join(str(d) for d in self.department_scope or []),
        }


def has_role(role, min_role):
    return ROLE_HIERARCHY.get(role, 0) >= ROLE_HIERARCHY.get(min_role, 99)


WRITE = {"POST", "PUT", "PATCH", "DELETE"}
ANY = None

# (methods, path regex, minimum role). First match wins; unmatched routes need "employee".
ROUTE_RULES = [
    # --- Core HR
    ({"GET", "POST"}, r"^/api/employees/\d+/documents$", "employee"),
    ({"GET", "POST", "DELETE"}, r"^/api/employees/\d+/benefits(/\d+)?$", "employee"),
    ({"GET"}, r"^/api/employees/\d+/leave-balances$", "employee"),
    ({"GET"}, r"^/api/employees/\d+/contracts$", "employee"),
    (WRITE, r"^/api/(employees|departments|positions|contracts|qualifications)(/.*)?$", "hr"),
    ({"GET"}, r"^/api/contracts/\d+$", "hr"),
    ({"PUT", "POST"}, r"^/api/leave/requests/\d+/(approve|reject)$", "manager"),
    (ANY, r"^/api/payroll/(run|runs)(/.*)?$", "hr"),
    (WRITE, r"^/api/benefits(/.*)?$", "hr"),
    # --- Talent
    ({"DELETE"}, r"^/api/candidates/\d+$", "hr"),
    (ANY, r"^/api/(requisitions|candidates|applications|interviews)(/.*)?$", "manager"),
    ({"POST"}, r"^/api/onboarding/\d+$", "hr"),
    (WRITE, r"^/api/performance(/\d+)?$", "manager"),
    ({"POST"}, r"^/api/training/\d+/(enroll|complete)$", "employee"),
    (WRITE, r"^/api/(training|competencies|career-paths|succession)(/.*)?$", "hr"),
    ({"GET"}, r"^/api/succession(/.*)?$", "manager"),
    # --- Analytics (aggregated, pseudonymized)
    ({"POST"}, r"^/api/analytics/scenario$", "executive"),
    ({"GET"}, r"^/api/analytics/scenarios$", "executive"),
    (ANY, r"^/api/analytics(/.*)?$", "hr"),
    # --- AI
    ({"PUT"}, r"^/api/workflows/\d+/decide$", "manager"),
    ({"POST"}, r"^/api/surveys/\d+/respond$", "employee"),
    ({"GET"}, r"^/api/surveys/\d+/results$", "manager"),
    (WRITE, r"^/api/surveys(/.*)?$", "hr"),
    ({"GET", "PUT"}, r"^/api/recommendations(/.*)?$", "manager"),
    ({"POST"}, r"^/api/recommendations$", "hr"),
]
_COMPILED_RULES = [(m, re.compile(p), r) for m, p, r in ROUTE_RULES]


def required_role(method, path):
    for methods, rx, role in _COMPILED_RULES:
        if (methods is None or method in methods) and rx.match(path):
            return role
    return "employee"


# Paths whose numeric segment is an employee id.
PATH_EMPLOYEE_PATTERNS = [re.compile(p) for p in (
    r"^/api/employees/(\d+)(?:/|$)",
    r"^/api/leave/balances/(\d+)$",
    r"^/api/onboarding/(\d+)$",
)]

# GET responses that contain per-employee rows: (path regex, key holding the employee id).
SCOPED_READS = [(re.compile(p), key) for p, key in (
    (r"^/api/employees$", "id"),
    (r"^/api/attendance$", "employee_id"),
    (r"^/api/leave/requests(/\d+)?$", "employee_id"),
    (r"^/api/payslips$", "employee_id"),
    (r"^/api/payroll/payslips(/\d+)?$", "employee_id"),
    (r"^/api/documents$", "employee_id"),
    (r"^/api/performance(/\d+)?$", "employee_id"),
    (r"^/api/training/enrollments$", "employee_id"),
)]

# Write bodies whose employee_id must belong to the caller's scope (employees: always themselves).
SELF_SERVICE_WRITES = [re.compile(p) for p in (
    r"^/api/leave/requests$",
    r"^/api/attendance$",
    r"^/api/documents$",
    r"^/api/training/\d+/(enroll|complete)$",
)]

# Writes on existing records that must be scope-checked by fetching the record first:
# (gateway path regex, upstream fetch path template, service).
PREFETCH_WRITES = [
    (re.compile(r"^/api/leave/requests/(\d+)/(approve|reject|cancel)$"), "/leave/requests/{id}", "core_hr"),
    (re.compile(r"^/api/performance/(\d+)$"), "/performance/{id}", "talent"),
]

# GET reads that expose salary / national id / payslip data and must be audited.
SENSITIVE_READS = [(re.compile(p), label) for p, label in (
    (r"^/api/(payslips|payroll/payslips)(/\d+)?$", "payslips"),
    (r"^/api/payroll/runs/\d+/payslips$", "payslips"),
    (r"^/api/employees(/\d+)?$", "national_id"),
    (r"^/api/employees/\d+/contracts$", "salary"),
    (r"^/api/contracts/\d+$", "salary"),
)]


def path_employee_id(path):
    for rx in PATH_EMPLOYEE_PATTERNS:
        m = rx.match(path)
        if m:
            return int(m.group(1))
    return None


def scoped_read_key(path):
    for rx, key in SCOPED_READS:
        if rx.match(path):
            return key
    return None


def sensitive_read_label(path):
    for rx, label in SENSITIVE_READS:
        if rx.match(path):
            return label
    return None


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def ensure_visible(employee_id, visible, what="this employee's data"):
    """visible=None means unrestricted."""
    if visible is None:
        return
    if _as_int(employee_id) not in visible:
        raise Forbidden(f"Access denied: {what} is outside your data scope")


def prepare_request(ctx, method, path, query, body, visible_ids):
    """Validate scope and inject identity into query/body. ``visible_ids`` is a callable
    returning the set of employee ids the caller may access (None = unrestricted).
    Mutates and returns (query, body)."""
    own = ctx.employee_id

    emp_in_path = path_employee_id(path)
    if emp_in_path is not None:
        ensure_visible(emp_in_path, visible_ids())

    if method == "GET" and scoped_read_key(path) == "employee_id" and not re.search(r"/\d+$", path):
        requested = query.get("employee_id")
        if requested:
            ensure_visible(requested, visible_ids())
        elif ctx.role == "employee":
            if own is None:
                raise Forbidden("Your account is not linked to an employee record")
            query["employee_id"] = str(own)

    if method in WRITE and isinstance(body, dict):
        if any(rx.match(path) for rx in SELF_SERVICE_WRITES):
            if ctx.role == "employee":
                if own is None:
                    raise Forbidden("Your account is not linked to an employee record")
                body["employee_id"] = own
            elif body.get("employee_id") in (None, ""):
                if own is None:
                    raise BadRequest("employee_id is required")
                body["employee_id"] = own
            else:
                ensure_visible(body["employee_id"], visible_ids())

        if path == "/api/performance" and method == "POST":
            if body.get("employee_id") is not None:
                ensure_visible(body["employee_id"], visible_ids())
            body.setdefault("reviewer_id", own)

    _inject_identity(ctx, method, path, query, body)
    return query, body


def _inject_identity(ctx, method, path, query, body):
    """Fields that must come from the verified token, never from the client."""
    own = ctx.employee_id
    if method == "GET":
        if path == "/api/copilot/history":
            query["user_id"] = str(ctx.user_id)
        elif path == "/api/workflows" and ctx.role == "employee":
            query["requester_id"] = str(own if own is not None else -1)
        return
    if not isinstance(body, dict):
        return
    if path == "/api/copilot/ask":
        body["user_id"] = ctx.user_id
        body["employee_id"] = own
    elif path == "/api/recognitions" and method == "POST":
        if own is None:
            raise BadRequest("Recognitions require an account linked to an employee")
        body["giver_id"] = own
    elif re.match(r"^/api/surveys/\d+/respond$", path):
        body["respondent_id"] = own if own is not None else f"user-{ctx.user_id}"
        body.pop("employee_id", None)
        body.pop("user_id", None)
    elif path == "/api/workflows" and method == "POST":
        body["requester_id"] = own
    elif re.match(r"^/api/workflows/\d+/decide$", path):
        body["decided_by"] = own if own is not None else ctx.user_id
    elif re.match(r"^/api/recommendations/\d+$", path) and method == "PUT":
        body["reviewer_id"] = ctx.user_id
    elif path == "/api/surveys" and method == "POST":
        body["created_by"] = ctx.user_id
    elif path == "/api/requisitions" and method == "POST":
        body["created_by"] = ctx.user_id
    elif path == "/api/payroll/run":
        body["initiated_by"] = ctx.username
    elif path == "/api/documents" and method == "POST":
        body["uploaded_by"] = ctx.username
    elif re.match(r"^/api/leave/requests/\d+/(approve|reject|cancel)$", path):
        body["decided_by"] = own if own is not None else ctx.user_id


def check_prefetched(ctx, path, record, visible):
    """Scope rules for writes on an existing record (see PREFETCH_WRITES)."""
    emp = _as_int((record or {}).get("employee_id"))
    if path.endswith("/cancel"):
        if ctx.role == "employee" and emp != ctx.employee_id:
            raise Forbidden("You can only cancel your own leave requests")
        ensure_visible(emp, visible, "this leave request")
        return
    if path.endswith(("/approve", "/reject")):
        if emp is not None and emp == ctx.employee_id and ctx.role != "admin":
            raise Forbidden("You cannot decide on your own leave request")
        ensure_visible(emp, visible, "this leave request")
        return
    ensure_visible(emp, visible, "this record")


def filter_response(path, data, visible):
    """Drop rows outside the caller's scope; refuse single records outside it."""
    key = scoped_read_key(path)
    if key is None or visible is None:
        return data
    if isinstance(data, list):
        return [r for r in data if not isinstance(r, dict) or _as_int(r.get(key)) in visible]
    if isinstance(data, dict) and key in data:
        ensure_visible(data.get(key), visible, "this record")
    return data


def audit_resource(path):
    """'/api/leave/requests/5/approve' -> ('leave/requests/approve', '5')."""
    parts = [p for p in path[len("/api/"):].split("/") if p]
    resource = "/".join(p for p in parts if not p.isdigit()) or "api"
    resource_id = next((p for p in parts if p.isdigit()), None)
    return resource, resource_id

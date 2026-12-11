"""JWT verification, role checking, password hashing, encryption helpers."""
import os
import hmac
import hashlib
from datetime import datetime, timedelta, timezone
from functools import wraps

import bcrypt
import jwt
from cryptography.fernet import Fernet
from flask import request, jsonify, g

JWT_SECRET = os.environ.get(
    "JWT_SECRET", "teamvine-jwt-secret-key-2026-please-change-in-prod"
)
JWT_ALGORITHM = "HS256"
JWT_EXPIRY_HOURS = 8
INTERNAL_SERVICE_TOKEN = os.environ.get(
    "INTERNAL_SERVICE_TOKEN", "teamvine-internal-token-2026"
)
ENCRYPTION_KEY = os.environ.get(
    "ENCRYPTION_KEY", "78YVDfReQCJV6JENBZiAz0dTXKEKgtRnHCznDGDDg1Y="
)
PSEUDONYM_SECRET = os.environ.get(
    "PSEUDONYM_SECRET", "teamvine-pseudonym-key-2026"
)

ROLES = ("employee", "manager", "hr", "executive", "admin")
ROLE_HIERARCHY = {
    "employee": 1,
    "manager": 2,
    "hr": 3,
    "executive": 4,
    "admin": 5,
}


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def check_password(password: str, password_hash: str) -> bool:
    return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))


def create_token(user_id: int, username: str, role: str, employee_id=None,
                 department_scope=None) -> str:
    payload = {
        "sub": user_id,
        "username": username,
        "role": role,
        "employee_id": employee_id,
        "department_scope": department_scope or [],
        "exp": datetime.now(timezone.utc) + timedelta(hours=JWT_EXPIRY_HOURS),
        "iat": datetime.now(timezone.utc),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_token(token: str) -> dict:
    return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])


def get_fernet() -> Fernet:
    return Fernet(ENCRYPTION_KEY.encode() if isinstance(ENCRYPTION_KEY, str) else ENCRYPTION_KEY)


def encrypt_field(value: str) -> str:
    if value is None:
        return None
    return get_fernet().encrypt(str(value).encode()).decode()


def decrypt_field(token: str) -> str:
    if token is None:
        return None
    return get_fernet().decrypt(token.encode()).decode()


def pseudonymize(employee_id) -> str:
    """HMAC-SHA256 of employee_id with secret key for analytics privacy."""
    key = PSEUDONYM_SECRET.encode()
    msg = str(employee_id).encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def require_internal_token(f):
    """Decorator: validate X-Internal-Token header on inter-service calls."""
    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.headers.get("X-Internal-Token", "")
        if token != INTERNAL_SERVICE_TOKEN:
            return jsonify({"error": "Invalid or missing internal service token"}), 401
        return f(*args, **kwargs)
    return decorated


def require_auth(f):
    """Decorator: require valid JWT in Authorization header."""
    @wraps(f)
    def decorated(*args, **kwargs):
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return jsonify({"error": "Authentication required"}), 401
        token = auth_header[7:]
        try:
            payload = decode_token(token)
            g.user = payload
            g.user_id = payload["sub"]
            g.role = payload["role"]
            g.employee_id = payload.get("employee_id")
            g.department_scope = payload.get("department_scope") or []
        except jwt.ExpiredSignatureError:
            return jsonify({"error": "Token expired"}), 401
        except jwt.InvalidTokenError:
            return jsonify({"error": "Invalid token"}), 401
        return f(*args, **kwargs)
    return decorated


def require_role(*allowed_roles):
    """Decorator factory: require one of the given roles (or higher)."""
    def decorator(f):
        @wraps(f)
        @require_auth
        def decorated(*args, **kwargs):
            user_level = ROLE_HIERARCHY.get(g.role, 0)
            min_required = min(ROLE_HIERARCHY.get(r, 99) for r in allowed_roles)
            # Allow if role is in allowed list OR hierarchy is high enough for admin
            if g.role in allowed_roles or g.role == "admin":
                return f(*args, **kwargs)
            # Also allow higher roles for hr/executive/manager patterns
            if user_level >= min_required and "employee" not in allowed_roles:
                return f(*args, **kwargs)
            return jsonify({"error": "Insufficient permissions"}), 403
        return decorated
    return decorator


def internal_headers(extra=None) -> dict:
    """Headers for inter-service HTTP calls."""
    h = {"X-Internal-Token": INTERNAL_SERVICE_TOKEN, "Content-Type": "application/json"}
    if extra:
        h.update(extra)
    return h

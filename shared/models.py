"""Shared helpers: DB connection, circuit breaker, rate limiter, HTTP client."""
import os
import sqlite3
import time
import threading
import logging
from contextlib import contextmanager
from collections import defaultdict

import requests

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 3  # seconds (REL)


class CircuitBreaker:
    """Simple circuit breaker for inter-service calls."""

    def __init__(self, failure_threshold=5, recovery_timeout=30):
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.failures = 0
        self.state = "closed"  # closed | open | half_open
        self.opened_at = None
        self._lock = threading.Lock()

    def call(self, func, *args, **kwargs):
        with self._lock:
            if self.state == "open":
                if time.time() - self.opened_at >= self.recovery_timeout:
                    self.state = "half_open"
                else:
                    raise CircuitOpenError("Circuit breaker is open")
        try:
            result = func(*args, **kwargs)
            with self._lock:
                self.failures = 0
                self.state = "closed"
            return result
        except Exception as e:
            with self._lock:
                self.failures += 1
                if self.failures >= self.failure_threshold:
                    self.state = "open"
                    self.opened_at = time.time()
            raise e


class CircuitOpenError(Exception):
    pass


class RateLimiter:
    """Sliding-window rate limiter per user key."""

    def __init__(self, max_requests=100, window_seconds=60):
        self.max_requests = max_requests
        self.window = window_seconds
        self._hits = defaultdict(list)
        self._lock = threading.Lock()

    def is_allowed(self, key: str) -> bool:
        now = time.time()
        with self._lock:
            hits = self._hits[key]
            self._hits[key] = [t for t in hits if now - t < self.window]
            if len(self._hits[key]) >= self.max_requests:
                return False
            self._hits[key].append(now)
            return True


class ServiceClient:
    """HTTP client for inter-service calls with circuit breaker, timeout, retry."""

    def __init__(self, base_url: str, token: str, timeout: float = DEFAULT_TIMEOUT):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.breaker = CircuitBreaker()

    def _headers(self, extra=None):
        h = {"X-Internal-Token": self.token, "Content-Type": "application/json"}
        if extra:
            h.update(extra)
        return h

    def request(self, method: str, path: str, json_data=None, retries=2, headers=None):
        url = f"{self.base_url}{path}"
        hdrs = self._headers(headers)

        def _do():
            last_err = None
            delay = 0.5
            for attempt in range(retries + 1):
                try:
                    resp = requests.request(
                        method, url, json=json_data, headers=hdrs, timeout=self.timeout
                    )
                    return resp
                except requests.RequestException as e:
                    last_err = e
                    if attempt < retries:
                        time.sleep(delay)
                        delay *= 2  # exponential backoff
            raise last_err

        return self.breaker.call(_do)

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, json_data=None, **kw):
        return self.request("POST", path, json_data=json_data, **kw)

    def put(self, path, json_data=None, **kw):
        return self.request("PUT", path, json_data=json_data, **kw)

    def delete(self, path, **kw):
        return self.request("DELETE", path, **kw)


def get_db(db_path: str):
    """Open SQLite connection with row factory."""
    os.makedirs(os.path.dirname(db_path) if os.path.dirname(db_path) else ".", exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def db_cursor(db_path: str):
    conn = get_db(db_path)
    try:
        cur = conn.cursor()
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def row_to_dict(row) -> dict:
    if row is None:
        return None
    return dict(row)


def rows_to_list(rows) -> list:
    return [dict(r) for r in rows]

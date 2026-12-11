import os
import sys

import pytest

ANALYTICS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT_DIR = os.path.dirname(ANALYTICS_DIR)  # contains shared/
for p in (ANALYTICS_DIR, ROOT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.pop("RECRUITMENT_SERVICE_URL", None)


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "analytics_test.db")


@pytest.fixture
def client(db_path):
    import app as analytics_app
    flask_app = analytics_app.create_app(db_path)
    flask_app.config["TESTING"] = True
    return flask_app.test_client()


@pytest.fixture
def headers():
    from shared.auth import INTERNAL_SERVICE_TOKEN
    return {"X-Internal-Token": INTERNAL_SERVICE_TOKEN}

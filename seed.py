"""
Optional one-shot seed runner for local (non-Docker) development.

In Docker, each service seeds itself on first startup when its DB is empty.
This script is useful when running services on the host against empty data dirs.
"""
import os
import sys
import importlib

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

os.environ.setdefault("ENCRYPTION_KEY", "78YVDfReQCJV6JENBZiAz0dTXKEKgtRnHCznDGDDg1Y=")
os.environ.setdefault("PSEUDONYM_SECRET", "teamvine-pseudonym-key-2026")
os.environ.setdefault(
    "JWT_SECRET", "teamvine-jwt-secret-key-2026-please-change-in-prod"
)


def _run_service_seed(service: str, seed_fn_name: str = "seed_if_empty", with_path=False):
    """Import and run a service seed with that service as CWD / import context."""
    service_dir = os.path.join(ROOT, service)
    # Clear colliding top-level modules (models, app, seed) between services
    for name in list(sys.modules):
        if name in ("models", "app", "seed") or name.startswith("models.") or name.startswith("seed."):
            del sys.modules[name]

    prev = os.getcwd()
    sys.path.insert(0, service_dir)
    os.chdir(service_dir)
    try:
        models = importlib.import_module("models")
        if hasattr(models, "init_db"):
            init_result = models.init_db()
        else:
            init_result = None
        seed_mod = importlib.import_module("seed")
        fn = getattr(seed_mod, seed_fn_name)
        if with_path and init_result:
            return fn(init_result)
        return fn()
    finally:
        os.chdir(prev)
        if service_dir in sys.path:
            sys.path.remove(service_dir)


def main():
    print("Seeding Teamvine demo data...")

    print(" core_hr:", "seeded" if _run_service_seed("core_hr") else "already populated")
    print(" talent:", "seeded" if _run_service_seed("talent") else "already populated")
    print(
        " analytics:",
        "seeded" if _run_service_seed("analytics", with_path=True) else "already populated",
    )
    print(" ai:", "seeded" if _run_service_seed("ai") else "already populated")

    for name in list(sys.modules):
        if name in ("models", "app", "seed") or name.startswith("models.") or name.startswith("seed."):
            del sys.modules[name]

    from gateway import models as gw_models

    gw_models.init_db()
    print(
        " gateway:",
        "seeded" if gw_models.seed_default_users() else "already populated",
    )

    print(
        "Done. Demo logins: admin/admin123, hr_user/hr123, "
        "manager1/mgr123, employee1/emp123, exec1/exec123"
    )


if __name__ == "__main__":
    main()

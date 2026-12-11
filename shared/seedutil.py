"""Load a service's local seed.py without colliding with the repo-root seed.py."""
import importlib.util
import os


def load_local_seed(service_file: str):
    seed_path = os.path.join(os.path.dirname(os.path.abspath(service_file)), "seed.py")
    spec = importlib.util.spec_from_file_location(
        f"teamvine_seed_{os.path.basename(os.path.dirname(seed_path))}", seed_path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

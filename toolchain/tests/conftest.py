import os


def pytest_xdist_auto_num_workers(config):
    """`-n auto` (pyproject addopts): every core on CI, where the suite runs against a 40-minute
    limit (#217); 2 locally, so a run leaves the machine usable. PYTEST_WORKERS overrides; `-n 0` runs in
    one process."""
    if os.environ.get("PYTEST_WORKERS"):
        return int(os.environ["PYTEST_WORKERS"])
    return (os.cpu_count() or 1) if os.environ.get("CI") else 2

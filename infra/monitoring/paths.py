import os
from datetime import datetime
from pathlib import Path

from infra.utils import get_project_root


def get_monitoring_base_dir() -> Path:
    override = os.environ.get("CODEBOARDING_MONITORING_BASE_DIR")
    if override:
        return Path(override).expanduser()
    return get_project_root() / "runs"


def get_monitoring_run_dir(log_path: str, create: bool = True) -> Path:
    runs_dir = get_monitoring_base_dir()
    run_dir = runs_dir / log_path

    if create:
        run_dir.mkdir(parents=True, exist_ok=True)

    return run_dir


def generate_log_path(name: str) -> str:
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    return f"{name}/{timestamp}"

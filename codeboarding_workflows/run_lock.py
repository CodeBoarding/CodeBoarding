"""One analysis at a time per output directory."""

import logging
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Concatenate

from filelock import FileLock, Timeout

from diagram_analysis.run_context import RunPaths

logger = logging.getLogger(__name__)

RUN_LOCK_FILENAME = "analysis_run.lock"
RUN_LOCK_TIMEOUT = 60 * 60
# One instance per output directory: a ``FileLock`` is reentrant only through the same instance.
_run_locks: dict[Path, FileLock] = {}


def exclusive_run[**P, R](workflow: Callable[Concatenate[RunPaths, P], R]) -> Callable[Concatenate[RunPaths, P], R]:
    """Run *workflow* alone in its output directory, so a failed run cannot undo another run's result."""

    @wraps(workflow)
    def locked(run_paths: RunPaths, *args: P.args, **kwargs: P.kwargs) -> R:
        output_dir = run_paths.output_dir.resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        lock = _run_locks.setdefault(output_dir, FileLock(output_dir / RUN_LOCK_FILENAME))
        try:
            lock.acquire(blocking=False)
        except Timeout:
            logger.warning("Another analysis is running in '%s'; waiting for it to finish.", output_dir)
            lock.acquire(timeout=RUN_LOCK_TIMEOUT)
        try:
            return workflow(run_paths, *args, **kwargs)
        finally:
            lock.release()

    return locked

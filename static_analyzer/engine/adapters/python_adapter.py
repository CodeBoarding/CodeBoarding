"""Python language adapter using Pyright."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from infra.repo_utils.ignore import RepoIgnoreManager
from static_analyzer.config import Language
from static_analyzer.engine.language_adapter import LanguageAdapter


class PythonAdapter(LanguageAdapter):
    VERSION = 2

    def __init__(self) -> None:
        self._venv: TemporaryDirectory[str] | None = None

    @property
    def language(self) -> str:
        return "Python"

    @property
    def language_enum(self) -> Language:
        return Language.PYTHON

    @property
    def lsp_command(self) -> list[str]:
        return ["pyright-langserver", "--stdio"]

    @property
    def language_id(self) -> str:
        return "python"

    @contextmanager
    def session(self) -> Iterator[None]:
        """Keep Pyright's package search independent of CodeBoarding's installed dependencies."""
        try:
            yield
        finally:
            if self._venv:
                self._venv.cleanup()
                self._venv = None

    def get_lsp_env(self, project_root: Path | None = None, source_files: Sequence[Path] = ()) -> dict[str, str]:
        env = {"PYTHONPATH": "", "PYTHONHOME": "", "PYTHONNOUSERSITE": "1", "VIRTUAL_ENV": ""}
        # Pyright can probe the default interpreter before it receives workspace settings.
        if python := self._isolated_python():
            env["PATH"] = str(python.parent) + os.pathsep + os.environ.get("PATH", "")
            env["VIRTUAL_ENV"] = str(python.parent.parent)
        return env

    def get_lsp_init_options(self, ignore_manager: RepoIgnoreManager | None = None) -> dict:
        return {
            "python": {
                "analysis": {
                    "autoSearchPaths": True,
                    "diagnosticMode": "workspace",
                    "useLibraryCodeForTypes": True,
                },
            },
        }

    def get_workspace_settings(self) -> dict:
        python = self._isolated_python()
        # All six rules default to "none" under basic mode.  Raising them to
        # "warning" makes pyright include the diagnostic code (e.g.
        # reportUnusedImport) which is needed for dead-code categorization.
        return {
            "python": {
                **({"pythonPath": str(python)} if python else {}),
                "analysis": {
                    "typeCheckingMode": "basic",
                    "diagnosticSeverityOverrides": {
                        "reportUnusedImport": "warning",
                        "reportUnusedVariable": "warning",
                        "reportUnusedFunction": "warning",
                        "reportUnusedClass": "warning",
                        "reportUnusedParameter": "warning",
                        "reportUnreachable": "warning",
                    },
                },
            },
        }

    def _isolated_python(self) -> Path | None:
        """Create one empty environment on first server startup, shared across restarts."""
        if self._venv is None:
            interpreter = sys.executable
            if getattr(sys, "frozen", False):
                # A bundled executable cannot run -m venv. Without Python, Pyright uses its bundled stubs.
                interpreter = shutil.which("python3") or shutil.which("python") or ""
                if not interpreter:
                    return None

            env = TemporaryDirectory(prefix="codeboarding-pyright-")
            try:
                subprocess.run([interpreter, "-I", "-m", "venv", "--without-pip", env.name], check=True)
            except BaseException:
                env.cleanup()
                raise
            self._venv = env
        return Path(self._venv.name) / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

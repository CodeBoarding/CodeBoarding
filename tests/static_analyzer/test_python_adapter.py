import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from static_analyzer.engine.adapters.python_adapter import PythonAdapter


def test_pyright_interpreter_lives_until_session_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", "host-packages")
    monkeypatch.setenv("PYTHONHOME", "host-python")
    adapter = PythonAdapter()
    with pytest.raises(RuntimeError, match="server failed"), adapter.session():
        env = adapter.get_lsp_env()
        settings = adapter.get_workspace_settings()
        assert settings is not None
        interpreter = Path(settings["python"]["pythonPath"])
        assert interpreter.is_file()
        assert Path(env["PATH"].split(os.pathsep)[0]) == interpreter.parent
        assert env["PYTHONPATH"] == env["PYTHONHOME"] == ""
        assert env["PYTHONNOUSERSITE"] == "1"
        assert os.environ["PYTHONPATH"] == "host-packages"
        with patch("subprocess.run") as run:
            assert adapter.get_lsp_env() == env
            run.assert_not_called()
        raise RuntimeError("server failed")

    assert not Path(env["VIRTUAL_ENV"]).exists()


def test_frozen_without_python_uses_bundled_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("PATH", "")
    adapter = PythonAdapter()
    with adapter.session(), patch("subprocess.run") as run:
        env = adapter.get_lsp_env()
        settings = adapter.get_workspace_settings()
        run.assert_not_called()
        assert env["PYTHONPATH"] == ""
        assert settings is not None and "pythonPath" not in settings["python"]

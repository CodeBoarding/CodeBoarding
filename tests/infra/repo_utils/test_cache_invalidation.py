import tempfile
import shutil
import unittest
from pathlib import Path

from infra.repo_utils.ignore import RepoIgnoreManager
from infra.utils import CODEBOARDING_DIR_NAME


class TestIgnorePatternEdgeCases(unittest.TestCase):
    """Edge cases for ignore pattern matching."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.repo_path = Path(self.temp_dir)
        (self.repo_path / CODEBOARDING_DIR_NAME).mkdir()
        self.ignore_manager = RepoIgnoreManager(self.repo_path)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_hidden_files_are_ignored(self):
        """Hidden files and directories should be ignored."""
        hidden_paths = [
            Path(".env"),
            Path(".vscode/settings.json"),
            Path(".idea/workspace.xml"),
            Path(".cache/data"),
        ]

        for path in hidden_paths:
            self.assertTrue(
                self.ignore_manager.should_ignore(path),
                f"Hidden path {path} should be ignored",
            )

    def test_minified_files_are_ignored(self):
        """Minified and bundled files should be ignored."""
        minified_paths = [
            Path("dist/app.min.js"),
            Path("build/bundle.js"),
            Path("out/app.bundle.js"),
            Path("static/styles.min.css"),
        ]

        for path in minified_paths:
            self.assertTrue(
                self.ignore_manager.should_ignore(path),
                f"Minified/bundled file {path} should be ignored",
            )

    def test_source_map_files_are_ignored(self):
        """Source map files should be ignored."""
        source_map_paths = [
            Path("dist/app.bundle.js.map"),
            Path("build/main.chunk.js.map"),
        ]

        for path in source_map_paths:
            self.assertTrue(
                self.ignore_manager.should_ignore(path),
                f"Source map {path} should be ignored",
            )

    def test_pycache_anywhere_is_ignored(self):
        """__pycache__ directories at any level should be ignored."""
        pycache_paths = [
            Path("__pycache__/module.cpython-312.pyc"),
            Path("src/__pycache__/utils.cpython-312.pyc"),
            Path("lib/package/__pycache__/helper.cpython-312.pyc"),
        ]

        for path in pycache_paths:
            self.assertTrue(
                self.ignore_manager.should_ignore(path),
                f"__pycache__ path {path} should be ignored",
            )


if __name__ == "__main__":
    unittest.main()

import os
import stat
import tempfile
import unittest
import shutil
from pathlib import Path
from unittest.mock import patch

from infra.constants import CODEBOARDINGIGNORE_FILENAME
from infra.repo_utils.ignore import RepoIgnoreManager, initialize_codeboardingignore
from infra.utils import CODEBOARDING_DIR_NAME


class TestRepoIgnoreManagerRealWorldScenario(unittest.TestCase):
    """End-to-end tests verifying ignore patterns work with actual files."""

    def setUp(self):
        """Create a temporary repository with actual files and ignore configurations."""
        self.temp_dir = tempfile.mkdtemp()
        self.repo_path = Path(self.temp_dir)
        self._create_test_repo_structure()
        self.ignore_manager = RepoIgnoreManager(self.repo_path)

    def tearDown(self):
        """Clean up the temporary repository."""
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _create_test_repo_structure(self):
        """Create a realistic repository structure with files to be analyzed."""
        # Create directories
        (self.repo_path / "src").mkdir()
        (self.repo_path / "src" / "components").mkdir()
        (self.repo_path / "spec").mkdir()
        (self.repo_path / "dist").mkdir()
        (self.repo_path / "node_modules").mkdir()
        (self.repo_path / CODEBOARDING_DIR_NAME).mkdir()

        # Create actual files that should be analyzed
        (self.repo_path / "src" / "main.py").write_text("# Main app code")
        (self.repo_path / "src" / "utils.py").write_text("# Utils")
        (self.repo_path / "src" / "components" / "button.ts").write_text("// Button component")
        (self.repo_path / "spec" / "main_spec.py").write_text("# Spec file")

        # Create files that should be ignored (generated/build artifacts)
        (self.repo_path / "dist" / "bundle.js").write_text("// Bundled code")
        (self.repo_path / "dist" / "app.min.js").write_text("// Minified code")
        (self.repo_path / "dist" / "app.bundle.js.map").write_text("// Source map")
        (self.repo_path / "node_modules" / "react").mkdir()
        (self.repo_path / "node_modules" / "react" / "index.js").write_text("// React library")

        # Create .gitignore with patterns
        gitignore_content = """*.log
*.tmp
generated/
temp_files/
"""
        (self.repo_path / ".gitignore").write_text(gitignore_content)

        # Create .codeboardingignore with patterns
        codeboardingignore_content = """# CodeBoarding Ignore File
vendor/
third_party/
*.backup
dist/
*.bundle.js
*.bundle.js.map
*.min.js
*.min.css
*.chunk.js
*.chunk.js.map
"""
        (self.repo_path / CODEBOARDING_DIR_NAME / ".codeboardingignore").write_text(codeboardingignore_content)

        # Create files matching gitignore patterns
        (self.repo_path / "build.log").write_text("Build log content")
        (self.repo_path / "cache.tmp").write_text("Temp cache")
        (self.repo_path / "generated").mkdir()
        (self.repo_path / "generated" / "code.py").write_text("# Generated")

        # Create files matching codeboardingignore patterns
        (self.repo_path / "vendor").mkdir()
        (self.repo_path / "vendor" / "library.py").write_text("# Vendor code")
        (self.repo_path / "app.backup").write_text("# Backup")

    def test_gitignore_patterns_are_applied(self):
        """Verify that .gitignore patterns are respected."""
        # Files matching gitignore patterns should be ignored
        self.assertTrue(self.ignore_manager.should_ignore(Path("build.log")))
        self.assertTrue(self.ignore_manager.should_ignore(Path("cache.tmp")))
        self.assertTrue(self.ignore_manager.should_ignore(Path("generated/code.py")))

    def test_codeboardingignore_patterns_are_applied(self):
        """Verify that .codeboardingignore patterns are respected."""
        # Files matching codeboardingignore patterns should be ignored
        self.assertTrue(self.ignore_manager.should_ignore(Path("vendor/library.py")))
        self.assertTrue(self.ignore_manager.should_ignore(Path("app.backup")))

    def test_default_ignored_directories_are_applied(self):
        """Verify that default ignored directories and file patterns are excluded."""
        # Default ignored directories
        self.assertTrue(self.ignore_manager.should_ignore(Path("node_modules/react/index.js")))
        self.assertTrue(self.ignore_manager.should_ignore(Path("dist/bundle.js")))
        self.assertTrue(self.ignore_manager.should_ignore(Path(CODEBOARDING_DIR_NAME) / "config.json"))

        # Default ignored file patterns (build artifacts, minified files)
        self.assertTrue(self.ignore_manager.should_ignore(Path("src/app.bundle.js")))
        self.assertTrue(self.ignore_manager.should_ignore(Path("src/app.bundle.js.map")))
        self.assertTrue(self.ignore_manager.should_ignore(Path("src/app.min.js")))
        self.assertTrue(self.ignore_manager.should_ignore(Path("src/styles.min.css")))
        self.assertTrue(self.ignore_manager.should_ignore(Path("dist/0.chunk.js")))
        self.assertTrue(self.ignore_manager.should_ignore(Path("dist/0.chunk.js.map")))

    def test_source_files_are_not_ignored(self):
        """Verify that actual source files are not ignored."""
        # Source code files in various locations
        self.assertFalse(self.ignore_manager.should_ignore(Path("src/main.py")))
        self.assertFalse(self.ignore_manager.should_ignore(Path("src/utils.py")))
        self.assertFalse(self.ignore_manager.should_ignore(Path("src/components/button.ts")))
        self.assertFalse(self.ignore_manager.should_ignore(Path("spec/main_spec.py")))

        # Normal directories and files
        self.assertFalse(self.ignore_manager.should_ignore(Path("src")))
        self.assertFalse(self.ignore_manager.should_ignore(Path("src/app.js")))
        self.assertFalse(self.ignore_manager.should_ignore(Path("src/styles.css")))

    def test_hidden_directories_are_ignored(self):
        """Verify that hidden directories (starting with .) are ignored."""
        self.assertTrue(self.ignore_manager.should_ignore(Path(".cache")))
        self.assertTrue(self.ignore_manager.should_ignore(Path(".vscode")))
        self.assertTrue(self.ignore_manager.should_ignore(Path(".idea")))

    def test_should_ignore_separates_mixed_files(self):
        """Verify that filtering separates source files from ignored files."""
        paths = [
            # Source files
            Path("src/main.py"),
            Path("src/components/button.ts"),
            Path("spec/main_spec.py"),
            # Files to be ignored
            Path("build.log"),
            Path("vendor/library.py"),
            Path("node_modules/react/index.js"),
            Path("dist/app.min.js"),
            Path("app.backup"),
            Path("src/app.bundle.js"),
        ]

        filtered = [path for path in paths if not self.ignore_manager.should_ignore(path)]

        # Only source files should be included (3 files)
        self.assertEqual(len(filtered), 3)
        self.assertIn(Path("src/main.py"), filtered)
        self.assertIn(Path("src/components/button.ts"), filtered)
        self.assertIn(Path("spec/main_spec.py"), filtered)

        # All ignored patterns should be excluded
        for ignored_path in [
            Path("build.log"),
            Path("vendor/library.py"),
            Path("node_modules/react/index.js"),
            Path("dist/app.min.js"),
            Path("app.backup"),
            Path("src/app.bundle.js"),
        ]:
            self.assertNotIn(ignored_path, filtered, f"{ignored_path} should be filtered out")

    def test_nested_ignored_directories_are_excluded(self):
        """Verify that files inside ignored directories are also excluded."""
        self.assertTrue(self.ignore_manager.should_ignore(Path("generated/code.py")))
        self.assertTrue(self.ignore_manager.should_ignore(Path("vendor/library.py")))
        self.assertTrue(self.ignore_manager.should_ignore(Path("node_modules/react/index.js")))


class TestUnreadableIgnoreFiles(unittest.TestCase):
    """An ignore file that exists but cannot be read must degrade to "no patterns",
    never crash. Reproduces CI running as root against an unreadable /root/.gitignore.
    """

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.repo_path = Path(self.temp_dir)

    def tearDown(self):
        for name in (".gitignore", Path(CODEBOARDING_DIR_NAME) / ".codeboardingignore"):
            p = self.repo_path / name
            if p.exists():
                os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_unreadable_gitignore_does_not_crash(self):
        gitignore = self.repo_path / ".gitignore"
        gitignore.write_text("*.log\n")
        os.chmod(gitignore, 0)

        manager = RepoIgnoreManager(self.repo_path)  # must not raise

        # The gitignore contributed nothing, but the .codeboardingignore default
        # template is still applied, so tests/ is still ignored.
        self.assertEqual("codeboardingignore", manager.categorize_file(self.repo_path / "tests" / "x.py"))


class TestCheckedIgnorePaths(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.repo_path = Path(self.temp_dir)
        (self.repo_path / "src").mkdir()
        (self.repo_path / "src" / "app.py").write_text("x = 1\n")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_repeat_calls_reuse_checked_result(self):
        manager = RepoIgnoreManager(self.repo_path)
        target = self.repo_path / "src" / "app.py"

        first = manager.should_ignore(target)
        self.assertFalse(first)
        self.assertEqual(first, manager.should_ignore(target))
        self.assertIn(str(target), manager._checked_paths)

    def test_reload_clears_checked_paths(self):
        manager = RepoIgnoreManager(self.repo_path)
        target = self.repo_path / "src" / "app.py"
        self.assertFalse(manager.should_ignore(target))

        (self.repo_path / ".gitignore").write_text("src/\n")
        manager.reload()

        self.assertTrue(manager.should_ignore(target))

    def test_relative_and_absolute_forms_agree(self):
        manager = RepoIgnoreManager(self.repo_path)
        (self.repo_path / ".gitignore").write_text("src/\n")
        manager.reload()

        self.assertTrue(manager.should_ignore(Path("src/app.py")))
        self.assertTrue(manager.should_ignore(self.repo_path / "src" / "app.py"))


class TestInitializeCodeboardingignore(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.repo_path = Path(self.temp_dir)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_creates_under_codeboarding_dir_and_is_loaded_by_manager(self):
        initialize_codeboardingignore(self.repo_path)

        ignore_file = self.repo_path / CODEBOARDING_DIR_NAME / CODEBOARDINGIGNORE_FILENAME
        self.assertTrue(ignore_file.is_file())
        self.assertFalse((self.repo_path / CODEBOARDINGIGNORE_FILENAME).exists())

        ignore_file.write_text("custom_excluded/\n", encoding="utf-8")
        manager = RepoIgnoreManager(self.repo_path)
        self.assertTrue(manager.should_ignore(Path("custom_excluded/app.py")))

    def test_does_not_overwrite_existing_file(self):
        ignore_dir = self.repo_path / CODEBOARDING_DIR_NAME
        ignore_dir.mkdir(parents=True)
        ignore_file = ignore_dir / CODEBOARDINGIGNORE_FILENAME
        ignore_file.write_text("keep_me/\n", encoding="utf-8")

        initialize_codeboardingignore(self.repo_path)

        self.assertEqual("keep_me/\n", ignore_file.read_text(encoding="utf-8"))

    def test_unreadable_codeboarding_dir_only_warns(self):
        with (
            patch.object(Path, "exists", side_effect=PermissionError("denied")),
            self.assertLogs("infra.repo_utils.ignore", level="WARNING"),
        ):
            initialize_codeboardingignore(self.repo_path)


if __name__ == "__main__":
    unittest.main()

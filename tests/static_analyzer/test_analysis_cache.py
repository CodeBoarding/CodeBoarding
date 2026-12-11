"""Tests for the StaticAnalysisCache class."""

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from infra.tool_registry import TOOL_REGISTRY, tool_fingerprint
from infra.utils import CODEBOARDING_DIR_NAME
from static_analyzer.analysis_cache import (
    STATIC_ANALYSIS_PKL,
    STATIC_ANALYSIS_SHA,
    STATIC_ANALYSIS_TAG,
    StaticAnalysisCache,
    static_keys,
)
from static_analyzer.analysis_result import StaticAnalysisResults
from static_analyzer.config import Language


def _realpaths(paths: list[str]) -> list[str]:
    return [str(Path(path).resolve()) for path in paths]


class TestStaticAnalysisCache(unittest.TestCase):
    """``load`` returns the unpickled cache with its tag SHA and the static keys it was built with.

    The warm start scopes itself by the file hashes the pkl records rather than by the SHA, so the
    loader hands back whatever's on disk along with its tag value.
    """

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.artifact_dir = Path(self.temp_dir) / CODEBOARDING_DIR_NAME
        self.repo_root = Path(self.temp_dir)
        self.cache = StaticAnalysisCache(self.artifact_dir, self.repo_root)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_load_returns_none_for_missing_artifact(self):
        self.assertIsNone(self.cache.load())

    def test_save_creates_artifact_directory_and_both_files(self):
        self.cache.save(StaticAnalysisResults(), source_sha="abc123")

        self.assertTrue((self.artifact_dir / STATIC_ANALYSIS_PKL).exists())
        self.assertTrue((self.artifact_dir / STATIC_ANALYSIS_SHA).exists())
        self.assertEqual(list(self.artifact_dir.glob("*.tmp")), [])

    def test_save_and_load_roundtrip(self):
        file1 = str(self.repo_root / "src/main.py")
        file2 = str(self.repo_root / "src/utils.py")
        results = StaticAnalysisResults(source_file_hashes={"src/main.py": "abc", "src/utils.py": "def"})
        results.add_source_files(Language.PYTHON, [file1, file2])

        self.cache.save(results, source_sha="sha-current")
        loaded = self.cache.load()

        assert loaded is not None
        cached_results, cached_sha, keys = loaded
        self.assertEqual(cached_sha, "sha-current")
        self.assertEqual(_realpaths(cached_results.get_source_files(Language.PYTHON)), _realpaths([file1, file2]))
        self.assertEqual(cached_results.source_file_hashes, {"src/main.py": "abc", "src/utils.py": "def"})
        self.assertEqual(keys, static_keys({"python"}))

    def test_load_returns_none_for_corrupted_artifact(self):
        self.cache.save(StaticAnalysisResults(), source_sha="sha-current")
        (self.artifact_dir / STATIC_ANALYSIS_PKL).write_bytes(b"not a valid pickle")

        self.assertIsNone(self.cache.load())

    def test_save_overwrites_existing_artifact(self):
        results1 = StaticAnalysisResults()
        results1.add_source_files(Language.PYTHON, [str(self.repo_root / "old.py")])
        self.cache.save(results1, source_sha="sha-old")
        results2 = StaticAnalysisResults()
        results2.add_source_files(Language.PYTHON, [str(self.repo_root / "new.py")])
        self.cache.save(results2, source_sha="sha-new")

        loaded = self.cache.load()

        assert loaded is not None
        self.assertEqual(
            _realpaths(loaded[0].get_source_files(Language.PYTHON)), _realpaths([str(self.repo_root / "new.py")])
        )
        self.assertEqual(loaded[1], "sha-new")

    def test_save_rejects_empty_source_sha(self):
        with self.assertRaisesRegex(ValueError, "source_sha"):
            self.cache.save(StaticAnalysisResults(), source_sha="")

    def test_a_pkl_without_its_tag_or_with_another_version_is_a_miss(self):
        self.cache.save(StaticAnalysisResults(), source_sha="sha-current")
        self.cache.sha_path.write_text("v999\nsha-current\n")
        self.assertIsNone(self.cache.load())
        self.cache.sha_path.unlink()
        self.assertIsNone(self.cache.load())

    def test_the_tag_records_the_static_key_of_each_language_held(self):
        results = StaticAnalysisResults()
        results.add_source_files(Language.TYPESCRIPT, [str(self.repo_root / "a.ts")])
        self.cache.save(results, source_sha="sha-current")

        lines = self.cache.sha_path.read_text().splitlines()

        self.assertEqual(
            lines, [STATIC_ANALYSIS_TAG, f"typescript={static_keys({'typescript'})['typescript']}", "sha-current"]
        )


def _pin(key: str) -> str:
    return tool_fingerprint(next(dep for dep in TOOL_REGISTRY if dep.key == key))


class TestStaticKeys(unittest.TestCase):
    """A language's static key names the server that runs, read without the network."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp()).resolve()
        self.servers = self.temp_dir / "servers"

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _keys(self, entries: dict, manifest: dict | None = None) -> dict[str, str]:
        with (
            patch("static_analyzer.analysis_cache.get_config", return_value=entries),
            patch("static_analyzer.analysis_cache.get_servers_dir", return_value=self.servers),
            patch(
                "static_analyzer.analysis_cache.read_manifest",
                return_value=manifest or {"tools": {"go": "gopls@0", "java": "jdtls@0", "kotlin": "kotlin@3"}},
            ),
            # Why: deciding must not wait on GitHub; kotlin-lsp's install may, the key may not.
            patch("infra.tool_registry.installers._latest_kotlin_lsp_pin", side_effect=AssertionError("network")),
            patch("urllib.request.urlopen", side_effect=AssertionError("network")),
        ):
            return static_keys(set(entries) | {"kotlin"})

    def test_a_managed_server_by_its_pin_kotlin_lsp_by_its_installed_build_any_other_by_its_path(self):
        """Why the pin, not what is installed: the run installs the pin first, and a runner may have nothing yet."""
        keys = self._keys(
            {
                "go": {"command": [str(self.servers / "bin" / "gopls"), "serve"]},
                "java": {"command": ["/usr/bin/java"], "jdtls_root": str(self.servers / "bin" / "jdtls")},
                "python": {"command": ["/opt/tools/pyright-langserver", "--stdio"]},
            }
        )

        self.assertEqual(
            keys,
            {
                "go": f"{_pin('go')}+1",
                "java": f"{_pin('java')}+1",
                "python": f"external:{Path('/opt/tools/pyright-langserver').resolve()}+1",
                "kotlin": "kotlin@3+1",
            },
        )

    def test_kotlin_lsp_is_unknown_until_installed(self):
        keys = self._keys(
            {"go": {"command": [str(self.servers / "bin" / "gopls"), "serve"]}},
            {"version": "0.9.0", "tools": "fingerprint"},
        )

        self.assertEqual(keys, {"go": f"{_pin('go')}+1", "kotlin": "+1"})

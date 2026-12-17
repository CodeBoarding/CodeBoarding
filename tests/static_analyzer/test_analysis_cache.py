"""Tests for the StaticAnalysisCache class."""

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from infra.utils import CODEBOARDING_DIR_NAME
from static_analyzer.analysis_cache import (
    STATIC_ANALYSIS_PKL,
    STATIC_ANALYSIS_SHA,
    STATIC_ANALYSIS_TAG,
    FAILED,
    StaticAnalysisCache,
    built_keys,
    moved_languages,
    static_keys,
)
from static_analyzer.analysis_result import StaticAnalysisResults
from static_analyzer.cfg import CallGraph
from static_analyzer.config import Language
from static_analyzer.engine.adapters import ADAPTER_REGISTRY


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
        # v21 stored symbol ends one line past an LSP range that stops at column zero.
        self.cache.sha_path.write_text("v21\nsha-current\n")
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


def _installed(build: str | None):
    """kotlin-lsp's *build* as ``installed.json`` records it; none installed for ``None``."""
    return patch(
        "static_analyzer.analysis_cache.read_manifest", return_value={"tools": {"kotlin": build}} if build else {}
    )


class TestStaticKeys(unittest.TestCase):
    """A language's static key is its adapter's VERSION: a server bump that changes no call moves nothing."""

    def setUp(self):
        self.adapters = {cls().config_key: cls for cls in ADAPTER_REGISTRY.values()}
        self.kotlin = str(self.adapters["kotlin"].VERSION)

    def test_each_language_by_its_adapter_version(self):
        with patch.object(self.adapters["python"], "VERSION", 7):
            keys = static_keys({"python", "go"})

        self.assertEqual(keys, {"python": "7", "go": str(self.adapters["go"].VERSION)})

    def test_kotlin_adds_the_build_it_installed(self):
        """Why: a released Core installs main's nightly kotlin-lsp pin at run time, with no VERSION bump."""
        with _installed("262.1"):
            self.assertEqual(static_keys({"kotlin"}), {"kotlin": f"{self.kotlin}+262.1"})
        with _installed(None):
            self.assertEqual(static_keys({"kotlin"}), {"kotlin": self.kotlin})

    def test_no_network_is_read(self):
        """Why: an update decides before any server installs, on a runner that keeps none."""
        with (
            patch("infra.tool_registry.installers._latest_kotlin_lsp_pin", side_effect=AssertionError("network")),
            patch("urllib.request.urlopen", side_effect=AssertionError("network")),
            _installed(None),
        ):
            self.assertEqual(set(static_keys({"kotlin", "java"})), {"kotlin", "java"})


class TestMovedLanguages(unittest.TestCase):
    """The one comparison every reuse decision makes."""

    def setUp(self):
        adapters = {cls().config_key: cls for cls in ADAPTER_REGISTRY.values()}
        self.python, self.kotlin = str(adapters["python"].VERSION), str(adapters["kotlin"].VERSION)

    def test_a_language_a_run_left_out_or_never_recorded_moved(self):
        """Why: a server that failed in the stored run is tried again by every run until it is held."""
        # Why moved under today's key too: a reuse decision must send the run to the analyzer to retry it.
        self.assertEqual(moved_languages({"python": FAILED + self.python}, {"python"}), {"python"})
        self.assertEqual(moved_languages({"python": self.python}, {"python", "go"}), {"go"})
        self.assertEqual(moved_languages({"python": self.python}, {"python"}), set())

    def test_kotlin_compares_its_version_alone_before_a_build_is_installed(self):
        """Why: a runner that keeps no servers has installed nothing when the update decides."""
        recorded = {"kotlin": f"{self.kotlin}+262.1"}
        with _installed(None):
            self.assertEqual(moved_languages(recorded, recorded.keys()), set())
        with _installed("262.1"):
            self.assertEqual(moved_languages(recorded, recorded.keys()), set())
        with _installed("262.2"):
            self.assertEqual(moved_languages(recorded, recorded.keys()), {"kotlin"})

    def test_a_cache_read_as_it_was_records_its_tags_keys(self):
        """Why: a runner that installed no kotlin-lsp would record a key without the build the tag holds."""
        results = StaticAnalysisResults()
        results.add_cfg(Language.KOTLIN, CallGraph(language="kotlin"))
        results.read_as_is = {"kotlin": f"{self.kotlin}+262.1"}

        with _installed(None):
            self.assertEqual(built_keys(results), {"kotlin": f"{self.kotlin}+262.1"})

    def test_a_cache_records_a_language_its_run_left_out_as_failed(self):
        results = StaticAnalysisResults()
        results.add_cfg(Language.PYTHON, CallGraph(language="python"))
        results.failed_languages = frozenset({"go", "python"})

        keys = static_keys(["python", "go"])
        self.assertEqual(built_keys(results), {key: FAILED + value for key, value in keys.items()})

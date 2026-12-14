"""Warm-start scoping never asks git.

The changed-file set is every file whose content hash differs from the hashes the pkl
recorded. Without recorded hashes only the caller's set (the incremental fingerprint diff)
is known, and none at all rebuilds every language.
This is what lets a full run reuse the pkl in a non-git frozen copy or a shallow CI clone.
"""

import pickle
import unittest
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

from static_analyzer import EngineConfig, StaticAnalyzer
from static_analyzer.analysis_cache import FAILED
from static_analyzer.analysis_result import StaticAnalysisResults
from static_analyzer.cfg import CallGraph
from static_analyzer.engine.lsp_client import LSPClient
from static_analyzer.lsp_client.diagnostics import LSPDiagnostic
from static_analyzer.node import Node


def _analyzer_with_one_engine(project_path: Path) -> StaticAnalyzer:
    analyzer = object.__new__(StaticAnalyzer)
    analyzer.repository_path = project_path
    analyzer._server_slots = 0
    adapter = MagicMock()
    adapter.language = "Python"
    adapter.language_enum = MagicMock()
    adapter.rebuilds_for.return_value = False
    client = MagicMock()
    config = EngineConfig(adapter=adapter, project_path=project_path)
    analyzer._engine_configs = [config]
    analyzer._engine_clients = [(config, client)]
    analyzer.collected_diagnostics = {}
    analyzer.ignore_manager = MagicMock()
    analyzer._loc_for_adapter = MagicMock(return_value=0)
    analyzer._clients_started = True
    analyzer._cached_results = None
    return analyzer


def _bucket(*paths: Path) -> dict:
    """A cached language state with one node per file."""
    graph = CallGraph()
    for path in paths:
        graph.add_node(Node(path.stem, 12, str(path), 1, 1))
    return {
        "call_graph": graph,
        "class_hierarchies": {},
        "package_relations": {},
        "references": [],
        "source_files": list(paths),
    }


class TestAnalyzeScopesTheWarmStart(unittest.TestCase):
    """Which changed-file set ``analyze`` hands the warm start, and what it records for the next one."""

    def setUp(self) -> None:
        self.project = Path("/proj").resolve()
        self.live = {"a.py": "1", "b.py": "2", "new.py": "3"}

    def _analyze(
        self, analyzer: StaticAnalyzer, recorded: dict[str, str] | None, built_with: str = "now"
    ) -> tuple[MagicMock, StaticAnalysisResults]:
        cached = StaticAnalysisResults(source_file_hashes=recorded)
        cache = MagicMock()
        cache.load.return_value = (cached, "sha", {c.adapter.config_key: built_with for c in analyzer._engine_configs})
        updated = StaticAnalysisResults()
        with (
            patch("static_analyzer.StaticAnalysisCache", return_value=cache),
            patch("static_analyzer.analysis_cache.static_keys", side_effect=lambda keys: dict.fromkeys(keys, "now")),
            patch.object(analyzer, "_update_cached_results", return_value=updated) as update,
            patch.object(analyzer, "_validate_analysis_results"),
        ):
            results = analyzer.analyze(cache_dir=Path("/out"), source_file_hashes=self.live)
        return update, results

    def test_a_full_run_re_analyses_the_files_whose_hash_differs(self) -> None:
        analyzer = _analyzer_with_one_engine(self.project)
        update, results = self._analyze(analyzer, recorded={"a.py": "1", "b.py": "old", "gone.py": "4"})

        changed = update.call_args.args[1]
        self.assertEqual(changed, {self.project / name for name in ("b.py", "new.py", "gone.py")})
        self.assertEqual(results.source_file_hashes, self.live)

    def test_a_language_whose_static_key_moved_is_rebuilt(self) -> None:
        analyzer = _analyzer_with_one_engine(self.project)
        update, _ = self._analyze(analyzer, recorded=self.live, built_with="then")

        self.assertEqual(update.call_args.args[2], {analyzer._engine_configs[0].adapter.config_key})

    def test_a_language_marked_failed_under_todays_key_is_not_rebuilt_whole(self) -> None:
        analyzer = _analyzer_with_one_engine(self.project)
        update, _ = self._analyze(analyzer, recorded=self.live, built_with=FAILED + "now")

        self.assertEqual(update.call_args.args[2], set())

    def test_a_language_marked_failed_under_another_key_is_rebuilt(self) -> None:
        analyzer = _analyzer_with_one_engine(self.project)
        update, _ = self._analyze(analyzer, recorded=self.live, built_with=FAILED + "then")

        self.assertEqual(update.call_args.args[2], {analyzer._engine_configs[0].adapter.config_key})

    def test_a_warm_start_with_nothing_to_do_reads_the_cache_as_it_was(self) -> None:
        analyzer = _analyzer_with_one_engine(self.project)
        _, results = self._analyze(analyzer, recorded=self.live)

        self.assertEqual(results.read_as_is, {analyzer._engine_configs[0].adapter.config_key: "now"})

    def test_a_warm_start_with_a_changed_file_did_not_read_the_cache_as_it_was(self) -> None:
        analyzer = _analyzer_with_one_engine(self.project)
        _, results = self._analyze(analyzer, recorded={**self.live, "a.py": "old"})

        self.assertIsNone(results.read_as_is)

    def test_with_recorded_hashes_a_supplied_set_re_analyses_nothing_they_show_current(self) -> None:
        """Why: after a run that failed past saving the pkl, the incremental diff names files the pkl already
        holds as they are now; a partial run supplies none, and the pkl it saves must still match the tree."""
        analyzer = _analyzer_with_one_engine(self.project)
        update, results = self._analyze(analyzer, recorded={"a.py": "1", "b.py": "old", "new.py": "3"})

        self.assertEqual(update.call_args.args[1], {self.project / "b.py"})
        self.assertEqual(results.source_file_hashes, self.live)

    def test_a_pkl_without_recorded_hashes_rebuilds_every_language(self) -> None:
        analyzer = _analyzer_with_one_engine(self.project)
        update, results = self._analyze(analyzer, recorded=None)

        self.assertEqual(update.call_args.args[1:], (set(), {analyzer._engine_configs[0].adapter.config_key}))
        self.assertEqual(results.source_file_hashes, self.live)

    def test_a_pickle_saved_before_hashes_were_recorded_reads_none(self) -> None:
        old = StaticAnalysisResults()
        del old.__dict__["source_file_hashes"]
        self.assertIsNone(pickle.loads(pickle.dumps(old)).source_file_hashes)


class TestWarmStartChangedFiles(unittest.TestCase):
    def setUp(self) -> None:
        self.project = Path("/proj").resolve()
        self.cached = StaticAnalysisResults()

    @patch("static_analyzer.update_cfg_for_changed_files", return_value={})
    def test_files_outside_project_root_are_scoped_out(self, mock_update) -> None:
        inside = self.project / "keep.py"
        outside = Path("/other/repo/skip.py").resolve()
        changes = {inside, outside}
        analyzer = _analyzer_with_one_engine(self.project)
        with (
            patch.object(analyzer, "_extract_language_dict", return_value={}),
            patch.object(analyzer, "_absorb_into_results"),
            patch.object(analyzer, "_collect_diagnostics_for"),
            patch("static_analyzer.track_lsp_result"),
        ):
            analyzer._update_cached_results(self.cached, changes)
        self.assertEqual(mock_update.call_args.args[1], {inside})

    def test_engine_configs_of_one_language_thread_one_dict_and_absorb_once(self) -> None:
        """Why: a config that copies the cache hands back the nodes another config invalidated."""
        changes = {self.project / "sub" / "a.py"}
        analyzer = _analyzer_with_one_engine(self.project)
        ((config, client),) = analyzer._engine_clients
        analyzer._engine_clients.append(
            (EngineConfig(adapter=config.adapter, project_path=self.project / "sub"), client)
        )
        first, second = {"call_graph": "first"}, {"call_graph": "second"}
        with (
            patch("static_analyzer.update_cfg_for_changed_files", side_effect=[first, second]) as mock_update,
            patch.object(analyzer, "_extract_language_dict", return_value={"call_graph": "cached"}) as extract,
            patch.object(analyzer, "_absorb_into_results") as absorb,
            patch.object(analyzer, "_collect_diagnostics_for"),
            patch("static_analyzer.track_lsp_result"),
        ):
            analyzer._update_cached_results(self.cached, changes)
        extract.assert_called_once()
        self.assertIs(mock_update.call_args_list[1].args[0], first)
        absorb.assert_called_once()
        self.assertIs(absorb.call_args.args[2], second)

    def test_discovery_exclusions_scope_changes_before_invalidation(self) -> None:
        inner_root = self.project / "plugins"
        excluded = inner_root / "Inner"
        inner_changes = {excluded / name for name in ("modified.cs", "added.cs", "deleted.cs")}
        outer_changes = {self.project / "Outer.cs", self.project / "plugins-extra" / "Other.cs"}
        changes = inner_changes | outer_changes
        analyzer = _analyzer_with_one_engine(self.project)
        ((outer, client),) = analyzer._engine_clients
        outer.excluded_roots = [excluded]
        outer.source_files = [self.project / "Unchanged.cs"]
        inner = EngineConfig(outer.adapter, inner_root, source_files=[excluded / "modified.cs"])
        analyzer._engine_clients.append((inner, client))
        cached = {"source_files": outer.source_files + inner.source_files}
        with (
            patch("static_analyzer.update_cfg_for_changed_files", side_effect=[cached, cached]) as update,
            patch.object(analyzer, "_extract_language_dict", return_value=cached),
            patch.object(analyzer, "_absorb_into_results"),
            patch.object(analyzer, "_collect_diagnostics_for"),
            patch("static_analyzer.track_lsp_result"),
        ):
            analyzer._update_cached_results(self.cached, changes)
        self.assertEqual(update.call_args_list[0].args[1], outer_changes)
        # Added/deleted paths are absent from source_files but still belong to the inner engine.
        self.assertEqual(update.call_args_list[1].args[1], inner_changes)

    def test_a_moved_static_key_rebuilds_its_language_alone(self) -> None:
        analyzer = _analyzer_with_one_engine(self.project)
        ((_, client),) = analyzer._engine_clients
        go_adapter = MagicMock(language="Go", config_key="go")
        go_adapter.rebuilds_for.return_value = False
        go = EngineConfig(adapter=go_adapter, project_path=self.project)
        analyzer._engine_clients.append((go, client))
        with (
            patch.object(analyzer, "_extract_language_dict", return_value={}),
            patch.object(analyzer, "_analyse_config", return_value=[]) as rebuild,
            patch.object(analyzer, "_absorb_into_results"),
        ):
            analyzer._update_cached_results(self.cached, set(), moved={"go"})
        rebuild.assert_called_once_with(go, client)

    def _java_in_two_projects(self, cached: dict, broken: str) -> tuple[StaticAnalyzer, MagicMock, MagicMock]:
        """Java analysed as two projects, ``first`` and ``second``; the server of *broken* fails."""
        analyzer = _analyzer_with_one_engine(self.project)
        ((_, client),) = analyzer._engine_clients
        adapter = MagicMock(language="Java", config_key="java", results_language="java")
        adapter.rebuilds_for.return_value = False
        configs = [
            EngineConfig(adapter, self.project / name, source_files=[self.project / name / "A.java"])
            for name in ("first", "second")
        ]
        analyzer._engine_clients = [(config, client) for config in configs]
        fresh = MagicMock(name="fresh first")

        def analyse(config: EngineConfig, _client: object) -> list:
            if config.project_path.name == broken:
                raise RuntimeError(f"{broken}: jdtls failed")
            return [(adapter, fresh)]

        for patcher in (
            patch.object(analyzer, "_extract_language_dict", return_value=cached),
            patch.object(analyzer, "_collect_diagnostics_for"),
            patch("static_analyzer.track_lsp_result"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        rebuild = patch.object(analyzer, "_analyse_config", side_effect=analyse)
        self.addCleanup(rebuild.stop)
        return analyzer, rebuild.start(), fresh

    def test_a_rebuild_that_fails_over_a_project_the_cache_held_stops_the_run(self) -> None:
        """Why: its cached part predates the change, so going on would show a diff that is not there."""
        analyzer, _, _ = self._java_in_two_projects(_bucket(self.project / "first" / "A.java"), broken="first")
        with patch.object(analyzer, "_absorb_into_results"), self.assertRaisesRegex(RuntimeError, "jdtls failed"):
            analyzer._update_cached_results(self.cached, set(), moved={"java"})

    def test_a_rebuild_keeps_the_fresh_projects_when_one_the_cache_lacked_fails_again(self) -> None:
        """Why: as in a full run, a project whose server never works does not fail every update or cost its
        siblings their fresh results."""
        analyzer, _, fresh = self._java_in_two_projects(_bucket(self.project / "first" / "A.java"), broken="second")
        with patch.object(analyzer, "_absorb_and_link") as absorb:
            results = analyzer._update_cached_results(self.cached, set(), moved={"java"})
        self.assertEqual([data for _, data in absorb.call_args.args[1]], [fresh])
        self.assertEqual((results.failed_languages, results.rebuilt_languages), ({"java"}, {"java"}))

    @patch("static_analyzer.update_cfg_for_changed_files", side_effect=lambda cached, *_: cached)
    def test_a_project_the_cache_lacked_is_retried_alone(self, update) -> None:
        """Why: rebuilding its whole language would re-analyse every healthy project on every run until it works."""
        cached = _bucket(self.project / "first" / "A.java")
        analyzer, rebuild, _ = self._java_in_two_projects(cached, broken="second")
        with patch.object(analyzer, "_absorb_and_link") as absorb:
            results = analyzer._update_cached_results(self.cached, {self.project / "first" / "A.java"})
        self.assertEqual([call.args[0].project_path.name for call in rebuild.call_args_list], ["second"])
        update.assert_called_once()
        self.assertEqual([data for _, data in absorb.call_args.args[1]], [cached])
        self.assertEqual((results.failed_languages, results.rebuilt_languages), ({"java"}, frozenset()))

    @patch("static_analyzer.update_cfg_for_changed_files")
    def test_a_language_with_no_changes_keeps_its_cache_without_a_server(self, mock_update) -> None:
        analyzer = _analyzer_with_one_engine(self.project)
        analyzer._server_slots = 1
        ((config, _),) = analyzer._engine_clients
        config.source_files = [self.project / "a.py"]
        analyzer._engine_configs = [config]
        cached = {"source_files": [self.project / "a.py"], "diagnostics": {"/proj/a.py": ["warning"]}}
        with (
            patch.object(analyzer, "_spawn_engine_client") as spawn,
            patch.object(analyzer, "_extract_language_dict", return_value=cached),
            patch.object(analyzer, "_absorb_into_results") as absorb,
        ):
            analyzer._update_cached_results(self.cached, set())
        spawn.assert_not_called()
        mock_update.assert_not_called()
        self.assertIs(absorb.call_args.args[2], cached)
        self.assertEqual(analyzer.collected_diagnostics[config.adapter.results_language], {"/proj/a.py": ["warning"]})

    def test_a_config_without_changes_keeps_the_diagnostics_a_sibling_config_merged(self) -> None:
        """Why: the carried snapshot predates the sibling's wait for late diagnostics."""
        changes = {self.project / "a.py"}
        analyzer = _analyzer_with_one_engine(self.project)
        ((config, client),) = analyzer._engine_clients
        sibling = EngineConfig(adapter=config.adapter, project_path=self.project / "nested")
        analyzer._engine_clients.append((sibling, client))
        language = config.adapter.results_language
        early, late = LSPDiagnostic(message="early"), LSPDiagnostic(message="late")
        snapshot = {"source_files": [], "diagnostics": {"/proj/a.py": [early]}}

        def merge(_adapter, _client, _analysis) -> None:
            analyzer.collected_diagnostics.setdefault(language, {})["/proj/a.py"] = [early, late]

        with (
            patch("static_analyzer.update_cfg_for_changed_files", return_value=snapshot),
            patch.object(analyzer, "_extract_language_dict", return_value=snapshot),
            patch.object(analyzer, "_absorb_into_results"),
            patch.object(analyzer, "_collect_diagnostics_for", side_effect=merge),
            patch("static_analyzer.track_lsp_result"),
        ):
            analyzer._update_cached_results(self.cached, changes)
        self.assertEqual(analyzer.collected_diagnostics[language], {"/proj/a.py": [early, late]})

    @patch("static_analyzer.update_cfg_for_changed_files")
    def test_a_config_the_pkl_holds_nothing_of_is_rebuilt_even_without_changes(self, mock_update) -> None:
        """Why: its server failed last run, so no change to its files would ever bring it back."""
        analyzer = _analyzer_with_one_engine(self.project)
        ((config, client),) = analyzer._engine_clients
        config.source_files = [self.project / "a.py"]
        with (
            patch.object(analyzer, "_extract_language_dict", return_value={"source_files": []}),
            patch.object(analyzer, "_run_full_analysis", return_value={}) as mock_full,
            patch.object(analyzer, "_absorb_into_results"),
            patch.object(analyzer, "_collect_diagnostics_for"),
            patch("static_analyzer.track_lsp_result"),
        ):
            analyzer._update_cached_results(self.cached, set())
        mock_full.assert_called_once_with(config, client)
        mock_update.assert_not_called()

    @patch("static_analyzer.update_cfg_for_changed_files", return_value={})
    def test_a_change_that_alters_how_imports_resolve_rebuilds_on_a_fresh_server(self, mock_update) -> None:
        changes = {self.project / "pnpm-workspace.yaml"}
        analyzer = _analyzer_with_one_engine(self.project)
        [(config, stale)] = analyzer._engine_clients
        adapter, stale_client = cast(MagicMock, config.adapter), cast(MagicMock, stale)
        adapter.rebuilds_for.return_value = True
        stale_client.shutdown.side_effect = lambda: setattr(stale_client, "alive", False)
        fresh = MagicMock()
        with (
            patch.object(analyzer, "_spawn_engine_client", return_value=fresh),
            patch.object(analyzer, "_run_full_analysis", return_value={}) as mock_full,
            patch.object(analyzer, "_absorb_into_results"),
            patch.object(analyzer, "_collect_diagnostics_for"),
            patch("static_analyzer.track_lsp_result"),
        ):
            analyzer._update_cached_results(self.cached, changes)

        stale_client.shutdown.assert_called()
        mock_full.assert_called_once_with(config, fresh)
        mock_update.assert_not_called()
        self.assertEqual(analyzer._engine_clients, [(config, fresh)])


class TestWarmStartOverSeveralConfigsOfOneLanguage(unittest.TestCase):
    """Configs of one language share a cached bucket, so what one config does decides what the others may carry."""

    def setUp(self) -> None:
        self.project = Path("/proj").resolve()
        self.first, self.second = self.project / "first" / "A.java", self.project / "second" / "B.java"
        self.analyzer = _analyzer_with_one_engine(self.project / "first")
        ((config, client),) = self.analyzer._engine_clients
        config.source_files = [self.first]
        sibling = EngineConfig(config.adapter, self.project / "second", source_files=[self.second])
        self.analyzer._engine_clients.append((sibling, client))

    def _absorbed(self, cached: dict, changed_files: set[Path], moved: set[str] = set()) -> list[tuple]:
        """Every (adapter, analysis) the warm start hands the final merge."""
        with (
            patch.object(self.analyzer, "_extract_language_dict", return_value=cached),
            patch.object(self.analyzer, "_absorb_and_link") as absorb,
            patch.object(self.analyzer, "_collect_diagnostics_for"),
            patch("static_analyzer.track_lsp_result"),
        ):
            self.analyzer._update_cached_results(StaticAnalysisResults(), changed_files, moved)
        return absorb.call_args.args[1]

    @patch("static_analyzer.update_cfg_for_changed_files")
    def test_a_config_that_rebuilds_rebuilds_its_language_without_the_cached_bucket(self, update) -> None:
        """Why: carried beside the rebuild, the bucket's old nodes of the rebuilt config would come back."""
        renamed = self.project / "first" / "Old.java"
        fresh = {"source_files": [self.first]}
        with patch.object(self.analyzer, "_run_full_analysis", return_value=fresh) as full:
            key = self.analyzer._engine_configs[0].adapter.config_key
            absorbed = self._absorbed(_bucket(renamed, self.second), {renamed, self.first}, moved={key})
        update.assert_not_called()
        self.assertEqual(full.call_count, 2)
        self.assertEqual([analysis for _adapter, analysis in absorbed], [fresh, fresh])

    def test_the_files_of_a_config_that_is_gone_leave_the_bucket(self) -> None:
        """Why: a full pass analyses no project whose config is gone, so its deleted files must not survive."""
        gone = self.project / "gone" / "C.java"
        ((_adapter, bucket),) = self._absorbed(_bucket(self.first, self.second, gone), {gone})
        self.assertEqual(bucket["source_files"], [self.first, self.second])
        self.assertNotIn("C", bucket["call_graph"].nodes)

    @patch("static_analyzer.update_cfg_for_changed_files", side_effect=lambda cached, *_args: cached)
    def test_a_config_the_cache_held_whose_server_cannot_start_stops_the_run(self, update) -> None:
        """Why: kept, its stale part would pass for current; dropped, its files would read as deleted and the
        update would prune their components."""
        ((first, client), (second, _)) = self.analyzer._engine_clients
        self.analyzer._server_slots = 1
        self.analyzer._engine_configs = [first, second]

        def spawn(config: EngineConfig) -> LSPClient:
            if config is first:
                raise RuntimeError("no jdtls")
            return client

        with (
            patch.object(self.analyzer, "_spawn_engine_client", side_effect=spawn),
            self.assertRaisesRegex(RuntimeError, "no jdtls"),
        ):
            self._absorbed(_bucket(self.first, self.second), {self.first, self.second})
        update.assert_not_called()

    def _resident_without_second(self, cached: dict) -> StaticAnalysisResults:
        """A resident analyzer whose server for ``second`` failed to start, so only ``first`` has a live client."""
        ((first, client), (second, _)) = self.analyzer._engine_clients
        self.analyzer._engine_configs = [first, second]
        self.analyzer._engine_clients = [(first, client)]
        with (
            patch.object(self.analyzer, "_extract_language_dict", return_value=cached),
            patch.object(self.analyzer, "_absorb_and_link"),
            patch.object(self.analyzer, "_collect_diagnostics_for"),
            patch("static_analyzer.track_lsp_result"),
            patch("static_analyzer.update_cfg_for_changed_files", side_effect=lambda cached, *_args: cached),
        ):
            return self.analyzer._update_cached_results(StaticAnalysisResults(), {self.first})

    def test_a_resident_server_that_did_not_start_for_a_project_the_cache_held_stops_the_run(self) -> None:
        """Why: without a live client the project looked removed, and the sweep dropped its cached files."""
        with self.assertRaisesRegex(RuntimeError, "did not start"):
            self._resident_without_second(_bucket(self.first, self.second))

    def test_a_resident_server_that_did_not_start_for_a_project_the_cache_lacked_leaves_it_out(self) -> None:
        results = self._resident_without_second(_bucket(self.first))
        self.assertEqual(results.failed_languages, {self.analyzer._engine_configs[1].adapter.config_key})

    def test_a_cold_run_leaves_out_a_project_whose_resident_server_did_not_start(self) -> None:
        """Why: ``first`` supplies the language, so without this the cache records a healthy key and never retries."""
        ((first, client), (second, _)) = self.analyzer._engine_clients
        self.analyzer._engine_configs = [first, second]
        self.analyzer._engine_clients = [(first, client)]
        with (
            patch.object(self.analyzer, "_analyse_config", return_value=[]) as analyse,
            patch.object(self.analyzer, "_absorb_and_link"),
        ):
            results = self.analyzer._run_full_lsp_pass()
        analyse.assert_called_once_with(first, client)
        self.assertEqual(results.failed_languages, {second.adapter.config_key})


if __name__ == "__main__":
    unittest.main()

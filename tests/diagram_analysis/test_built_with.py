"""What ``metadata.built_with`` claims about the tree on disk: only a finished run of this build claims its own stages.

Why: ``update_analysis`` returns or extends an analysis whose record matches this build, so a record that runs ahead
of the tree (a partial run over an older one, a run killed after a progress save) hides a regroup it needs.
"""

import json
from contextlib import AbstractContextManager
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch


from codeboarding_workflows.analysis import run_partial
from diagram_analysis.diagram_generator import DiagramGenerator
from diagram_analysis.io_utils import load_analysis_metadata, load_full_analysis
from diagram_analysis.run_context import RunContext, RunPaths
from static_analyzer.analysis_cache import StaticAnalysisCache
from static_analyzer.analysis_result import StaticAnalysisResults
from static_analyzer.cfg import CallGraph
from static_analyzer.config import Language
from tests.diagram_analysis.test_depth_change import TreeOnDisk
from tests.diagram_analysis.test_full_rerun_names import NamingAgent

OLDER = {
    "static_tag": "v20",
    "static_keys": {"python": "older+1"},
    "grouping_version": 0,
    "llm_version": 0,
    "model": "older/model",
    "output_version": 0,
}


@patch("diagram_analysis.diagram_generator.ProjectScanner.scan", return_value=[])
class TestBuiltWith(TreeOnDisk):
    def _record(self, built_with: dict | None) -> None:
        path = self.output / "analysis.json"
        document = json.loads(path.read_text())
        document["metadata"]["built_with"] = built_with
        path.write_text(json.dumps(document))

    def _progress_records(self) -> tuple[list[tuple[dict | None, int]], AbstractContextManager]:
        """Every progress save's ``(built_with, depth_cap)`` as written, and the patch that collects them."""
        records: list[tuple[dict | None, int]] = []
        original = DiagramGenerator._save_progress

        def save(generator, *args):
            original(generator, *args)
            metadata = load_analysis_metadata(self.output) or {}
            records.append((metadata.get("built_with"), metadata["depth_cap"]))

        return records, patch.object(DiagramGenerator, "_save_progress", save)

    def test_a_partial_run_keeps_the_record_of_the_rest_of_the_tree(self, _scan):
        for recorded in (OLDER, None):
            with self.subTest(recorded=recorded):
                generator, _ = self._generator(1, "first")
                generator.generate_analysis()
                self._record(recorded)
                pkl = (self.output / "static_analysis.pkl").stat().st_mtime_ns
                partial, _ = self._generator(1, "partial")

                with patch("codeboarding_workflows.analysis.build_generator", return_value=partial):
                    run_partial(
                        RunPaths(repo_path=self.repo, output_dir=self.output, project_name="repo"),
                        RunContext(run_id="partial", log_path="repo/partial"),
                        component_id="1",
                    )

                loaded = load_full_analysis(self.output)
                assert loaded is not None
                self.assertIn("1", loaded[1])
                metadata = load_analysis_metadata(self.output) or {}
                self.assertEqual(metadata.get("built_with"), recorded)
                # The final save raises the cap to the level the partial run grafted below it.
                self.assertEqual(metadata["depth_cap"], 2)
                # Why not saved over other keys: the next update would take it for a failed run's rebuild and regroup.
                self.assertEqual((self.output / "static_analysis.pkl").stat().st_mtime_ns, pkl)

    def test_a_progress_save_of_an_update_keeps_the_record_and_depth_on_disk(self, _scan):
        generator, _ = self._generator(1, "first")
        generator.generate_analysis()
        baseline = (load_analysis_metadata(self.output) or {})["built_with"]
        root, subs = load_full_analysis(self.output) or (None, {})
        deeper, _ = self._generator(2, "second", incremental=True)
        records, collecting = self._progress_records()

        with collecting:
            deeper.generate_analysis_incremental(root, subs)

        self.assertEqual(len(records), 3)
        self.assertEqual(set(map(json.dumps, records)), {json.dumps((baseline, 1))})
        self.assertEqual((load_analysis_metadata(self.output) or {})["depth_cap"], 2)

    def test_a_progress_save_of_a_full_run_records_nothing(self, _scan):
        generator, _ = self._generator(2, "first")
        records, collecting = self._progress_records()

        with collecting:
            generator.generate_analysis()

        self.assertEqual([built_with for built_with, _depth in records], [None] * 3)
        self.assertIsNotNone((load_analysis_metadata(self.output) or {})["built_with"])

    def _update_after_a_rebuild(
        self, base_calls: bool, fails: bool = False
    ) -> tuple[DiagramGenerator, NamingAgent, dict]:
        """An update whose static analysis rebuilt Python over a cache that held its calls, or none of them; *fails*:
        the model fails, as a quota error would."""
        generator, _ = self._generator(1, "first")
        generator.generate_analysis()
        stored = (load_analysis_metadata(self.output) or {})["built_with"]
        self._record({**stored, "static_keys": {"python": "older+1"}})
        root, subs = load_full_analysis(self.output) or (None, {})
        update, agent = self._generator(1, "second", incremental=True)
        live = cast(MagicMock, update._static_analyzer).analyze.return_value
        if not base_calls:
            graph = CallGraph(language="python")
            for node in live.get_cfg(Language.PYTHON).nodes.values():
                graph.add_node(node)
            live.incremental_base_results = StaticAnalysisResults()
            live.incremental_base_results.add_cfg(Language.PYTHON, graph)
        live.rebuilt_languages = frozenset({Language.PYTHON})
        if fails:
            agent.analyze = MagicMock(side_effect=RuntimeError("quota"))  # type: ignore[method-assign]
        update.generate_analysis_incremental(root, subs)
        return update, agent, stored

    def test_a_rebuild_saves_the_static_cache_only_with_the_finished_analysis(self, _scan):
        """Why: a retry that found the rebuilt graph as its base would see no call that changed."""
        saves: list[StaticAnalysisResults] = []
        original = StaticAnalysisCache.save

        def save(cache: StaticAnalysisCache, result: StaticAnalysisResults, source_sha: str) -> None:
            saves.append(result)
            original(cache, result, source_sha)

        with patch.object(StaticAnalysisCache, "save", save):
            with self.assertRaises(RuntimeError):
                self._update_after_a_rebuild(base_calls=False, fails=True)
            self.assertEqual([bool(result.rebuilt_languages) for result in saves], [False])  # the first run's alone
            saves.clear()
            self._update_after_a_rebuild(base_calls=False)
        self.assertEqual([bool(result.rebuilt_languages) for result in saves], [False, True])

    def test_an_update_over_a_cache_read_as_it_was_rewrites_nothing_and_records_its_tag(self, _scan):
        """Why: an analyzer that finds nothing to do (the IDE's, on most runs) need not re-pickle the cache, and a
        runner that installed no kotlin-lsp knows no build, so only the tag says what built the cache."""
        generator, _ = self._generator(1, "first")
        generator.generate_analysis()
        root, subs = load_full_analysis(self.output) or (None, {})
        update, _agent = self._generator(1, "second", incremental=True)
        cast(MagicMock, update._static_analyzer).analyze.return_value.read_as_is = {"python": "as-tagged"}
        with patch.object(StaticAnalysisCache, "save") as save:
            update.generate_analysis_incremental(root, subs)
        save.assert_not_called()
        self.assertEqual(
            (load_analysis_metadata(self.output) or {})["built_with"]["static_keys"], {"python": "as-tagged"}
        )

    def test_a_rebuilt_language_that_finds_the_same_calls_asks_nothing(self, _scan):
        """Why: a server or adapter upgrade that changes no call leaves every description standing."""
        update, agent, stored = self._update_after_a_rebuild(base_calls=True)

        self.assertEqual((update.members_with_moved_calls, agent.calls), (set(), []))
        self.assertEqual((load_analysis_metadata(self.output) or {})["built_with"], stored)

    def test_a_rebuilt_language_that_finds_other_calls_asks_about_their_callers(self, _scan):
        update, agent, _ = self._update_after_a_rebuild(base_calls=False)

        live = cast(MagicMock, update._static_analyzer).analyze.return_value.get_cfg(Language.PYTHON)
        self.assertEqual(update.members_with_moved_calls, {edge.get_source() for edge in live.edges})
        self.assertNotEqual(agent.calls, [])

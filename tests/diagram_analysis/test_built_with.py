"""What ``metadata.built_with`` claims about the tree on disk: only a finished run of this build claims its own stages.

Why: ``update_analysis`` returns or extends an analysis whose record matches this build, so a record that runs ahead
of the tree (a partial run over an older one, a run killed after a progress save) hides a regroup it needs.
"""

import json
from contextlib import AbstractContextManager
from pathlib import Path
from unittest.mock import patch

import pytest

from codeboarding_workflows.analysis import run_partial
from diagram_analysis.diagram_generator import DiagramGenerator
from diagram_analysis.io_utils import load_analysis_metadata, load_full_analysis
from diagram_analysis.run_context import RunContext, RunPaths
from static_analyzer.clustering.exceptions import IncrementalCacheMissingError
from tests.diagram_analysis.test_depth_change import TreeOnDisk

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

    def test_an_update_whose_static_key_moved_ends_after_the_static_analysis(self, _scan):
        """Why: the graph moved under unchanged files; the pkl it saved lets the regroup skip that work."""
        generator, _ = self._generator(1, "first")
        generator.generate_analysis()
        stored = (load_analysis_metadata(self.output) or {})["built_with"]
        self._record({**stored, "static_keys": {"python": "older+1", "go": "absent now+1"}})
        root, subs = load_full_analysis(self.output) or (None, {})
        update, agent = self._generator(1, "second", incremental=True)

        with pytest.raises(IncrementalCacheMissingError, match=r"\['python'\]"):
            update.generate_analysis_incremental(root, subs)
        self.assertEqual(agent.calls, [])
        self.assertTrue((self.output / "static_analysis.pkl").exists())

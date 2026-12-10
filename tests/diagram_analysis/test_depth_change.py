"""An incremental run at another depth than the analysis was built to replays the stored tree to it.

Why: the GitHub Action's depth input can change between runs; a deeper analysis must not describe again the
components it already holds, and a shallower one must not keep the levels below its new depth.
"""

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from codeboarding_workflows.fingerprint_diff import detect_changes_from_fingerprint
from diagram_analysis.diagram_generator import DiagramGenerator
from diagram_analysis.io_utils import load_analysis_metadata, load_full_analysis
from static_analyzer.analysis_result import StaticAnalysisResults
from static_analyzer.cfg import CallGraph
from static_analyzer.config import Language, NodeType
from static_analyzer.node import Node
from tests.diagram_analysis.test_full_rerun_names import NamingAgent

# Three packages of two sub-packages each: depth 1 holds the packages, depth 2 their sub-packages.
LAYOUT = {"billing": {"core": 4, "api": 3}, "orders": {"core": 3, "db": 3}, "shipping": {"core": 3, "rates": 3}}


class TreeOnDisk(unittest.TestCase):
    """A repository of ``LAYOUT`` with its analysis in ``.codeboarding``, built by generators named per run."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name) / "repo"
        self.output = self.repo / ".codeboarding"

    def tearDown(self):
        self.temp.cleanup()

    def _static_analysis(self) -> StaticAnalysisResults:
        graph = CallGraph(language="python")
        files: list[str] = []
        for package, subpackages in LAYOUT.items():
            for subpackage, count in subpackages.items():
                for index in range(count):
                    path = self.repo / "src" / package / subpackage / f"{subpackage}_{index}.py"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(f"def run_{index}():\n    return 1\n\n\ndef stop_{index}():\n    return 0\n")
                    files.append(str(path))
                    module = f"src.{package}.{subpackage}.{subpackage}_{index}"
                    graph.add_node(Node(f"{module}.run_{index}", NodeType.FUNCTION, str(path), 1, 2))
                    graph.add_node(Node(f"{module}.stop_{index}", NodeType.FUNCTION, str(path), 5, 6))
        results = StaticAnalysisResults()
        results.add_cfg(Language.PYTHON, graph)
        results.add_references(Language.PYTHON, list(graph.nodes.values()))
        results.add_source_files(Language.PYTHON, files)
        return results

    def _generator(self, depth_cap: int, run: str, incremental: bool = False) -> tuple[DiagramGenerator, NamingAgent]:
        results = self._static_analysis()
        if incremental:
            results.incremental_base_results = copy.deepcopy(results)
        analyzer = MagicMock(collected_diagnostics={})
        analyzer.analyze.return_value = results
        generator = DiagramGenerator(
            repo_location=self.repo,
            temp_folder=Path(self.temp.name),
            repo_name="repo",
            output_dir=self.output,
            depth_cap=depth_cap,
            run_id=run,
            log_path=f"repo/{run}",
            static_analyzer=analyzer,
            changes=detect_changes_from_fingerprint(self.repo, self.output) if incremental else None,
        )
        agent = NamingAgent(run)
        generator.scope_analysis_agent = agent
        generator._agent_llm = MagicMock()
        return generator, agent

    def _tree(self) -> tuple[dict[str, str], dict[str, list[str]]]:
        loaded = load_full_analysis(self.output)
        assert loaded is not None
        root, subs = loaded
        return {c.component_id: c.name for c in root.components}, {
            scope_id: sorted(c.component_id for c in sub.components) for scope_id, sub in subs.items()
        }

    def _replay(self, depth_cap: int, keep_below: int) -> NamingAgent:
        """``update_analysis`` at *depth_cap*: the stored tree, minus the sub-analyses at depth *keep_below* or deeper."""
        loaded = load_full_analysis(self.output)
        assert loaded is not None
        root, subs = loaded
        generator, agent = self._generator(depth_cap, "second", incremental=True)
        generator.generate_analysis_incremental(
            root, {scope_id: sub for scope_id, sub in subs.items() if scope_id.count(".") + 1 < keep_below}
        )
        return agent


class TestAnotherDepth(TreeOnDisk):
    @patch("diagram_analysis.diagram_generator.ProjectScanner.scan", return_value=[])
    def test_deeper_describes_only_the_new_bottom_components(self, _scan):
        generator, _ = self._generator(1, "first")
        generator.generate_analysis()
        top, subs = self._tree()
        self.assertEqual((len(top), subs), (3, {}))

        agent = self._replay(depth_cap=2, keep_below=2)

        after_top, after_subs = self._tree()
        self.assertEqual(after_top, top)
        self.assertEqual(set(after_subs), set(top))
        self.assertTrue(all(len(children) > 1 for children in after_subs.values()))
        self.assertEqual({scope for scope, _editable, _locked in agent.calls}, set(top))
        self.assertEqual(load_analysis_metadata(self.output)["depth_cap"], 2)

    @patch("diagram_analysis.diagram_generator.ProjectScanner.scan", return_value=[])
    def test_shallower_drops_the_levels_below_and_asks_the_model_nothing(self, _scan):
        generator, _ = self._generator(2, "first")
        generator.generate_analysis()
        top, subs = self._tree()
        self.assertEqual(set(subs), set(top))

        agent = self._replay(depth_cap=1, keep_below=1)

        self.assertEqual(self._tree(), (top, {}))
        self.assertEqual(agent.calls, [])
        self.assertEqual(load_analysis_metadata(self.output)["depth_cap"], 1)

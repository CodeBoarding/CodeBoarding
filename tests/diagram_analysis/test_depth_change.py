"""An incremental run at another depth than the analysis was built to replays the stored tree to it.

Why: the GitHub Action's depth input can change between runs; a deeper analysis must not describe again the
components it already holds, and a shallower one must not keep the levels below its new depth. Either way its arrows
join the new bottom level as a fresh run's would.
"""

import copy
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from agents.agent_responses import Component, Relation, RelationEdge, SourceCodeReference
from agents.scope_analysis_agent import ScopeAnalysisResult, ScopeComponentSemantics, ScopeRelationSemantics
from agents.scope_ids import ROOT_SCOPE_ID
from codeboarding_workflows.analysis import update_analysis
from codeboarding_workflows.fingerprint_diff import detect_changes_from_fingerprint
from diagram_analysis.analysis_json import OUTPUT_VERSION
from diagram_analysis.diagram_generator import DiagramGenerator, carrier_of, lift_relations
from diagram_analysis.io_utils import load_analysis_metadata, load_full_analysis
from diagram_analysis.run_context import RunContext, RunPaths
from diagram_analysis.run_mode import Reuse
from static_analyzer.analysis_result import StaticAnalysisResults
from static_analyzer.cfg import CallGraph
from static_analyzer.config import Language, NodeType
from static_analyzer.node import Node

# Three packages of two sub-packages each: depth 1 holds the packages, depth 2 their sub-packages.
LAYOUT = {"billing": {"core": 4, "api": 3}, "orders": {"core": 3, "db": 3}, "shipping": {"core": 3, "rates": 3}}
# Calls across packages and across sub-packages. At depth 1 the first three join one pair, and the last is inside
# a package; at depth 2 the first two join one pair.
CALLS = (
    ("billing.core.core_0.run_0", "orders.db.db_0.run_0"),
    ("billing.core.core_1.run_1", "orders.db.db_1.run_1"),
    ("billing.core.core_2.run_2", "orders.core.core_0.run_0"),
    ("billing.api.api_0.run_0", "shipping.rates.rates_0.run_0"),
    ("orders.core.core_1.run_1", "shipping.core.core_0.run_0"),
    ("billing.api.api_1.run_1", "billing.core.core_3.run_3"),
)


WORDS = ["Ledger", "Dispatch", "Pricing", "Routing", "Archive", "Audit", "Cache", "Gateway", "Inbox", "Journal"]


class NamingAgent:
    """Names every group it may edit ``<word> <run> handling`` and labels every connection it is shown
    ``calls (<run>)``, so what a run wrote is told apart from what it kept."""

    def __init__(self, run: str):
        self.run = run
        self.calls: list[tuple[str, set[str], frozenset[str]]] = []

    def analyze(self, scope, analysis, editable_group_ids, locked_name_ids, *a, **kw):
        self.calls.append((scope.scope_id, set(editable_group_ids), frozenset(locked_name_ids)))
        return ScopeAnalysisResult(
            description=f"Scope {scope.scope_id} as of {self.run}",
            components=[
                ScopeComponentSemantics(
                    group_id=group_id,
                    name=f"{WORDS[index % len(WORDS)]} {self.run} handling",
                    description=f"{group_id} described in {self.run}",
                )
                for index, group_id in enumerate(sorted(editable_group_ids))
            ],
            relations=[
                ScopeRelationSemantics(
                    source_group_id=relation.src_id,
                    target_group_id=relation.dst_id,
                    relation=f"calls ({self.run})",
                    key_edges=[edge.model_copy(deep=True) for edge in relation.all_edges],
                )
                for relation in analysis.components_relations
            ],
        )


class TreeOnDisk(unittest.TestCase):
    """A repository of ``LAYOUT`` with its analysis in ``.codeboarding``, built by generators named per run."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name) / "repo"
        self.output = self.repo / ".codeboarding"
        self.layout = copy.deepcopy(LAYOUT)

    def tearDown(self):
        self.temp.cleanup()

    def _static_analysis(self) -> StaticAnalysisResults:
        graph = CallGraph(language="python")
        files: list[str] = []
        for package, subpackages in self.layout.items():
            for subpackage, count in subpackages.items():
                for index in range(count):
                    path = self.repo / "src" / package / subpackage / f"{subpackage}_{index}.py"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if not path.exists():  # Why: a test edits a file between runs.
                        path.write_text(f"def run_{index}():\n    return 1\n\n\ndef stop_{index}():\n    return 0\n")
                    files.append(str(path))
                    module = f"src.{package}.{subpackage}.{subpackage}_{index}"
                    graph.add_node(Node(f"{module}.run_{index}", NodeType.FUNCTION, str(path), 1, 2))
                    graph.add_node(Node(f"{module}.stop_{index}", NodeType.FUNCTION, str(path), 5, 6))
        for caller, callee in CALLS:
            if f"src.{caller}" in graph.nodes and f"src.{callee}" in graph.nodes:
                graph.add_edge(f"src.{caller}", f"src.{callee}")
        results = StaticAnalysisResults()
        results.add_cfg(Language.PYTHON, graph)
        results.add_references(Language.PYTHON, list(graph.nodes.values()))
        results.add_source_files(Language.PYTHON, files)
        return results

    def _generator(
        self, depth_cap: int, run: str, incremental: bool = False, pkl: bool = True
    ) -> tuple[DiagramGenerator, NamingAgent]:
        """*pkl*: an incremental run finds the static analysis the stored one was built over."""
        results = self._static_analysis()
        if incremental and pkl:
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

    def _arrows(self) -> dict[tuple[str, str], tuple[str, frozenset[tuple[str, str]]]]:
        """Each saved arrow's label and calls; the save checked them against the tree (the writer's invariant)."""
        loaded = load_full_analysis(self.output)
        assert loaded is not None
        return {
            (relation.src_id, relation.dst_id): (
                relation.relation,
                frozenset((edge.source.qualified_name, edge.target.qualified_name) for edge in relation.all_edges),
            )
            for relation in loaded[0].components_relations
        }

    def _fresh_calls(self, depth_cap: int) -> dict[tuple[str, str], frozenset[tuple[str, str]]]:
        """The calls under each arrow a fresh run at *depth_cap* draws over the tree as it is now."""
        kept = self.repo, self.output
        fresh = Path(self.temp.name) / f"fresh-{depth_cap}"
        shutil.copytree(self.repo, fresh, ignore=shutil.ignore_patterns(".codeboarding"))
        self.repo, self.output = fresh, fresh / ".codeboarding"
        try:
            generator, _ = self._generator(depth_cap, "fresh")
            generator.generate_analysis()
            return {pair: calls for pair, (_label, calls) in self._arrows().items()}
        finally:
            self.repo, self.output = kept

    def _update(self, depth_cap: int, pkl: bool = True) -> tuple[Reuse, list[NamingAgent]]:
        """``update_analysis`` at *depth_cap*, its generator running over this tree; *pkl*: the cache was kept."""
        agents: list[NamingAgent] = []

        def build(*_args, **kwargs) -> DiagramGenerator:
            generator, agent = self._generator(kwargs["depth_cap"], "second", incremental=True, pkl=pkl)
            agents.append(agent)
            return generator

        with patch("codeboarding_workflows.analysis.build_generator", side_effect=build):
            reuse, _ = update_analysis(
                RunPaths(repo_path=self.repo, output_dir=self.output, project_name="repo"),
                RunContext(run_id="second", log_path="repo/second"),
                depth_cap=depth_cap,
            )
        return reuse, agents


@patch("diagram_analysis.diagram_generator.ProjectScanner.scan", return_value=[])
class TestAnotherDepth(TreeOnDisk):
    def _first(self, depth_cap: int) -> dict[tuple[str, str], tuple[str, frozenset[tuple[str, str]]]]:
        generator, _ = self._generator(depth_cap, "first")
        generator.generate_analysis()
        return self._arrows()

    def _edit(self) -> None:
        """A body edit in a file every depth's arrows reach, which moves no call."""
        path = self.repo / "src" / "billing" / "core" / "core_0.py"
        path.write_text(path.read_text().replace("return 1", "return 2"))

    def _deeper(self, edited: bool) -> None:
        self._first(1)
        top, _subs = self._tree()
        if edited:
            self._edit()

        reuse, (agent,) = self._update(2)

        after_top, after_subs = self._tree()
        self.assertEqual((reuse, after_top), (Reuse.DEPTH, top))
        self.assertEqual(set(after_subs), set(top))
        self.assertTrue(all(len(children) > 1 for children in after_subs.values()))
        # The edited package is described again too.
        self.assertEqual(
            {scope for scope, _editable, _locked in agent.calls}, set(top) | ({ROOT_SCOPE_ID} if edited else set())
        )
        self.assertEqual((load_analysis_metadata(self.output) or {})["depth_cap"], 2)
        arrows = self._arrows()
        self.assertEqual({pair: calls for pair, (_label, calls) in arrows.items()}, self._fresh_calls(2))
        # As in a fresh run, an arrow inside a package takes its label from the call that described the package's
        # parts, this run's; one across packages from the call that described the packages: the first run's, or
        # this run's for the edited package's.
        packages = {(source, target): {source.split(".")[0], target.split(".")[0]} for source, target in arrows}
        self.assertEqual(
            {pair: label for pair, (label, _calls) in arrows.items()},
            {
                pair: "calls (second)" if len(ends) == 1 or (edited and "1" in ends) else "calls (first)"
                for pair, ends in packages.items()
            },
        )
        self.assertEqual(len(arrows), 5)

    def _shallower(self, edited: bool) -> None:
        first = self._first(2)
        top, subs = self._tree()
        self.assertEqual(set(subs), set(top))
        if edited:
            self._edit()

        reuse, (agent,) = self._update(1)

        self.assertEqual((reuse, self._tree()), (Reuse.DEPTH, (top, {})))
        # Only the edited package is described again.
        self.assertEqual(agent.calls, [(ROOT_SCOPE_ID, {"1"}, frozenset({"1"}))] if edited else [])
        self.assertEqual((load_analysis_metadata(self.output) or {})["depth_cap"], 1)
        arrows = self._arrows()
        self.assertEqual({pair: calls for pair, (_label, calls) in arrows.items()}, self._fresh_calls(1))
        self.assertEqual(len(arrows), 3)
        # A lifted arrow keeps the label the level below gave it.
        self.assertEqual({label for label, _calls in arrows.values()}, {label for label, _calls in first.values()})

    def test_deeper_describes_only_the_new_bottom_components(self, _scan):
        self._deeper(edited=False)

    def test_deeper_with_a_changed_file(self, _scan):
        self._deeper(edited=True)

    def test_shallower_drops_the_levels_below_and_lifts_their_arrows(self, _scan):
        self._shallower(edited=False)

    def test_shallower_with_a_changed_file(self, _scan):
        self._shallower(edited=True)

    def test_an_unchanged_analysis_stands(self, _scan):
        first = self._first(2)

        self.assertEqual(self._update(2), (Reuse.UNCHANGED, []))
        self.assertEqual(self._arrows(), first)

    def _new_writer(self, pkl: bool) -> None:
        first = self._first(2)
        document = json.loads((self.output / "analysis.json").read_text())
        document["metadata"]["built_with"]["output_version"] = OUTPUT_VERSION - 1
        (self.output / "analysis.json").write_text(json.dumps(document))
        health = self.output / "health" / "health_report.json"
        health.unlink()

        reuse, (agent,) = self._update(2, pkl=pkl)

        self.assertEqual((reuse, agent.calls), (Reuse.RESAVED, []))
        self.assertEqual(self._arrows(), first)
        built_with = (load_analysis_metadata(self.output) or {})["built_with"]
        self.assertEqual(built_with["output_version"], OUTPUT_VERSION)
        # The writer's version covers health, so its report is written again.
        self.assertTrue(health.exists())

    def test_a_new_writer_saves_it_again(self, _scan):
        self._new_writer(pkl=True)

    def test_a_new_writer_saves_it_again_without_the_static_cache(self, _scan):
        self._new_writer(pkl=False)


@patch("diagram_analysis.diagram_generator.ProjectScanner.scan", return_value=[])
class TestAnArrowNoCallDraws(TreeOnDisk):
    """The model may draw an arrow no call backs between two expanded components; no leaf holds it."""

    def _drawn(self) -> None:
        generator, _ = self._generator(2, "first")
        generator.generate_analysis()
        document = json.loads((self.output / "analysis.json").read_text())
        document["components_relations"].append(
            {
                "relation": "notifies",
                "src_name": "",
                "dst_name": "",
                "src_id": "3",
                "dst_id": "1",
                "is_static": False,
                "key_edges": [],
                "evidence": "webhook",
            }
        )
        (self.output / "analysis.json").write_text(json.dumps(document))

    def test_it_stays_through_an_edit_elsewhere(self, _scan):
        self._drawn()
        path = self.repo / "src" / "orders" / "db" / "db_0.py"
        path.write_text(path.read_text().replace("return 1", "return 2"))

        self.assertEqual(self._update(2)[0], Reuse.INCREMENTAL)

        self.assertEqual(self._arrows()[("3", "1")], ("notifies", frozenset()))

    def test_it_goes_with_one_of_its_ends(self, _scan):
        self._drawn()
        del self.layout["shipping"]
        shutil.rmtree(self.repo / "src" / "shipping")

        self.assertEqual(self._update(2)[0], Reuse.INCREMENTAL)

        self.assertNotIn("3", self._tree()[0])
        self.assertFalse([pair for pair in self._arrows() if "3" in pair])


class TestLiftRelations(unittest.TestCase):
    """Relations keyed by the leaves of a tree that lost or gained levels since."""

    @staticmethod
    def _relation(source: str, target: str, label: str, calls: int) -> Relation:
        edges = [
            RelationEdge(
                source=SourceCodeReference(qualified_name=f"{source}.caller_{index}"),
                target=SourceCodeReference(qualified_name=f"{target}.callee_{index}"),
            )
            for index in range(calls)
        ]
        return Relation.from_edges(label, source, target, source, target, edges, True)

    def test_relations_landing_on_one_pair_merge_under_the_label_of_the_one_with_most_calls(self):
        leaves = {
            component_id: Component(name=f"C{component_id}", description="", key_entities=[], component_id=component_id)
            for component_id in ("1", "2", "3.1", "3.2")
        }
        relations = [
            self._relation("1.1", "2.1", "reads", 1),
            self._relation("1.2", "2.1", "writes", 2),
            self._relation("1.1", "1.2", "inside", 1),
            self._relation("1", "3", "above the leaves", 1),
            self._relation("2.2", "3.1", "kept", 1),
        ]

        lifted = lift_relations(relations, leaves)

        self.assertEqual(set(lifted), {("1", "2"), ("2", "3.1")})
        merged = lifted[("1", "2")]
        self.assertEqual((merged.relation, merged.src_name, merged.dst_name), ("writes", "C1", "C2"))
        self.assertEqual(
            {(edge.source.qualified_name, edge.target.qualified_name) for edge in merged.all_edges},
            {("1.1.caller_0", "2.1.callee_0"), ("1.2.caller_0", "2.1.callee_0"), ("1.2.caller_1", "2.1.callee_1")},
        )
        self.assertEqual(lifted[("2", "3.1")].relation, "kept")

    def test_lifting_takes_each_end_its_depth_not_the_tree_size(self):
        """Why: it runs on every save; 4k leaves and 30k relations took about a minute when each end scanned them."""
        leaves = {
            f"{top}.{child}": Component(name=f"C{top}.{child}", description="", key_entities=[])
            for top in range(1, 201)
            for child in range(1, 21)
        }
        relations = [
            self._relation(
                f"{index % 200 + 1}.{index % 20 + 1}.{index % 7}", f"{index % 199 + 1}.{index % 19 + 1}", "", 1
            )
            for index in range(30_000)
        ]

        started = time.monotonic()
        lift_relations(relations, leaves)

        self.assertLess(time.monotonic() - started, 5)


class TestCarrier(unittest.TestCase):
    def test_an_endpoint_goes_to_the_component_carried_from_its_nearest_ancestor_or_self(self):
        carried = {"10": "1", "11": "1", "20": "1.2", "30": "3.1.4", "40": "", "50": "12"}
        carrier = carrier_of(carried)

        for endpoint, expected in {
            "1": "11",
            "1.3.2": "11",
            "1.2": "20",
            "1.2.7": "20",
            "1.20": "11",
            "12.1": "50",
            "3.1": "",
            "3.1.4.1": "30",
            "": "40",
            "2": "",
        }.items():
            with self.subTest(endpoint=endpoint):
                self.assertEqual(carrier(endpoint), expected)


@patch("diagram_analysis.diagram_generator.ProjectScanner.scan", return_value=[])
class TestADeletedFile(TreeOnDisk):
    def test_the_components_that_held_it_are_described_and_named_again(self, _scan):
        """Why: a description or a name may be about the code a component lost."""
        generator, _ = self._generator(2, "first")
        generator.generate_analysis()
        loaded = load_full_analysis(self.output)
        assert loaded is not None
        root, subs = loaded
        deleted = "src/billing/core/core_3.py"
        held = {
            component.component_id
            for analysis in [root, *subs.values()]
            for component in analysis.components
            if any(group.file_path.endswith(deleted) for group in component.file_methods)
        }
        self.layout["billing"]["core"] = 3
        (self.repo / deleted).unlink()

        update, agent = self._generator(2, "second", incremental=True)
        update.generate_analysis_incremental(root, subs)

        self.assertEqual({group for _scope, editable, _locked in agent.calls for group in editable}, held)
        self.assertEqual({group for _scope, _editable, locked in agent.calls for group in locked}, set())

"""The service on the names partition: full runs draft, incremental runs replay, partial runs replay one scope."""

import unittest
from pathlib import Path

from agents.agent_responses import AnalysisInsights, Component
from agents.file_index_models import FileMethodGroup, MethodEntry
from infra.clustering_ids import ROOT_SCOPE_ID
from static_analyzer.analysis_result import StaticAnalysisResults
from static_analyzer.cfg import CallGraph
from static_analyzer.cfg.edge import EdgeKind, ReferenceEdge
from diagram_analysis.tree_shape import absorb_single_child_components
from static_analyzer.clustering import ClusterGroup, ClusterScopeResult
from static_analyzer.clustering.exceptions import IncrementalCacheMissingError
from static_analyzer.clustering.names.spec import FOLDERS, FRONTIER, NAMES, ComponentRule, ScopeSpec, TreeSpec
from static_analyzer.clustering.service import (
    NEW_SCOPE,
    ClusteringService,
    file_overlap,
    hierarchy_differs,
    unit_links,
)
from static_analyzer.config import Language, NodeType
from static_analyzer.node import Node
from tests.static_analyzer.names.conftest import rule_of, scope_of

REPO = Path("/repo")


def graph(language: str, files: dict[str, list[str]], edges: list[tuple[str, str]] = ()) -> CallGraph:
    """``{relative path: [qualified names]}``; ``()`` ends a method, ``_var`` a variable, any other capitalised
    last segment is a class."""
    out = CallGraph(language=language)
    for path, names in files.items():
        for index, name in enumerate(names):
            last = name.rsplit(".", 1)[-1]
            kind = (
                NodeType.VARIABLE
                if last.endswith("_var")
                else NodeType.CLASS if last[:1].isupper() and not last.endswith("()") else NodeType.FUNCTION
            )
            out.add_node(Node(name, kind, str(REPO / path), index * 4 + 1, index * 4 + 3))
    for source, target in edges:
        out.add_edge(source, target, call_sites=[{"file": "x.cs", "line": 1}])
    return out


def project(name: str, count: int, *subdirs: str, prefix: str = "") -> dict[str, list[str]]:
    layout: dict[str, list[str]] = {}
    stem = name.split(".")[0]
    for index in range(count):
        sub = subdirs[index % len(subdirs)] if subdirs else ""
        module = ".".join(part for part in (prefix, name, sub) if part)
        layout[f"src/{name}/{sub}/{stem}Type{index}.cs".replace("//", "/")] = [
            f"{module}.{stem}Type{index}",
            f"{module}.{stem}Type{index}.Run()",
        ]
    return layout


def eshop() -> dict[str, list[str]]:
    return (
        project("Ordering.API", 12, "Apis", "Application")
        | project("Ordering.Domain", 8)
        | project("OrderProcessor", 3)
        | project("Catalog.API", 8, "Model", "Apis")
        | project("Basket.API", 4, "Model")
        | project("Webhooks.API", 5)
        | project("WebhookClient", 3)
        | project("PaymentProcessor", 3)
    )


def analysis_for(csharp: CallGraph) -> StaticAnalysisResults:
    results = StaticAnalysisResults()
    results.add_cfg(Language.CSHARP, csharp)
    return results


def declares(path: str, name: str, count: int = 5) -> dict[str, list[str]]:
    """A file declaring one class ``name`` and ``count`` methods of it."""
    return {path: [name] + [f"{name}.M{i}()" for i in range(count)]}


def update(
    previous: "ClusteringService", base: ClusterScopeResult, before: CallGraph, after: CallGraph, max_depth: int = 3
) -> tuple["ClusteringService", ClusterScopeResult]:
    """An incremental run from ``before`` (whose full run is ``previous`` and ``base``) to ``after``."""
    analysis = analysis_for(after)
    analysis.incremental_base_results = analysis_for(before)
    service = ClusteringService(repo_dir=REPO)
    spec = TreeSpec.from_dict(previous.spec.to_dict())
    return service, service.build_incremental_hierarchy(analysis, max_depth, spec, persisted_from(base), REPO, REPO)


def basket(**extra: int) -> dict[str, list[str]]:
    """eShop with a Basket.API of Grpc/A/{X,Y}, Grpc/B, Repositories and a tiny Tools/T.cs, plus
    ``extra`` files (path below Basket.API -> methods)."""
    files = {"Grpc/A/X/S1.cs": 5, "Grpc/A/X/S2.cs": 5, "Grpc/A/Y/S3.cs": 5, "Grpc/A/Y/S4.cs": 5}
    files |= {"Grpc/B/M1.cs": 5, "Grpc/B/M2.cs": 5} | {f"Repositories/R{i}.cs": 8 for i in range(1, 5)}
    layout = {path: names for path, names in eshop().items() if "Basket.API" not in path}
    for path, count in (files | extra).items():
        layout |= declares(f"src/Basket.API/{path}", "Basket.API." + path.removesuffix(".cs").replace("/", "."), count)
    return layout | {"src/Basket.API/Tools/T.cs": ["Basket.API.Tools.t()"]}


BASKET_EDGES = [("Basket.API.Tools.t()", "Basket.API.Grpc.A.X.S1.M0()")]


def persisted_from(hierarchy: ClusterScopeResult) -> dict[str, AnalysisInsights]:
    """What a saved analysis.json would hand back: components with their files and methods."""
    scopes: dict[str, AnalysisInsights] = {}

    def visit(scope: ClusterScopeResult) -> None:
        components = []
        for group in scope.groups:
            by_file: dict[str, list[MethodEntry]] = {}
            for language, names in group.symbol_members_by_language.items():
                nodes = scope.graphs_by_language[language].nodes
                for name in sorted(names):
                    node = nodes[name]
                    by_file.setdefault(str(Path(node.file_path).relative_to(REPO)), []).append(
                        MethodEntry(
                            qualified_name=name, start_line=node.line_start, end_line=node.line_end, node_type="METHOD"
                        )
                    )
            components.append(
                Component(
                    name=group.group_id,
                    description="",
                    key_entities=[],
                    component_id=group.group_id,
                    file_methods=[
                        FileMethodGroup(file_path=path, methods=methods) for path, methods in sorted(by_file.items())
                    ],
                )
            )
            if group.children is not None:
                visit(group.children)
        scopes[scope.scope_id] = AnalysisInsights(description="", components=components, components_relations=[])

    visit(hierarchy)
    return scopes


class TestFullHierarchy(unittest.TestCase):
    def setUp(self):
        self.graph = graph("csharp", eshop() | {"src/Ordering.API/Apis/consts.cs": ["Ordering.API.Apis.limits_var"]})
        self.service = ClusteringService(repo_dir=Path("/repo"))
        self.hierarchy = self.service.build_full_hierarchy(analysis_for(self.graph), max_depth=2)

    def test_groups_are_the_specification_rules(self):
        root = scope_of(self.service.spec, ROOT_SCOPE_ID)
        self.assertEqual(
            [group.group_id for group in self.hierarchy.groups], [rule.component_id for rule in root.rules]
        )
        self.assertEqual(rule_of(root, "1").name, "Ordering.API")

    def test_leaves_are_files_and_members_are_callables_and_classes(self):
        leaves = self.hierarchy.leaf_clusters_by_language["csharp"]
        self.assertEqual(len(leaves.clusters), len({node.file_path for node in self.graph.nodes.values()}))
        ordering = self.hierarchy.groups[0]
        self.assertNotIn("Ordering.API.Apis.limits_var", ordering.qualified_names)
        self.assertIn("Ordering.API.Apis.OrderingType0.Run()", ordering.qualified_names)
        self.assertEqual(
            len(ordering.cluster_ids),
            len({node.file_path for name, node in self.graph.nodes.items() if name.startswith("Order")}),
        )

    def test_a_child_scope_replays_over_the_units_its_parent_placed_data_only_files_included(self):
        ordering = self.hierarchy.groups[0]
        assert ordering.children is not None
        consts = next(
            cluster_id
            for cluster_id, files in ordering.children.leaf_clusters_by_language["csharp"].cluster_to_files.items()
            if any(path.endswith("consts.cs") for path in files)
        )
        self.assertIn(consts, [cluster_id for group in ordering.children.groups for cluster_id in group.cluster_ids])

    def test_children_are_split_below_the_top_level_and_expandable_is_a_decision(self):
        ordering, basket = self.hierarchy.groups[0], self.hierarchy.groups[3]
        self.assertTrue(ordering.expandable)
        assert ordering.children is not None
        self.assertEqual([group.group_id for group in ordering.children.groups], ["1.1", "1.2", "1.3"])
        self.assertFalse(basket.expandable)
        self.assertIsNone(basket.children)
        self.assertIn("1.1", self.service.spec.scopes, "the spec is drafted one level deeper than the tree")
        self.assertTrue(scope_of(self.service.spec, "4").is_leaf)

    def test_the_top_level_folds_along_the_graph(self):
        """Fifteen root boxes, Tiny.API calling Ordering: the smallest box joins the one it calls."""
        layout = eshop() | project("Tiny.API", 2)
        for name in ("Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta", "Eta", "Theta", "Iota"):
            layout |= project(name, 3)
        edges = [(f"Tiny.API.TinyType{i}.Run()", "Ordering.API.Apis.OrderingType0.Run()") for i in range(2)]
        service = ClusteringService(repo_dir=Path("/repo"))
        service.build_full_hierarchy(analysis_for(graph("csharp", layout, edges)), max_depth=1)
        ordering = rule_of(scope_of(service.spec, ROOT_SCOPE_ID), "1")
        self.assertEqual(
            sorted(prefix[-1] for prefix in ordering.prefixes),
            ["OrderProcessor", "Ordering.API", "Ordering.Domain", "Tiny.API"],
        )

    def test_unit_links_count_calls_and_reference_edges_between_files(self):
        csharp = graph("csharp", {"a.cs": ["A", "A.Run()"], "b.cs": ["B", "B.Run()"]}, [("A.Run()", "B.Run()")])
        csharp.add_edge("A.Run()", "A", call_sites=[{"file": "a.cs", "line": 2}])
        csharp.add_reference_edge(ReferenceEdge("A", "B", EdgeKind.INHERITS))
        csharp.add_reference_edge(ReferenceEdge("B", "B.Run()", EdgeKind.CONTAINS))
        self.assertEqual(unit_links({"csharp": csharp}), {(str(REPO / "a.cs"), str(REPO / "b.cs")): 2})

    def test_a_part_whose_units_own_no_callable_or_class_is_not_drawn_but_its_files_stay(self):
        layout = eshop() | {f"src/Assets/Asset{i}.cs": [f"Assets.asset{i}_var"] for i in range(6)}
        hierarchy = ClusteringService(repo_dir=Path("/repo")).build_full_hierarchy(
            analysis_for(graph("csharp", layout)), max_depth=2
        )

        def visit(scope: ClusterScopeResult) -> None:
            for group in scope.groups:
                self.assertTrue(any(group.symbol_members_by_language.values()), f"{group.group_id} owns nothing")
                if group.children is not None:
                    visit(group.children)

        visit(hierarchy)
        self.assertNotIn("Assets", {group.name for group in hierarchy.groups})
        placed = {path for group in hierarchy.groups for path in group.file_reasons}
        self.assertTrue({str(REPO / f"src/Assets/Asset{i}.cs") for i in range(6)} <= placed)

    def test_a_child_holding_no_callable_or_class_joins_the_sibling_it_links_to(self):
        """eShop's Basket.API: Program.cs is top-level statements only. Its "files in this folder"
        child would draw nothing, so it joins Repositories/, which it calls, not the first part."""
        service, repository = "Basket.API.Grpc.BasketService", "Basket.API.Repositories.RedisRepository"
        basket = {
            "src/Basket.API/Grpc/BasketService.cs": [service]
            + [f"{service}.{m}()" for m in ("Get", "Update", "Delete")],
            "src/Basket.API/Repositories/RedisRepository.cs": [repository]
            + [f"{repository}.{m}()" for m in ("Load", "Save", "Remove")],
            "src/Basket.API/Program.cs": ["Basket.API.app_var"],
        }
        layout = {path: names for path, names in eshop().items() if "Basket.API" not in path} | basket
        edges = [("Basket.API.app_var", f"{repository}.Load()")]
        hierarchy = ClusteringService(repo_dir=Path("/repo")).build_full_hierarchy(
            analysis_for(graph("csharp", layout, edges)), max_depth=2
        )
        box = next(group for group in hierarchy.groups if group.name == "Basket.API")
        assert box.children is not None
        self.assertEqual([group.name for group in box.children.groups], ["Grpc/", "Repositories/"])
        self.assertEqual({path for group in box.children.groups for path in group.file_reasons}, set(box.file_reasons))
        repositories = next(group for group in box.children.groups if group.name == "Repositories/")
        self.assertIn("a guest", repositories.file_reasons[str(REPO / "src/Basket.API/Program.cs")])

    def test_every_box_opened_alone_holds_what_the_full_run_drew_and_its_children_hold_all_its_files(self):
        """The stored rules alone place every file: a Program.cs that draws nothing, a tiny Tools/
        and loose files beside folders all land where the full run drew them, at every depth."""

        grpc = "Basket.API.Grpc"
        layout = {path: names for path, names in eshop().items() if "Basket.API" not in path} | (
            declares("src/Basket.API/Grpc/A/Svc.cs", f"{grpc}.A.Svc")
            | declares("src/Basket.API/Grpc/B/Map.cs", f"{grpc}.B.Map")
            | declares("src/Basket.API/Grpc/Base.cs", f"{grpc}.Base")
            | declares("src/Basket.API/Repositories/Repo.cs", "Basket.API.Repositories.Repo")
            | declares("src/Basket.API/Tools/Tool.cs", "Basket.API.Tools.Tool", 1)
            | {"src/Basket.API/Program.cs": ["Basket.API.app_var"]}
        )
        edges = [("Basket.API.app_var", f"{grpc}.A.Svc.M0()"), ("Basket.API.Tools.Tool.M0()", f"{grpc}.B.Map.M0()")]
        graphs = graph("csharp", layout, edges)
        service = ClusteringService(repo_dir=Path("/repo"))
        full = service.build_full_hierarchy(analysis_for(graphs), max_depth=4)

        def check(groups: list) -> int:
            opened = 0
            for group in groups:
                if group.children is None:
                    continue
                opened += 1
                below = [path for child in group.children.groups for path in child.file_reasons]
                self.assertEqual(sorted(below), sorted(group.file_reasons), f"{group.name}: every file in one child")
                alone = ClusteringService(repo_dir=Path("/repo")).build_scope_hierarchy(
                    {"csharp": graphs}, 1, group.group_id, service.spec
                )
                self.assertEqual(
                    {g.name: set(g.file_reasons) for g in alone.groups},
                    {g.name: set(g.file_reasons) for g in group.children.groups},
                    f"{group.name} opened alone",
                )
                opened += check(group.children.groups)
            return opened

        self.assertGreaterEqual(check(full.groups), 3)
        box = next(group for group in full.groups if group.name == "Basket.API")
        assert box.children is not None
        grpc_box = next(group for group in box.children.groups if "Program.cs" in str(list(group.file_reasons)))
        assert grpc_box.children is not None
        self.assertEqual(
            sorted(group.name for group in grpc_box.children.groups),
            ["A/", "B/", "files in this folder"],
            "a guest from the parent folder never widens the folder its host splits",
        )

    def test_a_guest_that_joins_the_loose_files_does_not_open_them(self):
        """Tools/t.cs (one function) calls q.cs and joins the loose files. On their own, p.cs (8)
        and q.cs (7) are no split of two substantial parts; the guest must not make q.cs's part 8."""

        shop = (
            declares("src/Shop.API/p.cs", "Shop.API.P", 8)
            | declares("src/Shop.API/q.cs", "Shop.API.Q", 7)
            | declares("src/Shop.API/Core/r.cs", "Shop.API.Core.R", 10)
            | declares("src/Shop.API/Tools/t.cs", "Shop.API.Tools.T", 1)
        )
        layout = {path: names for path, names in eshop().items() if "Basket.API" not in path} | shop
        graphs = graph("csharp", layout, [("Shop.API.Tools.T.M0()", "Shop.API.Q.M0()")])
        hierarchy = ClusteringService(repo_dir=REPO).build_full_hierarchy(analysis_for(graphs), max_depth=3)
        box = next(group for group in hierarchy.groups if group.name == "Shop.API")
        assert box.children is not None
        loose = next(group for group in box.children.groups if group.name.startswith("files in"))
        self.assertIn(str(REPO / "src/Shop.API/Tools/t.cs"), loose.file_reasons)
        self.assertFalse(loose.expandable)

    def test_every_run_needs_a_depth_of_one_or_more(self):
        service, graphs = ClusteringService(repo_dir=REPO), graph("csharp", eshop())
        with self.assertRaises(ValueError):
            service.build_full_hierarchy(analysis_for(graphs), max_depth=0)
        with self.assertRaises(ValueError):
            service.build_incremental_hierarchy(analysis_for(graphs), 0, TreeSpec(), {}, REPO, REPO)
        with self.assertRaises(ValueError):
            service.build_scope_hierarchy({"csharp": graphs}, 0, ROOT_SCOPE_ID, TreeSpec())

    def test_a_part_that_draws_nothing_never_makes_a_split_of_its_own(self):
        """Core/ beside a Program.cs of top-level statements is no folder split (it would open into
        Core/ alone): the box opens by its files instead, Program.cs folded into them."""
        layout = (
            {path: names for path, names in eshop().items() if "Basket.API" not in path}
            | declares("src/Ledger.API/Core/Ledger.cs", "Ledger.API.Core.Ledger", 9)
            | declares("src/Ledger.API/Core/Entry.cs", "Ledger.API.Core.Entry", 9)
            | {"src/Ledger.API/Program.cs": ["Ledger.API.app_var"]}
        )
        hierarchy = ClusteringService(repo_dir=Path("/repo")).build_full_hierarchy(
            analysis_for(graph("csharp", layout)), max_depth=3
        )

        def visit(scope: ClusterScopeResult) -> None:
            for group in scope.groups:
                if group.children is not None:
                    self.assertGreaterEqual(len(group.children.groups), 2, f"{group.group_id} opens into one child")
                    visit(group.children)

        visit(hierarchy)
        box = next(group for group in hierarchy.groups if group.name == "Ledger.API")
        assert box.children is not None
        self.assertEqual([group.name for group in box.children.groups], ["Entry.cs", "Ledger.cs"])
        self.assertIn(str(REPO / "src/Ledger.API/Program.cs"), box.children.groups[0].file_reasons)

    def test_connections_come_from_the_graph(self):
        edges = [("Catalog.API.Model.CatalogType0.Run()", "Ordering.API.Apis.OrderingType0.Run()")]
        hierarchy = ClusteringService(repo_dir=Path("/repo")).build_full_hierarchy(
            analysis_for(graph("csharp", eshop(), edges)), max_depth=1
        )
        self.assertEqual([(c.source_group_id, c.target_group_id) for c in hierarchy.connections], [("2", "1")])
        self.assertEqual(hierarchy.connections[0].edges[0].call_sites, [{"file": "x.cs", "line": 1}])

    def test_materialized_groups_explain_every_file_placement(self):
        hierarchy = ClusteringService(repo_dir=Path("/repo")).build_full_hierarchy(
            analysis_for(graph("csharp", eshop())), max_depth=1
        )
        clustered_files = {
            file_path
            for clusters in hierarchy.leaf_clusters_by_language.values()
            for file_path in clusters.file_to_clusters
        }
        reasons = {file_path: reason for group in hierarchy.groups for file_path, reason in group.file_reasons.items()}

        self.assertEqual(set(reasons), clustered_files)
        self.assertTrue(all(reason for reason in reasons.values()))
        self.assertTrue(
            all(
                reason.startswith(("matches namespace prefix", "qualified names match", "falls under", "not claimed"))
                for reason in reasons.values()
            )
        )


class TestIncrementalHierarchy(unittest.TestCase):
    def setUp(self):
        self.layout = eshop()
        first = ClusteringService(repo_dir=Path("/repo"))
        baseline = first.build_full_hierarchy(analysis_for(graph("csharp", self.layout)), max_depth=2)
        self.spec = TreeSpec.from_dict(first.spec.to_dict())
        self.persisted = persisted_from(baseline)

    def _incremental(self, layout: dict[str, list[str]]) -> tuple[ClusteringService, ClusterScopeResult]:
        analysis = analysis_for(graph("csharp", layout))
        analysis.incremental_base_results = analysis_for(graph("csharp", self.layout))
        service = ClusteringService(repo_dir=Path("/repo"))
        hierarchy = service.build_incremental_hierarchy(
            analysis, 2, self.spec, self.persisted, REPO, REPO / ".codeboarding"
        )
        return service, hierarchy

    def test_data_only_files_a_layer_falls_back_to_are_not_a_new_scope(self):
        layout: dict[str, list[str]] = {}
        for layer in ("Application", "Domain", "Infrastructure"):
            for feature in ("Incidents", "Teams"):
                for index in range(2):
                    layout[f"src/Beacon.{layer}/{feature}/{feature}{index}.cs"] = [
                        f"Beacon.{layer}.{feature}.{feature}Thing{index}",
                        f"Beacon.{layer}.{feature}.{feature}Thing{index}.Run()",
                    ]
        layout["src/Beacon.Application/Constants/Limits.cs"] = ["Beacon.Application.Constants.Limits.max_var"]
        layout["src/Beacon.Application/Constants/Defaults.cs"] = ["Beacon.Application.Constants.Defaults.min_var"]
        first = ClusteringService(repo_dir=Path("/repo"))
        baseline = first.build_full_hierarchy(analysis_for(graph("csharp", layout)), max_depth=1)
        analysis = analysis_for(graph("csharp", layout))
        analysis.incremental_base_results = analysis_for(graph("csharp", layout))
        service = ClusteringService(repo_dir=Path("/repo"))
        hierarchy = service.build_incremental_hierarchy(
            analysis, 1, TreeSpec.from_dict(first.spec.to_dict()), persisted_from(baseline), REPO, REPO
        )
        root = scope_of(service.spec, ROOT_SCOPE_ID)
        self.assertEqual([rule.name for rule in root.rules if rule.origin == NEW_SCOPE], [])
        self.assertFalse(hierarchy_differs(hierarchy, persisted_from(baseline)))

    def test_unchanged_names_replay_to_the_same_components(self):
        _, hierarchy = self._incremental(self.layout)
        self.assertEqual(
            [(g.group_id, g.previous_component_id) for g in hierarchy.groups],
            [(g, g) for g in ["1", "2", "3", "4", "5"]],
        )
        self.assertFalse(hierarchy_differs(hierarchy, self.persisted))

    def test_a_new_file_inside_a_known_scope_joins_it(self):
        layout = self.layout | {"src/Catalog.API/Model/CatalogType99.cs": ["Catalog.API.Model.CatalogType99"]}
        service, hierarchy = self._incremental(layout)
        catalog = next(group for group in hierarchy.groups if group.group_id == "2")
        self.assertIn("Catalog.API.Model.CatalogType99", catalog.qualified_names)
        self.assertEqual(catalog.previous_component_id, "2")
        self.assertEqual(len(scope_of(service.spec, ROOT_SCOPE_ID).rules), 5)
        self.assertTrue(hierarchy_differs(hierarchy, self.persisted))

    def test_a_new_directory_becomes_a_new_component_with_a_fresh_id(self):
        service, hierarchy = self._incremental(self.layout | project("Shipping.API", 3))
        shipping = next(group for group in hierarchy.groups if group.previous_component_id == "")
        self.assertEqual(shipping.group_id, "6")
        self.assertEqual(len(shipping.qualified_names), 6)
        rule = rule_of(scope_of(service.spec, ROOT_SCOPE_ID), "6")
        self.assertEqual((rule.origin, rule.prefixes, rule.terms), (NEW_SCOPE, (("src", "Shipping.API"),), ()))

    def test_a_new_directory_a_saved_base_already_holds_is_still_a_new_component(self):
        """Why: a run that failed after saving the pkl leaves the base holding the files it added."""
        layout = self.layout | project("Shipping.API", 3)
        analysis = analysis_for(graph("csharp", layout))
        analysis.incremental_base_results = analysis_for(graph("csharp", layout))
        service = ClusteringService(repo_dir=Path("/repo"))
        added = [path for path in layout if "Shipping.API" in path]
        hierarchy = service.build_incremental_hierarchy(
            analysis, 2, self.spec, self.persisted, REPO, REPO / ".codeboarding", added
        )
        shipping = next(group for group in hierarchy.groups if group.previous_component_id == "")
        self.assertEqual(rule_of(scope_of(service.spec, ROOT_SCOPE_ID), shipping.group_id).origin, NEW_SCOPE)

    def test_a_single_new_file_nothing_claims_lands_in_the_loose_files(self):
        service, hierarchy = self._incremental(self.layout | {"src/Shipping/Ship.cs": ["Shipping.Ship"]})
        root = scope_of(service.spec, ROOT_SCOPE_ID)
        loose = next(rule for rule in root.rules if rule.is_fallback_only)
        self.assertEqual(loose.name, "Loose files in src")
        bucket = next(group for group in hierarchy.groups if group.group_id == loose.component_id)
        self.assertEqual(bucket.qualified_names, {"Shipping.Ship"})
        self.assertEqual([rule.origin for rule in root.rules if rule.origin == NEW_SCOPE], [])

    def test_a_retired_directory_leaves_no_group_and_no_rule(self):
        layout = {path: names for path, names in self.layout.items() if "Payment" not in path}
        self.assertIn("5", self.spec.scopes, "the baseline drafted the retired component's scope")
        service, hierarchy = self._incremental(layout)
        self.assertEqual([group.group_id for group in hierarchy.groups], ["1", "2", "3", "4"])
        self.assertTrue(hierarchy_differs(hierarchy, self.persisted))
        self.assertIsNone(scope_of(service.spec, ROOT_SCOPE_ID).rule("5"))
        self.assertNotIn("5", service.spec.scopes)

    def test_a_baseline_without_a_call_graph_cannot_be_built_on(self):
        analysis = analysis_for(graph("csharp", self.layout))
        analysis.incremental_base_results = StaticAnalysisResults()
        with self.assertRaisesRegex(IncrementalCacheMissingError, "call graph"):
            ClusteringService(repo_dir=Path("/repo")).build_incremental_hierarchy(
                analysis, 2, self.spec, self.persisted, REPO, REPO
            )

    def test_a_new_directory_in_a_scope_drawn_from_words_is_still_a_new_component(self):
        """No rule owns a prefix here, so the new files must be keyed by where they leave the old units."""
        rules = [ComponentRule("1", "Sink", terms=("sink",)), ComponentRule("2", "Logger", terms=("logger",))]
        spec = TreeSpec(scopes={ROOT_SCOPE_ID: ScopeSpec(ROOT_SCOPE_ID, rules, rung=FRONTIER)})
        old = {
            f"src/Serilog/Core/{name}.cs": [f"Serilog.Core.{name}", f"Serilog.Core.{name}.Emit()"]
            for name in ("FileSink", "ConsoleSink", "Logger", "LoggerConfiguration")
        }
        new = old | {
            f"src/Serilog/Sampling/{name}.cs": [f"Serilog.Sampling.{name}", f"Serilog.Sampling.{name}.IsEnabled()"]
            for name in ("LevelSampler", "SinkSampler", "LoggerSampler")
        }
        analysis = analysis_for(graph("csharp", new))
        analysis.incremental_base_results = analysis_for(graph("csharp", old))
        service = ClusteringService(repo_dir=Path("/repo"))
        hierarchy = service.build_incremental_hierarchy(analysis, 1, spec, {}, REPO, REPO)
        sampling = rule_of(scope_of(service.spec, ROOT_SCOPE_ID), "3")
        self.assertEqual((sampling.origin, sampling.prefixes), (NEW_SCOPE, (("src", "Serilog", "Sampling"),)))
        self.assertEqual(len(next(group for group in hierarchy.groups if group.group_id == "3").qualified_names), 6)

    def test_a_new_directory_whose_names_vote_elsewhere_is_still_a_new_component(self):
        """Its names carry ``Order``, which the Ordering rule owns; the directory still wins."""
        layout = self.layout | {
            f"src/Shipping/OrderShipment{i}.cs": [f"Shipping.OrderShipment{i}", f"Shipping.OrderShipment{i}.Run()"]
            for i in range(3)
        }
        service, hierarchy = self._incremental(layout)
        shipping = next(group for group in hierarchy.groups if group.previous_component_id == "")
        self.assertEqual(len(shipping.qualified_names), 6)
        rule = rule_of(scope_of(service.spec, ROOT_SCOPE_ID), shipping.group_id)
        self.assertEqual((rule.origin, rule.prefixes), (NEW_SCOPE, (("src", "Shipping"),)))

    def test_a_baseline_without_a_specification_cannot_be_built_on(self):
        analysis = analysis_for(graph("csharp", self.layout))
        analysis.incremental_base_results = StaticAnalysisResults()
        with self.assertRaisesRegex(IncrementalCacheMissingError, "tree specification"):
            ClusteringService(repo_dir=Path("/repo")).build_incremental_hierarchy(
                analysis, 2, TreeSpec(), self.persisted, REPO, REPO
            )

    def test_a_cold_static_analysis_cannot_be_built_on(self):
        with self.assertRaises(IncrementalCacheMissingError):
            ClusteringService(repo_dir=Path("/repo")).build_incremental_hierarchy(
                analysis_for(graph("csharp", self.layout)), 2, self.spec, self.persisted, REPO, REPO
            )


class TestIncrementalOnSplitsBelowTheTop(unittest.TestCase):
    @staticmethod
    def files(folder: str, *stems: str) -> dict[str, list[str]]:
        return {f"src/{folder}/{s}.cs": [f"X.{s}", *(f"X.{s}.m{i}()" for i in range(4))] for s in stems}

    def test_a_new_folder_beside_folders_whose_files_were_all_replaced_is_recorded_where_it_is(self):
        """Alpha/X and Alpha/Y keep their folders but every file is renamed; Alpha/Z is new. The
        baseline's X and Y still settle where Alpha's folders are, so Z is a rule of its own folder."""

        def layout(x: str, y: str, z: str | None = None) -> dict[str, list[str]]:
            folders = {"Beta": "Beta", "Alpha/X": x, "Alpha/Y": y} | ({"Alpha/Z": z} if z else {})
            out = {path: names for path, names in eshop().items() if "Basket.API" not in path}
            for folder, stem in folders.items():
                for i in range(3):
                    name = f"Pay.API.{folder.replace('/', '.')}.{stem}{i}"
                    out[f"src/Pay.API/{folder}/{stem}{i}.cs"] = [name] + [f"{name}.M{j}()" for j in range(6)]
            return out

        before, after = layout("Xa", "Ya"), layout("Xn", "Yn", "Zn")
        first = ClusteringService(repo_dir=REPO)
        base = first.build_full_hierarchy(analysis_for(graph("csharp", before)), max_depth=3)
        analysis = analysis_for(graph("csharp", after))
        analysis.incremental_base_results = analysis_for(graph("csharp", before))
        service = ClusteringService(repo_dir=REPO)
        hierarchy = service.build_incremental_hierarchy(
            analysis, 3, TreeSpec.from_dict(first.spec.to_dict()), persisted_from(base), REPO, REPO
        )
        box = next(group for group in hierarchy.groups if group.name == "Pay.API")
        alpha = next(
            scope
            for sid, scope in service.spec.scopes.items()
            if sid.startswith(box.group_id + ".") and any(rule.name == "X/" for rule in scope.rules)
        )
        added = [rule for rule in alpha.rules if rule.name not in ("X/", "Y/")]
        self.assertEqual([rule.prefixes for rule in added], [(("src", "Pay.API", "Alpha", "Z"),)])

    def test_a_part_whose_files_stop_declaring_anything_keeps_them(self):
        """C/ drew two classes; an update leaves it constants only. Nothing is replayed by a fold of
        live facts, so C/ keeps its files and A/'s split of files never loses them."""

        def layout(drawn: bool) -> dict[str, list[str]]:

            out = {path: names for path, names in eshop().items() if "Basket.API" not in path}
            out |= declares("src/Pay.API/A/Alpha.cs", "Pay.API.A.Alpha", 9) | declares(
                "src/Pay.API/A/Beta.cs", "Pay.API.A.Beta", 9
            )
            out |= declares("src/Pay.API/B/Gamma.cs", "Pay.API.B.Gamma", 6) | declares(
                "src/Pay.API/B/Delta.cs", "Pay.API.B.Delta", 6
            )
            if drawn:
                return (
                    out
                    | declares("src/Pay.API/C/Cfg.cs", "Pay.API.C.Cfg", 3)
                    | declares("src/Pay.API/C/Cfg2.cs", "Pay.API.C.Cfg2", 3)
                )
            return out | {
                "src/Pay.API/C/Cfg.cs": ["Pay.API.C.cfg_var"],
                "src/Pay.API/C/Cfg2.cs": ["Pay.API.C.cfg2_var"],
            }

        before = graph("csharp", layout(True), [("Pay.API.C.Cfg.M0()", "Pay.API.A.Alpha.M0()")])
        after = graph("csharp", layout(False), [("Pay.API.C.cfg_var", "Pay.API.A.Alpha.M0()")])
        first = ClusteringService(repo_dir=REPO)
        base = first.build_full_hierarchy(analysis_for(before), max_depth=3)
        _, hierarchy = update(first, base, before, after)
        box = next(group for group in hierarchy.groups if group.name == "Pay.API")
        assert box.children is not None
        below = sorted(path for child in box.children.groups for path in child.file_reasons)
        self.assertEqual(below, sorted(box.file_reasons))
        for child in box.children.groups:
            if child.children is not None:
                grand = sorted(path for g in child.children.groups for path in g.file_reasons)
                self.assertEqual(grand, sorted(child.file_reasons), f"{child.name} loses no file")

    def test_a_new_sub_folder_beside_loose_files_becomes_its_own_part(self):
        """Grpc/ has loose files (Base.cs) beside A/ and B/. They claim their folder only as a
        fallback, so a new Grpc/C/ is a new part, not more loose files."""
        loose, new = {"Grpc/Base.cs": 5}, {"Grpc/C/X.cs": 5, "Grpc/C/Y.cs": 5}
        before = graph("csharp", basket(**loose), BASKET_EDGES)
        after = graph("csharp", basket(**loose, **new), BASKET_EDGES)
        first = ClusteringService(repo_dir=REPO)
        _, hierarchy = update(first, first.build_full_hierarchy(analysis_for(before), max_depth=3), before, after)
        box = next(group for group in hierarchy.groups if group.name == "Basket.API")
        assert box.children is not None
        grpc_box = next(group for group in box.children.groups if group.name == "Grpc/")
        assert grpc_box.children is not None
        parts = {group.name: {Path(path).name for path in group.file_reasons} for group in grpc_box.children.groups}
        self.assertEqual(parts.get("C"), {"X.cs", "Y.cs"})
        self.assertEqual(parts.get("files in this folder"), {"Base.cs"})

    def test_a_later_file_in_a_tiny_folder_is_a_guest_and_never_shapes_its_hosts_split(self):
        """Tools/T.cs is a guest of Grpc/. Two files an update adds to Tools/ reach Grpc/ by the
        folder's fallback; when Grpc/ is split later they are guests too, not a Tools/ part."""
        layout = basket(**{"Tools/T2.cs": 6, "Tools/T3.cs": 6})
        before, after = graph("csharp", basket(), BASKET_EDGES), graph("csharp", layout, BASKET_EDGES)
        first = ClusteringService(repo_dir=REPO)
        base = first.build_full_hierarchy(analysis_for(before), max_depth=1)
        _, hierarchy = update(first, base, before, after)
        box = next(group for group in hierarchy.groups if group.name == "Basket.API")
        assert box.children is not None
        grpc = next(group for group in box.children.groups if group.name == "Grpc/")
        assert grpc.children is not None
        self.assertEqual(sorted(group.name for group in grpc.children.groups), ["A/", "B/"])

    def test_a_box_expanded_after_an_update_keeps_the_files_the_update_added_below_it(self):
        """The full run draws depth 1 and Basket.API is expanded once (its scopes are stored); an
        update at depth 1 adds Grpc/A/Loose.cs; expanding Basket.API again still shows it."""
        before = graph("csharp", basket(), BASKET_EDGES)
        after = graph("csharp", basket(**{"Grpc/A/Loose.cs": 5}), BASKET_EDGES)
        first = ClusteringService(repo_dir=REPO)
        base = first.build_full_hierarchy(analysis_for(before), max_depth=1)
        box_id = next(group.group_id for group in base.groups if group.name == "Basket.API")
        first.build_scope_hierarchy({"csharp": before}, 3, box_id, first.spec)
        service, _ = update(first, base, before, after, max_depth=1)
        expanded = ClusteringService(repo_dir=REPO).build_scope_hierarchy({"csharp": after}, 4, box_id, service.spec)

        def leaves(groups: list) -> set[str]:
            """Files of the deepest boxes, each opened box's children holding all of its files."""
            out: set[str] = set()
            for group in groups:
                if group.children is None:
                    out |= set(group.file_reasons)
                    continue
                below = leaves(group.children.groups)
                self.assertEqual(below, set(group.file_reasons), f"{group.name} loses a file")
                out |= below
            return out

        self.assertIn(str(REPO / "src/Basket.API/Grpc/A/Loose.cs"), leaves(expanded.groups))

    def test_an_update_never_moves_a_file_an_earlier_update_left_in_the_loose_files(self):
        """The first update adds a lone F/U.cs, which the loose files take; the second adds F/V.cs
        and F/W.cs. F/ existed already, so it gets no rule that would take U.cs along."""
        u, vw = {"F/U.cs": 5}, {"F/V.cs": 5, "F/W.cs": 5}
        graphs = [graph("csharp", basket(**{"L1.cs": 5, "L2.cs": 5, **extra})) for extra in ({}, u, u | vw)]
        first = ClusteringService(repo_dir=REPO)
        base = first.build_full_hierarchy(analysis_for(graphs[0]), max_depth=3)
        second, middle = update(first, base, graphs[0], graphs[1])
        _, last = update(second, middle, graphs[1], graphs[2])

        def holder(scope: ClusterScopeResult) -> str:
            """The deepest box holding F/U.cs."""
            path = str(REPO / "src/Basket.API/F/U.cs")
            group = next(group for group in scope.groups if path in group.file_reasons)
            return holder(group.children) if group.children else group.group_id

        self.assertEqual(holder(last), holder(middle))

    def test_a_new_file_the_loose_files_would_catch_still_follows_its_links(self):
        """Once a split of files has loose files, their fallback must not keep new files from their links."""
        old = self.files("conv", "DocxReader", "DocxWriter", "PdfReader", "PdfWriter", "Notes")
        key = lambda stem: ("src", "conv", f"{stem}.cs")  # noqa: E731
        rules = [
            ComponentRule("1", "docx files", prefixes=(key("DocxReader"), key("DocxWriter")), origin=NAMES),
            ComponentRule("2", "pdf files", prefixes=(key("PdfReader"), key("PdfWriter")), origin=NAMES),
            ComponentRule("3", "Loose files in src.conv", fallback_prefixes=(("src", "conv"),), origin="loose"),
        ]
        spec = TreeSpec(scopes={ROOT_SCOPE_ID: ScopeSpec(ROOT_SCOPE_ID, rules, rung=NAMES)})
        new = old | self.files("conv", "PdfOutline", "Scratch")
        analysis = analysis_for(graph("csharp", new, [("X.PdfOutline.m0()", "X.PdfReader.m0()")]))
        analysis.incremental_base_results = analysis_for(graph("csharp", old))
        service = ClusteringService(repo_dir=REPO)
        hierarchy = service.build_incremental_hierarchy(analysis, 1, spec, {}, REPO, REPO)
        root = scope_of(service.spec, ROOT_SCOPE_ID)
        self.assertIn(key("PdfOutline"), rule_of(root, "2").prefixes, "a linked new file joins by its key")
        self.assertEqual(
            [rule.origin for rule in root.rules], [NAMES, NAMES, "loose"], "no folder rule, no second loose"
        )
        self.assertTrue(rule_of(root, "3").is_fallback_only, "an unlinked new file leaves the loose files a fallback")
        loose = next(group for group in hierarchy.groups if group.group_id == "3")
        self.assertEqual({name.split(".")[1] for name in loose.qualified_names}, {"Notes", "Scratch"})

    def one_part_left(self) -> tuple[dict[str, list[str]], dict[str, list[str]], TreeSpec]:
        """app/ was split into a/ and b/; every file of b/ has since been deleted."""
        old = self.files("app/a", "A1", "A2", "A3") | self.files("app/b", "B1", "B2", "B3")
        new = self.files("app/a", "A1", "A2", "A3")
        spec = TreeSpec(
            scopes={
                ROOT_SCOPE_ID: ScopeSpec(
                    ROOT_SCOPE_ID, [ComponentRule("1", "app", prefixes=(("src", "app"),))], rung=FRONTIER
                ),
                "1": ScopeSpec(
                    "1",
                    [
                        ComponentRule("1.1", "a/", prefixes=(("src", "app", "a"),), origin=FOLDERS),
                        ComponentRule("1.2", "b/", prefixes=(("src", "app", "b"),), origin=FOLDERS),
                    ],
                    rung=FOLDERS,
                ),
            }
        )
        return old, new, spec

    def test_a_split_left_with_one_part_after_an_update_closes(self):
        old, new, spec = self.one_part_left()
        for max_depth in (2, 1):
            analysis = analysis_for(graph("csharp", new))
            analysis.incremental_base_results = analysis_for(graph("csharp", old))
            service = ClusteringService(repo_dir=REPO)
            hierarchy = service.build_incremental_hierarchy(
                analysis, max_depth, TreeSpec.from_dict(spec.to_dict()), {}, REPO, REPO
            )
            self.assertTrue(scope_of(service.spec, "1").is_leaf, f"max_depth={max_depth}")
            app = next(group for group in hierarchy.groups if group.group_id == "1")
            self.assertEqual((app.expandable, app.children), (False, None), f"max_depth={max_depth}")

    def test_a_split_left_with_one_part_closes_when_expanded_on_demand(self):
        """No baseline here: the box is read against today's files all the same."""
        _, new, spec = self.one_part_left()
        service = ClusteringService(repo_dir=REPO)
        self.assertEqual(service.build_scope_hierarchy({"csharp": graph("csharp", new)}, 1, "1", spec).groups, [])
        self.assertTrue(scope_of(service.spec, "1").is_leaf)
        _, new, spec = self.one_part_left()
        top = ClusteringService(repo_dir=REPO).build_scope_hierarchy(
            {"csharp": graph("csharp", new)}, 1, ROOT_SCOPE_ID, spec
        )
        self.assertFalse(next(group for group in top.groups if group.group_id == "1").expandable)


class TestFullHierarchyOverPrevious(unittest.TestCase):
    """A full run drafts afresh, then gives each drafted component the id of the previous one it continues."""

    def setUp(self):
        first = ClusteringService(repo_dir=REPO)
        self.baseline = first.build_full_hierarchy(analysis_for(graph("csharp", eshop())), max_depth=2)
        self.previous = persisted_from(self.baseline)
        self.spec = TreeSpec.from_dict(first.spec.to_dict())

    def _rebuild(
        self, layout: dict[str, list[str]], previous: dict[str, AnalysisInsights] | None = None
    ) -> tuple[ClusteringService, ClusterScopeResult]:
        service = ClusteringService(repo_dir=REPO)
        hierarchy = service.build_full_hierarchy(
            analysis_for(graph("csharp", layout)), 2, self.previous if previous is None else previous, self.spec
        )
        return service, hierarchy

    @staticmethod
    def _ids_by_rule_name(service: ClusteringService) -> dict[str, str]:
        return {rule.name: rule.component_id for rule in scope_of(service.spec, ROOT_SCOPE_ID).rules}

    def test_an_unchanged_tree_continues_every_component_under_its_id(self):
        service, hierarchy = self._rebuild(eshop())
        self.assertFalse(hierarchy_differs(hierarchy, self.previous))
        previous_ids = {c.component_id for scope in self.previous.values() for c in scope.components}
        self.assertEqual(service.carried_from, {component_id: component_id for component_id in previous_ids})

    def test_ids_follow_the_code_when_the_size_order_changes(self):
        """Ordering keeps 12 of its 23 files and Catalog grows from 8 to 14: drafted alone, Catalog would be 1."""
        layout = {
            path: names
            for path, names in eshop().items()
            if "Ordering.Domain" not in path and "OrderProcessor" not in path
        } | project("Catalog.API", 14, "Model", "Apis")
        drafted = ClusteringService(repo_dir=REPO)
        drafted.build_full_hierarchy(analysis_for(graph("csharp", layout)), max_depth=2)
        self.assertEqual(self._ids_by_rule_name(drafted)["Catalog.API"], "1")
        service, _ = self._rebuild(layout)
        ids = self._ids_by_rule_name(service)
        self.assertEqual((ids["Ordering.API"], ids["Catalog.API"]), ("1", "2"))

    def test_a_new_component_never_takes_an_id_the_previous_scope_retired(self):
        scope_of(self.spec, ROOT_SCOPE_ID).last_id = 9
        service, hierarchy = self._rebuild(eshop() | project("Shipping.API", 6))
        [new] = [group for group in hierarchy.groups if group.group_id not in service.carried_from]
        self.assertEqual(new.group_id, "10")
        self.assertEqual(scope_of(service.spec, ROOT_SCOPE_ID).last_id, 10)

    def test_a_component_that_kept_less_than_half_its_code_starts_over(self):
        layout = {path: names for path, names in eshop().items() if "Webhooks" not in path or path.endswith("0.cs")}
        service, _ = self._rebuild(layout)
        webhooks = next(
            component
            for component in self.previous[ROOT_SCOPE_ID].components
            if "Webhook" in str(component.file_methods[0].file_path)
        )
        self.assertNotIn(webhooks.component_id, service.carried_from.values())

    def test_only_an_id_issued_under_its_scope_is_continued(self):
        """``legacy.1`` would take ``1`` from the component that holds it, and ``²`` would crash the run."""
        previous = persisted_from(self.baseline)
        first, second, third, fourth = previous[ROOT_SCOPE_ID].components[:4]
        self.assertEqual(first.component_id, "1")
        second.component_id, third.component_id, fourth.component_id = "legacy.1", "²", "legacy_component_1"
        service, hierarchy = self._rebuild(eshop(), previous)
        ids = [group.group_id for group in hierarchy.groups]
        self.assertEqual(len(ids), len(set(ids)), ids)
        self.assertEqual(service.carried_from["1"], "1")
        self.assertFalse({"legacy.1", "²", "legacy_component_1"} & set(service.carried_from.values()))

    def test_children_lifted_into_an_absorbed_root_keep_the_ids_they_were_saved_under(self):
        """Config draws no callable, so the root holds Ordering.API alone and the save lifts its children into it."""
        config = {f"src/Config/Settings{i}.cs": [f"Config.Settings{i}.Value_var"] for i in range(6)}
        layout = project("Ordering.API", 12, "Apis", "Application") | config
        first = ClusteringService(repo_dir=REPO)
        saved = persisted_from(first.build_full_hierarchy(analysis_for(graph("csharp", layout)), max_depth=2))
        root = saved.pop(ROOT_SCOPE_ID)
        self.assertEqual(absorb_single_child_components(root, saved), ["1"])
        first.spec.reroot(["1"])
        service = ClusteringService(repo_dir=REPO)
        service.build_full_hierarchy(analysis_for(graph("csharp", layout)), 2, {ROOT_SCOPE_ID: root}, first.spec)
        # The lone component takes a fresh id; its children keep theirs, which absorption lifts back onto the root.
        self.assertEqual(service.carried_from, {"3.1": "1", "3.2": "2"})

    def test_id_overlap_weighs_each_file_by_its_members(self):
        old = {("a.py", "a.f"), ("a.py", "a.g"), ("b.py", "b.f")}
        self.assertEqual(file_overlap(old, old), 1.0)
        self.assertEqual(file_overlap({("c.py", "c.f")}, old), 0.0)
        # A respelled qualified name in the same file is still the same file's code, so the id continues.
        self.assertEqual(file_overlap({("a.py", "A.f"), ("a.py", "A.g"), ("b.py", "B.f")}, old), 1.0)

    def test_code_added_to_a_shared_file_does_not_make_a_split_off_part_continue_the_old_component(self):
        old = {("a.py", "a.f")} | {("b.py", f"b.f{i}") for i in range(4)}
        # The part that kept a.py and grew it to 10 members holds a fifth of the old code.
        grown = {("a.py", f"a.f{i}") for i in range(10)}
        self.assertEqual(file_overlap(grown, old), 1 / 14)
        self.assertEqual(file_overlap({("b.py", f"b.f{i}") for i in range(4)}, old), 4 / 5)

    def test_a_first_expansion_numbers_its_children_from_one(self):
        """A depth-1 run drafts depth-2 rules it never builds; they must not push the first built children's ids up."""
        shallow = ClusteringService(repo_dir=REPO)
        baseline = shallow.build_full_hierarchy(analysis_for(graph("csharp", eshop())), max_depth=1)
        spec = TreeSpec.from_dict(shallow.spec.to_dict())
        service = ClusteringService(repo_dir=REPO)
        hierarchy = service.build_full_hierarchy(
            analysis_for(graph("csharp", eshop())), 2, persisted_from(baseline), spec
        )
        children = {group.group_id: group.children.groups for group in hierarchy.groups if group.children is not None}
        self.assertTrue(any(children.values()))
        for parent_id, groups in children.items():
            if groups:
                self.assertEqual(min(int(child.group_id.rpartition(".")[2]) for child in groups), 1, parent_id)

    def test_only_built_components_continue_previous_ones(self):
        service = ClusteringService(repo_dir=REPO)
        hierarchy = service.build_full_hierarchy(analysis_for(graph("csharp", eshop())), 1, self.previous, self.spec)
        self.assertEqual(set(service.carried_from), {group.group_id for group in hierarchy.groups})


class TestScopeHierarchy(unittest.TestCase):
    def setUp(self):
        self.graph = graph("csharp", eshop())
        first = ClusteringService(repo_dir=Path("/repo"))
        self.hierarchy = first.build_full_hierarchy(analysis_for(self.graph), max_depth=1)
        self.spec = first.spec

    def _scope(self, component_id: str) -> ClusterScopeResult:
        return ClusteringService(repo_dir=Path("/repo")).build_scope_hierarchy(
            {"csharp": self.graph}, 1, component_id, self.spec
        )

    def test_a_component_replays_its_folders(self):
        scope = self._scope("1")
        self.assertEqual([group.group_id for group in scope.groups], ["1.1", "1.2", "1.3"])

    def test_a_partial_run_holds_the_units_a_full_run_placed_data_only_files_included(self):
        graph_with_consts = graph(
            "csharp", eshop() | {"src/Ordering.API/Apis/consts.cs": ["Ordering.API.Apis.limits_var"]}
        )
        first = ClusteringService(repo_dir=Path("/repo"))
        full = first.build_full_hierarchy(analysis_for(graph_with_consts), max_depth=2)
        partial = ClusteringService(repo_dir=Path("/repo")).build_scope_hierarchy(
            {"csharp": graph_with_consts}, 1, "1", first.spec
        )
        assert full.groups[0].children is not None
        self.assertEqual(
            [(g.group_id, sorted(g.cluster_ids)) for g in partial.groups],
            [(g.group_id, sorted(g.cluster_ids)) for g in full.groups[0].children.groups],
        )

    def test_a_small_component_comes_back_without_groups(self):
        self.assertEqual(self._scope("4").groups, [])


class TestRerootIndexes(unittest.TestCase):
    def test_rejects_group_id_collision(self):
        child_scope = ClusterScopeResult(scope_id="1.1", groups=[ClusterGroup(group_id="1.1.2", cluster_ids=[2])])
        hierarchy = ClusterScopeResult(
            scope_id="root",
            groups=[
                ClusterGroup(group_id="1.1", cluster_ids=[1], children=child_scope),
                ClusterGroup(group_id="1.2", cluster_ids=[3]),
            ],
        )
        with self.assertRaisesRegex(ValueError, "duplicate clustering group ID '1.2'"):
            hierarchy.reroot_indexes(["1.1"])

    def test_rejects_scope_id_collision(self):
        hierarchy = ClusterScopeResult(scope_id="root")
        hierarchy.preclustered_scopes = {
            "1.1.2": ClusterScopeResult(scope_id="1.1.2"),
            "1.2": ClusterScopeResult(scope_id="1.2"),
        }
        with self.assertRaisesRegex(ValueError, "duplicate clustering scope ID '1.2'"):
            hierarchy.reroot_indexes(["1.1"])

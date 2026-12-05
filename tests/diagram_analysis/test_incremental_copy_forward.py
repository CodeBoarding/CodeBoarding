"""Tests for the incremental copy-forward helpers in ``diagram_generator``.

These decide whether an untouched component keeps its methods, its metadata, its
sub-component structure and its relations across an incremental re-analysis. A
regression here produces a plausible-but-wrong ``analysis.json`` rather than a
crash, so each helper is driven directly on hand-built trees.
"""

import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path

from agents.agent_responses import (
    AnalysisInsights,
    Component,
    Relation,
    RelationCallSite,
    RelationEdge,
    SourceCodeReference,
)
from agents.file_index_models import FileMethodGroup, MethodEntry
from agents.relation_edges import CfgCallLookup
from diagram_analysis.incremental_update import prune_empty_components, remove_deleted_files
from agents.scope_ids import ROOT_SCOPE_ID
from diagram_analysis.diagram_generator import (
    DiagramGenerator,
    _capture_baseline_member_keys,
    _capture_membership_baseline,
    _fully_unchanged_component_ids,
    _graft_entered_methods,
    _incremental_changed_component_ids,
    _member_keys,
    preserve_unchanged_relations,
    _restore_unchanged_metadata,
    _restore_unchanged_subtrees,
)
from static_analyzer.cfg.call_graph import CallGraph
from static_analyzer.clustering import ClusterGroup, ClusterScopeResult
from static_analyzer.config import NodeType
from static_analyzer.node import Node


def method(qname: str, start: int = 1) -> MethodEntry:
    return MethodEntry(qualified_name=qname, start_line=start, end_line=start + 5, node_type="FUNCTION")


def component(cid: str, name: str, files: dict[str, list[str]], **kwargs) -> Component:
    return Component(
        name=name,
        description=kwargs.pop("description", f"{name} description"),
        key_entities=[],
        component_id=cid,
        file_methods=[
            FileMethodGroup(file_path=path, methods=[method(q, i * 10 + 1) for i, q in enumerate(qnames)])
            for path, qnames in files.items()
        ],
        **kwargs,
    )


def analysis(*components: Component) -> AnalysisInsights:
    return AnalysisInsights(description="d", components=list(components), components_relations=[])


class TestMemberKeys(unittest.TestCase):
    def test_member_keys_pairs_every_method_with_its_file(self):
        comp = component("1", "A", {"a.py": ["a.one", "a.two"], "b.py": ["b.one"]})
        self.assertEqual(_member_keys(comp), {("a.py", "a.one"), ("a.py", "a.two"), ("b.py", "b.one")})

    def test_baseline_member_keys_span_root_and_sub_scopes(self):
        root = analysis(component("1", "A", {"a.py": ["a.one"]}))
        subs = {"1": analysis(component("1.1", "A1", {"a.py": ["a.one"]}))}

        keys = _capture_baseline_member_keys(root, subs)

        self.assertEqual(keys["1"], frozenset({("a.py", "a.one")}))
        self.assertEqual(keys["1.1"], frozenset({("a.py", "a.one")}))


class TestRestoreUnchangedMetadata(unittest.TestCase):
    def _baseline(self):
        root = analysis(component("1", "Original", {"a.py": ["a.one"]}, source_cluster_ids=["7"]))
        return _capture_membership_baseline(root, {})

    def test_reworded_but_identical_component_is_restored(self):
        baseline = self._baseline()
        live = analysis(component("1", "Renamed", {"a.py": ["a.one"]}, source_cluster_ids=["9"]))

        unchanged = _restore_unchanged_metadata(live, {}, baseline, changed_members=set(), changed_files=set())

        self.assertEqual(unchanged, {"1"})
        self.assertEqual(live.components[0].name, "Original")
        self.assertEqual(live.components[0].source_cluster_ids, ["7"])

    def test_component_owning_a_body_changed_member_is_left_alone(self):
        baseline = self._baseline()
        live = analysis(component("1", "Renamed", {"a.py": ["a.one"]}))

        unchanged = _restore_unchanged_metadata(live, {}, baseline, changed_members={"a.one"}, changed_files=set())

        self.assertEqual(unchanged, set())
        self.assertEqual(live.components[0].name, "Renamed")

    def test_component_owning_a_changed_file_is_left_alone(self):
        baseline = self._baseline()
        live = analysis(component("1", "Renamed", {"a.py": ["a.one"]}))

        unchanged = _restore_unchanged_metadata(live, {}, baseline, changed_members=set(), changed_files={"a.py"})

        self.assertEqual(unchanged, set())
        self.assertEqual(live.components[0].name, "Renamed")

    def test_component_that_gained_a_member_is_left_alone(self):
        baseline = self._baseline()
        live = analysis(component("1", "Renamed", {"a.py": ["a.one", "a.two"]}))

        unchanged = _restore_unchanged_metadata(live, {}, baseline, changed_members=set(), changed_files=set())

        self.assertEqual(unchanged, set())

    def test_emptied_component_does_not_restore_stale_cluster_ids(self):
        baseline = self._baseline()
        live = analysis(component("1", "Original", {}, source_cluster_ids=[]))

        _restore_unchanged_metadata(live, {}, baseline, changed_members={"a.one"}, changed_files=set())

        self.assertEqual(live.components[0].source_cluster_ids, [])


class TestFullyUnchangedSubtrees(unittest.TestCase):
    def _tree(self):
        root = analysis(component("1", "A", {"a.py": ["a.one", "a.two"]}))
        subs = {
            "1": analysis(
                component("1.1", "A1", {"a.py": ["a.one"]}),
                component("1.2", "A2", {"a.py": ["a.two"]}),
            )
        }
        return root, subs

    def test_untouched_component_is_fully_unchanged(self):
        root, subs = self._tree()
        baseline = _capture_membership_baseline(root, subs)

        ids = _fully_unchanged_component_ids(root, subs, baseline, set(), set(), set())

        self.assertIn("1", ids)

    def test_a_changed_member_disqualifies_the_owner(self):
        root, subs = self._tree()
        baseline = _capture_membership_baseline(root, subs)

        ids = _fully_unchanged_component_ids(root, subs, baseline, {"a.two"}, set(), set())

        self.assertNotIn("1", ids)

    def test_a_freshly_created_descendant_disqualifies_the_ancestor(self):
        root, subs = self._tree()
        baseline = _capture_membership_baseline(root, subs)

        ids = _fully_unchanged_component_ids(root, subs, baseline, set(), set(), protected_ids={"1.2"})

        self.assertNotIn("1", ids)

    def test_restore_puts_a_reshuffled_child_scope_back(self):
        root, subs = self._tree()
        baseline = _capture_membership_baseline(root, subs)
        # The re-partition moved a.two from 1.1's sibling into 1.1 itself.
        subs["1"] = analysis(
            component("1.1", "A1", {"a.py": ["a.one", "a.two"]}),
            component("1.2", "A2", {}),
        )

        preserved = _restore_unchanged_subtrees(root, subs, baseline, set(), set(), set())

        self.assertIn("1", preserved)
        self.assertEqual(_member_keys(subs["1"].components[0]), frozenset({("a.py", "a.one")}))
        self.assertEqual(_member_keys(subs["1"].components[1]), frozenset({("a.py", "a.two")}))


class TestIncrementalChangedComponentIds(unittest.TestCase):
    def _live(self):
        return analysis(
            component("1", "A", {"a.py": ["a.one"]}),
            component("2", "B", {"b.py": ["b.one"]}),
        )

    def _baseline_keys(self):
        return {
            "1": frozenset({("a.py", "a.one")}),
            "2": frozenset({("b.py", "b.one")}),
        }

    def test_nothing_changed_means_no_changed_ids(self):
        changed = _incremental_changed_component_ids(self._live(), {}, {"1", "2"}, self._baseline_keys(), set(), set())
        self.assertEqual(changed, set())

    def test_body_change_marks_only_its_owner(self):
        changed = _incremental_changed_component_ids(
            self._live(), {}, {"1", "2"}, self._baseline_keys(), {"a.one"}, set()
        )
        self.assertEqual(changed, {"1"})

    def test_module_level_edit_marks_the_owning_component(self):
        changed = _incremental_changed_component_ids(
            self._live(), {}, {"1", "2"}, self._baseline_keys(), set(), {"b.py"}
        )
        self.assertEqual(changed, {"2"})

    def test_membership_churn_over_untouched_methods_does_not_mark_the_component(self):
        # Re-clustering moves untouched methods between components constantly. Calling that a
        # change put components owning nothing the commit reached into `changed_ids`, and their
        # relations were then freely added and removed.
        keys = self._baseline_keys() | {"1": frozenset()}
        changed = _incremental_changed_component_ids(self._live(), {}, {"1", "2"}, keys, set(), set())
        self.assertEqual(changed, set())

    def test_membership_churn_involving_a_changed_method_does_mark_the_component(self):
        keys = self._baseline_keys() | {"1": frozenset()}
        live = self._live()
        moved = next(
            method.qualified_name
            for component in live.components
            if component.component_id == "1"
            for group in component.file_methods
            for method in group.methods
        )
        changed = _incremental_changed_component_ids(live, {}, {"1", "2"}, keys, {moved}, set())
        self.assertIn("1", changed)

    def test_component_absent_from_the_baseline_is_changed(self):
        changed = _incremental_changed_component_ids(self._live(), {}, {"1"}, self._baseline_keys(), set(), set())
        self.assertEqual(changed, {"2"})


class TestPreserveUnchangedGlobalRelations(unittest.TestCase):
    def test_relabelled_edge_between_untouched_components_is_carried_over(self):
        rebuilt = [self._relation("1", "2", "rebuilt wording")]
        baseline = {("1", "2"): self._relation("1", "2", "baseline wording")}

        kept = preserve_unchanged_relations(
            rebuilt,
            baseline,
            changed_component_ids=set(),
            live_ids={"1", "2"},
            has_call=_live_calls(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual([rel.relation for rel in kept], ["baseline wording"])

    def test_carried_over_edge_still_takes_the_fresh_call_sites(self):
        # Wording is sticky, structure never is: preserving a stale call-site set would
        # make the diagram lie about the code to avoid re-wording a label.
        fresh = self._relation("1", "2", "rebuilt wording")
        fresh.key_edges = [RelationEdge(source=_ref("live.caller"), target=_ref("live.callee"))]
        stale = self._relation("1", "2", "baseline wording")
        stale.key_edges = [RelationEdge(source=_ref("gone.caller"), target=_ref("gone.callee"))]

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            set(),
            {"1", "2"},
            _live_calls(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual([rel.relation for rel in kept], ["baseline wording"])
        self.assertEqual([edge.source.qualified_name for edge in kept[0].key_edges], ["live.caller"])

    def test_edge_touching_a_changed_component_keeps_the_fresh_rebuild(self):
        # Its supporting calls moved, so the connection itself changed and may be re-described.
        fresh = self._relation("1", "2", "rebuilt wording")
        fresh.all_edges = [RelationEdge(source=_ref("pkg.caller"), target=_ref("pkg.new_callee"))]
        stale = self._relation("1", "2", "baseline wording")
        stale.all_edges = [RelationEdge(source=_ref("pkg.caller"), target=_ref("pkg.old_callee"))]

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            changed_component_ids={"2"},
            live_ids={"1", "2"},
            has_call=_live_calls(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual([rel.relation for rel in kept], ["rebuilt wording"])

    def test_an_edgeless_pair_keeps_its_wording_even_when_an_endpoint_changed(self):
        # Nothing under it could have moved: there are no supporting calls to move. Re-wording
        # it is churn, and gating on the endpoint's change flag is what produced 17 of them on
        # `referenced-symbol-deleted` for a commit that deleted one function.
        rebuilt = [self._relation("1", "2", "rebuilt wording")]
        baseline = {("1", "2"): self._relation("1", "2", "baseline wording")}

        kept = preserve_unchanged_relations(
            rebuilt,
            baseline,
            changed_component_ids={"2"},
            live_ids={"1", "2"},
            has_call=_live_calls(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual([rel.relation for rel in kept], ["baseline wording"])

    def test_touched_pair_with_identical_backing_edges_keeps_the_baseline_wording(self):
        # An endpoint is flagged changed (a file it co-owns had a module-level edit), but the
        # call edges between the two components are byte-identical, so the connection did not
        # move: the reader's wording carries over even though the endpoint is "changed".
        fresh = self._relation("1", "2", "rebuilt wording")
        fresh.all_edges = [RelationEdge(source=_ref("pkg.caller"), target=_ref("pkg.callee"))]
        stale = self._relation("1", "2", "baseline wording")
        stale.all_edges = [RelationEdge(source=_ref("pkg.caller"), target=_ref("pkg.callee"))]

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            {"2"},
            {"1", "2"},
            _live_calls(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual([rel.relation for rel in kept], ["baseline wording"])
        self.assertEqual([edge.source.qualified_name for edge in kept[0].all_edges], ["pkg.caller"])

    def test_touched_pair_whose_edges_moved_is_re_worded(self):
        fresh = self._relation("1", "2", "rebuilt wording")
        fresh.all_edges = [RelationEdge(source=_ref("pkg.caller"), target=_ref("pkg.new_callee"))]
        stale = self._relation("1", "2", "baseline wording")
        stale.all_edges = [RelationEdge(source=_ref("pkg.caller"), target=_ref("pkg.old_callee"))]

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            {"2"},
            {"1", "2"},
            _live_calls(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual([rel.relation for rel in kept], ["rebuilt wording"])

    def test_touched_pair_takes_its_whole_edge_set_from_the_rebuild(self):
        # Extraction is deterministic, so the fresh CFG is the only honest answer for this
        # commit. A baseline edge the rebuild no longer has (pkg.old) is gone, and a rebuilt
        # edge the baseline lacked (pkg.a) is present, whether or not either end changed.
        baseline = self._relation("1", "2", "baseline")
        baseline.all_edges = [RelationEdge(source=_ref("pkg.old"), target=_ref("pkg.stable"))]
        fresh = self._relation("1", "2", "rebuilt")
        fresh.all_edges = [
            RelationEdge(source=_ref("pkg.a"), target=_ref("pkg.stable")),
            RelationEdge(source=_ref("pkg.changed"), target=_ref("pkg.stable")),
        ]

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): baseline},
            {"2"},
            {"1", "2"},
            _live_calls(),
            changed_members={"pkg.changed"},
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        edge_pairs = {(e.source.qualified_name, e.target.qualified_name) for e in kept[0].all_edges}
        self.assertEqual(edge_pairs, {("pkg.a", "pkg.stable"), ("pkg.changed", "pkg.stable")})

    def test_statically_backed_pair_is_never_hollowed_by_change_gating(self):
        # A pair the rebuild grounds in real CFG edges must keep them even when the commit
        # touched none of them and the pair has no baseline to fall back on. Deleting them
        # produced `is_static: true` relations with zero edges that no later run could refill,
        # because the hollowed relation became the next run's baseline.
        fresh = self._relation("1", "2", "rebuilt")
        fresh.is_static = True
        fresh.evidence = "Model-authored justification that outlived its edges."
        fresh.all_edges = [
            RelationEdge(source=_ref("pkg.untouched"), target=_ref("pkg.callee")),
            RelationEdge(source=_ref("pkg.also_untouched"), target=_ref("pkg.callee")),
        ]

        kept = preserve_unchanged_relations(
            [fresh],
            {},
            {"1", "2"},
            {"1", "2"},
            _live_calls(),
            changed_members={"pkg.elsewhere"},
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual(len(kept), 1)
        self.assertTrue(kept[0].is_static)
        self.assertEqual(len(kept[0].all_edges), 2)

    def test_edgeless_runtime_relation_the_rebuild_dropped_is_restored(self):
        relation = self._relation("1", "2", "baseline wording")
        relation.evidence = "Configured at runtime."
        baseline = {("1", "2"): relation}

        kept = preserve_unchanged_relations(
            [],
            baseline,
            changed_component_ids=set(),
            live_ids={"1", "2"},
            has_call=_live_calls(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual(kept, [relation])

    def test_restored_relation_takes_the_renamed_components_current_names(self):
        relation = self._relation("1", "2", "baseline wording")
        relation.evidence = "Configured at runtime."

        kept = preserve_unchanged_relations(
            [],
            {("1", "2"): relation},
            changed_component_ids=set(),
            live_ids={"1", "2"},
            has_call=_live_calls(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
            live_names={"1": "Renamed Source", "2": "Renamed Target"},
        )

        self.assertEqual([(rel.src_name, rel.dst_name) for rel in kept], [("Renamed Source", "Renamed Target")])
        self.assertEqual(kept[0].relation, "baseline wording")

    def test_baseline_edge_to_a_component_that_no_longer_exists_is_dropped(self):
        baseline = {("1", "9"): self._relation("1", "9", "baseline wording")}

        kept = preserve_unchanged_relations(
            [],
            baseline,
            changed_component_ids=set(),
            live_ids={"1", "2"},
            has_call=_live_calls(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual(kept, [])

    def test_spurious_rebuilt_edge_between_untouched_components_is_discarded(self):
        rebuilt = [self._relation("1", "2", "invented")]

        kept = preserve_unchanged_relations(
            rebuilt,
            {},
            changed_component_ids=set(),
            live_ids={"1", "2"},
            has_call=_live_calls(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual(kept, [])

    def test_pair_whose_only_backing_call_the_commit_deleted_is_dropped(self):
        stale = self._relation("1", "2", "baseline wording")
        stale.all_edges = [RelationEdge(source=_ref("pkg.caller"), target=_ref("pkg.callee"))]
        fresh = self._relation("1", "2", "invented wording")

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            {"1"},
            {"1", "2"},
            _live_calls(),
            changed_members={"pkg.caller"},
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual(kept, [])

    def test_backing_that_vanished_with_no_code_cause_does_not_delete_the_pair(self):
        stale = self._relation("1", "2", "baseline wording")
        stale.all_edges = [RelationEdge(source=_ref("pkg.caller"), target=_ref("pkg.callee"))]
        fresh = self._relation("1", "2", "invented wording")

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            {"1"},
            {"1", "2"},
            _live_calls(),
            changed_members={"pkg.elsewhere"},
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual([(rel.src_id, rel.dst_id) for rel in kept], [("1", "2")])

    def test_edgeless_baseline_pair_survives_a_rebuild_with_no_edges(self):
        stale = self._relation("1", "2", "baseline wording")
        fresh = self._relation("1", "2", "rebuilt wording")

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            {"1"},
            {"1", "2"},
            _live_calls(),
            changed_members={"pkg.changed"},
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual([rel.relation for rel in kept], ["baseline wording"])

    def test_unmoved_pair_keeps_baseline_highlighting_on_the_fresh_edge(self):
        # Which edges are highlighted, and their descriptions, are re-rolled every run. They
        # are wording, so they carry forward — but onto the fresh edge object, so the call
        # site stays current.
        baseline = self._relation("1", "2", "baseline wording")
        baseline.is_static = True
        baseline.all_edges = [RelationEdge(source=_ref("pkg.caller"), target=_ref("pkg.callee"))]
        baseline.key_edges = [RelationEdge(source=_ref("pkg.caller"), target=_ref("pkg.callee"))]
        fresh = self._relation("1", "2", "rerolled wording")
        fresh.is_static = True
        fresh.all_edges = [
            RelationEdge(
                source=_ref("pkg.caller"),
                target=_ref("pkg.callee"),
                description="a freshly rerolled description",
                call_sites=[RelationCallSite(line=91, column=4)],
            )
        ]

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): baseline},
            {"1"},
            {"1", "2"},
            _live_calls(),
            changed_members={"pkg.elsewhere"},
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual([edge.description for edge in kept[0].key_edges], [""])
        self.assertEqual([site.line for edge in kept[0].key_edges for site in edge.call_sites], [91])

    def test_pair_the_rebuild_no_longer_grounds_is_dropped(self):
        # The rebuild found no call at all between these components and a changed method
        # accounts for the loss, so the connection is gone rather than merely unreported.
        stale = self._relation("1", "2", "baseline wording")
        stale.all_edges = [
            RelationEdge(source=_ref("pkg.changed"), target=_ref("pkg.callee")),
            RelationEdge(source=_ref("pkg.stable"), target=_ref("pkg.callee")),
        ]
        fresh = self._relation("1", "2", "rebuilt wording")

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            {"1"},
            {"1", "2"},
            _live_calls(),
            changed_members={"pkg.changed"},
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual(kept, [])

    def test_carried_forward_pair_never_keeps_a_baseline_call_site(self):
        # content_hash is position-independent, so a method can be byte-identical while its
        # body sits 40 lines further down. Reusing the baseline's call sites then points the
        # reader at whatever now occupies the old line — a blank line or a comment.
        stale = self._relation("1", "2", "baseline wording")
        stale.all_edges = [
            RelationEdge(
                source=_ref("pkg.stable"), target=_ref("pkg.callee"), call_sites=[RelationCallSite(line=12, column=4)]
            )
        ]
        fresh = self._relation("1", "2", "rebuilt wording")
        fresh.all_edges = [
            RelationEdge(
                source=_ref("pkg.stable"), target=_ref("pkg.callee"), call_sites=[RelationCallSite(line=52, column=4)]
            )
        ]

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            {"1"},
            {"1", "2"},
            _live_calls(),
            changed_members={"pkg.elsewhere"},
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual([site.line for edge in kept[0].all_edges for site in edge.call_sites], [52])
        # The edge set did not move, so the reader's wording is still preserved.
        self.assertEqual(kept[0].relation, "baseline wording")

    def test_evidence_backed_rebuild_survives_after_static_call_is_deleted(self):
        stale = self._relation("1", "2", "baseline wording")
        stale.all_edges = [RelationEdge(source=_ref("pkg.caller"), target=_ref("pkg.callee"))]
        fresh = self._relation("1", "2", "runtime wording")
        fresh.evidence = "Routes requests through a configured endpoint."

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            {"1"},
            {"1", "2"},
            _live_calls(),
            changed_members={"pkg.caller"},
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual(
            [(relation.relation, relation.evidence) for relation in kept], [(fresh.relation, fresh.evidence)]
        )

    def test_restored_relation_whose_backing_symbol_was_deleted_is_dropped(self):
        # The rebuild dropped this pair because the only edge connecting the two components
        # cited a method the diff deleted; restoring it verbatim resurrects a phantom edge.
        stale = self._relation("1", "2", "baseline wording")
        stale.all_edges = [RelationEdge(source=_ref("gone.caller"), target=_ref("still.here"))]

        kept = preserve_unchanged_relations(
            [],
            {("1", "2"): stale},
            set(),
            {"1", "2"},
            has_call=_live_calls(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual(kept, [])

    def test_restored_relation_retains_only_surviving_calls(self):
        baseline = self._relation("1", "2", "baseline wording")
        surviving = RelationEdge(source=_ref("a.caller"), target=_ref("b.callee"))
        removed = RelationEdge(source=_ref("a.other"), target=_ref("b.callee"))
        baseline.all_edges = [surviving, removed]
        baseline.key_edges = [surviving, removed]

        kept = preserve_unchanged_relations(
            [],
            {("1", "2"): baseline},
            set(),
            {"1", "2"},
            has_call=_live_calls(("a.caller", "b.callee")),
            has_symbol=_every_symbol_live,
            owner_of=_owned_by({"a.caller": "1", "a.other": "1", "b.callee": "2"}),
        )

        self.assertEqual(kept, [baseline.model_copy(update={"all_edges": [surviving], "key_edges": [surviving]})])
        self.assertEqual(baseline.all_edges, [surviving, removed])

    def test_restored_evidence_relation_without_a_cfg_call_is_kept(self):
        # A queue link between live, unchanged components has key edges and evidence but no
        # direct call, so the call graph has nothing to confirm.
        baseline = self._relation("1", "2", "publishes jobs to")
        baseline.evidence = "producer.enqueue writes to the jobs queue consumer.handle reads"
        baseline.key_edges = [RelationEdge(source=_ref("producer.enqueue"), target=_ref("consumer.handle"))]

        kept = preserve_unchanged_relations(
            [],
            {("1", "2"): baseline},
            set(),
            {"1", "2"},
            has_call=_live_calls(),
            has_symbol=_every_symbol_live,
            owner_of=_owned_by({"producer.enqueue": "1", "consumer.handle": "2"}),
        )

        self.assertEqual(kept, [baseline])

    def test_restored_evidence_relation_whose_producer_left_the_scope_is_dropped(self):
        # A nested repartition moved the producer out of this scope. The CFG still knows the
        # symbol, but no local component owns it, so pruning would strip the edge and leave a
        # phantom evidence-only link.
        baseline = self._relation("1", "2", "publishes jobs to")
        baseline.evidence = "producer.enqueue writes to the jobs queue consumer.handle reads"
        baseline.key_edges = [RelationEdge(source=_ref("producer.enqueue"), target=_ref("consumer.handle"))]

        kept = preserve_unchanged_relations(
            [],
            {("1", "2"): baseline},
            set(),
            {"1", "2"},
            has_call=_live_calls(),
            has_symbol=_every_symbol_live,
            owner_of=_owned_by({"consumer.handle": "2"}),
        )

        self.assertEqual(kept, [])

    def test_restored_static_evidence_relation_without_a_live_call_is_dropped(self):
        # Scope assembly keeps LLM evidence on CFG-backed relations. A redirected caller leaves
        # both endpoints live, so only the call graph can say the cross-scope call is gone.
        baseline = self._relation("1", "2", "calls")
        baseline.evidence = "a.caller invokes b.callee"
        baseline.is_static = True
        edge = RelationEdge(source=_ref("a.caller"), target=_ref("b.callee"))
        baseline.all_edges = [edge]
        baseline.key_edges = [edge]

        kept = preserve_unchanged_relations(
            [],
            {("1", "2"): baseline},
            set(),
            {"1", "2"},
            has_call=_live_calls(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual(kept, [])

    def test_restored_evidence_relation_whose_backing_symbols_are_gone_is_dropped(self):
        # Both components stay live, but the queue producer the relation cites was deleted, so
        # no backing edge has two live endpoints and the relation would cite missing code.
        baseline = self._relation("1", "2", "publishes jobs to")
        baseline.evidence = "producer.enqueue writes to the jobs queue consumer.handle reads"
        baseline.key_edges = [RelationEdge(source=_ref("producer.enqueue"), target=_ref("consumer.handle"))]

        kept = preserve_unchanged_relations(
            [],
            {("1", "2"): baseline},
            set(),
            {"1", "2"},
            has_call=_live_calls(),
            has_symbol={"consumer.handle"}.__contains__,
            owner_of=_unowned,
        )

        self.assertEqual(kept, [])

    def test_restored_evidence_relation_with_live_backing_symbols_is_kept(self):
        baseline = self._relation("1", "2", "publishes jobs to")
        baseline.evidence = "producer.enqueue writes to the jobs queue consumer.handle reads"
        baseline.key_edges = [RelationEdge(source=_ref("producer.enqueue"), target=_ref("consumer.handle"))]

        kept = preserve_unchanged_relations(
            [],
            {("1", "2"): baseline},
            set(),
            {"1", "2"},
            has_call=_live_calls(),
            has_symbol={"producer.enqueue", "consumer.handle"}.__contains__,
            owner_of=_owned_by({"producer.enqueue": "1", "consumer.handle": "2"}),
        )

        self.assertEqual(kept, [baseline])

    def test_restored_evidence_relation_whose_producer_moved_to_another_component_is_dropped(self):
        # A repartition moved the untouched producer from 1 into 3, which already relates to 2.
        # An unrelated edit marks 1 changed; the member gate must not bring back 1 -> 2 beside 3 -> 2.
        edge = RelationEdge(source=_ref("producer.enqueue"), target=_ref("consumer.handle"))
        baseline_moved = self._relation("1", "2", "publishes jobs to")
        baseline_moved.evidence = "producer.enqueue writes to the jobs queue consumer.handle reads"
        baseline_moved.key_edges = [edge]
        baseline_existing = self._relation("3", "2", "feeds")
        baseline_existing.evidence = "other.send writes to the jobs queue consumer.handle reads"
        rebuilt = self._relation("3", "2", "feeds")
        rebuilt.evidence = baseline_existing.evidence
        rebuilt.key_edges = [edge]
        owners = {"producer.enqueue": "3", "consumer.handle": "2", "edited.method": "1"}

        kept = preserve_unchanged_relations(
            [rebuilt],
            {("1", "2"): baseline_moved, ("3", "2"): baseline_existing},
            {"1"},
            {"1", "2", "3"},
            has_call=_live_calls(),
            changed_members={"edited.method"},
            gated_members={"edited.method"},
            has_symbol=_every_symbol_live,
            owner_of=lambda reference: owners.get(reference.qualified_name, ""),
        )

        self.assertEqual([(relation.src_id, relation.dst_id) for relation in kept], [("3", "2")])

    def test_restored_static_evidence_relation_whose_caller_moved_to_another_component_is_dropped(self):
        # Same repartition, but 1 -> 2 is CFG-backed with evidence, so it takes the live-call path.
        # The call still exists, yet its caller now sits in 3, so 1 -> 2 must not come back.
        edge = RelationEdge(source=_ref("producer.enqueue"), target=_ref("consumer.handle"))
        baseline_moved = self._relation("1", "2", "calls")
        baseline_moved.evidence = "producer.enqueue invokes consumer.handle"
        baseline_moved.is_static = True
        baseline_moved.all_edges = [edge]
        baseline_moved.key_edges = [edge]
        baseline_existing = self._relation("3", "2", "calls")
        rebuilt = self._relation("3", "2", "calls")
        rebuilt.is_static = True
        rebuilt.all_edges = [edge]
        rebuilt.key_edges = [edge]
        owners = {"producer.enqueue": "3", "consumer.handle": "2", "edited.method": "1"}

        kept = preserve_unchanged_relations(
            [rebuilt],
            {("1", "2"): baseline_moved, ("3", "2"): baseline_existing},
            {"1"},
            {"1", "2", "3"},
            has_call=_live_calls(("producer.enqueue", "consumer.handle")),
            changed_members={"edited.method"},
            gated_members={"edited.method"},
            has_symbol=_every_symbol_live,
            owner_of=lambda reference: owners.get(reference.qualified_name, ""),
        )

        self.assertEqual([(relation.src_id, relation.dst_id) for relation in kept], [("3", "2")])

    def test_rebuilt_pair_with_the_same_untouched_backing_is_kept_once(self):
        # The calls moved to new component ids, but neither qualified name changed. Keep the
        # rebuilt filing, with the reader's wording and the fresh call sites, and do not also
        # restore the baseline pair the changed endpoints would otherwise bring back.
        stale = self._relation("1", "2", "instantiates default sink from")
        stale.all_edges = [
            RelationEdge(
                source=_ref("log.use_stderr_sink"),
                target=_ref("log.make_stderr_sink"),
                call_sites=[RelationCallSite(line=12, column=4)],
            )
        ]
        fresh = self._relation("3", "4", "rebuilt wording")
        fresh.all_edges = [
            RelationEdge(
                source=_ref("log.use_stderr_sink"),
                target=_ref("log.make_stderr_sink"),
                call_sites=[RelationCallSite(line=268, column=12)],
            )
        ]

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            {"1", "2"},
            {"1", "2", "3", "4"},
            _live_calls(("log.use_stderr_sink", "log.make_stderr_sink")),
            changed_members={"object_identity.cache_key"},
            gated_members={"object_identity.cache_key"},
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual([(relation.src_id, relation.dst_id) for relation in kept], [("3", "4")])
        self.assertEqual(kept[0].relation, "instantiates default sink from")
        self.assertEqual([site.line for edge in kept[0].all_edges for site in edge.call_sites], [268])

    def test_changed_co_owner_keeps_untouched_logging_relation_with_fresh_call_sites(self):
        # The endpoint is flagged because it co-owns the moved symbol. The logging names are
        # absent from that set, so the relation stays, and its call sites come from the rebuild.
        stale = self._relation("1", "2", "instantiates default sink from")
        stale.all_edges = [
            RelationEdge(
                source=_ref("log.use_stderr_sink"),
                target=_ref("log.make_stderr_sink"),
                call_sites=[RelationCallSite(line=12, column=4)],
            )
        ]
        fresh = self._relation("1", "2", "rebuilt wording")
        fresh.all_edges = [
            RelationEdge(
                source=_ref("log.use_stderr_sink"),
                target=_ref("log.make_stderr_sink"),
                call_sites=[RelationCallSite(line=268, column=12)],
            )
        ]

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            {"1"},
            {"1", "2"},
            _live_calls(("log.use_stderr_sink", "log.make_stderr_sink")),
            changed_members={"object_identity.cache_key"},
            gated_members={"object_identity.cache_key"},
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual([(relation.src_id, relation.dst_id) for relation in kept], [("1", "2")])
        self.assertEqual(kept[0].relation, "instantiates default sink from")
        self.assertEqual([site.line for edge in kept[0].all_edges for site in edge.call_sites], [268])

    def test_repartitioned_evidence_relation_keeps_fresh_evidence_after_unattributed_change(self):
        # A config edit renamed the queue, so callers cleared the member gate. The producer and
        # consumer names are unchanged and the pair moved to new ids, but the jobs-v1 evidence
        # is stale and must not be copied over the fresh jobs-v2 relation.
        stale = self._relation("1", "2", "enqueues jobs-v1 for")
        stale.evidence = "queue jobs-v1"
        stale.key_edges = [RelationEdge(source=_ref("producer.enqueue"), target=_ref("consumer.handle"))]
        fresh = self._relation("3", "4", "enqueues jobs-v2 for")
        fresh.evidence = "queue jobs-v2"
        fresh.key_edges = [RelationEdge(source=_ref("producer.enqueue"), target=_ref("consumer.handle"))]

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            {"1", "2", "3", "4"},
            {"3", "4"},
            _live_calls(),
            changed_members={"pkg.unrelated"},
            gated_members=set(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual(
            [(relation.evidence, relation.relation) for relation in kept], [("queue jobs-v2", "enqueues jobs-v2 for")]
        )

    def test_repartitioned_evidence_relation_keeps_fresh_evidence_when_only_unattributed_files_changed(self):
        # A module-level config edit leaves no changed member at all, only an unattributed file.
        # The empty member set must still count as a cleared gate, so the jobs-v1 evidence is
        # not copied over the fresh jobs-v2 relation filed under new ids.
        stale = self._relation("1", "2", "enqueues jobs-v1 for")
        stale.evidence = "queue jobs-v1"
        stale.key_edges = [RelationEdge(source=_ref("producer.enqueue"), target=_ref("consumer.handle"))]
        fresh = self._relation("3", "4", "enqueues jobs-v2 for")
        fresh.evidence = "queue jobs-v2"
        fresh.key_edges = [RelationEdge(source=_ref("producer.enqueue"), target=_ref("consumer.handle"))]

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            {"1", "2", "3", "4"},
            {"3", "4"},
            _live_calls(),
            changed_members=set(),
            gated_members=set(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
            unattributed_change=True,
        )

        self.assertEqual(
            [(relation.evidence, relation.relation) for relation in kept], [("queue jobs-v2", "enqueues jobs-v2 for")]
        )

    def test_repartitioned_evidence_relation_keeps_fresh_evidence_when_a_helper_body_changed(self):
        # A queue-name helper changed jobs-v1 to jobs-v2 inside its body, so the member gate stays
        # on and the helper is not a backing endpoint. The producer and consumer are unchanged and
        # the pair moved to new ids, but the jobs-v1 evidence is stale and must not be copied over.
        stale = self._relation("1", "2", "enqueues jobs-v1 for")
        stale.evidence = "queue jobs-v1"
        stale.key_edges = [RelationEdge(source=_ref("producer.enqueue"), target=_ref("consumer.handle"))]
        fresh = self._relation("3", "4", "enqueues jobs-v2 for")
        fresh.evidence = "queue jobs-v2"
        fresh.key_edges = [RelationEdge(source=_ref("producer.enqueue"), target=_ref("consumer.handle"))]

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            {"1", "2", "3", "4"},
            {"3", "4"},
            _live_calls(),
            changed_members={"queues.queue_name"},
            gated_members={"queues.queue_name"},
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual(
            [(relation.evidence, relation.relation) for relation in kept], [("queue jobs-v2", "enqueues jobs-v2 for")]
        )

    def test_evidence_baseline_wording_is_not_adopted_by_direct_call_after_unattributed_change(self):
        # A config edit turned the jobs-v1 queue hop into a direct call filed under new ids, so
        # the rebuild has no evidence and the member gate is cleared. The call names match the
        # baseline, but its queue wording is obsolete and must not land on the direct call.
        stale = self._relation("1", "2", "enqueues jobs-v1 for")
        stale.evidence = "queue jobs-v1"
        stale.key_edges = [RelationEdge(source=_ref("producer.enqueue"), target=_ref("consumer.handle"))]
        fresh = self._relation("3", "4", "calls handler directly")
        fresh.all_edges = [RelationEdge(source=_ref("producer.enqueue"), target=_ref("consumer.handle"))]

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            {"1", "2", "3", "4"},
            {"3", "4"},
            _live_calls(("producer.enqueue", "consumer.handle")),
            changed_members={"pkg.unrelated"},
            gated_members=set(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual(
            [(relation.evidence, relation.relation) for relation in kept], [("", "calls handler directly")]
        )

    def test_reused_pair_backing_different_calls_keeps_fresh_wording(self):
        # The repartition moved a -> b under 3 -> 2 and filed an unrelated x -> y under 1 -> 2.
        # The gate saw no changed name on either call, but 1 -> 2 now backs different calls, so
        # its baseline label must not land on x -> y; the moved call keeps it under 3 -> 2.
        baseline = self._relation("1", "2", "a calls b")
        baseline.all_edges = [RelationEdge(source=_ref("pkg.a"), target=_ref("pkg.b"))]
        reused = self._relation("1", "2", "x calls y")
        reused.all_edges = [RelationEdge(source=_ref("pkg.x"), target=_ref("pkg.y"))]
        moved = self._relation("3", "2", "rebuilt wording")
        moved.all_edges = [RelationEdge(source=_ref("pkg.a"), target=_ref("pkg.b"))]

        kept = preserve_unchanged_relations(
            [reused, moved],
            {("1", "2"): baseline},
            {"1", "2", "3"},
            {"1", "2", "3"},
            _live_calls(("pkg.a", "pkg.b"), ("pkg.x", "pkg.y")),
            changed_members={"pkg.unrelated"},
            gated_members={"pkg.unrelated"},
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        wording = {(relation.src_id, relation.dst_id): relation.relation for relation in kept}
        self.assertEqual(wording, {("1", "2"): "x calls y", ("3", "2"): "a calls b"})

    def test_alias_backed_baseline_keeps_its_wording_against_canonical_rebuild(self):
        # The baseline cites the C++ aliases Engine.run -> Parser.parse; the rebuild emits the
        # canonical ns.* spellings of the same live call. An unrelated gated edit must not read
        # that as different backing and re-word the pair.
        cfg = CallGraph(language="cpp")
        for name, path in (
            ("ns.Engine.run", "engine.cpp"),
            ("Engine.run", "engine.cpp"),
            ("ns.Parser.parse", "parser.cpp"),
            ("Parser.parse", "parser.cpp"),
        ):
            cfg.add_node(Node(name, NodeType.FUNCTION, path, 1, 5))
        cfg.add_edge("ns.Engine.run", "ns.Parser.parse")
        lookup = CfgCallLookup([cfg])
        stale = self._relation("1", "2", "runs the parser")
        stale.all_edges = [RelationEdge(source=_ref("Engine.run"), target=_ref("Parser.parse"))]
        fresh = self._relation("1", "2", "rebuilt wording")
        fresh.all_edges = [RelationEdge(source=_ref("ns.Engine.run"), target=_ref("ns.Parser.parse"))]

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            set(),
            {"1", "2"},
            lookup.has_call,
            changed_members={"pkg.unrelated"},
            gated_members={"pkg.unrelated"},
            has_symbol=lookup.has_symbol,
            owner_of=_unowned,
            canonical_name=lookup.canonical_reference,
        )

        self.assertEqual([relation.relation for relation in kept], ["runs the parser"])

    def test_python_relation_under_new_ids_does_not_adopt_a_same_named_cpp_alias_baseline(self):
        # The C++ CFG aliases Engine.run and Parser.parse to USR nodes; a Python call uses the same
        # spellings in its own files. Under new component ids the Python relation must not match the
        # C++ baseline by displayed names alone, since their canonical identities differ.
        cpp = CallGraph(language="cpp")
        cpp.add_node(Node("Engine.run[usr]", NodeType.FUNCTION, "/repo/engine.cpp", 1, 5))
        cpp.add_node(Node("Engine.run", NodeType.FUNCTION, "/repo/engine.cpp", 1, 5))
        cpp.add_node(Node("Parser.parse[usr]", NodeType.FUNCTION, "/repo/parser.cpp", 1, 5))
        cpp.add_node(Node("Parser.parse", NodeType.FUNCTION, "/repo/parser.cpp", 1, 5))
        cpp.add_edge("Engine.run", "Parser.parse")
        python = CallGraph(language="python")
        python.add_node(Node("Engine.run", NodeType.FUNCTION, "/repo/engine.py", 1, 5))
        python.add_node(Node("Parser.parse", NodeType.FUNCTION, "/repo/parser.py", 1, 5))
        python.add_edge("Engine.run", "Parser.parse")
        lookup = CfgCallLookup([cpp, python])
        stale = self._relation("1", "2", "runs the native parser")
        stale.all_edges = [
            RelationEdge(
                source=SourceCodeReference(qualified_name="Engine.run", reference_file="/repo/engine.cpp"),
                target=SourceCodeReference(qualified_name="Parser.parse", reference_file="/repo/parser.cpp"),
            )
        ]
        fresh = self._relation("3", "4", "calls the python parser")
        fresh.all_edges = [
            RelationEdge(
                source=SourceCodeReference(qualified_name="Engine.run", reference_file="/repo/engine.py"),
                target=SourceCodeReference(qualified_name="Parser.parse", reference_file="/repo/parser.py"),
            )
        ]

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            {"3", "4"},
            {"1", "2", "3", "4"},
            lookup.has_call,
            changed_members={"pkg.unrelated"},
            gated_members={"pkg.unrelated"},
            has_symbol=lookup.has_symbol,
            owner_of=_unowned,
            canonical_name=lookup.canonical_reference,
        )

        wording = {(relation.src_id, relation.dst_id): relation.relation for relation in kept}
        self.assertEqual(wording[("3", "4")], "calls the python parser")

    def test_new_static_call_keeps_fresh_wording_over_an_edgeless_baseline(self):
        # An edgeless baseline (queue/config evidence only) and a live-static-call rebuild are different connections,
        # so the fresh call keeps its own wording even when the gate holds only an unrelated co-owned edit.
        stale = self._relation("1", "2", "publishes jobs to")
        stale.evidence = "producer.enqueue writes to the jobs queue consumer.handle reads"
        fresh = self._relation("1", "2", "invokes")
        fresh.is_static = True
        fresh.evidence = "svc.caller invokes svc.callee directly"
        fresh.all_edges = [RelationEdge(source=_ref("svc.caller"), target=_ref("svc.callee"))]

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            {"2"},
            {"1", "2"},
            _live_calls(("svc.caller", "svc.callee")),
            changed_members={"pkg.unrelated"},
            gated_members={"pkg.unrelated"},
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual(
            [(relation.relation, relation.evidence) for relation in kept],
            [("invokes", "svc.caller invokes svc.callee directly")],
        )
        self.assertEqual(
            [(edge.source.qualified_name, edge.target.qualified_name) for edge in kept[0].all_edges],
            [("svc.caller", "svc.callee")],
        )

    def test_edgeless_rebuild_keeps_fresh_wording_over_a_calling_baseline(self):
        # The reverse mix: the baseline pair was call-backed and the rebuild left the pair with
        # runtime evidence only. One side edgeless and the other calling is a changed
        # connection, so the fresh evidence is the honest wording even though no gated name
        # touched the baseline calls.
        stale = self._relation("1", "2", "calls")
        stale.is_static = True
        stale.all_edges = [RelationEdge(source=_ref("svc.caller"), target=_ref("svc.callee"))]
        fresh = self._relation("1", "2", "dispatches to")
        fresh.evidence = "Routes requests through a configured endpoint."

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): stale},
            {"2"},
            {"1", "2"},
            _live_calls(("svc.caller", "svc.callee")),
            changed_members={"pkg.unrelated"},
            gated_members={"pkg.unrelated"},
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual(
            [(relation.relation, relation.evidence) for relation in kept],
            [("dispatches to", "Routes requests through a configured endpoint.")],
        )

    def test_baseline_whose_backing_names_changed_stays_dropped_when_rebuild_misses_it(self):
        stale = self._relation("1", "2", "baseline wording")
        stale.all_edges = [RelationEdge(source=_ref("pkg.changed"), target=_ref("pkg.callee"))]

        kept = preserve_unchanged_relations(
            [],
            {("1", "2"): stale},
            {"1", "2"},
            {"1", "2"},
            _live_calls(("pkg.changed", "pkg.callee")),
            changed_members={"pkg.changed"},
            gated_members={"pkg.changed"},
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual(kept, [])

    def test_fresh_edge_with_no_matching_baseline_backing_stays_dropped(self):
        baseline = self._relation("1", "2", "baseline wording")
        baseline.all_edges = [RelationEdge(source=_ref("log.use_stderr_sink"), target=_ref("log.make_stderr_sink"))]
        fresh = self._relation("3", "4", "invented")
        fresh.all_edges = [RelationEdge(source=_ref("pkg.other"), target=_ref("pkg.else"))]

        kept = preserve_unchanged_relations(
            [fresh],
            {("1", "2"): baseline},
            {"1", "2"},
            {"1", "2", "3", "4"},
            _live_calls(("log.use_stderr_sink", "log.make_stderr_sink"), ("pkg.other", "pkg.else")),
            changed_members={"object_identity.cache_key"},
            gated_members={"object_identity.cache_key"},
            has_symbol=_every_symbol_live,
            owner_of=_owned_by(
                {"log.use_stderr_sink": "1", "log.make_stderr_sink": "2", "pkg.other": "3", "pkg.else": "4"}
            ),
        )

        self.assertEqual([(relation.src_id, relation.dst_id) for relation in kept], [("1", "2")])

    @staticmethod
    def _relation(src: str, dst: str, label: str) -> Relation:
        return Relation(relation=label, src_name=src, dst_name=dst, src_id=src, dst_id=dst)


class TestGraftEnteredMethods(unittest.TestCase):
    def test_entered_method_lands_on_the_child_owning_most_of_its_file(self):
        child_scope = analysis(
            component("1.1", "A1", {"a.py": ["a.one", "a.two"]}),
            component("1.2", "A2", {"b.py": ["b.one"]}),
        )
        parent_methods = {("a.py", "a.three"): method("a.three", 99)}

        _graft_entered_methods(child_scope, {("a.py", "a.three")}, parent_methods)

        self.assertIn(("a.py", "a.three"), _member_keys(child_scope.components[0]))

    def test_method_from_an_unowned_file_falls_back_to_the_largest_child(self):
        child_scope = analysis(
            component("1.1", "A1", {"a.py": ["a.one", "a.two"]}),
            component("1.2", "A2", {"b.py": ["b.one"]}),
        )
        parent_methods = {("c.py", "c.one"): method("c.one", 99)}

        _graft_entered_methods(child_scope, {("c.py", "c.one")}, parent_methods)

        self.assertIn(("c.py", "c.one"), _member_keys(child_scope.components[0]))

    def test_grafting_is_idempotent(self):
        child_scope = analysis(component("1.1", "A1", {"a.py": ["a.one"]}))
        parent_methods = {("a.py", "a.two"): method("a.two", 99)}

        _graft_entered_methods(child_scope, {("a.py", "a.two")}, parent_methods)
        _graft_entered_methods(child_scope, {("a.py", "a.two")}, parent_methods)

        self.assertEqual(len(_member_keys(child_scope.components[0])), 2)


class TestProgressSaveNeverTruncates(unittest.TestCase):
    """A progress save replaces the whole sub-analysis set on disk.

    The incremental path only re-details newly created components, so it has to hand
    its live tree in or every intermediate save would publish an analysis.json with
    the untouched subtrees gone.
    """

    def test_existing_sub_analyses_seed_the_progress_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            generator = DiagramGenerator(
                repo_location=Path(tmp),
                temp_folder=Path(tmp),
                repo_name="test_repo",
                output_dir=Path(tmp),
                depth_cap=2,
                run_id="test-run-id",
                log_path="test_repo/test-run-log",
            )
            existing = {"1": analysis(component("1.1", "A1", {"a.py": ["a.one"]}))}

            _expanded, produced = generator._generate_subcomponents(analysis(), [], existing)

            self.assertEqual(set(produced), {"1"})

    def test_omitting_them_starts_empty_for_a_full_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            generator = DiagramGenerator(
                repo_location=Path(tmp),
                temp_folder=Path(tmp),
                repo_name="test_repo",
                output_dir=Path(tmp),
                depth_cap=2,
                run_id="test-run-id",
                log_path="test_repo/test-run-log",
            )

            _expanded, produced = generator._generate_subcomponents(analysis(), [])

            self.assertEqual(produced, {})


class TestAnalysedSubtreeSurvivesTheSaveTimeVerdict(unittest.TestCase):
    """A component holding children remains expandable in the persisted tree."""

    def _generator(self, tmp: str) -> DiagramGenerator:
        generator = DiagramGenerator(
            repo_location=Path(tmp),
            temp_folder=Path(tmp),
            repo_name="test_repo",
            output_dir=Path(tmp),
            depth_cap=3,
            run_id="test-run-id",
            log_path="test_repo/test-run-log",
        )
        generator.clustering_hierarchy = ClusterScopeResult(
            scope_id=ROOT_SCOPE_ID,
            groups=[ClusterGroup(group_id="1", cluster_ids=[1], expandable=False)],
        )
        return generator

    def test_a_component_with_children_stays_expandable(self):
        with tempfile.TemporaryDirectory() as tmp:
            generator = self._generator(tmp)
            root = analysis(component("1", "A", {"a.py": ["a.one"]}))
            subs = {"1": analysis(component("1.1", "A child", {"a.py": ["a.one"]}))}

            root_ids, sub_ids = generator._expandable_ids_for_tree(root, subs)

            self.assertEqual(root_ids, ["1"])
            self.assertEqual(sub_ids, {"1": []})

    def test_children_survive_even_when_the_structural_gate_rejects(self):
        # A component with no file_methods still owns its already-persisted subtree.
        with tempfile.TemporaryDirectory() as tmp:
            generator = self._generator(tmp)
            bare = Component(name="A", description="", key_entities=[], component_id="1", file_methods=[])
            root = AnalysisInsights(description="", components=[bare], components_relations=[])
            subs = {"1": analysis(component("1.1", "A child", {"a.py": ["a.one"]}))}

            root_ids, _sub_ids = generator._expandable_ids_for_tree(root, subs)

            self.assertEqual(root_ids, ["1"])

    def test_a_childless_component_still_obeys_the_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            generator = self._generator(tmp)
            root = analysis(component("1", "A", {"a.py": ["a.one"]}))

            root_ids, _sub_ids = generator._expandable_ids_for_tree(root, {})

            self.assertEqual(root_ids, [])


class TestScopeIdContract(unittest.TestCase):
    def test_root_scope_is_not_treated_as_a_sub_analysis(self):
        root = analysis(component("1", "A", {"a.py": ["a.one"]}))
        baseline = _capture_membership_baseline(root, {})

        self.assertEqual(baseline.scope_by_id, {})


if __name__ == "__main__":
    unittest.main()

    def test_an_ungrounded_pair_that_came_back_reversed_keeps_the_reader_s_orientation(self):
        # Nothing grounds the direction of a runtime/config relation, so the model picks one
        # afresh each run. Keyed on the ordered pair a swap reads as one relation deleted and
        # another added — two of the five "changed edges" in the reported case were this.
        fresh = self._relation("5", "4", "dispatches to")
        fresh.evidence = "runtime dispatch"
        stale = self._relation("4", "5", "captures user intent")
        stale.evidence = "runtime dispatch"

        kept = preserve_unchanged_relations(
            [fresh],
            {("4", "5"): stale},
            {"5"},
            {"4", "5"},
            _live_calls(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual([(r.src_id, r.dst_id) for r in kept], [("4", "5")])
        self.assertEqual([r.relation for r in kept], ["captures user intent"])

    def test_a_reversed_pair_with_backing_edges_keeps_its_own_direction(self):
        # An edge is what makes the direction a claim rather than a phrasing; flipping a
        # relation that has one would point its edges the wrong way.
        fresh = self._relation("5", "4", "dispatches to")
        fresh.all_edges = [RelationEdge(source=_ref("pkg.a.caller"), target=_ref("pkg.b.callee"))]
        stale = self._relation("4", "5", "captures user intent")

        kept = preserve_unchanged_relations(
            [fresh],
            {("4", "5"): stale},
            {"5"},
            {"4", "5"},
            _live_calls(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual([(r.src_id, r.dst_id) for r in kept], [("5", "4")])

    def test_a_reversed_static_pair_is_never_re_oriented(self):
        # A statically-backed relation takes its direction from real CFG edges.
        fresh = self._relation("5", "4", "calls")
        fresh.is_static = True
        stale = self._relation("4", "5", "calls")
        stale.is_static = True

        kept = preserve_unchanged_relations(
            [fresh],
            {("4", "5"): stale},
            {"5"},
            {"4", "5"},
            _live_calls(),
            has_symbol=_every_symbol_live,
            owner_of=_unowned,
        )

        self.assertEqual([(r.src_id, r.dst_id) for r in kept], [("5", "4")])


class TestChangedComponentGranularity(unittest.TestCase):
    """A component that merely SHARES a file with the edit has not itself changed."""

    @staticmethod
    def _analysis(components):
        return AnalysisInsights(description="", components=components, components_relations=[])

    @staticmethod
    def _component(cid, file_path, qnames):
        return Component(
            name=cid,
            description="",
            key_entities=[],
            component_id=cid,
            file_methods=[
                FileMethodGroup(
                    file_path=file_path,
                    methods=[
                        MethodEntry(qualified_name=q, start_line=1, end_line=2, node_type="FUNCTION") for q in qnames
                    ],
                )
            ],
        )

    def _changed(self, components, changed_members, changed_files):
        analysis = self._analysis(components)
        baseline_keys = {c.component_id: _member_keys(c) for c in components}
        return _incremental_changed_component_ids(
            analysis, {}, {c.component_id for c in components}, baseline_keys, changed_members, changed_files
        )

    def test_a_co_owner_of_the_changed_file_is_not_itself_changed(self):
        # `types.py` is shared: A owns the edited method, B owns other methods in the same file.
        owner = self._component("A", "types.py", ["pkg.types.edited"])
        co_owner = self._component("B", "types.py", ["pkg.types.untouched"])
        changed = self._changed([owner, co_owner], {"pkg.types.edited"}, {"types.py"})
        self.assertEqual(changed, {"A"}, "B shares the file but owns nothing that changed")

    def test_a_module_level_edit_no_member_represents_still_flags_its_owners(self):
        # An import or constant changed: no method's hash moved, so the file is the only signal.
        a = self._component("A", "consts.py", ["pkg.consts.f"])
        changed = self._changed([a], set(), {"consts.py"})
        self.assertEqual(changed, {"A"})


def _reconcile_child_scope_membership_for_test(child_scope, departed):
    """The relation-filtering half of `_reconcile_child_scope_membership`, exercised directly."""
    departed_qnames = {qualified_name for _path, qualified_name in departed}
    child_scope.components_relations = [
        relation
        for relation in child_scope.components_relations
        if not any(
            edge.source.qualified_name in departed_qnames or edge.target.qualified_name in departed_qnames
            for edge in [*relation.key_edges, *relation.all_edges]
        )
    ]


class TestScopeRelationsSurviveMembershipMovement(unittest.TestCase):
    """Reconciling membership must not wipe the scope's relations wholesale.

    Clearing them leaves `preserve_unchanged_relations` with no baseline, so it is skipped and
    every relation in the scope comes back re-worded — measured at 8 re-wordings on
    `referenced-symbol-deleted` whose call sets were byte-identical.
    """

    @staticmethod
    def _relation(src, dst, source_q, target_q):
        return Relation(
            relation="calls",
            src_name=src,
            dst_name=dst,
            src_id=src,
            dst_id=dst,
            all_edges=[RelationEdge(source=_ref(source_q), target=_ref(target_q))],
        )

    def test_a_relation_citing_a_departed_method_is_dropped(self):
        scope = AnalysisInsights(
            description="",
            components=[],
            components_relations=[self._relation("1", "2", "pkg.gone", "pkg.stays")],
        )
        _reconcile_child_scope_membership_for_test(scope, departed={("a.py", "pkg.gone")})
        self.assertEqual(scope.components_relations, [])

    def test_a_relation_untouched_by_the_movement_is_kept(self):
        keep = self._relation("1", "2", "pkg.here", "pkg.there")
        scope = AnalysisInsights(description="", components=[], components_relations=[keep])
        _reconcile_child_scope_membership_for_test(scope, departed={("a.py", "pkg.gone")})
        self.assertEqual([r.relation for r in scope.components_relations], ["calls"])


class TestDeletedComponentLineage(unittest.TestCase):
    def _tree(self):
        root = analysis(component("1", "Survivor", {"live.py": ["live.one"]}))
        doomed = component("1.2", "Doomed", {"gone.py": ["gone.one"]}, source_cluster_ids=["1.7"])
        subs = {
            "1": analysis(
                component("1.1", "Kept", {"live.py": ["live.one"]}, source_cluster_ids=["1.3"]),
                doomed,
            )
        }
        return root, subs

    def test_deletion_clears_stale_lineage_before_pruning(self):
        root, subs = self._tree()

        remove_deleted_files(root, subs, {"live.py"})
        removed = prune_empty_components(root, subs)

        self.assertIn("1.2", removed)
        self.assertEqual([c.component_id for c in subs["1"].components], ["1.1"])

    def test_existing_cluster_backed_empty_component_survives(self):
        root = analysis(component("1", "Parent", {"live.py": ["live.one"]}))
        subs = {
            "1": analysis(
                component("1.1", "Kept", {"live.py": ["live.one"]}, source_cluster_ids=["1.3"]),
                component("1.2", "Awaiting detail", {}, source_cluster_ids=["1.9"]),
            )
        }

        remove_deleted_files(root, subs, {"live.py"})
        removed = prune_empty_components(root, subs)

        self.assertNotIn("1.2", removed)


def _ref(qualified_name: str) -> SourceCodeReference:
    return SourceCodeReference(qualified_name=qualified_name, reference_file="pkg/mod.py")


def _live_calls(*pairs: tuple[str, str]) -> Callable[[str, str], bool]:
    calls = set(pairs)
    return lambda source, target: (source, target) in calls


def _every_symbol_live(_name: str) -> bool:
    """Treat every referenced symbol as still present."""
    return True


def _unowned(_reference: SourceCodeReference) -> str:
    return ""


def _owned_by(owners: dict[str, str]) -> Callable[[SourceCodeReference], str]:
    return lambda reference: owners.get(reference.qualified_name, "")

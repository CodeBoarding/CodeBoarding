"""Entry point for clustering a call graph: draft the tree specification once, replay it everywhere."""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import replace
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

from infra.clustering_ids import ROOT_SCOPE_ID, ClusterId, CodeBoardingClusterIds, ComponentId, ScopeId
from infra.repo_utils.path_utils import normalize_repo_path
from static_analyzer.analysis_result import StaticAnalysisResults
from static_analyzer.cfg import CallGraph
from static_analyzer.cfg.edge import EdgeKind
from static_analyzer.clustering.exceptions import IncrementalCacheMissingError
from static_analyzer.clustering.models import (
    ClusterConnectionEdge,
    ClusterGroup,
    ClusterResult,
    ClusterScopeResult,
    GroupConnection,
)
from static_analyzer.clustering.names.inventory import Unit, units_from_graphs
from static_analyzer.clustering.names.replay import FALLBACK, PREFIX, TERM, Partition, divergence, replay
from static_analyzer.clustering.names.root import Links, draft_root, loose_rule
from static_analyzer.clustering.names.spec import (
    KEYED_RUNGS,
    LEAF,
    ComponentRule,
    Prefix,
    ScopeSpec,
    TreeSpec,
    is_root,
)
from static_analyzer.clustering.names.split import Facts, fold_undrawn, follow, split_scope
from static_analyzer.config import CALLABLE_TYPES, CLASS_TYPES

AFFINE_REFERENCE_KINDS = frozenset({EdgeKind.INHERITS, EdgeKind.TYPEREF})
"""Reference edges that count as links between files, with the call edges. CONTAINS never
crosses a file; IMPORT is not emitted yet and would be too dense to weigh."""

FILE_STRATEGY = "file_leaves"
"""Recorded on a ``ClusterResult`` whose leaves are files: the unit the names partition."""

NEW_SCOPE = "new_scope"
logger = logging.getLogger(__name__)

CARRY_OVERLAP = 0.5
"""A drafted component continues a previous one when they share more than this much of their code: past a
half, neither side can continue two components of the other."""

MemberKey = tuple[str, str]
"""``(repo-relative file, qualified name)`` of one member."""


def file_overlap(live: Collection[MemberKey], previous: Collection[MemberKey]) -> float:
    """Jaccard over files, each weighing the most members it holds on either side; decides which id continues.

    Why files: a file is the clustering unit, and an engine release may respell the qualified names in it.
    """
    live_counts = Counter(path for path, _ in live)
    previous_counts = Counter(path for path, _ in previous)
    weights = live_counts | previous_counts
    union = sum(weights.values())
    shared = sum(weights[path] for path in live_counts.keys() & previous_counts.keys())
    return shared / union if union else 0.0


def membership_overlap(live: Collection[MemberKey], previous: Collection[MemberKey]) -> float:
    """Jaccard over members; decides whether a continued component keeps its name.

    Why members, not files: a file that keeps its path while its methods are replaced holds new responsibilities,
    and the name it earned for the old ones must not lock.
    """
    live_keys, previous_keys = set(live), set(previous)
    union = len(live_keys | previous_keys)
    return len(live_keys & previous_keys) / union if union else 0.0


def component_member_keys(component: Any) -> frozenset[MemberKey]:
    """The members a persisted component holds, one per method of its ``file_methods``: what the overlaps compare."""
    return frozenset(
        (group.file_path, method.qualified_name) for group in component.file_methods for method in group.methods
    )


def file_leaf_clusters(graph: CallGraph) -> ClusterResult:
    """One leaf cluster per file.

    Why files: Leiden's communities cross the boundaries a name partition keeps, which capped
    any grouping over them at 0.34 on the Beacon ruler against 0.94 for the same names over
    files. A file pools its identifiers and crosses no boundary in any ruler.
    """
    clusters: dict[ClusterId, set[str]] = {}
    cluster_to_files: dict[ClusterId, set[str]] = {}
    file_to_clusters: dict[str, set[ClusterId]] = {}
    for cluster_id, file_path in enumerate(sorted({node.file_path for node in graph.nodes.values() if node.file_path})):
        clusters[cluster_id] = {name for name, node in graph.nodes.items() if node.file_path == file_path}
        cluster_to_files[cluster_id] = {file_path}
        file_to_clusters[file_path] = {cluster_id}
    return ClusterResult(
        clusters=clusters,
        cluster_to_files=cluster_to_files,
        file_to_clusters=file_to_clusters,
        strategy=FILE_STRATEGY,
    )


def unit_links(graphs: Mapping[str, CallGraph]) -> Links:
    """Edges between files, directed from the calling file to the called one.

    Call edges plus the reference kinds that cross a file. The direction is what tells a
    helper (called by one sibling) from an application (calls others, called by none).
    """
    links: dict[tuple[str, str], int] = {}
    for graph in graphs.values():
        pairs = [(edge.get_source(), edge.get_destination()) for edge in graph.edges]
        pairs.extend((ref.src, ref.dst) for ref in graph.reference_edges if ref.kind in AFFINE_REFERENCE_KINDS)
        for source, target in pairs:
            left, right = graph.nodes.get(source), graph.nodes.get(target)
            if left is None or right is None or not left.file_path or not right.file_path:
                continue
            if left.file_path != right.file_path:
                key = (left.file_path, right.file_path)
                links[key] = links.get(key, 0) + 1
    return links


class ClusteringService:
    """Build the component hierarchy: the top level from the directory frontier, every scope
    below it from the first split its evidence supports.

    A full run drafts each scope as it materializes it, and the scope below each component
    too, so whether a component is expandable is a recorded decision. An incremental run
    replays the stored specification over the live names, appends a rule for every new scope,
    and never moves an unchanged unit. A partial run replays or drafts one scope. ``spec``
    holds whatever the last build produced or extended; the caller persists it.
    """

    def __init__(self, repo_dir: Path | None = None) -> None:
        self._repo_dir = repo_dir
        """Where the files live: a unit's position is its directory under this root."""
        self.spec = TreeSpec()
        self._links: Links = {}
        self._facts = Facts.of({}, {})
        self._baseline: _Baseline | None = None
        self.carried_from: dict[ComponentId, ComponentId] = {}
        """Drafted component id -> the previous component it continues, after a full build over a previous analysis."""

    def build_full_hierarchy(
        self,
        static_analysis: StaticAnalysisResults,
        max_depth: int,
        previous: Mapping[ScopeId, Any] = MappingProxyType({}),
        previous_spec: TreeSpec | None = None,
    ) -> ClusterScopeResult:
        """Draft the specification from every language's names and materialize the tree.

        ``previous`` (scope id -> persisted analysis) is the analysis this run replaces: a drafted component that
        continues one of its components takes over that component's id.
        """
        if max_depth < 1:
            raise ValueError("max_depth must be at least 1")
        graphs = static_analysis.available_cfgs()
        units = units_from_graphs(graphs, self._repo_dir)
        self._read(graphs)
        self.spec = TreeSpec()
        if previous:
            # Why a drafting pass first: each scope is drafted as it materializes, so the ids to carry are known only
            # once the tree is; the pass below replays the renumbered specification.
            self._materialize(graphs, units, ROOT_SCOPE_ID, 1, max_depth)
            self._carry_ids(graphs, units, max_depth, previous, previous_spec)
        hierarchy = self._materialize(graphs, units, ROOT_SCOPE_ID, 1, max_depth)
        hierarchy.index_hierarchy()
        return hierarchy

    def build_incremental_hierarchy(
        self,
        static_analysis: StaticAnalysisResults,
        max_depth: int,
        spec: TreeSpec,
        persisted_scopes: Mapping[ScopeId, Any],
        repo_dir: Path,
        artifact_dir: Path,
        added_files: Collection[str] = (),
    ) -> ClusterScopeResult:
        """Replay ``spec`` over the live names; a new scope becomes a new rule, nothing else moves.

        ``added_files`` (repo-relative) are the files the persisted analysis never had. Why: the base static
        analysis is the saved pkl, which a run that failed after saving it leaves holding them already.
        """
        if max_depth < 1:
            raise ValueError("max_depth must be at least 1")
        base = static_analysis.incremental_base_results
        graphs = static_analysis.available_cfgs()
        if base is None:
            raise IncrementalCacheMissingError(artifact_dir)
        if spec.scope(ROOT_SCOPE_ID) is None:
            raise IncrementalCacheMissingError(artifact_dir, "the baseline carries no tree specification")
        if graphs and not base.available_cfgs():
            raise IncrementalCacheMissingError(artifact_dir, "the baseline static analysis carries no call graph")
        self.spec = spec
        self._repo_dir = repo_dir
        units = units_from_graphs(graphs, repo_dir)
        self._read(graphs)
        added = {normalize_repo_path(path, repo_dir) for path in added_files}
        base_units = [
            unit
            for unit in units_from_graphs(base.available_cfgs(), repo_dir)
            if normalize_repo_path(unit.unit_id, repo_dir) not in added
        ]
        baseline = _Baseline(persisted_scopes, repo_dir, base_units)
        self._baseline = baseline
        hierarchy = self._materialize(graphs, units, ROOT_SCOPE_ID, 1, max_depth, baseline=baseline)
        hierarchy.index_hierarchy()
        return hierarchy

    def build_scope_hierarchy(
        self,
        graphs: Mapping[str, CallGraph],
        max_depth: int,
        root_scope_id: ScopeId,
        spec: TreeSpec,
    ) -> ClusterScopeResult:
        """Replay or draft one existing component's scope and the tree below it.

        A scope the specification already calls a leaf comes back without groups; the
        caller decides what to tell the user.
        """
        if max_depth < 1:
            raise ValueError("max_depth must be at least 1")
        self.spec = spec
        self._read(graphs)
        units = self._scope_units(units_from_graphs(graphs, self._repo_dir), root_scope_id)
        if not is_root(root_scope_id):
            # The scope's own graphs, induced by the files its ancestors' replay placed in it, so a
            # partial run sees the units a full run would have handed it, data-only files included.
            graphs = self._induced_graphs(units, graphs)
        hierarchy = self._materialize(graphs, units, root_scope_id, 1, max_depth)
        hierarchy.index_hierarchy()
        return hierarchy

    def _read(self, graphs: Mapping[str, CallGraph]) -> None:
        """The file links and facts every split of this run weighs."""
        self._links = unit_links(graphs)
        self._facts = Facts.of(graphs, self._links)

    def _materialize(
        self,
        graphs: Mapping[str, CallGraph],
        units: list[Unit],
        scope_id: ScopeId,
        depth: int,
        max_depth: int,
        *,
        baseline: _Baseline | None = None,
        opened: tuple[ScopeSpec, Partition] | None = None,
    ) -> ClusterScopeResult:
        """The scope's groups and, down to ``max_depth``, theirs. ``opened`` is the scope already
        read by its parent, which reads each child to tell whether it opens."""
        result = ClusterScopeResult(scope_id=scope_id, graphs_by_language=dict(graphs))
        opened = opened or self._open(scope_id, units, baseline)
        if opened is None:
            return result
        scope, partition = opened
        result.leaf_clusters_by_language = self._leaf_clusters(graphs)
        leaf_by_unit = {
            file_path: cluster_id
            for partition_result in result.leaf_clusters_by_language.values()
            for cluster_id, files in partition_result.cluster_to_files.items()
            for file_path in files
        }
        previous_ids = baseline.component_ids(scope_id) if baseline is not None else frozenset()
        members_of = partition.members
        for rule in scope.rules:
            members = members_of.get(rule.component_id)
            if not members:
                continue
            # Every name voted; the members the agents own are the callables and classes.
            owned_by_language: dict[str, set[str]] = {}
            for unit in members:
                nodes = graphs[unit.language].nodes
                owned = {name for name in unit.names if nodes[name].type in CALLABLE_TYPES | CLASS_TYPES}
                owned_by_language.setdefault(unit.language, set()).update(owned)
            group = ClusterGroup(
                group_id=rule.component_id,
                name=rule.name,
                cluster_ids=sorted({leaf_by_unit[unit.unit_id] for unit in members}),
                previous_component_id=rule.component_id if rule.component_id in previous_ids else "",
            )
            group.symbol_members_by_language = owned_by_language
            for unit in members:
                group.file_reasons[unit.unit_id] = self._placement_reason(unit, rule, partition.placed_by[unit.unit_id])
            result.groups.append(group)
        result.connections = self._build_connections(graphs, result.groups)
        for group in result.groups:
            child_graphs = self._induced_graphs(members_of[group.group_id], graphs)
            child_units = units_from_graphs(child_graphs, self._repo_dir)
            child = self._open(group.group_id, child_units, baseline) if child_units else None
            group.expandable = child is not None
            if child is None or depth >= max_depth:
                continue
            children = self._materialize(
                child_graphs, child_units, group.group_id, depth + 1, max_depth, baseline=baseline, opened=child
            )
            group.expandable = bool(children.groups)
            group.children = children if children.groups else None
        return result

    def _carry_ids(
        self,
        graphs: Mapping[str, CallGraph],
        units: list[Unit],
        max_depth: int,
        previous: Mapping[ScopeId, Any],
        previous_spec: TreeSpec | None,
    ) -> None:
        """Renumber the drafted specification so every component that continues a previous one keeps its id.

        Why top-down, and new ids above any the scope used: a kept id keeps its parent's prefix, and a retired id
        never comes back meaning something else.
        """
        previous_keys = {
            component.component_id: component_member_keys(component)
            for scope in previous.values()
            for component in scope.components
            if component.component_id
        }
        by_members = {keys: component_id for component_id, keys in sorted(previous_keys.items()) if keys}
        ids: dict[str, str] = {}
        last_ids: dict[ScopeId, int] = {}

        def visit(
            scope_id: ScopeId, final_id: ScopeId, scope_units: list[Unit], previous_id: ScopeId | None, depth: int
        ) -> None:
            scope = self.spec.scope(scope_id)
            if scope is None or scope.is_leaf:
                return
            partition = replay(scope_units, scope)
            live = {
                rule.component_id: self._member_keys(partition.members.get(rule.component_id, []), graphs)
                for rule in scope.rules
            }
            # Past max_depth the draft has rules this run never builds: they continue nothing.
            built = depth <= max_depth
            previous_scope = previous.get(previous_id) if built and previous_id is not None else None
            # The previous components of this scope by their local number. Only an id this scheme issues under that
            # scope has one; a legacy or hand-edited id continues nothing, so no two ids can end up the same.
            numbered: dict[str, str] = {}
            if previous_scope is not None and previous_id is not None:
                previous_prefix = CodeBoardingClusterIds.prefix_for_scope(previous_id)
                for component in previous_scope.components:
                    parent, _, local = component.component_id.rpartition(".")
                    if parent == previous_prefix and re.fullmatch(r"[1-9][0-9]*", local):
                        numbered[component.component_id] = local
            drawn = [component_id for component_id, keys in live.items() if keys]
            # Save-time absorption lifts a lone expanded component's children into this scope, so they are the
            # ones that face this scope's previous components.
            lone_scope = self.spec.scope(drawn[0]) if len(drawn) == 1 and depth < max_depth else None
            lone = lone_scope is not None and not lone_scope.is_leaf
            candidates = [
                (file_overlap(live[rule_id], previous_keys[old_id]), rule_id, old_id)
                for rule_id in ([] if lone else drawn)
                for old_id in numbered
            ]
            matched: dict[str, str] = {}
            for overlap, rule_id, old_id in sorted(candidates, key=lambda c: (-c[0], c[1], c[2])):
                if overlap > CARRY_OVERLAP and rule_id not in matched and old_id not in matched.values():
                    matched[rule_id] = old_id
            prefix = CodeBoardingClusterIds.prefix_for_scope(final_id)
            used = [int(local) for local in numbered.values()]
            # Only a scope the previous run built published ids; the last_id of one it only drafted counts rules
            # nobody saw, so honouring it would skip ids on a first expansion.
            previous_last = (
                previous_spec.scope(previous_id)
                if previous_spec is not None and previous_id is not None and previous_scope is not None
                else None
            )
            last = max([*used, previous_last.last_id if previous_last is not None else 0], default=0)
            for rule in scope.rules:
                old_id = matched.get(rule.component_id)
                if old_id is not None:
                    new_id = CodeBoardingClusterIds.qualify_local_id(numbered[old_id], prefix)
                    self.carried_from[new_id] = old_id
                else:
                    last += 1
                    new_id = CodeBoardingClusterIds.qualify_local_id(str(last), prefix)
                    # A component whose parent changed keeps no id, but identical members still carry its name.
                    same = by_members.get(live[rule.component_id])
                    if built and same is not None and same not in self.carried_from.values():
                        self.carried_from[new_id] = same
                ids[rule.component_id] = new_id
                child_previous = previous_id if lone else old_id
                visit(
                    rule.component_id, new_id, partition.members.get(rule.component_id, []), child_previous, depth + 1
                )
            last_ids[final_id] = last

        visit(ROOT_SCOPE_ID, ROOT_SCOPE_ID, units, ROOT_SCOPE_ID, 1)
        self.spec.renumber(ids, last_ids)
        logger.info("[Names] %d of the drafted components continue a previous one", len(self.carried_from))

    def _member_keys(self, members: Iterable[Unit], graphs: Mapping[str, CallGraph]) -> frozenset[MemberKey]:
        """The members a component drawn over ``members`` owns: its callables and classes."""
        return frozenset(
            (normalize_repo_path(unit.unit_id, self._repo_dir), name)
            for unit in members
            for name in unit.names
            if graphs[unit.language].nodes[name].type in CALLABLE_TYPES | CLASS_TYPES
        )

    def _open(
        self, scope_id: ScopeId, units: list[Unit], baseline: _Baseline | None
    ) -> tuple[ScopeSpec, Partition] | None:
        """The scope's rules and where they place ``units``; ``None`` for a closed box.

        A box is closed when its spec calls it a leaf, or when its rules place the units in fewer
        than two parts: a split is two parts or more. Units no rule claims become the loose files,
        on every path, so none is dropped. Files deleted since the split was drawn
        leave it with one, whichever path reads it (an update, an expand on demand, a parent
        checking whether a child opens), and the box then closes for good. Incremental runs never
        draft a scope again, so a closed box does not reopen and a leaf does not split as it grows.
        """
        scope = self._scope_rules(scope_id, units)
        if scope.is_leaf:
            return None
        partition = replay(units, scope)
        if baseline is not None:
            partition = self._admit_new_scopes(scope, units, partition, baseline)
        if partition.unplaced:
            # Files no rule claims (new since the scope was drafted, on an update or an expand
            # of a box the update never reached) are never dropped: they are the loose files.
            taken = baseline.component_ids(scope_id) if baseline is not None else ()
            scope.rules.append(replace(loose_rule(units), component_id=scope.next_id(taken)))
            partition = replay(units, scope)
        if baseline is not None:
            self._retire_empty_rules(scope, partition)
        if not is_root(scope_id) and sum(1 for rule in scope.rules if partition.members.get(rule.component_id)) < 2:
            self.spec.set_scope(ScopeSpec(scope_id, rung=LEAF, leaf_reason="one part left after an update"))
            for rule in scope.rules:
                self._drop_scopes_below(rule.component_id)
            return None
        return scope, partition

    def _scope_units(self, units: list[Unit], scope_id: ScopeId) -> list[Unit]:
        """The units a scope holds: every unit at the root, else its rule's members in the parent's replay."""
        if is_root(scope_id):
            return units
        parent_id = scope_id.rpartition(".")[0] or ROOT_SCOPE_ID
        parent = self.spec.scope(parent_id)
        if parent is None:
            return []
        return replay(self._scope_units(units, parent_id), parent).members.get(scope_id, [])

    def _scope_rules(self, scope_id: ScopeId, units: list[Unit]) -> ScopeSpec:
        """The scope's rules from the specification, drafted now if it was never reached.

        A drafted scope folds its parts that draw nothing into the parts they link to, so its
        stored rules alone place every unit where it is drawn, on this run and every later one.
        """
        scope = self.spec.scope(scope_id)
        if scope is not None:
            return scope
        if is_root(scope_id):
            scope = draft_root(units, self._links)
        else:
            parent = self.spec.scope(scope_id.rpartition(".")[0] or ROOT_SCOPE_ID)
            rule = next((rule for rule in parent.rules if rule.component_id == scope_id), None) if parent else None
            scope = split_scope(scope_id, units, self._facts, rule.guests if rule else ())
        scope = fold_undrawn(scope, units, self._facts)
        self.spec.set_scope(scope)
        return scope

    def _drop_scopes_below(self, component_id: ComponentId) -> None:
        for scope_id in [s for s in self.spec.scopes if s == component_id or s.startswith(f"{component_id}.")]:
            del self.spec.scopes[scope_id]

    def _admit_new_scopes(
        self,
        scope: ScopeSpec,
        units: list[Unit],
        partition: Partition,
        baseline: _Baseline,
    ) -> Partition:
        """Append a rule for every group of new units that leaves the tree of the baseline's units in this scope.

        Why the baseline's tree, of this scope only: a scope drawn from words owns no prefix at
        all; a directory whose every file was replaced in one update is not a new directory; and
        a sibling's directories must not decide where this scope's new files diverge. Why new
        units only: a unit the baseline already placed is a rule's residue. Why prefix only: a
        new rule with words could re-vote an existing unit.
        """
        taken = baseline.component_ids(scope.scope_id)
        if scope.rung in KEYED_RUNGS:
            return self._admit_by_links(scope, units, partition, baseline, taken)
        owned = {prefix for rule in scope.rules for prefix in rule.prefixes + rule.fallback_prefixes}
        settled = {unit.position for unit in self._scope_units(baseline.units, scope.scope_id)}
        fresh: dict[Prefix, list[Unit]] = {}
        for unit in (unit for members in partition.new_scopes.values() for unit in members if baseline.is_new(unit)):
            fresh.setdefault(divergence(unit.position, settled), []).append(unit)
        added = False
        for key, members in sorted(fresh.items()):
            # Files that declare nothing are no part of their own: they stay with the rule whose
            # fallback holds them, else the loose files.
            # A folder the baseline already had is not new: a rule on it would take its unchanged files.
            existing = any(position[: len(key)] == key for position in settled)
            if (
                len(members) < 2
                or key in owned
                or existing
                or not any(unit.unit_id in self._facts.drawn for unit in members)
            ):
                continue
            scope.rules.append(
                ComponentRule(scope.next_id(taken), key[-1] if key else "New scope", prefixes=(key,), origin=NEW_SCOPE)
            )
            added = True
            logger.info("[Names] %s: new scope %s (%d units)", scope.scope_id, ".".join(key), len(members))
        return replay(units, scope) if added else partition

    def _admit_by_links(
        self, scope: ScopeSpec, units: list[Unit], partition: Partition, baseline: _Baseline, taken: frozenset[str]
    ) -> Partition:
        """A split of files by name, calls or one box per file owns files, not folders: a new file
        joins the child it shares the most links with, which records its key; one with no link
        joins the loose files.

        Why every new file no key claims, and not only the unplaced ones: once the loose files
        exist, their fallback catches each later new file before its links are read.
        """
        fresh = [unit for unit in units if baseline.is_new(unit) and partition.placed_by.get(unit.unit_id) != PREFIX]
        if not fresh:
            return partition
        rules = list(scope.rules)
        named = [index for index, rule in enumerate(rules) if not rule.is_fallback_only]
        for unit in fresh:
            found = follow([unit], [partition.members.get(rules[i].component_id, []) for i in named], self._links)
            if found is not None:
                index = named[found]
                rules[index] = replace(rules[index], prefixes=rules[index].prefixes + (unit.key,))
        scope.rules[:] = rules
        return replay(units, scope)

    def _retire_empty_rules(self, scope: ScopeSpec, partition: Partition) -> None:
        """Drop a rule that claims nothing, and the scopes below it, so the spec matches the tree.

        A fallback-only rule stays: it is the scope's last resort and legitimately empty.
        """
        for rule in list(scope.rules):
            if rule.is_fallback_only or partition.size(rule.component_id):
                continue
            scope.rules.remove(rule)
            self._drop_scopes_below(rule.component_id)
            logger.info("[Names] %s: retired %s (%s), it claims nothing", scope.scope_id, rule.component_id, rule.name)

    @staticmethod
    def _placement_reason(unit: Unit, rule: ComponentRule, placed_by: str) -> str:
        """Explain the deterministic rule that assigned one file to a group."""
        if placed_by == PREFIX and unit.key in rule.guests:
            return (
                "a guest: moved in from a tiny folder or a part that declares no function, method or class, "
                "to the part it links to most"
            )
        if placed_by == PREFIX:
            matches = [prefix for prefix in rule.prefixes if unit.key[: len(prefix)] == prefix]
            prefix = max(matches, key=len, default=())
            return f"matches namespace prefix {'.'.join(prefix) or '<root>'}"
        if placed_by == TERM:
            return f"qualified names match group terms: {', '.join(rule.terms)}"
        if placed_by == FALLBACK:
            matches = [prefix for prefix in rule.fallback_prefixes if unit.position[: len(prefix)] == prefix]
            prefix = max(matches, key=len, default=())
            return f"falls under fallback prefix {'.'.join(prefix) or '<root>'}"
        return "not claimed by a named grouping rule"

    @staticmethod
    def _leaf_clusters(graphs: Mapping[str, CallGraph]) -> dict[str, ClusterResult]:
        """File leaves per language, ids disjoint across languages."""
        leaves: dict[str, ClusterResult] = {}
        offset = 0
        for language in sorted(graphs):
            partition = file_leaf_clusters(graphs[language])
            leaves[language] = ClusterResult(
                clusters={cluster_id + offset: members for cluster_id, members in partition.clusters.items()},
                cluster_to_files={
                    cluster_id + offset: files for cluster_id, files in partition.cluster_to_files.items()
                },
                file_to_clusters={
                    path: {cluster_id + offset for cluster_id in ids}
                    for path, ids in partition.file_to_clusters.items()
                },
                strategy=FILE_STRATEGY,
            )
            offset += len(partition.clusters)
        return leaves

    @staticmethod
    def _induced_graphs(members: Iterable[Unit], graphs: Mapping[str, CallGraph]) -> dict[str, CallGraph]:
        """The per-language subgraphs of the members' files, every declaration included.

        Why files and not the agents' symbol members: the child scope was drafted over the units
        its parent placed, data-only files among them, and must replay over the same.
        """
        files = {(unit.language, unit.unit_id) for unit in members}
        child_graphs: dict[str, CallGraph] = {}
        for language, graph in graphs.items():
            names = {name for name, node in graph.nodes.items() if (language, node.file_path) in files}
            if names:
                child_graphs[language] = graph.filter_by_nodes(names)
        return child_graphs

    @staticmethod
    def _build_connections(graphs: Mapping[str, CallGraph], groups: list[ClusterGroup]) -> list[GroupConnection]:
        group_id_by_qualified_name = {
            (language, qualified_name): group.group_id
            for group in groups
            for language, qualified_names in group.symbol_members_by_language.items()
            for qualified_name in qualified_names
        }
        by_pair: dict[tuple[ComponentId, ComponentId], GroupConnection] = {}
        for language, graph in graphs.items():
            for edge in graph.edges:
                source = edge.get_source()
                target = edge.get_destination()
                source_group = group_id_by_qualified_name.get((language, source), "")
                target_group = group_id_by_qualified_name.get((language, target), "")
                if not source_group or not target_group or source_group == target_group:
                    continue
                connection = by_pair.setdefault(
                    (source_group, target_group),
                    GroupConnection(source_group_id=source_group, target_group_id=target_group),
                )
                connection.edges.append(
                    ClusterConnectionEdge(
                        language=language,
                        source_qualified_name=source,
                        target_qualified_name=target,
                        call_sites=edge.call_sites,
                    )
                )
        return [by_pair[pair] for pair in sorted(by_pair)]


class _Baseline:
    """What the previous run knew: component ids per scope, and every file its graph declared.

    Why the graph and not the persisted members: a file declaring only data is a unit the
    partition places but never a member the agents describe, so it is absent from
    ``file_methods`` and would look new on every run.
    """

    def __init__(self, persisted_scopes: Mapping[ScopeId, Any], repo_dir: Path, units: Iterable[Unit]) -> None:
        self._repo_dir = repo_dir
        self._ids_by_scope = {
            scope_id: frozenset(component.component_id for component in scope.components if component.component_id)
            for scope_id, scope in persisted_scopes.items()
        }
        self.units = list(units)
        """The baseline's units, for the tree a new directory must leave to be one."""
        self._files = {normalize_repo_path(unit.unit_id, repo_dir) for unit in self.units}

    def component_ids(self, scope_id: ScopeId) -> frozenset[ComponentId]:
        return self._ids_by_scope.get(scope_id, frozenset())

    def is_new(self, unit: Unit) -> bool:
        return normalize_repo_path(unit.unit_id, self._repo_dir) not in self._files


def hierarchy_differs(hierarchy: ClusterScopeResult, persisted_scopes: Mapping[ScopeId, Any]) -> bool:
    """Whether any scope gained, lost, or re-membered a component against what was persisted."""
    for scope_id, scope in _scopes(hierarchy):
        persisted = persisted_scopes.get(scope_id)
        if persisted is None:
            return True
        persisted_members = {
            component.component_id: {
                method.qualified_name for group in component.file_methods for method in group.methods
            }
            for component in persisted.components
            if component.component_id
        }
        live_members = {group.group_id: group.qualified_names for group in scope.groups}
        if set(live_members) != set(persisted_members):
            return True
        if any(live_members[component_id] != persisted_members[component_id] for component_id in live_members):
            return True
    return False


def _scopes(scope: ClusterScopeResult) -> Iterable[tuple[ScopeId, ClusterScopeResult]]:
    yield scope.scope_id, scope
    for group in scope.groups:
        if group.children is not None:
            yield from _scopes(group.children)

import copy
import json
import logging
import os
import re
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from langchain_core.language_models import BaseChatModel

from agents.agent_responses import (
    AnalysisInsights,
    Component,
    Relation,
    SourceCodeReference,
)
from agents.component_ownership import ComponentOwnershipIndex
from diagram_analysis.incremental_update import (
    IncrementalUpdater,
    prune_empty_components,
    remove_deleted_files,
)
from agents.incremental_results import RecursiveScopeUpdateResult
from agents.file_index_models import FileEntry, FileMethodGroup, MethodEntry
from agents import LLM_VERSION
from agents.llm_config import get_current_agent_model_ref, initialize_agent_llm
from agents.llm_errors import LLMAuthError, LLMQuotaError, is_quota_exhausted, llm_failure_properties
from agents.relation_edges import (
    index_relation_endpoints,
    preserve_unchanged_relations,
    prune_ungrounded_edges,
)
from agents.scope_ids import ROOT_SCOPE_ID
from infra.clustering_ids import CodeBoardingClusterIds
from infra.constants import ROOT_DOCUMENT_NAMES
from agents.scope_analysis_agent import ScopeAnalysisAgent
from agents.content_hash import SourceCache, hash_repo_source_files, tree_hash_from_file_hashes
from diagram_analysis.analysis_json import (
    OUTPUT_VERSION,
    BuiltWith,
    FileCoverageReport,
    FileCoverageSummary,
    NotAnalyzedFile,
    file_nested_relation_edges,
)
from diagram_analysis.exceptions import (
    ClusteringScopeUnavailableError,
    ScopeContainmentError,
    ScopeSemanticsError,
    UnreadableAnalysisError,
)
from diagram_analysis.file_coverage import FileCoverage
from diagram_analysis.file_index import build_files_index, refresh_method_spans_from_cfg
from diagram_analysis.io_utils import load_analysis_metadata, load_full_analysis, save_analysis, write_fingerprint
from diagram_analysis.incremental_changes import compute_changed_members, members_with_changed_calls
from diagram_analysis.scope_assembly import ScopeAssembler
from infra.repo_utils.path_utils import normalize_repo_path
from infra.utils import ANALYSIS_FILENAME, sanitize
from diagram_analysis.scope_plan import plan_scope_result_update
from diagram_analysis.tree_shape import absorb_single_child_components
from health.config import initialize_health_dir, load_health_config
from health.runner import run_health_checks
from infra.monitoring import StreamingStatsWriter
from infra.monitoring.mixin import MonitoringMixin
from infra.monitoring.paths import get_monitoring_run_dir
from infra.repo_utils.change_detector import ChangeSet
from infra.repo_utils.ignore import RepoIgnoreManager
from static_analyzer import StaticAnalysisFatalError, StaticAnalyzer, get_static_analysis
from static_analyzer.analysis_cache import STATIC_ANALYSIS_TAG, StaticAnalysisCache, built_keys, moved_languages
from static_analyzer.analysis_result import StaticAnalysisResults
from diagram_analysis.reference_resolver import StaticReferenceResolver
from diagram_analysis.cluster_relations import (
    build_global_node_to_component_map,
    build_global_relations,
    is_self_or_descendant,
    iter_ancestor_ids,
)
from static_analyzer.clustering import (
    GROUPING_VERSION,
    ClusterGroup,
    ClusterScopeResult,
)
from static_analyzer.clustering.exceptions import IncrementalCacheMissingError
from static_analyzer.clustering.names.spec import SPEC_VERSION, TreeSpec
from static_analyzer.clustering.names.tokens import humanize, is_natural_name
from static_analyzer.clustering.service import (
    ClusteringService,
    component_member_keys,
    hierarchy_differs,
    membership_overlap,
)
from static_analyzer.config import AdapterName
from static_analyzer.programming_language import ProgrammingLanguage
from static_analyzer.scanner import ProjectScanner
from infra.monitoring.telemetry.events import track_analysis

logger = logging.getLogger(__name__)

_EMPTY_PERSISTED_SCOPES: Mapping[str, AnalysisInsights] = MappingProxyType({})


NAME_LOCK_OVERLAP = 0.8
"""A component that still holds this much of what its predecessor held keeps that predecessor's name."""

CarryMode = Literal["names", "ids", "none"]
"""What a full run keeps from the analysis it replaces: ids and the names, descriptions and relation labels of the
components it continues; ids only, with every component described again; or nothing."""


def _empty_analysis_message(repo_name: str, scanned: list[ProgrammingLanguage]) -> str:
    """Describe empty static analysis using the scanner's supported-language results."""
    supported = ", ".join(AdapterName)
    if not scanned:
        return (
            f"CodeBoarding detected no supported languages with counted code in {repo_name}. "
            "The repository may have no source files, only unsupported languages, or only files with "
            f"no counted code. Supported languages: {supported}."
        )
    analysable = ", ".join(pl.language for pl in scanned)
    return (
        f"Analysis of {analysable} in {repo_name} produced no results, so there is no architecture to build. "
        "Check whether .codeboardingignore or the default ignore rules exclude every source file, "
        "and look for 'Error during engine analysis' earlier in this log for language-server failures."
    )


def component_depth(component_id: str | None) -> int:
    """Return the absolute diagram depth for a hierarchical component id."""
    if not component_id:
        return 1
    return component_id.count(".") + 1


def _component_expansion_seeds(components: list[Component], max_depth: int) -> list[tuple[Component, int]]:
    """Return components that may still be expanded, paired with absolute depth."""
    return [
        (component, depth) for component in components if (depth := component_depth(component.component_id)) < max_depth
    ]


def _owned_method_keys(components: Iterable[Component]) -> set[tuple[str, str]]:
    """The ``(file_path, qualified_name)`` set the given components collectively own."""
    return {key for component in components for key in component_member_keys(component)}


def _key_entity_is_owned(
    entity: SourceCodeReference,
    member_keys: set[tuple[str, str]],
    repo_dir: Path,
) -> bool:
    """Return whether a key entity still names one of the component's methods."""
    if entity.reference_file is None:
        return any(qualified_name == entity.qualified_name for _path, qualified_name in member_keys)
    entity_key = (normalize_repo_path(entity.reference_file, repo_dir), entity.qualified_name)
    normalized_keys = {(normalize_repo_path(path, repo_dir), qualified_name) for path, qualified_name in member_keys}
    return entity_key in normalized_keys


def _reconcile_child_scope(
    parent: Component,
    child_scope: AnalysisInsights,
    parent_keys: set[tuple[str, str]],
    child_keys: set[tuple[str, str]],
    repo_dir: Path,
) -> None:
    """Bring a child scope's membership up to its parent's, preserving unchanged placements.

    ``update_scope`` may shift a handful of methods into or out of a parent. Re-clustering
    the whole subtree to absorb that would renumber sub-components nothing touched, so
    instead drop only the departed methods — the double-ownership fix — and graft each
    entered method onto the child component with the strongest same-file affinity, leaving
    every method that stayed exactly where it was.
    """
    departed = child_keys - parent_keys
    entered = parent_keys - child_keys
    if departed:
        for child in child_scope.components:
            had_methods = any(group.methods for group in child.file_methods)
            for group in child.file_methods:
                group.methods = [m for m in group.methods if (group.file_path, m.qualified_name) not in departed]
            child.file_methods = [group for group in child.file_methods if group.methods]
            remaining = set(component_member_keys(child))
            child.key_entities = [
                entity for entity in child.key_entities if _key_entity_is_owned(entity, remaining, repo_dir)
            ]
            if had_methods and not remaining:
                child.source_cluster_ids = []
    if entered:
        parent_methods = {
            (group.file_path, method.qualified_name): method
            for group in parent.file_methods
            for method in group.methods
        }
        _graft_entered_methods(child_scope, entered, parent_methods)
    if departed:
        # Membership moved, so a scoped relation may cite a method that just left. Those are
        # consumed as authoritative by ``build_global_relations``, so they must go — but only
        # THEY must. Clearing the whole scope left the next step with no baseline to compare
        # against, so `preserve_unchanged_relations` was skipped outright and every relation in
        # the scope came back re-worded: measured on `referenced-symbol-deleted`, scopes 3 and
        # 3.2 arrived with 0 baseline pairs and produced 8 re-wordings whose call sets were
        # byte-identical. Relations that never mention a departed method are kept so their
        # wording can be carried forward.
        departed_qnames = {qualified_name for _path, qualified_name in departed}
        child_scope.components_relations = [
            relation
            for relation in child_scope.components_relations
            if not any(
                edge.source.qualified_name in departed_qnames or edge.target.qualified_name in departed_qnames
                for edge in [*relation.key_edges, *relation.all_edges]
            )
        ]
    child_scope.files = build_files_index(child_scope, repo_dir)


def _graft_entered_methods(
    child_scope: AnalysisInsights,
    entered: set[tuple[str, str]],
    parent_methods: dict[tuple[str, str], MethodEntry],
) -> None:
    """Place each entered method on the child component that already owns most of its file."""
    file_owner_counts: defaultdict[str, Counter[str]] = defaultdict(Counter)
    child_by_id: dict[str, Component] = {}
    for child in child_scope.components:
        child_by_id[child.component_id] = child
        for group in child.file_methods:
            file_owner_counts[group.file_path][child.component_id] += len(group.methods)
    # Deterministic home for a method whose file no child owns yet.
    fallback = max(
        child_scope.components,
        key=lambda c: (sum(len(g.methods) for g in c.file_methods), c.component_id),
    )
    for file_path, qualified_name in sorted(entered):
        counts = file_owner_counts.get(file_path)
        target = child_by_id[max(counts, key=lambda cid: (counts[cid], cid))] if counts else fallback
        _append_method(target, file_path, parent_methods[(file_path, qualified_name)])
        file_owner_counts[file_path][target.component_id] += 1


def _append_method(component: Component, file_path: str, method: MethodEntry) -> None:
    for group in component.file_methods:
        if group.file_path == file_path:
            if all(existing.qualified_name != method.qualified_name for existing in group.methods):
                group.methods.append(method)
            return
    component.file_methods.append(FileMethodGroup(file_path=file_path, methods=[method]))


@dataclass
class _ComponentBaseline:
    """One component's pre-update metadata and membership, for verbatim restoration."""

    name: str
    description: str
    key_entities: list[SourceCodeReference]
    source_cluster_ids: list[str]
    member_keys: frozenset[tuple[str, str]]
    member_qnames: frozenset[str]


@dataclass
class _MembershipBaseline:
    """Pre-update snapshot the incremental restores unchanged components from."""

    meta_by_id: dict[str, _ComponentBaseline] = field(default_factory=dict)
    # sub-scope_id -> a verbatim deep copy of the child-scope analysis, so a component with
    # no changed member anywhere in its subtree can have its whole sub-component structure
    # (which method sits in which child) restored, not just its top-level ownership.
    scope_by_id: dict[str, AnalysisInsights] = field(default_factory=dict)


@dataclass
class _IncrementalPreparation:
    """Clustering inputs prepared before incremental updates run."""

    structure_changed: bool
    baseline_membership: _MembershipBaseline
    has_membership_changes: bool = False
    has_source_changes: bool = False

    @property
    def has_changes(self) -> bool:
        return self.structure_changed or self.has_membership_changes or self.has_source_changes


def _iter_incremental_scopes(
    root_analysis: AnalysisInsights,
    sub_analyses: dict[str, AnalysisInsights],
) -> Iterator[tuple[str, AnalysisInsights]]:
    """Yield ``(scope_id, analysis)`` for the root and every expanded sub-scope."""
    yield ROOT_SCOPE_ID, root_analysis
    for scope_id, sub in sub_analyses.items():
        yield scope_id, sub


def _capture_baseline_member_keys(
    root_analysis: AnalysisInsights,
    sub_analyses: dict[str, AnalysisInsights],
) -> dict[str, frozenset[tuple[str, str]]]:
    """Per-component ``{id -> frozenset((file, qname))}`` — the member-key half of the baseline.

    Captured before ``remove_deleted_files`` so a deleted method still shows as a membership
    change at save-time relation preservation. Deliberately lighter than
    ``_capture_membership_baseline`` (no deep copies of scopes/metadata), which the restore
    passes need captured *after* the scrub so they don't re-inject a deleted method.
    """
    keys: dict[str, frozenset[tuple[str, str]]] = {}
    for _scope_id, analysis in _iter_incremental_scopes(root_analysis, sub_analyses):
        for component in analysis.components:
            if not component.component_id:
                continue
            keys[component.component_id] = component_member_keys(component)
    return keys


def _capture_membership_baseline(
    root_analysis: AnalysisInsights,
    sub_analyses: dict[str, AnalysisInsights],
) -> _MembershipBaseline:
    """Snapshot per-scope method ownership and per-component metadata before the update.

    The clustering hierarchy repairs ownership before it is applied. This snapshot retains
    component metadata and unchanged child scopes that can be restored verbatim afterward.
    """
    return _MembershipBaseline(
        meta_by_id=_component_baselines([root_analysis, *sub_analyses.values()]),
        scope_by_id={scope_id: analysis.model_copy(deep=True) for scope_id, analysis in sub_analyses.items()},
    )


def _component_baselines(scopes: Iterable[AnalysisInsights]) -> dict[str, _ComponentBaseline]:
    """Each component's metadata and membership, by id."""
    baselines: dict[str, _ComponentBaseline] = {}
    for analysis in scopes:
        for component in analysis.components:
            if not component.component_id:
                continue
            keys = component_member_keys(component)
            baselines[component.component_id] = _ComponentBaseline(
                name=component.name,
                description=component.description,
                key_entities=[entity.model_copy(deep=True) for entity in component.key_entities],
                source_cluster_ids=list(component.source_cluster_ids),
                member_keys=keys,
                member_qnames=frozenset(qualified_name for _path, qualified_name in keys),
            )
    return baselines


def _restore_unchanged_metadata(
    root_analysis: AnalysisInsights,
    sub_analyses: dict[str, AnalysisInsights],
    baseline: _MembershipBaseline,
    changed_members: set[str],
    changed_files: set[str],
) -> set[str]:
    """Restore name/description/key_entities of components identical to their baseline.

    A component with the same membership as the baseline, no body-changed member, and no
    module-level edit in a file it owns did not genuinely change; the planner may still have
    reworded it. Restoring its metadata and returning its id lets the caller drop it from the
    refresh set, so its relations to other unchanged components are carried over verbatim
    rather than re-derived.
    """
    unchanged_ids: set[str] = set()
    for _scope_id, analysis in _iter_incremental_scopes(root_analysis, sub_analyses):
        for component in analysis.components:
            meta = baseline.meta_by_id.get(component.component_id)
            if meta is None:
                continue
            final_keys = component_member_keys(component)
            owns_changed_file = any(group.file_path in changed_files for group in component.file_methods)
            # Ignore membership changes caused only by symbols the commit added or deleted.
            drifted = {key for key in (final_keys ^ meta.member_keys) if key[1] not in changed_members}
            if drifted:
                continue
            # Membership is baseline-identical, so everything DERIVED FROM MEMBERSHIP is restored
            # even when a body inside the component changed. Cluster ids are the repartition's
            # own numbering for the same set of methods, and key entities are a choice among
            # those methods — editing one method's body makes neither of them wrong. Gating both
            # on "owns a changed file" re-authored them for every component that merely shares a
            # file with the edit: measured on `referenced-symbol-deleted`, 11 components changed
            # cluster ids and 3 changed key entities for a commit that deleted one function.
            if final_keys or not meta.member_keys:
                component.source_cluster_ids = list(meta.source_cluster_ids)
            # An entity survives unless its symbol is GONE. Editing a method's body does not
            # make the class it lives in a worse choice of key entity — dropping on "changed"
            # rather than "deleted" is why `File` and `LazyFile` vanished from three components
            # when one method inside them was edited.
            live_qnames = {qname for _path, qname in final_keys}
            component.key_entities = [
                entity.model_copy(deep=True) for entity in meta.key_entities if entity.qualified_name in live_qnames
            ]
            if (meta.member_qnames & changed_members) or owns_changed_file:
                continue
            # Prose is held to the stricter gate: a component whose code changed may honestly
            # want re-describing, and only a component nothing touched is safe to call unchanged.
            component.name = meta.name
            component.description = meta.description
            unchanged_ids.add(component.component_id)
    return unchanged_ids


def _fully_unchanged_component_ids(
    root_analysis: AnalysisInsights,
    sub_analyses: dict[str, AnalysisInsights],
    baseline: _MembershipBaseline,
    changed_members: set[str],
    changed_files: set[str],
    protected_ids: set[str],
) -> set[str]:
    """Ids of components whose entire subtree is byte-identical to the baseline.

    A component qualifies when, at every depth, no member changed, no file it owns had a
    module-level edit, and it neither gained nor lost a member. Containment (parent is a
    superset of every descendant) means a component's own top-level member set already spans
    its whole subtree, so testing that set is enough: no member qname is in ``changed_members``,
    no owned file is in ``changed_files``, and the live keys equal the baseline. A subtree
    holding a freshly created component is excluded — restoring it verbatim would delete that
    component, and new components are never restored.
    """
    fully_unchanged: set[str] = set()
    for _scope_id, analysis in _iter_incremental_scopes(root_analysis, sub_analyses):
        for component in analysis.components:
            cid = component.component_id
            meta = baseline.meta_by_id.get(cid)
            if meta is None or meta.member_qnames & changed_members:
                continue
            if any(group.file_path in changed_files for group in component.file_methods):
                continue
            if any(is_self_or_descendant(protected_id, cid) for protected_id in protected_ids):
                continue
            if component_member_keys(component) == meta.member_keys:
                fully_unchanged.add(cid)
    return fully_unchanged


def _restore_unchanged_subtrees(
    root_analysis: AnalysisInsights,
    sub_analyses: dict[str, AnalysisInsights],
    baseline: _MembershipBaseline,
    changed_members: set[str],
    changed_files: set[str],
    protected_ids: set[str],
) -> set[str]:
    """Restore the whole child-scope subtree of every fully-unchanged component, verbatim.

    The hierarchy repairs ownership at every clustered scope, but an entirely untouched
    descendant scope need not be rebuilt at all. Restore its baseline deep copy so metadata
    and child boundaries remain byte-for-byte stable.

    Returns the full set of preserved ids so the caller can skip them in the reconcile pass;
    the restore itself only rewrites each maximal subtree once (restoring a root already
    covers its descendants).
    """
    fully_unchanged = _fully_unchanged_component_ids(
        root_analysis, sub_analyses, baseline, changed_members, changed_files, protected_ids
    )
    for scope_id, analysis in _iter_incremental_scopes(root_analysis, sub_analyses):
        # A component whose parent scope is also fully unchanged is restored by that parent.
        if scope_id != ROOT_SCOPE_ID and scope_id in fully_unchanged:
            continue
        for component in analysis.components:
            cid = component.component_id
            if cid not in fully_unchanged:
                continue
            for descendant_id, baseline_scope in baseline.scope_by_id.items():
                if is_self_or_descendant(descendant_id, cid):
                    sub_analyses[descendant_id] = baseline_scope.model_copy(deep=True)
    return fully_unchanged


def _incremental_changed_component_ids(
    root_analysis: AnalysisInsights,
    sub_analyses: dict[str, AnalysisInsights],
    baseline_component_ids: set[str],
    baseline_member_keys: dict[str, frozenset[tuple[str, str]]],
    changed_members: set[str],
    changed_files: set[str],
) -> set[str]:
    """Component ids whose global relations may legitimately differ from the baseline.

    A live component counts as changed when it is absent from the baseline (freshly
    created), owns a body-changed member, owns a file with a module-level edit no member
    represents (``changed_files``), or its live member-key set differs from the baseline —
    it gained or lost a member. Membership churn alone (a new caller of another component,
    or the last caller removed) relabels the edges between the two components even with no
    surviving body-hash change, so it must be treated as changed or the genuinely-new edge
    is dropped / the stale baseline edge restored. Because every ancestor scope lists a
    method in its own ``file_methods``, the owner of a change and all of its ancestors are
    captured together. Everything else is preserved verbatim.
    """
    # Files whose edit some member already accounts for. The file-level signal exists for a
    # MODULE-level edit no member represents — an import, a constant, a docstring — so applying
    # it to a file that also has a changed member flags every other co-owner of that file as
    # changed too. Measured on `referenced-symbol-deleted`: components 1, 3, 3.1, 3.2 and 4.2
    # own none of the five changed methods and most have identical membership, yet all were
    # marked changed because they co-own `types.py`/`utils.py` with the component that does.
    # That is what opens the label gate for their relations and re-words them.
    represented_files = {
        group.file_path
        for _scope, analysis in _iter_incremental_scopes(root_analysis, sub_analyses)
        for component in analysis.components
        for group in component.file_methods
        if any(method.qualified_name in changed_members for method in group.methods)
    }
    unrepresented_files = changed_files - represented_files

    changed: set[str] = set()
    for _scope_id, analysis in _iter_incremental_scopes(root_analysis, sub_analyses):
        for component in analysis.components:
            component_id = component.component_id
            if not component_id:
                continue
            live_keys = component_member_keys(component)
            body_changed = any(
                method.qualified_name in changed_members for group in component.file_methods for method in group.methods
            )
            file_changed = any(group.file_path in unrepresented_files for group in component.file_methods)
            # Membership counts as changed only when the difference involves a member the
            # commit itself touched. Re-clustering moves untouched methods between components
            # all the time; treating that as a change put components owning nothing the commit
            # reached into `changed_ids`, and their relations were then freely added and removed.
            drift = live_keys ^ baseline_member_keys.get(component_id, frozenset())
            membership_changed = any(qualified_name in changed_members for _path, qualified_name in drift)
            if component_id not in baseline_component_ids or body_changed or file_changed or membership_changed:
                changed.add(component_id)
    return changed


def carrier_of(carried: Mapping[str, str]) -> Callable[[str], str]:
    """Who continues an endpoint, of *carried* (live id to the old id it continues): ``""`` for none.

    An endpoint belongs to the component carried from its nearest ancestor-or-self. Why a lookup built once: it is
    asked for every end of every relation, and walking the ancestors keeps each answer to the endpoint's depth.
    """
    continues: dict[str, str] = {}
    for new, old in carried.items():
        continues[old] = max(continues.get(old, new), new)

    def carrier(endpoint: str) -> str:
        return next((continues[ancestor] for ancestor in iter_ancestor_ids(endpoint) if ancestor in continues), "")

    return carrier


def drawn_by_calls(relation: Relation) -> bool:
    """Whether call edges draw *relation*. Why it matters: the model may draw one without any between parents."""
    return bool(relation.all_edges or relation.key_edges)


def lift_relations(relations: Iterable[Relation], leaves: Mapping[str, Component]) -> dict[tuple[str, str], Relation]:
    """*relations* keyed by the *leaves* they land on: each end of one calls draw goes to the leaf that is it or its
    ancestor; one without calls stays where the model drew it.

    Why: a tree that lost levels below a component folds them into it, and a relation keyed by a component that
    since gained children holds no leaf's edges. Relations landing on one pair merge, combining their call edges
    under the label of the one with the most; one inside a single leaf, or with an end no leaf holds, goes.
    """
    carrier = carrier_of({leaf: leaf for leaf in leaves})
    landed: dict[tuple[str, str], list[Relation]] = {}
    unlifted: dict[tuple[str, str], Relation] = {}
    for relation in relations:
        if not drawn_by_calls(relation):
            unlifted[(relation.src_id, relation.dst_id)] = relation
            continue
        pair = (carrier(relation.src_id), carrier(relation.dst_id))
        if pair[0] and pair[1] and pair[0] != pair[1]:
            landed.setdefault(pair, []).append(relation)
    lifted = {
        (source, target): max(group, key=lambda relation: len(relation.all_edges)).model_copy(
            deep=True,
            update={
                "src_id": source,
                "dst_id": target,
                "src_name": leaves[source].name,
                "dst_name": leaves[target].name,
                "all_edges": Relation.unique_edges([edge for relation in group for edge in relation.all_edges]),
                "key_edges": Relation.unique_edges([edge for relation in group for edge in relation.key_edges]),
            },
        )
        for (source, target), group in landed.items()
    }
    return {**unlifted, **lifted}


def distinguish_expanded_component_names(
    root_analysis: AnalysisInsights,
    sub_analyses: dict[str, AnalysisInsights],
) -> list[tuple[str, str, str]]:
    """Give every expanded component a distinct document name; returns ``(id, old, new)`` per rename.

    Why: renderers write the root under a fixed name and one document per expanded component
    under ``sanitize(name)``, case-insensitively; scopes named in parallel can still collide.
    The `` (id)`` suffix an earlier save added goes first, so a component no longer expanded,
    or no longer colliding, gets its plain name back.
    """
    scopes = {ROOT_SCOPE_ID: root_analysis, **sub_analyses}
    components = {component.component_id: component for scope in scopes.values() for component in scope.components}
    renamed: list[tuple[str, str, str]] = []
    taken = {sanitize(name).casefold() for name in ROOT_DOCUMENT_NAMES}
    for component_id in CodeBoardingClusterIds.sort(set(components)):
        component = components[component_id]
        new_name = re.sub(rf" \({re.escape(component_id)}\)_*$", "", component.name)
        if component_id in sub_analyses:
            key = sanitize(new_name).casefold()
            if key in taken:
                new_name = f"{new_name} ({component_id})"
                while sanitize(new_name).casefold() in taken:
                    new_name += "_"
                logger.warning(
                    "Expanded components would share document '%s'; renamed %s to %r", key, component_id, new_name
                )
            taken.add(sanitize(new_name).casefold())
        if new_name == component.name:
            continue
        old_name = component.name
        component.name = new_name
        for scope_analysis in scopes.values():
            for relation in scope_analysis.components_relations:
                if relation.src_id == component_id and relation.src_name == old_name:
                    relation.src_name = new_name
                if relation.dst_id == component_id and relation.dst_name == old_name:
                    relation.dst_name = new_name
        renamed.append((component_id, old_name, new_name))
    return renamed


class DiagramGenerator:
    def __init__(
        self,
        repo_location: Path,
        temp_folder: Path,
        repo_name: str,
        output_dir: Path,
        depth_cap: int,
        run_id: str,
        log_path: str,
        project_name: str | None = None,
        monitoring_enabled: bool = False,
        static_analyzer: StaticAnalyzer | None = None,
        changes: ChangeSet | None = None,
    ):
        self.repo_location = repo_location
        self.temp_folder = temp_folder
        self.repo_name = repo_name
        self.output_dir = output_dir
        self.depth_cap = depth_cap
        self.project_name = project_name
        self.run_id = run_id
        self.log_path = log_path
        self.monitoring_enabled = monitoring_enabled
        self.force_full_analysis = False  # Set to True to skip incremental updates
        self.carry: CarryMode = "names"  # a forced run carries nothing
        # Source-tree changeset for the iterative path: the files the warm-start re-LSPs and
        # the members whose bodies changed. ``None`` is a full run.
        self.changes: ChangeSet | None = changes
        # Qnames whose method body changed vs the baseline, derived once per incremental run.
        # Ownership repair is independent of this signal; it drives metadata refresh and lets
        # the save-time global relation rebuild identify components the commit actually changed.
        self._changed_members: set[str] = set()
        # Changed files whose edit no hashed member represents (module-level/config content).
        # A component owning one of these counts as changed even with no body-hash or membership
        # change, so its metadata and global relations are re-derived, not carried over stale.
        self._changed_unattributed_files: set[str] = set()
        # The members a language analysed again in full now calls differently, though their files did not change;
        # the update reads it to tell a resave from an incremental run.
        self.members_with_moved_calls: set[str] = set()
        # The components an update found holding less code than before (deleted or moved files): described again,
        # their names kept by the usual overlap rule.
        self._components_that_lost_code: set[str] = set()
        # The static cache came back as it is, so there is nothing to write; or the run rebuilt a language and saves
        # it only with the finished analysis.
        self._static_analysis_unsaved = False
        # Incremental-only baseline captured at the top of ``generate_analysis_incremental``,
        # so the save-time global relation rebuild can carry an edge between two unchanged
        # components over verbatim instead of re-deriving (and re-labelling) it.
        # ``None`` => full analysis: rebuild every relation. Keyed by ``(src_id, dst_id)``.
        self._baseline_global_relations: dict[tuple[str, str], Relation] | None = None
        # Full run over a previous analysis: what that analysis said, and which drafted component
        # continues which of its components (new id -> previous id).
        self._previous: dict[str, _ComponentBaseline] | None = None
        self._previous_scopes: dict[str, AnalysisInsights] = {}
        self._previous_relations: list[Relation] = []
        self._previous_rule_names: dict[str, str] = {}
        self._previous_changed_files: set[str] = set()
        self._carried_from: dict[str, str] = {}
        self._baseline_component_ids: set[str] = set()
        # Per-component baseline member-key set, captured with the membership baseline. A
        # component whose live member keys differ from these gained or lost a member (without
        # necessarily a body-hash change), so its relations may legitimately relabel — the
        # save-time global rebuild must treat it as changed.
        self._baseline_member_keys: dict[str, frozenset[tuple[str, str]]] = {}
        # Whole-tree content hash, stamped into the pkl's sibling .sha file to name
        # the source state it reflects (NOT a cache gate). ``prepare_analysis``
        # fills it from the live tree when unset; ``None`` is a tag-less save.
        self.source_sha: str | None = None
        # Whole-tree ``{posix_path: sha16}`` fingerprint, computed once per run and
        # reused for source_sha, the sidecar, and every save's source_tree_hash
        # instead of re-walking the tree each time.
        self._source_tree_fingerprint: dict[str, str] | None = None
        self._static_analyzer = static_analyzer

        self.static_analysis: StaticAnalysisResults | None = None  # Cache static analysis for reuse
        # What each stage of this run is built with, recorded by the final save; set with the static analysis.
        self.built_with: BuiltWith | None = None
        # What a progress save records, ``(built_with, depth_cap)``: the analysis on disk until the final save, so a
        # run killed midway is not taken for a finished one. A full run's tree is new, so it records nothing.
        self._progress_record: tuple[BuiltWith | None, int] = (None, depth_cap)
        self.clustering_hierarchy: ClusterScopeResult | None = None
        # The tree specification the components are drawn from: drafted by a full analysis,
        # read back by every run that builds on one, persisted with every save.
        self.tree_spec: TreeSpec | None = None
        self._agent_llm: BaseChatModel | None = None
        self._incremental_preparation: _IncrementalPreparation | None = None
        self.scope_assembler = ScopeAssembler(repo_location)
        self.scope_analysis_agent: ScopeAnalysisAgent | None = None
        # Semantic analysis degrades to the deterministic names rather than failing the run, so
        # count the scopes that took that path: nothing else in the output says it happened.
        # Child scopes are enriched on the expansion pool, hence the lock.
        self._naming_counts_lock = threading.Lock()
        self._scopes_enriched = 0
        self._scopes_unnamed = 0
        # Settled component names by id, so a child scope is told the names it sits inside.
        self._names_by_id: dict[str, str] = {}
        self.incremental_updater: IncrementalUpdater | None = None
        self.file_coverage_data: dict = {}

        self._monitoring_agents: dict[str, MonitoringMixin] = {}
        self.stats_writer: StreamingStatsWriter | None = None
        self._analysis_start_time = time.time()

    @track_analysis
    def process_component(
        self, component: Component
    ) -> tuple[str, AnalysisInsights, list[Component]] | tuple[None, None, list]:
        return self._process_component(component)

    def deterministic_analysis(
        self,
        *,
        hierarchy_depth: int | None = None,
        target_component: Component | None = None,
        incremental: bool = False,
        persisted_scopes: Mapping[str, AnalysisInsights] = _EMPTY_PERSISTED_SCOPES,
    ) -> None:
        """Run source fingerprinting, static analysis, and deterministic clustering."""
        if incremental and target_component is not None:
            raise ValueError("Incremental clustering does not support a selected component scope")
        self._incremental_preparation = None
        self._analysis_start_time = time.time()
        # Fingerprint the whole tree once; source_sha, the sidecar, and every
        # save's source_tree_hash reuse it instead of re-walking per call.
        self._source_tree_fingerprint = hash_repo_source_files(self.repo_location)
        # Compute the source-state tag from live source when a caller didn't
        # supply one, so the pkl always gets a .sha sibling for the next
        # warm-start — no caller has to thread source_sha in.
        if self.source_sha is None:
            self.source_sha = self._source_tree_hash() or None

        if self._static_analyzer is not None:
            logger.info("Using injected StaticAnalyzer (clients already running)")
            static_analysis = self._get_static_with_injected_analyzer()
        else:
            static_analysis = self._get_static_with_new_analyzer()

        self.static_analysis = static_analysis
        current = BuiltWith(
            static_tag=STATIC_ANALYSIS_TAG,
            static_keys=built_keys(static_analysis),
            grouping_version=GROUPING_VERSION,
            llm_version=LLM_VERSION,
            model=get_current_agent_model_ref(),
            output_version=OUTPUT_VERSION,
        )
        if not incremental and target_component is None and not static_analysis.present_languages():
            scanned = ProjectScanner(self.repo_location).scan()
            raise StaticAnalysisFatalError(_empty_analysis_message(self.repo_name, scanned))
        recorded: BuiltWith | None = None
        if incremental or target_component is not None:
            stored = load_analysis_metadata(Path(self.output_dir)) or {}
            recorded = BuiltWith.model_validate(stored["built_with"]) if stored.get("built_with") else None
            self._progress_record = (recorded, int(stored.get("depth_cap", self.depth_cap)))
            # A partial run expands one component and leaves the rest as other versions built them.
            self.built_with = recorded if target_component is not None else current
        else:
            self.built_with = current
        if static_analysis.read_as_is is not None:
            pass  # nothing to write
        elif static_analysis.rebuilt_languages:
            # Why after the run: a retry that found the rebuilt graph as its base would see no call that changed.
            self._static_analysis_unsaved = target_component is None
        elif target_component is None or (recorded is not None and recorded.static_keys == current.static_keys):
            # Why now: a run that fails in a later stage keeps it, so the retry re-analyses only the files that moved.
            # Not a partial run's over other keys than the analysis records: the next update would take it for a
            # failed run's rebuild and regroup.
            self._persist_static_analysis_artifact()
        depth = hierarchy_depth if hierarchy_depth is not None else self.depth_cap
        if incremental:
            root_analysis = persisted_scopes.get(ROOT_SCOPE_ID)
            if root_analysis is None:
                raise ValueError("Incremental clustering requires the persisted root analysis")
            sub_analyses = {
                scope_id: analysis for scope_id, analysis in persisted_scopes.items() if scope_id != ROOT_SCOPE_ID
            }
            self.tree_spec = self._stored_tree_spec()
            self._incremental_preparation = self._prepare_incremental_clustering(root_analysis, sub_analyses, depth)
        elif target_component is None:
            carry = "none" if self.force_full_analysis else self.carry
            previous_scopes, previous_spec = self._previous_analysis() if carry != "none" else ({}, None)
            service = ClusteringService(self.repo_location)
            self.clustering_hierarchy = service.build_full_hierarchy(
                static_analysis, depth, previous_scopes, previous_spec
            )
            self.tree_spec = service.spec
            if previous_scopes and carry == "names":
                self._adopt_previous(previous_scopes, previous_spec, service.carried_from)
        else:
            # A partial run expands one component of an existing analysis, so it replays the
            # specification that analysis was drawn from rather than drafting a new one.
            self.tree_spec = self._stored_tree_spec()
            self._record_partial_names(target_component, persisted_scopes)
            scope = self._build_component_scope(target_component, depth)
            self.clustering_hierarchy = ClusterScopeResult(scope_id=ROOT_SCOPE_ID)
            self.clustering_hierarchy.register_scope(target_component.component_id, scope)

        # --- Capture Static Analysis Stats ---
        static_stats: dict[str, Any] = {"repo_name": self.repo_name, "languages": {}}
        scanner = ProjectScanner(self.repo_location)
        loc_by_language = {pl.language: pl.size for pl in scanner.scan()}
        for language in sorted(static_analysis.present_languages(), key=str):
            files = static_analysis.source_files_of_language(language)
            static_stats["languages"][language] = {
                "file_count": len(files),
                "lines_of_code": loc_by_language.get(language, 0),
            }

        # Build file coverage data from scanner's all_text_files and analyzed files
        self.file_coverage_data = self._build_file_coverage(scanner, static_analysis)

        self._run_health_report(static_analysis)

        if self.monitoring_enabled:
            monitoring_dir = get_monitoring_run_dir(self.log_path, create=True)
            logger.debug(f"Monitoring enabled. Writing stats to {monitoring_dir}")

            # Save code_stats.json
            code_stats_file = monitoring_dir / "code_stats.json"
            with open(code_stats_file, "w", encoding="utf-8") as f:
                json.dump(static_stats, f, indent=2)
            logger.debug(f"Written code_stats.json to {code_stats_file}")

    def _previous_analysis(self) -> tuple[dict[str, AnalysisInsights], TreeSpec | None]:
        """The analysis a full run replaces, read before the first progress save overwrites it.

        Why an unreadable file is not fatal: the run rewrites it and loses only the names it held, while a non-zero
        exit would fail the GitHub Action.
        """
        path = Path(self.output_dir) / ANALYSIS_FILENAME
        if not path.is_file():
            return {}, None
        try:
            loaded = load_full_analysis(Path(self.output_dir))
        except UnreadableAnalysisError as error:
            logger.warning("Not carrying names from %s (expected when an older format wrote it): %s", path, error)
            return {}, None
        if loaded is None or not loaded[0].components:
            return {}, None
        root_analysis, sub_analyses = loaded
        stored_spec = (load_analysis_metadata(Path(self.output_dir)) or {}).get("tree_spec")
        try:
            spec = TreeSpec.from_dict(stored_spec) if stored_spec else None
        except (AttributeError, TypeError, ValueError) as error:
            # Names carry without it, as from an analysis saved before it existed: only which ids were retired and
            # which names were placeholders are lost.
            logger.warning(
                "Carrying names from %s without its tree specification, which does not parse: %s", path, error
            )
            spec = None
        return {ROOT_SCOPE_ID: root_analysis, **sub_analyses}, spec

    def _adopt_previous(
        self,
        previous_scopes: dict[str, AnalysisInsights],
        previous_spec: TreeSpec | None,
        carried_from: dict[str, str],
    ) -> None:
        """Keep what naming a drafted tree needs from the analysis it replaces."""
        root_analysis = previous_scopes[ROOT_SCOPE_ID]
        self._previous = _component_baselines(previous_scopes.values())
        self._previous_scopes = previous_scopes
        self._carried_from = carried_from
        # Shallowest pair first: a scope's own label beats the one its descendants inherited from it.
        self._previous_relations = sorted(
            (
                relation
                for scope in previous_scopes.values()
                for relation in scope.components_relations
                if relation.src_id and relation.dst_id
            ),
            key=lambda relation: (
                relation.src_id.count(".") + relation.dst_id.count("."),
                relation.src_id,
                relation.dst_id,
            ),
        )
        self._previous_rule_names = {
            rule.component_id: humanize(rule.name)
            for scope in (previous_spec.scopes.values() if previous_spec is not None else ())
            for rule in scope.rules
        }
        previous_hashes = {
            normalize_repo_path(file_path, self.repo_location): entry.content_hash
            for file_path, entry in root_analysis.files.items()
        }
        # A file the previous analysis never held is as changed as one it held with other contents.
        self._previous_changed_files = {
            file_path
            for file_path, content_hash in self._source_tree_fingerprint_map().items()
            if previous_hashes.get(file_path) != content_hash
        }

    def _stored_tree_spec(self) -> TreeSpec:
        """The specification the baseline analysis.json was drawn from."""
        stored = (load_analysis_metadata(Path(self.output_dir)) or {}).get("tree_spec")
        if not stored:
            raise IncrementalCacheMissingError(
                Path(self.output_dir),
                "the baseline analysis.json carries no tree specification (written before it existed)",
            )
        if stored.get("version") != SPEC_VERSION:
            raise IncrementalCacheMissingError(
                Path(self.output_dir),
                f"the baseline tree specification is version {stored.get('version')}; this build replays {SPEC_VERSION}",
            )
        return TreeSpec.from_dict(stored)

    def _scope_agent(self) -> ScopeAnalysisAgent:
        """Initialize the shared semantic agent only when a scope needs analysis."""
        if self.scope_analysis_agent is None:
            assert self.static_analysis is not None
            if self._agent_llm is None:
                self._agent_llm = initialize_agent_llm()
            self.scope_analysis_agent = ScopeAnalysisAgent(self.repo_location, self.static_analysis, self._agent_llm)
            self._monitoring_agents["ScopeAnalysisAgent"] = self.scope_analysis_agent
        return self.scope_analysis_agent

    def _enrich_scope(
        self,
        scope: ClusterScopeResult,
        analysis: AnalysisInsights,
        editable_group_ids: set[str],
        locked_name_ids: frozenset[str] = frozenset(),
        changed_files: frozenset[str] = frozenset(),
        incremental: bool = False,
    ) -> None:
        """Apply bounded semantic enrichment while preserving deterministic scope structure."""
        try:
            if editable_group_ids:
                self._apply_scope_semantics(
                    scope, analysis, editable_group_ids, locked_name_ids, changed_files, incremental
                )
        finally:
            self._record_names(analysis)

    def _apply_scope_semantics(
        self,
        scope: ClusterScopeResult,
        analysis: AnalysisInsights,
        editable_group_ids: set[str],
        locked_name_ids: frozenset[str],
        changed_files: frozenset[str],
        incremental: bool,
    ) -> None:
        enclosing_names = self._enclosing_names(scope.scope_id)
        with self._naming_counts_lock:
            self._scopes_enriched += 1
        try:
            semantics = self._scope_agent().analyze(
                scope,
                analysis,
                editable_group_ids,
                locked_name_ids,
                changed_files,
                incremental,
                enclosing_names=enclosing_names,
            )
        except (LLMAuthError, LLMQuotaError, ScopeSemanticsError):
            raise
        except Exception as error:
            if is_quota_exhausted(error):
                raise LLMQuotaError(error) from error
            raise ScopeSemanticsError(scope.scope_id, telemetry_properties=llm_failure_properties(error)) from error
        if semantics is None:
            with self._naming_counts_lock:
                self._scopes_unnamed += 1
            return
        assert self.static_analysis is not None
        unnamed = self.scope_assembler.apply_semantics(
            analysis,
            scope,
            semantics,
            editable_group_ids,
            set(locked_name_ids),
            StaticReferenceResolver(self.repo_location, self.static_analysis),
            reserved_names=enclosing_names,
        )
        if unnamed:
            logger.warning(
                "Scope %s: %d of %d editable groups keep deterministic names (%s)",
                scope.scope_id,
                len(unnamed),
                len(editable_group_ids),
                ", ".join(sorted(unnamed)),
            )
            with self._naming_counts_lock:
                self._scopes_unnamed += 1

    def _record_names(self, analysis: AnalysisInsights) -> None:
        with self._naming_counts_lock:
            for component in analysis.components:
                if component.component_id:
                    self._names_by_id[component.component_id] = component.name

    def _record_partial_names(
        self, target_component: Component, persisted_scopes: Mapping[str, AnalysisInsights]
    ) -> None:
        """A partial run names inside an existing tree; its children must know that tree's names."""
        for scope_analysis in persisted_scopes.values():
            self._record_names(scope_analysis)
        with self._naming_counts_lock:
            self._names_by_id[target_component.component_id] = target_component.name

    def _enclosing_names(self, scope_id: str) -> tuple[str, ...]:
        """The names of the components a scope sits inside, outermost first."""
        if scope_id == ROOT_SCOPE_ID:
            return ()
        parts = scope_id.split(".")
        with self._naming_counts_lock:
            names = [self._names_by_id.get(".".join(parts[: index + 1])) for index in range(len(parts))]
        return tuple(name for name in names if name)

    def _naming_sets(
        self,
        scope: ClusterScopeResult,
        analysis: AnalysisInsights,
        refreshed_ids: Collection[str],
        baseline: Mapping[str, _ComponentBaseline],
        predecessors: Mapping[str, str],
        changed_files: Collection[str],
        changed_members: Collection[str],
    ) -> tuple[set[str], frozenset[str]]:
        """The groups the model may describe, and those of them that keep their predecessor's name.

        Why a directory or identifier name is always editable: locked or carried forward, it would ship on every run.
        """
        unnatural_ids = {
            component.component_id for component in analysis.components if not is_natural_name(component.name)
        }
        editable = [
            group
            for group in scope.groups
            if group.group_id in refreshed_ids
            or group.group_id in unnatural_ids
            or bool(self._group_files(group, scope) & set(changed_files))
            or bool(group.qualified_names & set(changed_members))
        ]
        # Why the members from before deleted files were scrubbed (an update's): after the scrub, a component that
        # lost most of its code would still overlap its old self in full and keep a name about what is gone.
        locked_ids = frozenset(
            group.group_id
            for group in editable
            if group.group_id not in unnatural_ids
            and (meta := baseline.get(predecessor := predecessors.get(group.group_id, ""))) is not None
            and membership_overlap(
                self._group_member_keys(group, scope), self._baseline_member_keys.get(predecessor, meta.member_keys)
            )
            >= NAME_LOCK_OVERLAP
        )
        return {group.group_id for group in editable}, locked_ids

    def _enrich_drafted_scope(self, scope: ClusterScopeResult, analysis: AnalysisInsights) -> None:
        """Name a freshly drafted scope; a component that continues the previous analysis keeps what it said."""
        group_ids = {group.group_id for group in scope.groups}
        previous = self._previous
        if previous is None:
            self._enrich_scope(scope, analysis, group_ids)
            return
        carried: dict[str, str] = {}
        carried_names: set[str] = set()
        for component in analysis.components:
            old_id = self._carried_from.get(component.component_id)
            meta = previous.get(old_id) if old_id else None
            if old_id is None or meta is None:
                continue
            # The save may have told two expanded components apart with their id; that is no part of the name.
            name = re.sub(rf" \({re.escape(old_id)}\)_*$", "", meta.name)
            # The drafted name is this run's placeholder; it is the only one known for a previous analysis saved
            # without its specification.
            placeholders = {component.name, self._previous_rule_names.get(old_id, component.name)}
            # Two components carried from different previous scopes may share a name only one of them can keep.
            if (
                not is_natural_name(name)
                or any(
                    name == placeholder or name.startswith(f"{placeholder} {old_id}") for placeholder in placeholders
                )
                or name in carried_names
            ):
                continue
            carried[component.component_id] = old_id
            carried_names.add(name)
            component.name = name
            component.description = meta.description
            component.key_entities = [entity.model_copy(deep=True) for entity in meta.key_entities]
        # A carried name outranks a drafted one: a sibling drafted under it is told apart as the draft tells its own
        # apart, and goes to the model to be named.
        groups_by_id = {group.group_id: group for group in scope.groups}
        taken = {component.name for component in analysis.components}
        for component in analysis.components:
            if component.component_id not in carried and component.name in carried_names:
                component.name = groups_by_id[component.component_id].unique_name(taken)
        assert self.static_analysis is not None
        resolver = StaticReferenceResolver(self.repo_location, self.static_analysis)
        # A carried key entity may since have moved to another file or line, or out of the component.
        resolver.fix_key_entities_refs(analysis, set(carried))
        previous_scope = self._previous_scopes.get(
            ROOT_SCOPE_ID if scope.scope_id == ROOT_SCOPE_ID else self._carried_from.get(scope.scope_id, "")
        )
        carried_description = previous_scope.description if previous_scope is not None else ""
        if carried_description:
            analysis.description = carried_description

        # Each carried pair keeps the label the previous analysis gave it, or gave its descendants.
        carrier = carrier_of(carried)
        labels: dict[tuple[str, str], Relation] = {}
        for relation in self._previous_relations:
            pair = (carrier(relation.src_id), carrier(relation.dst_id))
            if pair[0] and pair[1] and pair[0] != pair[1]:
                labels.setdefault(pair, relation)
        components = {component.component_id: component for component in analysis.components}
        ownership = ComponentOwnershipIndex.from_analysis(analysis)
        carried_relations: list[Relation] = []
        for (source, target), previous_relation in sorted(labels.items()):
            relation = previous_relation.model_copy(
                deep=True,
                update={
                    "src_id": source,
                    "dst_id": target,
                    "src_name": components[source].name,
                    "dst_name": components[target].name,
                },
            )
            # A still-connected pair has its key edges grounded in today's calls when merged below. One no call joins
            # any more stands, as in a fresh run, only on evidence whose edges still resolve; a static relation's
            # edges were the calls that are gone.
            if scope.connection_between(source, target) is None:
                if previous_relation.is_static or not previous_relation.evidence.strip():
                    continue
                relation.key_edges = ScopeAssembler.resolve_semantic_edges(
                    relation.key_edges, components[source], components[target], ownership, resolver
                )
                if not relation.key_edges:
                    continue
            carried_relations.append(relation)
        carried_pairs = {(relation.src_id, relation.dst_id) for relation in carried_relations}
        analysis.components_relations = carried_relations
        self.scope_assembler.merge_scope_relations(analysis, scope)

        refreshed_ids = {
            group.group_id
            for group in scope.groups
            if group.group_id not in carried
            or self._group_member_keys(group, scope) != previous[carried[group.group_id]].member_keys
        }
        editable_ids, locked_ids = self._naming_sets(
            scope, analysis, refreshed_ids, previous, carried, self._previous_changed_files, ()
        )
        # A connection the previous analysis never had, between two components nobody changed, needs a label. The
        # model is shown its ends for that label alone; it may not touch them otherwise.
        unchanged = [
            relation
            for relation in analysis.components_relations
            if relation.src_id not in editable_ids and relation.dst_id not in editable_ids
        ]
        new_pairs = {
            (relation.src_id, relation.dst_id)
            for relation in unchanged
            if (relation.src_id, relation.dst_id) not in carried_pairs
        }
        label_only = {endpoint for pair in new_pairs for endpoint in pair}
        kept = {
            component.component_id: (component.description, component.key_entities)
            for component in analysis.components
            if component.component_id in label_only
        }
        self._enrich_scope(
            scope,
            analysis,
            editable_ids | label_only,
            locked_ids | label_only,
            frozenset(self._previous_changed_files),
            incremental=True,
        )
        if not label_only:
            return
        # Opening the label-only ends let the model rewrite or drop what they had. Put that back: their descriptions,
        # key entities and carried relations, and the scope's carried description unless a change opened the scope.
        for component in analysis.components:
            if component.component_id in kept:
                component.description, component.key_entities = kept[component.component_id]
        analysis.components_relations = [
            *(relation for relation in unchanged if (relation.src_id, relation.dst_id) not in new_pairs),
            *(
                relation
                for relation in analysis.components_relations
                if (relation.src_id, relation.dst_id) in new_pairs
                or relation.src_id in editable_ids
                or relation.dst_id in editable_ids
            ),
        ]
        if carried_description and not editable_ids:
            analysis.description = carried_description

    def _enrich_incremental_scopes(
        self,
        hierarchy: ClusterScopeResult,
        root_analysis: AnalysisInsights,
        sub_analyses: dict[str, AnalysisInsights],
        refreshed_ids: set[str],
        baseline_membership: _MembershipBaseline,
        skip_scope_ids: frozenset[str] = frozenset(),
    ) -> None:
        """Re-run semantic analysis only for scopes containing changed groups or files."""
        self._record_names(root_analysis)
        for scope_analysis in sub_analyses.values():
            self._record_names(scope_analysis)
        changed_files = self._incremental_changed_files(root_analysis)
        for scope in self._cluster_scopes(hierarchy):
            if scope.scope_id in skip_scope_ids:
                continue
            analysis = root_analysis if scope.scope_id == ROOT_SCOPE_ID else sub_analyses.get(scope.scope_id)
            if analysis is None:
                continue
            editable_ids, locked_ids = self._naming_sets(
                scope,
                analysis,
                refreshed_ids,
                baseline_membership.meta_by_id,
                {group.group_id: group.group_id for group in scope.groups},
                changed_files,
                self._changed_members,
            )
            if not editable_ids:
                continue
            self._enrich_scope(
                scope,
                analysis,
                editable_ids,
                locked_ids,
                frozenset(changed_files),
                incremental=True,
            )

    def _incremental_changed_files(self, root_analysis: AnalysisInsights) -> set[str]:
        """Map changed live and removed members back to repository-relative files."""
        changed_files = set(self._changed_unattributed_files)
        for graph in self.static_analysis.available_cfgs().values() if self.static_analysis is not None else ():
            for qualified_name in self._changed_members:
                node = graph.nodes.get(qualified_name)
                if node is not None and node.file_path:
                    changed_files.add(normalize_repo_path(node.file_path, self.repo_location))
        for file_path, entry in root_analysis.files.items():
            if any(method.qualified_name in self._changed_members for method in entry.methods):
                changed_files.add(normalize_repo_path(file_path, self.repo_location))
        return changed_files

    def _group_files(self, group: ClusterGroup, scope: ClusterScopeResult) -> set[str]:
        """Return normalized files containing a deterministic group's symbols."""
        files: set[str] = set()
        for language, qualified_names in group.symbol_members_by_language.items():
            graph = scope.graphs_by_language.get(language)
            if graph is None:
                continue
            for qualified_name in qualified_names:
                node = graph.nodes.get(qualified_name)
                if node is not None and node.file_path:
                    files.add(normalize_repo_path(node.file_path, self.repo_location))
        return files

    def _group_member_keys(self, group: ClusterGroup, scope: ClusterScopeResult) -> frozenset[tuple[str, str]]:
        """Return current file and qualified-name keys for one group."""
        keys: set[tuple[str, str]] = set()
        for language, qualified_names in group.symbol_members_by_language.items():
            graph = scope.graphs_by_language.get(language)
            if graph is None:
                continue
            for qualified_name in qualified_names:
                node = graph.nodes.get(qualified_name)
                if node is not None and node.file_path:
                    keys.add((normalize_repo_path(node.file_path, self.repo_location), qualified_name))
        return frozenset(keys)

    @staticmethod
    def _cluster_scopes(hierarchy: ClusterScopeResult) -> list[ClusterScopeResult]:
        """Return every deterministic scope in hierarchy order."""
        scopes = [hierarchy]
        for group in hierarchy.groups:
            if group.children is not None:
                scopes.extend(DiagramGenerator._cluster_scopes(group.children))
        return scopes

    def _tree_spec_dict(self) -> dict:
        return self.tree_spec.to_dict() if self.tree_spec is not None else {}

    def agent_init(self) -> None:
        """Initialize analysis helpers after deterministic analysis."""
        assert self.static_analysis is not None
        self.incremental_updater = IncrementalUpdater(self.repo_location, self.static_analysis, self.changes)
        self._initialize_stats_writer()

    def prepare_analysis(
        self,
        *,
        hierarchy_depth: int | None = None,
        target_component: Component | None = None,
        incremental: bool = False,
        persisted_scopes: Mapping[str, AnalysisInsights] = _EMPTY_PERSISTED_SCOPES,
    ) -> None:
        """Prepare deterministic inputs, then initialize analysis helpers."""
        self.deterministic_analysis(
            hierarchy_depth=hierarchy_depth,
            target_component=target_component,
            incremental=incremental,
            persisted_scopes=persisted_scopes,
        )
        self.agent_init()

    def _initialize_stats_writer(self) -> None:
        """Initialize monitoring after every active agent is known."""
        if self.monitoring_enabled:
            monitoring_dir = get_monitoring_run_dir(self.log_path, create=True)
            self.stats_writer = StreamingStatsWriter(
                monitoring_dir=monitoring_dir,
                agents_dict=self._monitoring_agents,
                repo_name=self.project_name or self.repo_name,
                output_dir=str(self.output_dir),
                start_time=self._analysis_start_time,
            )

    def _prepare_incremental_clustering(
        self,
        root_analysis: AnalysisInsights,
        sub_analyses: dict[str, AnalysisInsights],
        hierarchy_depth: int,
    ) -> _IncrementalPreparation:
        """Replay the stored specification and capture the incremental change context."""
        assert self.static_analysis is not None
        if self.static_analysis.incremental_base_results is None:
            if self.changes is None or self.changes.files:
                error = IncrementalCacheMissingError(self.output_dir)
                logger.error("%s", error)
                raise error
            # Why: with no file changed since the analysis, the graph it was built over is today's.
            self.static_analysis.incremental_base_results = copy.copy(self.static_analysis)

        self._baseline_component_ids = {
            component.component_id
            for _scope_id, analysis in _iter_incremental_scopes(root_analysis, sub_analyses)
            for component in analysis.components
            if component.component_id
        }
        self._baseline_global_relations = {
            (relation.src_id, relation.dst_id): relation.model_copy(deep=True)
            for relation in root_analysis.components_relations
            if relation.src_id and relation.dst_id
        }
        self._baseline_member_keys = _capture_baseline_member_keys(root_analysis, sub_analyses)

        live_files = {
            normalize_repo_path(node.file_path, self.repo_location)
            for graph in self.static_analysis.available_cfgs().values()
            for node in graph.nodes.values()
            if node.file_path
        }
        remove_deleted_files(root_analysis, sub_analyses, live_files)
        # Why: what a component's description says may be about the code it lost (a deleted or moved file).
        self._components_that_lost_code = {
            component.component_id
            for _scope_id, analysis in _iter_incremental_scopes(root_analysis, sub_analyses)
            for component in analysis.components
            if component.component_id
            and self._baseline_member_keys.get(component.component_id, frozenset()) - component_member_keys(component)
        }

        changed_members = (
            compute_changed_members(
                root_analysis.files,
                self.static_analysis,
                self.changes,
                self.repo_location,
            )
            if self.changes is not None
            else None
        )
        # A language analysed again in full (its adapter VERSION moved, or a change altered how imports resolve), or
        # with a project the cache lacked, can find other calls in files that did not change, which the content diff
        # above cannot see.
        moved_calls = members_with_changed_calls(
            self.static_analysis.incremental_base_results,
            self.static_analysis,
            self.static_analysis.rebuilt_languages,
        )
        self.members_with_moved_calls = moved_calls.members
        if moved_calls.members:
            rebuilt = sorted(language.value for language in self.static_analysis.rebuilt_languages)
            logger.info(f"{len(moved_calls.members)} member(s) of {rebuilt} call differently after the rebuild.")
        self._changed_members = moved_calls.members | (
            changed_members.members if changed_members is not None else set()
        )
        self._changed_unattributed_files = changed_members.unattributed_files if changed_members is not None else set()

        baseline_membership = _capture_membership_baseline(root_analysis, sub_analyses)
        assert self.tree_spec is not None
        persisted = {ROOT_SCOPE_ID: root_analysis, **sub_analyses}
        # Scopes the specification never reached are drafted deterministically here.
        service = ClusteringService(repo_dir=self.repo_location)
        self.clustering_hierarchy = service.build_incremental_hierarchy(
            self.static_analysis,
            hierarchy_depth,
            self.tree_spec,
            persisted,
            self.repo_location,
            self.output_dir,
            self.changes.added_files if self.changes is not None else (),
        )
        self.tree_spec = service.spec
        return _IncrementalPreparation(
            structure_changed=hierarchy_differs(self.clustering_hierarchy, persisted),
            baseline_membership=baseline_membership,
            has_membership_changes=moved_calls.has_membership_changes
            or bool(self._components_that_lost_code)
            or (changed_members.has_membership_changes if changed_members is not None else False),
            has_source_changes=bool(self._changed_members or self._changed_unattributed_files),
        )

    def _expandable_ids_for_tree(
        self,
        root_analysis: AnalysisInsights,
        sub_analyses: dict[str, AnalysisInsights],
        preserved_expandable_ids: Collection[str] = (),
    ) -> tuple[list[str] | None, dict[str, list[str]] | None]:
        """Return the clustering service's expansion decisions for every persisted scope."""
        clustering_groups = self.clustering_hierarchy.clustering_groups if self.clustering_hierarchy else {}
        if clustering_groups:

            def is_expandable(component: Component) -> bool:
                component_id = component.component_id
                if component_id in sub_analyses:
                    return True
                if not component.file_methods:
                    return False
                group = clustering_groups.get(component_id)
                if group is not None:
                    return group.expandable
                return component_id in preserved_expandable_ids

            def precomputed_ids(scope: AnalysisInsights) -> list[str]:
                return [
                    component.component_id
                    for component in scope.components
                    if component.component_id and is_expandable(component)
                ]

            return precomputed_ids(root_analysis), {
                scope_id: precomputed_ids(scope) for scope_id, scope in sub_analyses.items()
            }

        return None, None

    def _process_component(
        self, component: Component
    ) -> tuple[str, AnalysisInsights, list[Component]] | tuple[None, None, list]:
        """Analyze a component from its precomputed hierarchy scope."""
        preclustered_scopes = self.clustering_hierarchy.preclustered_scopes if self.clustering_hierarchy else {}
        scope = preclustered_scopes.get(component.component_id)
        if scope is None:
            raise ClusteringScopeUnavailableError(component.component_id, "no precomputed scope")

        try:
            analysis = self.scope_assembler.build(scope)
            self.scope_assembler.qualify_source_cluster_ids(analysis, component.component_id)
            self._enrich_drafted_scope(scope, analysis)
            new_components = [child for child in analysis.components if child.component_id in preclustered_scopes]

            return component.component_id, analysis, new_components
        except (LLMAuthError, LLMQuotaError, ScopeSemanticsError):
            # An LLM failure aborts the whole run rather than shipping this component with deterministic names.
            raise
        except Exception:
            logger.exception("Error processing component %s", component.name)
            return None, None, []

    def _run_health_report(self, static_analysis: StaticAnalysisResults) -> None:
        """Run health checks and write the report to the output directory."""
        health_config_dir = Path(self.output_dir) / "health"
        initialize_health_dir(health_config_dir)
        health_config = load_health_config(health_config_dir)

        health_report = run_health_checks(
            static_analysis,
            self.repo_name,
            config=health_config,
            repo_path=self.repo_location,
        )
        if health_report is not None:
            health_path = Path(self.output_dir) / "health" / "health_report.json"
            with open(health_path, "w", encoding="utf-8") as f:
                f.write(health_report.model_dump_json(indent=2, exclude_none=True))
            logger.info(f"Health report written to {health_path} (score: {health_report.overall_score:.3f})")
        else:
            logger.warning("Health checks skipped: no languages found in static analysis results")

    def _strip_ignored(
        self,
        analysis: AnalysisInsights,
        sub_analyses: dict[str, AnalysisInsights] | None = None,
    ) -> None:
        """Sweep ``.codeboardingignore``-matched files out of the rendered tree.

        Single chokepoint applied right before every ``save_analysis(...)`` so
        the serialized architecture honors the user's ignore rules, regardless
        of which discovery path (LSP imports, clustering, plugin) added
        a file. Other layers (file_monitor, file_coverage, function_size)
        already use ``RepoIgnoreManager``; this extends the same authority to
        the analyzer's persisted output.

        Idempotent. Mutates in place. Empty components are kept (relations may
        reference them); downstream renderers handle zero-method components.
        """
        ignore_manager = RepoIgnoreManager(self.repo_location)
        ignore_manager.strip_ignored(analysis)
        for sub in (sub_analyses or {}).values():
            ignore_manager.strip_ignored(sub)

    def _build_file_coverage(self, scanner: ProjectScanner, static_analysis: StaticAnalysisResults) -> dict:
        """Build file coverage data comparing all text files against analyzed files."""
        ignore_manager = RepoIgnoreManager(self.repo_location)
        coverage = FileCoverage(self.repo_location, ignore_manager)

        # Convert to Path objects for set operations
        all_files = {Path(f) for f in scanner.all_text_files}
        analyzed_files = {Path(f) for f in static_analysis.get_all_source_files()}

        return coverage.build(all_files, analyzed_files)

    def _write_file_coverage(self) -> None:
        """Write file_coverage.json to output directory."""
        if not self.file_coverage_data:
            return

        report = FileCoverageReport(
            version=1,
            generated_at=datetime.now(timezone.utc).isoformat(),
            analyzed_files=self.file_coverage_data["analyzed_files"],
            not_analyzed_files=[NotAnalyzedFile(**entry) for entry in self.file_coverage_data["not_analyzed_files"]],
            summary=FileCoverageSummary(**self.file_coverage_data["summary"]),
        )

        coverage_path = Path(self.output_dir) / "file_coverage.json"
        with open(coverage_path, "w", encoding="utf-8") as f:
            f.write(report.model_dump_json(indent=2, exclude_none=True))
        logger.info(f"File coverage report written to {coverage_path}")

    def _get_static_with_injected_analyzer(self) -> StaticAnalysisResults:
        """Run the injected analyzer with the configured cache policy."""
        assert self._static_analyzer is not None
        disable_reuse = os.getenv("CODEBOARDING_DISABLE_CACHE_REUSE", "").lower() in ("1", "true", "yes")
        skip_cache = self.force_full_analysis or disable_reuse
        if self.force_full_analysis:
            logger.info("Force full analysis: skipping static analysis cache")
        if disable_reuse:
            logger.info("CODEBOARDING_DISABLE_CACHE_REUSE set; skipping static analysis cache")
        result = self._static_analyzer.analyze(
            skip_cache=skip_cache,
            source_sha=self.source_sha,
            cache_dir=self.output_dir,
            source_file_hashes=self._source_tree_fingerprint_map(),
        )
        result.diagnostics = self._static_analyzer.collected_diagnostics
        return result

    def _get_static_with_new_analyzer(self) -> StaticAnalysisResults:
        """Run static analysis with a newly created analyzer."""
        disable_reuse = os.getenv("CODEBOARDING_DISABLE_CACHE_REUSE", "").lower() in ("1", "true", "yes")
        skip_cache = self.force_full_analysis or disable_reuse
        if self.force_full_analysis:
            logger.info("Force full analysis: skipping static analysis cache")
        if disable_reuse:
            logger.info("CODEBOARDING_DISABLE_CACHE_REUSE set; skipping static analysis cache")
        current = None if skip_cache else self._static_cache_of_this_tree()
        if current is not None:
            return current
        return get_static_analysis(
            self.repo_location,
            skip_cache=skip_cache,
            source_sha=self.source_sha,
            cache_dir=self.output_dir,
            source_file_hashes=self._source_tree_fingerprint_map(),
        )

    def _static_cache_of_this_tree(self) -> StaticAnalysisResults | None:
        """The static cache when it was built over today's tree by today's adapters: read as it is, no analyzer.

        Why: an analyzer prepares every project (installs, restores, starts servers) before it finds nothing to do.
        That holds for a regroup or a full run over an unchanged tree, and for the run after one that failed past
        saving the cache. Loaded when no file is known to have changed, or when the tag's tree hash is today's, so
        an update whose files did change does not load the pkl here and again in the analyzer.
        """
        cache = StaticAnalysisCache(self.output_dir, self.repo_location)
        if self.changes is not None and self.changes.files and cache.source_sha() != self._source_tree_hash():
            return None
        loaded = cache.load()
        if loaded is None:
            return None
        cached, _sha, recorded = loaded
        if cached.source_file_hashes != self._source_tree_fingerprint_map() or moved_languages(
            recorded, recorded.keys()
        ):
            return None
        logger.info("No file and no adapter moved since the static analysis; reading it as it is.")
        cached.read_as_is = recorded
        # The graph an update diffs against is the cache's, as when the analyzer finds nothing to re-analyse.
        cached.incremental_base_results = copy.copy(cached)
        return cached

    def _persist_static_analysis_artifact(self) -> None:
        """Save the static analysis as ``static_analysis.pkl`` with its source-state tag."""
        assert self.static_analysis is not None
        if self.source_sha is None:
            raise RuntimeError("Cannot persist static analysis without a source SHA")
        StaticAnalysisCache(self.output_dir, self.repo_location).save(self.static_analysis, source_sha=self.source_sha)

    def _source_tree_fingerprint_map(self) -> dict[str, str]:
        """The whole-tree fingerprint, fingerprinting on first use if preparation didn't."""
        if self._source_tree_fingerprint is None:
            self._source_tree_fingerprint = hash_repo_source_files(self.repo_location)
        return self._source_tree_fingerprint

    def _source_tree_hash(self) -> str:
        """The source-tree version key aggregated from the cached fingerprint."""
        return tree_hash_from_file_hashes(self._source_tree_fingerprint_map())

    def _build_component_scope(self, component: Component, hierarchy_depth: int) -> ClusterScopeResult:
        """Precompute an exact hierarchy rooted at one persisted component ID."""
        assert self.static_analysis is not None
        graphs = self.static_analysis.available_cfgs()
        if not graphs:
            raise ClusteringScopeUnavailableError(component.component_id, "no owned CFG nodes")
        remaining_depth = max(1, hierarchy_depth - component_depth(component.component_id))
        assert self.tree_spec is not None
        service = ClusteringService(self.repo_location)
        # The service replays the specification from the root down to this component, so the
        # scope holds the units a full run placed in it, data-only files included.
        scope = service.build_scope_hierarchy(graphs, remaining_depth, component.component_id, self.tree_spec)
        self.tree_spec = service.spec
        if not scope.groups:
            decided = self.tree_spec.scope(component.component_id)
            raise ClusteringScopeUnavailableError(
                component.component_id, decided.leaf_reason if decided is not None else "no rules"
            )
        return scope

    def _generate_subcomponents(
        self,
        analysis: AnalysisInsights,
        root_components: list[Component],
        existing_sub_analyses: dict[str, AnalysisInsights] | None = None,
    ) -> tuple[list[Component], dict[str, AnalysisInsights]]:
        """Generate subcomponents using absolute component depth and a frontier queue.

        ``existing_sub_analyses`` seeds the progress saves. A save with a non-None
        ``sub_analyses`` replaces the whole set on disk, so the incremental path — which
        only re-details the newly created components — must hand its live tree in or every
        intermediate save would publish an analysis.json with the untouched subtrees gone.
        """
        max_workers = min(os.cpu_count() or 4, 8)

        expanded_components: list[Component] = []
        sub_analyses: dict[str, AnalysisInsights] = dict(existing_sub_analyses or {})

        # Group stats to avoid cluttering the local variable scope
        stats = {"submitted": 0, "completed": 0, "saves": 0, "errors": 0}

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_task: dict[Future, tuple[Component, int]] = {}

            def submit_component(comp: Component, lvl: int):
                future = executor.submit(self._process_component, comp)
                future_to_task[future] = (comp, lvl)
                stats["submitted"] += 1
                logger.debug("Submitted component='%s' at level=%d", comp.name, lvl)

            # 1. Initial Seeding
            for component, level in _component_expansion_seeds(root_components, self.depth_cap):
                submit_component(component, level)

            logger.info(
                "Subcomponent generation started with %d workers. Initial tasks: %d", max_workers, stats["submitted"]
            )

            # 2. Process Queue
            while future_to_task:
                completed_futures, _ = wait(future_to_task.keys(), return_when=FIRST_COMPLETED)

                # Read every outcome in the batch before acting on any of it: an LLM failure
                # must abort the run before a sibling's success is saved or expanded.
                outcomes: list[tuple[Component, int, tuple[str | None, AnalysisInsights | None, list[Component]]]] = []
                for future in completed_futures:
                    component, level = future_to_task.pop(future)
                    stats["completed"] += 1
                    try:
                        outcomes.append((component, level, future.result()))
                    except (LLMAuthError, LLMQuotaError, ScopeSemanticsError):
                        for pending in future_to_task:
                            pending.cancel()
                        raise
                    except Exception:
                        stats["errors"] += 1
                        logger.exception("Component '%s' generated an exception", component.name)

                for component, level, (comp_name, sub_analysis, new_components) in outcomes:
                    if comp_name and sub_analysis:
                        sub_analyses[comp_name] = sub_analysis
                        expanded_components.append(component)
                        stats["saves"] += 1

                        logger.debug("Saving intermediate analysis for '%s'", comp_name)
                        self._save_progress(analysis, sub_analyses)

                    if new_components and level + 1 < self.depth_cap:
                        for child in new_components:
                            submit_component(child, level + 1)

                        logger.info("Expanded '%s' with %d new children.", comp_name, len(new_components))

                logger.info(
                    "Progress: %d completed, %d in flight, %d errors",
                    stats["completed"],
                    len(future_to_task),
                    stats["errors"],
                )

            logger.info("Subcomponent generation complete: %s", stats)

        return expanded_components, sub_analyses

    @track_analysis
    def generate_analysis(self) -> Path:
        """
        Generate the graph analysis for the given repository.
        The output is stored in a single analysis.json file in output_dir.
        Components are analyzed in parallel as soon as their parents complete.
        """
        if self.static_analysis is None or self.clustering_hierarchy is None:
            self.prepare_analysis()

        # Start monitoring (tracks start time)
        monitor = self.stats_writer if self.stats_writer else nullcontext()
        with monitor:
            # Generate the initial analysis
            logger.info("Generating initial analysis")

            assert self.clustering_hierarchy is not None
            analysis = self.scope_assembler.build(self.clustering_hierarchy)
            self._enrich_drafted_scope(self.clustering_hierarchy, analysis)
            root_components = [
                component
                for component in analysis.components
                if component.component_id in self.clustering_hierarchy.preclustered_scopes
            ]
            logger.info(f"Found {len(root_components)} components to analyze at level 1")

            # Process components using a frontier queue: submit children as soon as parent finishes.
            _expanded_components, sub_analyses = self._generate_subcomponents(analysis, root_components)

            analysis_path = self.finalize_and_save(analysis, sub_analyses)
            logger.info(f"Analysis complete. Written unified analysis to {analysis_path}")
            return analysis_path

    def _save_progress(self, analysis: AnalysisInsights, sub_analyses: dict[str, AnalysisInsights]) -> None:
        """Save the tree mid-run as a reader rebuilds it, its relations at the expansion frontier.

        Every field comes from the run itself, so the save never reads the file it replaces. Why the
        relations are put back afterwards: the run keeps building each scope on its own.
        """
        self._strip_ignored(analysis, sub_analyses)
        expandable_ids, sub_expandable_ids = self._expandable_ids_for_tree(analysis, sub_analyses)
        scopes = [analysis, *sub_analyses.values()]
        relations = [scope.components_relations for scope in scopes]
        try:
            self.rebuild_global_relations(analysis, sub_analyses)
            save_analysis(
                analysis=analysis,
                output_dir=Path(self.output_dir),
                sub_analyses=sub_analyses,
                repo_name=self.repo_name,
                file_coverage_summary=self._build_file_coverage_summary(),
                repo_dir=self.repo_location,
                source_tree_hash=self._source_tree_hash(),
                expandable_component_ids=expandable_ids,
                sub_expandable_ids=sub_expandable_ids,
                depth_cap=self._progress_record[1],
                tree_spec=self._tree_spec_dict(),
                built_with=self._progress_record[0],
            )
        finally:
            for scope, scope_relations in zip(scopes, relations):
                scope.components_relations = scope_relations

    def rebuild_global_relations(
        self,
        root_analysis: AnalysisInsights,
        sub_analyses: dict[str, AnalysisInsights],
    ) -> list:
        """Rebuild cross-boundary component relations at the deepest available granularity.

        Walks the full CFG with a global node->deepest-component-id map so we
        catch edges like ``1.1.1 -> 2.1.2`` that per-level analysis cannot see.
        Mutates ``root_analysis.components_relations`` in place, and applies the same
        frontier-wide ownership gate to every sub-scope's relations.
        """
        if not self.static_analysis:
            return []
        cfg_graphs = {str(lang): self.static_analysis.get_cfg(lang) for lang in self.static_analysis.get_languages()}
        global_relations = build_global_relations(root_analysis, sub_analyses, cfg_graphs)
        ownership = ComponentOwnershipIndex.from_node_owners(
            build_global_node_to_component_map(root_analysis, sub_analyses)
        )
        if self._baseline_global_relations is not None:
            # Incremental: the wholesale rebuild would relabel edges between two untouched
            # components, so carry those over verbatim from the baseline.
            changed_ids = _incremental_changed_component_ids(
                root_analysis,
                sub_analyses,
                self._baseline_component_ids,
                self._baseline_member_keys,
                self._changed_members,
                self._changed_unattributed_files,
            )
            live = {
                component.component_id: component
                for _scope_id, analysis in _iter_incremental_scopes(root_analysis, sub_analyses)
                for component in analysis.components
                if component.component_id
            }
            live_ids = set(live)
            parents = {scope_id for scope_id, sub in sub_analyses.items() if sub.components}
            leaves = {
                component_id: component for component_id, component in live.items() if component_id not in parents
            }
            # The relations calls draw join the baseline's leaves, which a change of depth moves. A component that
            # gained or lost children since is no untouched end of one.
            carrier = carrier_of({leaf: leaf for leaf in leaves})
            changed_ids |= {
                lifted or endpoint
                for relation in self._baseline_global_relations.values()
                if drawn_by_calls(relation)
                for endpoint in (relation.src_id, relation.dst_id)
                if (lifted := carrier(endpoint)) != endpoint
            } & live_ids
            live_qnames = {
                qualified_name
                for lang in self.static_analysis.get_languages()
                for qualified_name in self.static_analysis.get_cfg(lang).nodes
            }
            global_relations = preserve_unchanged_relations(
                global_relations,
                lift_relations(self._baseline_global_relations.values(), leaves),
                changed_ids,
                live_ids,
                live_qnames,
                self._changed_members,
            )
            # Same reason as the per-scope path: preservation re-injects baseline edges after
            # the grounding filters ran, so the assembled list is filtered once more.
            global_relations = prune_ungrounded_edges(
                global_relations,
                ownership.owner_of,
                StaticReferenceResolver(self.repo_location, self.static_analysis).keep_relation_edge,
                self._changed_members,
            )
        root_analysis.components_relations = global_relations
        file_nested_relation_edges(root_analysis, sub_analyses, self.repo_location)
        return global_relations

    def finalize_for_save(
        self,
        root_analysis: AnalysisInsights,
        sub_analyses: dict[str, AnalysisInsights],
    ) -> None:
        """Prepare and validate an analysis tree for its authoritative save."""
        self._strip_ignored(root_analysis, sub_analyses)
        # Absorption must not erase the evidence of an invalid parent-child boundary.
        assert_scope_containment(root_analysis, sub_analyses)
        self.rebuild_global_relations(root_analysis, sub_analyses)
        absorbed_ids = absorb_single_child_components(root_analysis, sub_analyses)
        if self.clustering_hierarchy is not None:
            self.clustering_hierarchy.reroot_indexes(absorbed_ids)
        if self.tree_spec is not None:
            self.tree_spec.reroot(absorbed_ids)
        assert_scope_containment(root_analysis, sub_analyses)
        distinguish_expanded_component_names(root_analysis, sub_analyses)

    def finalize_and_save(
        self,
        root_analysis: AnalysisInsights,
        sub_analyses: dict[str, AnalysisInsights],
        *,
        persist_side_artifacts: bool = True,
        preserved_expandable_ids: Collection[str] = (),
    ) -> Path:
        """Shared post-analysis tail for every flow: finalize, persist, return the path.

        ``finalize_for_save`` then ``save_analysis`` (stamped with the current
        ``source_tree_hash`` and file-coverage summary). ``persist_side_artifacts``
        writes ``file_coverage.json`` and ``fingerprint.json``; the partial flow
        leaves them unchanged. The static-analysis cache was saved when it was built, or is saved here when the run rebuilt a language.
        """
        self.finalize_for_save(root_analysis, sub_analyses)
        if self._scopes_unnamed:
            logger.warning(
                "Semantic naming fell back to deterministic names for %d of %d scopes",
                self._scopes_unnamed,
                self._scopes_enriched,
            )
        if persist_side_artifacts:
            source_tree_hash = self._source_tree_hash()
        else:
            # Partial keeps the prior hash so metadata matches the unchanged fingerprint.
            prior_metadata = load_analysis_metadata(Path(self.output_dir)) or {}
            source_tree_hash = prior_metadata.get("source_tree_hash", "") or self._source_tree_hash()
        expandable_component_ids, sub_expandable_ids = self._expandable_ids_for_tree(
            root_analysis,
            sub_analyses,
            preserved_expandable_ids,
        )
        analysis_path = save_analysis(
            analysis=root_analysis,
            output_dir=Path(self.output_dir),
            sub_analyses=sub_analyses,
            repo_name=self.repo_name,
            file_coverage_summary=self._build_file_coverage_summary(),
            repo_dir=self.repo_location,
            source_tree_hash=source_tree_hash,
            expandable_component_ids=expandable_component_ids,
            sub_expandable_ids=sub_expandable_ids,
            # A cap below the tree's realized depth would freeze later runs at that shallower depth (a partial
            # run grafts a level below the cap); a progress save keeps the stored cap, so it may lag the tree.
            depth_cap=max([self.depth_cap, *(component_depth(scope_id) + 1 for scope_id in sub_analyses)]),
            tree_spec=self._tree_spec_dict(),
            built_with=self.built_with,
        ).resolve()
        if persist_side_artifacts:
            if self._static_analysis_unsaved:
                self._persist_static_analysis_artifact()
                self._static_analysis_unsaved = False
            self._write_file_coverage()
            # Whole-tree sidecar (not the component-only files block) so the next
            # incremental diffs the same set source_tree_hash covers.
            write_fingerprint(Path(self.output_dir), self._source_tree_fingerprint_map())
        return analysis_path

    def _build_file_coverage_summary(self) -> FileCoverageSummary:
        return FileCoverageSummary(**self.file_coverage_data["summary"])

    def _rescope_child_analyses(
        self,
        scope: AnalysisInsights,
        sub_analyses: dict[str, AnalysisInsights],
        preserved_ids: set[str],
    ) -> None:
        """Reconcile each child scope whose membership diverges from its parent's, surgically.

        Why: ``update_scope`` re-partitions a parent against the live clustering, but a
        child scope is a separate ``AnalysisInsights`` that no patch touches — a method
        that moved to another component would otherwise stay in the old owner's subtree
        and appear under two components.

        Only reconcile a scope whose parent's live method set differs from what its
        children currently reflect; an agreeing scope is left byte-for-byte, so a small
        change stops rippling into subtrees nothing touched. The reconcile itself is
        surgical (drop departed, graft entered) rather than a fresh re-cluster, so even a
        genuinely-changed component keeps its unchanged methods where they already were.
        Recurse into every scope so a deeper boundary that shifted is still caught.

        ``preserved_ids`` are components whose subtree was already restored verbatim from
        the baseline, where each parent holds exactly its children's methods (the store
        refuses anything else), so there is nothing to reconcile and they are skipped.
        """
        for component in scope.components:
            if component.component_id in preserved_ids:
                continue
            child_scope = sub_analyses.get(component.component_id)
            if child_scope is None or not child_scope.components:
                continue
            parent_keys = _owned_method_keys([component])
            child_keys = _owned_method_keys(child_scope.components)
            if parent_keys != child_keys:
                _reconcile_child_scope(component, child_scope, parent_keys, child_keys, self.repo_location)
            self._rescope_child_analyses(child_scope, sub_analyses, preserved_ids)

    def _apply_incremental_hierarchy(
        self,
        clustering: ClusterScopeResult,
        root_analysis: AnalysisInsights,
        sub_analyses: dict[str, AnalysisInsights],
    ) -> RecursiveScopeUpdateResult:
        """Apply persisted-scope updates by traversing one precomputed hierarchy."""
        assert self.incremental_updater is not None
        scope = root_analysis if clustering.scope_id == ROOT_SCOPE_ID else sub_analyses.get(clustering.scope_id)
        if scope is None:
            return RecursiveScopeUpdateResult()

        decision = plan_scope_result_update(scope, clustering, self._changed_members)
        applied = self.incremental_updater.update_scope(
            clustering.scope_id,
            scope,
            decision,
            clustering,
        )
        result = RecursiveScopeUpdateResult(
            refresh_ids=set(applied.refresh_ids),
            new_component_ids=set(applied.new_component_ids),
            removed_ids=set(applied.removed_ids),
        )
        if applied.refresh_ids or applied.removed_ids:
            result.relation_contexts[clustering.scope_id] = applied.relation_context

        for group in clustering.groups:
            if group.children is None or group.group_id not in sub_analyses:
                continue
            child_result = self._apply_incremental_hierarchy(group.children, root_analysis, sub_analyses)
            result.refresh_ids |= child_result.refresh_ids
            result.new_component_ids |= child_result.new_component_ids
            result.removed_ids |= child_result.removed_ids
            result.relation_contexts.update(child_result.relation_contexts)
        return result

    @track_analysis
    def generate_analysis_incremental(
        self,
        root_analysis: AnalysisInsights,
        sub_analyses: dict[str, AnalysisInsights],
    ) -> Path:
        """Update an existing analysis by replaying its tree specification over the live names."""
        persisted_scopes = {ROOT_SCOPE_ID: root_analysis, **sub_analyses}
        if self.static_analysis is None:
            self.prepare_analysis(incremental=True, persisted_scopes=persisted_scopes)
        elif self._incremental_preparation is None:
            self._incremental_preparation = self._prepare_incremental_clustering(
                root_analysis,
                sub_analyses,
                self.depth_cap,
            )
            if self.incremental_updater is None:
                self.agent_init()
        assert self.static_analysis is not None
        assert self._incremental_preparation is not None
        preparation = self._incremental_preparation
        monitor = self.stats_writer if self.stats_writer else nullcontext()
        with monitor:
            if not preparation.has_changes:
                logger.info("Cluster and group membership deltas are empty; rewriting without re-detailing.")
                # No structural change, but a body-only edit still moves content
                # hashes — refresh the files index from live source so they don't
                # go stale (relations are already the global set here).
                # Re-scope anyway: a baseline written before child scopes were
                # confined to their parent stays drifted until something repairs it.
                self._rescope_child_analyses(root_analysis, sub_analyses, set())
                self._refresh_files_index(root_analysis, sub_analyses)
                return self.finalize_and_save(root_analysis, sub_analyses)

            assert self.incremental_updater is not None
            assert self.clustering_hierarchy is not None
            hierarchy = self.clustering_hierarchy
            baseline_membership = preparation.baseline_membership
            apply_result = self._apply_incremental_hierarchy(hierarchy, root_analysis, sub_analyses)
            # Freeze the whole subtree of components with no changed member, then reconcile
            # child scopes whose repaired parent membership genuinely changed.
            preserved_ids = _restore_unchanged_subtrees(
                root_analysis,
                sub_analyses,
                baseline_membership,
                self._changed_members,
                self._changed_unattributed_files,
                apply_result.new_component_ids,
            )
            self._rescope_child_analyses(root_analysis, sub_analyses, preserved_ids)
            # Fail before the first write rather than after: the later save-time check would
            # leave a persisted tree from the intermediate saves below.
            assert_scope_containment(root_analysis, sub_analyses)
            # A component identical to its baseline did not change: restore any metadata the
            # planner reworded and drop it from the refresh set so its relations carry over.
            unchanged_ids = _restore_unchanged_metadata(
                root_analysis,
                sub_analyses,
                baseline_membership,
                self._changed_members,
                self._changed_unattributed_files,
            )
            apply_result.refresh_ids -= unchanged_ids

            removed_ids = prune_empty_components(root_analysis, sub_analyses)
            if removed_ids:
                apply_result.refresh_ids -= removed_ids
                apply_result.new_component_ids -= removed_ids
            _drop_removed_subtree_analyses(sub_analyses, apply_result.removed_ids | removed_ids)

            # A deeper cap than the baseline's opens the components that cap left as leaves.
            stored_depth = int((load_analysis_metadata(Path(self.output_dir)) or {}).get("depth_cap", self.depth_cap))
            opened_ids = {
                scope_id
                for scope_id in hierarchy.preclustered_scopes
                if scope_id not in sub_analyses and component_depth(scope_id) >= stored_depth
            }
            created_components = _collect_components_by_id(
                apply_result.new_component_ids | opened_ids,
                root_analysis,
                sub_analyses,
            )
            new_components = [
                component
                for component in created_components
                if component.component_id in hierarchy.preclustered_scopes
                and component_depth(component.component_id) < self.depth_cap
            ]
            generated_scope_ids: frozenset[str] = frozenset()
            if new_components:
                existing_scope_ids = set(sub_analyses)
                _, redetailed_subs = self._generate_subcomponents(root_analysis, new_components, sub_analyses)
                _merge_sub_analyses(sub_analyses, redetailed_subs)
                generated_scope_ids = frozenset(set(redetailed_subs) - existing_scope_ids)

            if apply_result.relation_contexts:
                # Each context froze its changed set when its scope was planned, before the
                # copy-forward pass proved some of those components byte-identical and dropped
                # them from the refresh set. Narrow the contexts to what actually changed, or
                # relations between two restored components would be reworded for nothing.
                settled = apply_result.refresh_ids | apply_result.new_component_ids | apply_result.removed_ids
                self.incremental_updater.generate_all_scope_relations(
                    root_analysis,
                    sub_analyses,
                    {
                        scope_id: replace(context, changed_ids=context.changed_ids & settled)
                        for scope_id, context in apply_result.relation_contexts.items()
                    },
                    self._changed_members,
                    self._changed_unattributed_files,
                )

            self._enrich_incremental_scopes(
                hierarchy,
                root_analysis,
                sub_analyses,
                apply_result.refresh_ids | apply_result.new_component_ids | self._components_that_lost_code,
                baseline_membership,
                generated_scope_ids,
            )

            self._refresh_files_index(root_analysis, sub_analyses)

            analysis_path = self.finalize_and_save(root_analysis, sub_analyses)
            n_subs = sum(len(sub.components) for sub in sub_analyses.values())
            logger.info(
                "[incremental] saved: %d root + %d sub-components, %d relations",
                len(root_analysis.components),
                n_subs,
                len(root_analysis.components_relations),
            )
            return analysis_path

    def _refresh_files_index(
        self,
        root_analysis: AnalysisInsights,
        sub_analyses: dict[str, AnalysisInsights],
    ) -> None:
        """Rebuild live per-scope file indexes and union them into the root index."""
        assert self.static_analysis is not None
        analyses = (root_analysis, *sub_analyses.values())
        source_cache: SourceCache = {}
        for analysis in analyses:
            refresh_method_spans_from_cfg(analysis, self.static_analysis, self.repo_location)
            analysis.files = build_files_index(analysis, self.repo_location, source_cache)
            index_relation_endpoints(analysis, self.repo_location)

        unified_files: dict[str, FileEntry] = {}
        for analysis in analyses:
            for fp, entry in analysis.files.items():
                unified_files.setdefault(fp, FileEntry()).merge_from(entry)
        root_analysis.files = unified_files


def assert_scope_containment(
    root_analysis: AnalysisInsights,
    sub_analyses: dict[str, AnalysisInsights],
) -> None:
    """Raise ``ScopeContainmentError`` unless each child scope holds exactly its parent's methods."""
    components_by_id = {
        component.component_id: component
        for analysis in [root_analysis, *sub_analyses.values()]
        for component in analysis.components
        if component.component_id
    }
    violations: list[str] = []
    for component_id, child_scope in sorted(sub_analyses.items()):
        parent = components_by_id.get(component_id)
        if parent is None:
            continue
        owned = component_member_keys(parent)
        held: set = set()
        for child in child_scope.components:
            escaped = component_member_keys(child) - owned
            held |= component_member_keys(child)
            if escaped:
                violations.append(
                    f"{child.component_id or child.name} holds {len(escaped)} method(s) outside parent {component_id}"
                )
        if child_scope.components and owned - held:
            violations.append(f"{component_id} holds {len(owned - held)} method(s) none of its children holds")
    if violations:
        raise ScopeContainmentError(violations)


def _collect_components_by_id(
    component_ids: set[str],
    root_analysis: AnalysisInsights,
    sub_analyses: dict[str, AnalysisInsights],
) -> list[Component]:
    """Return concrete ``Component`` objects matching the given IDs across root + sub-analyses."""
    if not component_ids:
        return []
    found: list[Component] = []
    seen: set[str] = set()
    for analysis in [root_analysis, *sub_analyses.values()]:
        for component in analysis.components:
            if component.component_id in component_ids and component.component_id not in seen:
                found.append(component)
                seen.add(component.component_id)
    return found


def _drop_removed_subtree_analyses(sub_analyses: dict[str, AnalysisInsights], removed_ids: set[str]) -> None:
    for removed_id in removed_ids:
        for scope_id in list(sub_analyses):
            if is_self_or_descendant(scope_id, removed_id):
                del sub_analyses[scope_id]


def _merge_sub_analyses(
    target: dict[str, AnalysisInsights],
    updates: dict[str, AnalysisInsights],
) -> None:
    """Merge *updates* into *target*, preserving components absent from an update.

    In the incremental path, scoped operations may have inserted brand-new
    components outside the regenerated sub-analysis. A plain ``dict.update()``
    would wipe those survivors out.

    For each key in *updates*, we:
      1. Keep old components whose IDs are absent from the new sub-analysis.
      2. Replace everything else with the new sub-analysis data.

    Relations are not merged here: they live once on the root as the global set
    and are rebuilt wholesale by ``rebuild_global_relations`` after this merge.
    """
    for key, new_sub in updates.items():
        old_sub = target.get(key)
        if old_sub is None:
            target[key] = new_sub
            continue

        new_ids = {c.component_id for c in new_sub.components}
        surviving = [c for c in old_sub.components if c.component_id not in new_ids]
        if surviving:
            new_sub.components = surviving + new_sub.components

        target[key] = new_sub

"""Render one deterministic component scope for semantic analysis."""

from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from agents.agent_responses import AnalysisInsights, Component
from agents.constants import ModelCapabilities
from agents.llm_errors import ScopeContextTooLargeError
from infra.repo_utils.path_utils import normalize_repo_path
from static_analyzer.cfg.edge import EdgeKind
from static_analyzer.clustering import ClusterConnectionEdge, ClusterGroup, ClusterScopeResult
from static_analyzer.clustering.names.tokens import is_natural_name
from static_analyzer.node import Node

logger = logging.getLogger(__name__)

#: Example edges per directed group pair; the count is always given, the examples let
#: a relation's ``key_edges`` cite exact symbols.
MAX_EXAMPLE_EDGES = 5

#: The reason a file gets when no rule placed it. Most files carry it, so it is left out rather than
#: repeated: the prompt says a file without a reason is a plain member.
DEFAULT_GROUPING_REASON = "member of the deterministic group"


class Previous(NamedTuple):
    """What an older analysis said, keyed by the ids a full run carried: shown to the model, never written."""

    components: Mapping[str, Component]
    relations: Mapping[tuple[str, str], str]
    descriptions: Mapping[str, str]
    """By scope id."""


def render_scope_context(
    scope: ClusterScopeResult,
    analysis: AnalysisInsights,
    repo_dir: Path,
    editable_group_ids: set[str] | frozenset[str],
    locked_name_ids: set[str] | frozenset[str],
    changed_files: set[str] | frozenset[str],
    incremental: bool,
    enclosing_names: Sequence[str] = (),
    max_tokens: int = ModelCapabilities.FALLBACK_INPUT,
    previous: Previous | None = None,
) -> str:
    """Return complete group files, boundary candidates, and known calls as JSON.

    ``enclosing_names``: the components this scope sits inside, outermost first, so the
    model does not name a child after its parent.

    ``max_tokens``: the most this context may take. Over it, the least load-bearing parts are trimmed
    in order; if it still does not fit, :class:`ScopeContextTooLargeError` is raised instead of
    sending a prompt the provider will reject.

    ``previous``: what an older analysis said about the groups a full run carried ids for, shown as ``existing``
    text the model may reuse. An incremental run shows its own baseline instead.
    """
    old = Previous({}, {}, {}) if incremental or previous is None else previous
    boundary_reasons = _boundary_reasons(scope, repo_dir)
    components = {component.component_id: component for component in analysis.components}
    groups = []
    for group in scope.groups:
        component = components.get(group.group_id)
        shown = component if incremental else old.components.get(group.group_id)
        file_reasons = _group_file_reasons(group, scope, repo_dir)
        groups.append(
            {
                "group_id": group.group_id,
                "status": "changed" if group.group_id in editable_group_ids else "unchanged",
                "name_locked": group.group_id in locked_name_ids,
                "files": [
                    {"path": file_path}
                    | ({"grouping_reason": reason} if reason != DEFAULT_GROUPING_REASON else {})
                    | ({"changed": file_path in changed_files} if incremental else {})
                    for file_path, reason in file_reasons.items()
                ],
                "bordering_files": [
                    {"path": file_path, "reasons": sorted(reasons)}
                    for file_path, reasons in sorted(boundary_reasons.get(group.group_id, {}).items())
                ],
                "existing": (
                    {
                        "name": shown.name if incremental else shown_name(shown),
                        "description": shown.description,
                        "key_entities": [entity.qualified_name for entity in shown.key_entities],
                    }
                    if shown is not None
                    else None
                ),
            }
        )

    payload = {
        "scope_id": scope.scope_id,
        "mode": "incremental" if incremental else "full",
        "existing_description": analysis.description if incremental else old.descriptions.get(scope.scope_id) or None,
        "groups": groups,
        "enclosing_components": list(enclosing_names),
        "known_connections": _known_connections(scope, repo_dir),
        "existing_relations": [
            {
                "source_group_id": relation.src_id,
                "target_group_id": relation.dst_id,
                "relation": old.relations.get((relation.src_id, relation.dst_id), relation.relation),
                "evidence": relation.evidence,
            }
            for relation in analysis.components_relations
            if relation.src_id and relation.dst_id
        ],
    }
    text = _dump(payload)
    for trim, what in _TRIMS:
        if _tokens(text) <= max_tokens:
            return text
        logger.warning(
            "Scope %s context is ~%d tokens, over its %d budget: %s",
            scope.scope_id,
            _tokens(text),
            max_tokens,
            what,
        )
        trim(payload)
        text = _dump(payload)
    if _tokens(text) > max_tokens:
        raise ScopeContextTooLargeError(scope.scope_id, _tokens(text), max_tokens)
    return text


def shown_name(component: Component) -> str | None:
    """An older component's name as a full run shows it: None when it is no natural text.

    Why the id comes off: the save tells two expanded components apart with it, and it names no responsibility.
    """
    name = re.sub(rf" \({re.escape(component.component_id)}\)_*$", "", component.name)
    return name if is_natural_name(name) else None


def _dump(payload: dict[str, Any]) -> str:
    """Why: nobody reads this JSON but the model, and indentation was a third of its size."""
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _tokens(text: str) -> int:
    return int(len(text) / ModelCapabilities.CHARS_PER_TOKEN)


def _drop_bordering_files(payload: dict[str, Any]) -> None:
    for group in payload["groups"]:
        references = sorted(
            {
                reason
                for entry in group.pop("bordering_files", [])
                for reason in entry["reasons"]
                if " reference " in reason
            }
        )
        if references:
            group["boundary_references"] = references


def _one_example_without_locations(payload: dict[str, Any]) -> None:
    for connection in payload["known_connections"]:
        connection["examples"] = [
            {"source": example["source"], "target": example["target"]} for example in connection["examples"][:1]
        ]


def _files_by_path_only(payload: dict[str, Any]) -> None:
    for group in payload["groups"]:
        group["files"] = [
            {"path": entry["path"], "changed": True} if entry.get("changed") else entry["path"]
            for entry in group["files"]
        ]


#: Trim optional detail in order, preserving structural references and changed-file markers.
_TRIMS = (
    (_drop_bordering_files, "compacting boundary evidence"),
    (_one_example_without_locations, "keeping one example per connection, without locations"),
    (_files_by_path_only, "listing files by path only"),
)


def scope_file_paths(scope: ClusterScopeResult, repo_dir: Path) -> frozenset[str]:
    """Return every analyzed file available to this scope's tools."""
    return frozenset(
        normalize_repo_path(node.file_path, repo_dir)
        for graph in scope.graphs_by_language.values()
        for node in graph.nodes.values()
        if node.file_path
    )


def scope_method_names(scope: ClusterScopeResult) -> frozenset[str]:
    """Return every analyzed symbol available to this scope's call tool."""
    return frozenset(name for graph in scope.graphs_by_language.values() for name in graph.nodes)


def _group_file_reasons(
    group: ClusterGroup,
    scope: ClusterScopeResult,
    repo_dir: Path,
) -> dict[str, str]:
    reasons: dict[str, str] = {
        normalize_repo_path(file_path, repo_dir): reason for file_path, reason in group.file_reasons.items()
    }
    files = {
        normalize_repo_path(scope.graphs_by_language[language].nodes[name].file_path, repo_dir)
        for language, names in group.symbol_members_by_language.items()
        if language in scope.graphs_by_language
        for name in names
        if name in scope.graphs_by_language[language].nodes
    }
    for file_path in files:
        reasons.setdefault(file_path, DEFAULT_GROUPING_REASON)
    return dict(sorted(reasons.items()))


def _known_connections(scope: ClusterScopeResult, repo_dir: Path) -> list[dict[str, Any]]:
    """One entry per directed group pair: the number of distinct calls and a few in full.

    Why: a dense scope has thousands of cross-group calls, and one object per edge exceeds
    a model's context; the count labels the connection, the examples name exact symbols.
    """
    by_pair: dict[tuple[str, str], list[ClusterConnectionEdge]] = defaultdict(list)
    for connection in scope.connections:
        by_pair[(connection.source_group_id, connection.target_group_id)].extend(connection.edges)

    connections: list[dict[str, Any]] = []
    for (source_group_id, target_group_id), edges in sorted(by_pair.items()):
        seen: set[tuple[str, str, str]] = set()
        distinct: list[ClusterConnectionEdge] = []
        for edge in edges:
            key = (edge.language, edge.source_qualified_name, edge.target_qualified_name)
            if key in seen:
                continue
            seen.add(key)
            distinct.append(edge)
        distinct.sort(key=lambda edge: (edge.source_qualified_name, edge.target_qualified_name))
        connections.append(
            {
                "source_group_id": source_group_id,
                "target_group_id": target_group_id,
                "calls": len(distinct),
                "examples": [_example(edge, scope, repo_dir) for edge in distinct[:MAX_EXAMPLE_EDGES]],
            }
        )
    return connections


def _example(edge: ClusterConnectionEdge, scope: ClusterScopeResult, repo_dir: Path) -> dict[str, str]:
    graph = scope.graphs_by_language.get(edge.language)
    source = graph.nodes.get(edge.source_qualified_name) if graph is not None else None
    target = graph.nodes.get(edge.target_qualified_name) if graph is not None else None
    return {
        "source": edge.source_qualified_name,
        "source_at": _location(source, repo_dir),
        "target": edge.target_qualified_name,
        "target_at": _location(target, repo_dir),
    }


def _location(node: Node | None, repo_dir: Path) -> str:
    return f"{normalize_repo_path(node.file_path, repo_dir)}:{node.line_start}" if node is not None else ""


def _boundary_reasons(
    scope: ClusterScopeResult,
    repo_dir: Path,
) -> dict[str, dict[str, set[str]]]:
    reasons: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    owners = {
        (language, name): group.group_id
        for group in scope.groups
        for language, names in group.symbol_members_by_language.items()
        for name in names
    }
    for connection in scope.connections:
        for edge in connection.edges:
            graph = scope.graphs_by_language.get(edge.language)
            if graph is None:
                continue
            source = graph.nodes.get(edge.source_qualified_name)
            target = graph.nodes.get(edge.target_qualified_name)
            if source is not None:
                path = normalize_repo_path(source.file_path, repo_dir)
                reasons[connection.source_group_id][path].add(f"calls group {connection.target_group_id}")
            if target is not None:
                path = normalize_repo_path(target.file_path, repo_dir)
                reasons[connection.target_group_id][path].add(f"called by group {connection.source_group_id}")

    for language, graph in scope.graphs_by_language.items():
        for reference in graph.reference_edges:
            if reference.kind is EdgeKind.CONTAINS:
                continue
            source_group = owners.get((language, reference.src))
            target_group = owners.get((language, reference.dst))
            if not source_group or not target_group or source_group == target_group:
                continue
            source = graph.nodes.get(reference.src)
            target = graph.nodes.get(reference.dst)
            if source is not None:
                path = normalize_repo_path(source.file_path, repo_dir)
                reasons[source_group][path].add(f"{reference.kind.value} reference to group {target_group}")
            if target is not None:
                path = normalize_repo_path(target.file_path, repo_dir)
                reasons[target_group][path].add(f"{reference.kind.value} reference from group {source_group}")
    return reasons

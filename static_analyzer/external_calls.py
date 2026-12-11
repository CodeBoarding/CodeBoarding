"""Finish the call edges an engine could not: answers in files it holds no symbols for.

A repository with several solutions runs one engine per solution root, and a call into a
project outside the caller's solution resolves to a file only the other engine named. A
warm start re-analyses only the changed files, and a call into an unchanged one resolves to
a file that analysis never named. Each engine keeps those answers; once the graphs are
merged, they are resolved here the way the engine resolves its own.

Linking asks the language server nothing. Where it runs:

- Full build: ``StaticAnalyzer._absorb_and_link``, after every engine merged. The owning
  servers may already be down, so the implementations a linked call is owed come from the merged INHERITS edges.
- Warm start: the partial build resolves against the unchanged declarations itself, so only its
  answers in other engines' files reach here, at that same final merge.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from dataclasses import dataclass

from static_analyzer.cfg import CallGraph
from static_analyzer.engine.language_adapter import LanguageAdapter
from static_analyzer.engine.models import CallSite, ExternalCallSite
from static_analyzer.engine.source_inspector import SourceInspector
from static_analyzer.graph_definitions import (
    CALL,
    OVERRIDE,
    RECEIVER,
    CallTargets,
    GraphIndex,
    override_nodes,
    targets_for,
    targets_through,
)
from static_analyzer.internal_references import is_self_or_container_edge, parent_qualified_name
from static_analyzer.node import Node

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LinkedCalls:
    """The edges linking added, and the sites no node in the graph could finish."""

    edges: list[tuple[str, str]]
    unresolved: list[ExternalCallSite]


def link_external_call_sites(
    index: GraphIndex,
    sites: list[ExternalCallSite],
    adapter: LanguageAdapter,
    inspector: SourceInspector,
    analysed_files: Collection[str],
) -> LinkedCalls:
    """Add the edges whose targets the indexed graph holds.

    *analysed_files* are the files the recording engine read, whose overrides it expanded itself.
    A receiver site stands in only for a call no definition finished, as in the engine.
    """
    call_graph = index.call_graph
    edges: list[tuple[str, str]] = []
    unresolved: list[ExternalCallSite] = []
    reached: set[tuple[str, str, int, int]] = set()
    dispatched: dict[str, list[tuple[Node, CallSite, str]]] = {}
    for site in sorted(sites, key=lambda site: site.kind == RECEIVER):
        caller = index.node(site.caller)
        if caller is None:
            continue
        if site.kind == OVERRIDE:
            dispatched.setdefault(site.member, []).append((caller, site.call_site, site.receiver))
            continue
        written = (site.caller, site.call_site.file, site.call_site.line, site.call_site.column)
        if site.kind == RECEIVER and written in reached:
            continue
        targets = _targets(index, inspector, site, adapter)
        if not targets.nodes:
            unresolved.append(site)
            continue
        reached.add(written)
        implementations = [] if adapter.expands_virtual_dispatch else _implementations(index, targets)
        edges.extend(_add_edges(call_graph, caller, targets.nodes + implementations, site.call_site))

    for qualified_name, calls in dispatched.items():
        dispatched_from = call_graph.nodes.get(qualified_name)
        overrides = override_nodes(index, dispatched_from) if dispatched_from is not None else []
        elsewhere = [node for node in overrides if node.file_path not in analysed_files]
        if dispatched_from is None or not elsewhere:
            continue
        owner = parent_qualified_name(dispatched_from.fully_qualified_name)
        for caller, call_site, receiver in calls:
            edges.extend(_add_edges(call_graph, caller, _run_by(index, owner, receiver, elsewhere), call_site))

    logger.info(
        "External call sites: %d kept, %d new edges, %d point outside this graph",
        len(sites),
        len(edges),
        len(unresolved),
    )
    return LinkedCalls(edges, unresolved)


def record_package_imports(
    package_dependencies: dict[str, dict], adapter: LanguageAdapter, edges: list[tuple[str, str]]
) -> None:
    """Record each linked edge that crosses packages: each engine derived its own before the merge."""
    for source, destination in edges:
        src_pkg, dst_pkg = adapter.extract_package(source), adapter.extract_package(destination)
        if src_pkg == dst_pkg:
            continue
        src_info = package_dependencies.get(src_pkg)
        dst_info = package_dependencies.get(dst_pkg)
        if src_info is not None and dst_pkg not in src_info.setdefault("imports", []):
            src_info["imports"].append(dst_pkg)
            src_info["imports"].sort()
        if dst_info is not None and src_pkg not in dst_info.setdefault("imported_by", []):
            dst_info["imported_by"].append(src_pkg)
            dst_info["imported_by"].sort()


def _implementations(index: GraphIndex, targets: CallTargets) -> list[Node]:
    """The members of the same name on every subtype a dispatched call reaches, by the merged INHERITS edges.

    Why: an engine asks its server for implementations only of calls into its own files.
    """
    dispatched = set(targets.implementations)
    found: list[Node] = []
    for node in targets.nodes:
        if (node.file_path, node.line_start - 1, node.col_start) not in dispatched:
            continue
        owner = parent_qualified_name(node.fully_qualified_name)
        member = node.fully_qualified_name[len(owner) + 1 :]
        seen: set[str] = set()
        frontier = list(index.derived.get(owner, []))
        while frontier:
            subtype = frontier.pop().fully_qualified_name
            if subtype in seen:
                continue
            seen.add(subtype)
            implementation = index.call_graph.nodes.get(f"{subtype}.{member}")
            if implementation is not None:
                found.append(implementation)
            frontier.extend(index.derived.get(subtype, []))
    return found


def _run_by(index: GraphIndex, owner: str, receiver: str, overrides: list[Node]) -> list[Node]:
    """The *overrides* a call on a *receiver* deriving from *owner* can run: those at or below *receiver*."""
    if not receiver or receiver not in _types_at_or_below(index, owner):
        return overrides
    reachable = _types_at_or_below(index, receiver)
    return [node for node in overrides if parent_qualified_name(node.fully_qualified_name) in reachable]


def _types_at_or_below(index: GraphIndex, type_name: str) -> set[str]:
    """*type_name* and every type the merged INHERITS edges derive from it."""
    found = {type_name}
    frontier = [type_name]
    while frontier:
        for derived in index.derived.get(frontier.pop(), []):
            if derived.fully_qualified_name not in found:
                found.add(derived.fully_qualified_name)
                frontier.append(derived.fully_qualified_name)
    return found


def _targets(
    index: GraphIndex, inspector: SourceInspector, site: ExternalCallSite, adapter: LanguageAdapter
) -> CallTargets:
    if site.kind != RECEIVER:
        return targets_for(index, inspector, site.file, site.line, site.character, site.kind, adapter, site.call_site)
    receiver = index.declaration_at(inspector, site.file, site.line, site.character)
    member = index.call_graph.nodes.get(f"{receiver.fully_qualified_name}.{site.member}") if receiver else None
    return targets_through(index, inspector, member, CALL, adapter, site.call_site) if member else CallTargets.none()


def _add_edges(call_graph: CallGraph, caller: Node, targets: list[Node], call_site: CallSite) -> list[tuple[str, str]]:
    """The edges from *caller* to *targets* this call site adds, the way the engine rejects its own.

    An end the graph holds no node for is a declaration an engine keeps only as an edge's end, which the edge adds.
    """
    location = {"file": call_site.file, "line": call_site.line, "column": call_site.column}
    added: list[tuple[str, str]] = []
    for destination in targets:
        if is_self_or_container_edge(caller.fully_qualified_name, destination.fully_qualified_name):
            continue
        if (destination.file_path, destination.line_start) == (caller.file_path, caller.line_start):
            continue
        for end in (caller, destination):
            if not call_graph.has_node(end.fully_qualified_name):
                call_graph.add_node(end)
        before = len(call_graph.edges)
        call_graph.add_edge(caller.fully_qualified_name, destination.fully_qualified_name, call_sites=[location])
        if len(call_graph.edges) > before:
            added.append((caller.fully_qualified_name, destination.fully_qualified_name))
    return added

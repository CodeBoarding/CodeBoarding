"""Merge component relations and index their source endpoints."""

from collections.abc import Callable, Collection, Iterable, Mapping
from operator import attrgetter
from pathlib import Path
from types import MappingProxyType

from agents.agent_responses import AnalysisInsights, Relation, RelationEdge, SourceCodeReference
from infra.clustering_ids import is_self_or_descendant
from infra.repo_utils.path_utils import normalize_repo_path
from static_analyzer.cfg.call_graph import CallGraph

_NO_NAME_OVERRIDES: Mapping[str, str] = MappingProxyType({})
_QUALIFIED_NAME: Callable[[SourceCodeReference], str] = attrgetter("qualified_name")


class CfgCallLookup:
    """Call and symbol lookups across every language CFG, aliases resolved by the graph."""

    def __init__(self, cfgs: Iterable[CallGraph]):
        self._cfgs = tuple(cfgs)

    def live_calls(self, source_name: str, target_name: str) -> list[RelationEdge]:
        """The CFG calls from source to target. Two aliases of one node make a self-call, which backs nothing."""
        return [
            RelationEdge.from_edge(edge)
            for cfg in self._cfgs
            if (edge := cfg.get_edge(source_name, target_name)) is not None
            and edge.get_source() != edge.get_destination()
        ]

    def has_call(self, source_name: str, target_name: str) -> bool:
        return bool(self.live_calls(source_name, target_name))

    def has_symbol(self, name: str) -> bool:
        return any(cfg.has_node(name) for cfg in self._cfgs)

    def canonical_name(self, name: str, reference_file: str | None = None) -> str:
        """The canonical spelling of a name in the CFG that declares it, the identity ``get_edge`` resolves it to.

        Why: in a mixed-language repo one spelling can alias nodes in two CFGs, so the reference's file
        picks the endpoint's own graph instead of the first CFG holding that spelling.
        """
        owners = [cfg for cfg in self._cfgs if cfg.has_node(name)]
        if reference_file and len(owners) > 1:
            owners = [
                cfg for cfg in owners if _same_file(cfg.nodes[cfg.canonical_name(name)].file_path, reference_file)
            ] or owners
        return owners[0].canonical_name(name) if owners else name

    def canonical_reference(self, reference: SourceCodeReference) -> str:
        """The canonical name of a reference, resolved in the CFG that holds its file."""
        return self.canonical_name(reference.qualified_name, reference.reference_file)


def append_or_merge_relation(
    relations: list[Relation],
    relation: Relation,
    *,
    key: tuple[str, str] | None = None,
    include_relation: bool = False,
) -> None:
    relation_to_add = relation.with_merged_edges()
    relation_id = key if key is not None else relation_to_add.pair_key(include_relation)
    for existing in relations:
        if existing.pair_key(include_relation) != relation_id:
            continue
        existing.merge_edges_from(relation_to_add)
        return
    relations.append(relation_to_add)


def merge_relations_by_pair(relations: list[Relation], include_relation: bool = False) -> list[Relation]:
    merged: list[Relation] = []
    for relation in relations:
        append_or_merge_relation(merged, relation, include_relation=include_relation)
    return merged


def index_relation_endpoints(analysis: AnalysisInsights, repo_dir: Path) -> None:
    """Fill missing spans for relation endpoints already present in the file index."""
    spans_by_file: dict[str, dict[str, tuple[int, int]]] = {}
    for relation in analysis.components_relations:
        for edge in [*relation.key_edges, *relation.all_edges]:
            for reference in (edge.source, edge.target):
                if not reference.reference_file:
                    continue
                file_path = normalize_repo_path(reference.reference_file, repo_dir)
                file_spans = spans_by_file.setdefault(file_path, {})
                start_line, end_line = file_spans.get(reference.qualified_name, (0, 0))
                file_spans[reference.qualified_name] = (
                    start_line or reference.reference_start_line or 0,
                    end_line or reference.reference_end_line or 0,
                )

    for file_path, spans in spans_by_file.items():
        entry = analysis.files.get(file_path)
        if entry is not None:
            entry.merge_method_spans(spans)


def edge_touches_change(source: str, target: str, changed_members: Collection[str]) -> bool:
    """Return whether either endpoint changed and warrants re-describing the pair."""
    return source in changed_members or target in changed_members


def pair_untouched_by_change(
    relation: Relation, changed_members: Collection[str], previous: Relation | None = None
) -> bool:
    """Whether the commit gives no reason to re-describe this pair.

    Why: baseline calls expose deletions absent from rebuilt edges.
    """
    if not changed_members:
        return False
    edges = list(relation.all_edges or relation.key_edges)
    if previous is not None:
        edges += list(previous.all_edges or previous.key_edges)
    if not edges:
        return False
    return not any(
        edge_touches_change(edge.source.qualified_name, edge.target.qualified_name, changed_members) for edge in edges
    )


def _is_internal_self_relation(relation: Relation) -> bool:
    """A component related to itself by concrete intra-component calls.

    Its supporting calls — the concrete method-to-method calls stored under the relation —
    are real CFG calls whose endpoints currently fall in the same
    component, so at this granularity there is no cross-component connection to draw — the
    loop is the residue of a rollup that collapsed a cross-child edge onto its shared parent.
    The CFG still holds every such edge, so expanding the component re-materialises it across
    the split children as a real cross-component relation. An edgeless self-relation (a
    runtime/config label with no backing call) is kept: nothing in the CFG would bring it
    back, so dropping it would lose evidence that lives nowhere else.
    """
    return (
        bool(relation.src_id) and relation.src_id == relation.dst_id and bool(relation.all_edges or relation.key_edges)
    )


def drop_internal_self_relations(relations: list[Relation]) -> list[Relation]:
    """Remove statically-backed self-loops from an assembled relation list (CFG untouched)."""
    return [relation for relation in relations if not _is_internal_self_relation(relation)]


def ground_relation_edges(
    llm_key_edges: list[RelationEdge], static_edges: list[RelationEdge]
) -> tuple[list[RelationEdge], list[RelationEdge]]:
    """Ground an LLM relation's key edges in deterministic static edges."""
    static_unique = Relation.unique_edges(static_edges)
    if not static_unique:
        merged = Relation.unique_edges(llm_key_edges)
        return merged, merged
    highlighted: list[RelationEdge] = []
    for static_edge in static_unique:
        match = next(
            (
                key
                for key in llm_key_edges
                if _qualified_names_match(key.source.qualified_name, static_edge.source.qualified_name)
                and _qualified_names_match(key.target.qualified_name, static_edge.target.qualified_name)
            ),
            None,
        )
        if match is None:
            continue
        highlighted.append(
            static_edge.model_copy(update={"description": match.description}) if match.description else static_edge
        )
    return highlighted, static_unique


def edge_crosses_components(
    edge: RelationEdge,
    owner_of: Callable[[SourceCodeReference], str],
    src_id: str,
    dst_id: str,
) -> bool:
    """Return whether each endpoint has an owner within its side of the declared component pair.

    Why an unowned endpoint fails: no component holds it, so analysis.json, which cites only
    component members, could not record the edge.
    """
    for reference, component_id in ((edge.source, src_id), (edge.target, dst_id)):
        owner = owner_of(reference)
        if component_id and not (owner and is_self_or_descendant(owner, component_id)):
            return False
    return True


def prune_ungrounded_edges(
    relations: list[Relation],
    owner_of: Callable[[SourceCodeReference], str],
    keep_edge: Callable[[RelationEdge], bool],
    changed_members: set[str] | None = None,
) -> list[Relation]:
    """Re-apply edge filters after baseline preservation, moving each misfiled edge to the pair its owners join.

    Why never left where it was: analysis.json files an edge under the pair its owners join, so a
    misfiled one cannot be saved; one whose pair no relation holds is dropped.
    """
    by_pair: dict[tuple[str, str], Relation] = {(relation.src_id, relation.dst_id): relation for relation in relations}
    additions: dict[tuple[str, str], list[RelationEdge]] = {}

    def find_relation_pair_for_edge(edge: RelationEdge) -> tuple[str, str] | None:
        source = owner_of(edge.source)
        target = owner_of(edge.target)
        if is_self_or_descendant(source, target) or is_self_or_descendant(target, source):
            return None
        for pair in by_pair:
            if is_self_or_descendant(source, pair[0]) and is_self_or_descendant(target, pair[1]):
                return pair
        return None

    kept: list[Relation] = []
    for relation in relations:
        all_edges: list[RelationEdge] = []
        for edge in relation.all_edges:
            if not keep_edge(edge) or not (owner_of(edge.source) and owner_of(edge.target)):
                continue
            if edge_crosses_components(edge, owner_of, relation.src_id, relation.dst_id):
                all_edges.append(edge)
                continue
            matching_pair = find_relation_pair_for_edge(edge)
            if matching_pair is not None:
                additions.setdefault(matching_pair, []).append(edge)
        surviving = {edge.identity() for edge in all_edges}
        key_edges = [edge for edge in relation.key_edges if edge.identity() in surviving]
        kept.append(relation.model_copy(update={"all_edges": all_edges, "key_edges": key_edges}))

    settled: list[Relation] = []
    for relation in kept:
        moved = additions.get((relation.src_id, relation.dst_id))
        if moved:
            relation = relation.model_copy(update={"all_edges": Relation.unique_edges([*relation.all_edges, *moved])})
        if not relation.all_edges and not relation.key_edges and not relation.evidence.strip():
            continue
        settled.append(relation)

    return drop_reverse_duplicates(settled, changed_members)


def rebind_edges_to_indexed_names(
    relations: list[Relation], indexed_name: Callable[[SourceCodeReference], str]
) -> list[Relation]:
    """Rename each edge endpoint to the spelling its component indexes, dropping an edge with an ambiguous alias.

    Why: ownership accepts a CFG alias by suffix, but analysis.json can only cite an indexed name.
    """

    def rebind(edge: RelationEdge) -> RelationEdge | None:
        source, target = indexed_name(edge.source), indexed_name(edge.target)
        if not (source and target):
            return None
        if (source, target) == (edge.source.qualified_name, edge.target.qualified_name):
            return edge
        return edge.model_copy(
            update={
                "source": edge.source.model_copy(update={"qualified_name": source}),
                "target": edge.target.model_copy(update={"qualified_name": target}),
            }
        )

    return [
        relation.model_copy(
            update={
                "all_edges": Relation.unique_edges(
                    [rebound for edge in relation.all_edges if (rebound := rebind(edge)) is not None]
                ),
                "key_edges": Relation.unique_edges(
                    [rebound for edge in relation.key_edges if (rebound := rebind(edge)) is not None]
                ),
            }
        )
        for relation in relations
    ]


def refresh_edges_from_calls(
    relations: list[Relation],
    live_calls: Callable[[str, str], list[RelationEdge]],
    repo_dir: Path,
) -> list[Relation]:
    """Copy call sites and endpoint spans onto each edge from its live CFG call, keeping its names.

    Why: a kept baseline edge still carries the baseline's line numbers.
    """

    def file_of(reference: SourceCodeReference) -> str:
        return normalize_repo_path(reference.reference_file or "", repo_dir)

    def files(edge: RelationEdge) -> tuple[str, str]:
        return (file_of(edge.source), file_of(edge.target))

    def anchored(reference: SourceCodeReference, live: SourceCodeReference) -> bool:
        return reference.qualified_name == live.qualified_name or file_of(reference) == file_of(live)

    def refresh(edge: RelationEdge) -> RelationEdge:
        calls = live_calls(edge.source.qualified_name, edge.target.qualified_name)
        if not calls:
            return edge
        # Copy from a file match, else a lone call whose every endpoint keeps this edge's name or file.
        # Why per endpoint: a moved file still indexes the same name, and an unchanged file still
        # indexes its alias, but an alias in another file would cite a symbol no file indexes.
        lone = (
            calls[0]
            if len(calls) == 1 and anchored(edge.source, calls[0].source) and anchored(edge.target, calls[0].target)
            else None
        )
        call = next((call for call in calls if files(call) == files(edge)), lone)
        if call is None:
            return edge
        return edge.model_copy(
            update={
                "source": _with_span_of(edge.source, call.source),
                "target": _with_span_of(edge.target, call.target),
                "call_sites": call.call_sites,
            }
        )

    return [
        relation.model_copy(
            update={
                "all_edges": [refresh(edge) for edge in relation.all_edges],
                "key_edges": [refresh(edge) for edge in relation.key_edges],
            }
        )
        for relation in relations
    ]


def drop_reverse_duplicates(relations: list[Relation], changed_members: set[str] | None = None) -> list[Relation]:
    """Collapse an ungrounded relation duplicated in the opposite direction."""
    grounded_pairs = {
        (relation.src_id, relation.dst_id)
        for relation in relations
        if (relation.all_edges or relation.key_edges)
        and (
            changed_members is None
            or any(edge.source.qualified_name in changed_members for edge in [*relation.all_edges, *relation.key_edges])
        )
    }
    kept: list[Relation] = []
    dropped_bare: set[tuple[str, str]] = set()
    by_pair = {(relation.src_id, relation.dst_id): relation for relation in relations}
    for relation in relations:
        pair = (relation.src_id, relation.dst_id)
        reverse = (relation.dst_id, relation.src_id)
        if relation.all_edges or relation.key_edges or relation.is_static:
            kept.append(relation)
            continue
        if reverse in grounded_pairs:
            continue
        other = by_pair.get(reverse) if reverse != pair else None
        if (
            changed_members is None
            and other is not None
            and not (other.all_edges or other.key_edges or other.is_static)
        ):
            loser = max((relation, other), key=lambda item: (-len(item.evidence or ""), item.src_id, item.dst_id))
            if (loser.src_id, loser.dst_id) == pair and reverse not in dropped_bare:
                dropped_bare.add(pair)
                continue
        kept.append(relation)
    return kept


def _qualified_names_match(first: str, second: str) -> bool:
    """Return whether canonical or suffix-qualified names denote the same symbol."""
    first, second = first.replace(":", "."), second.replace(":", ".")
    return first == second or first.endswith(f".{second}") or second.endswith(f".{first}")


def _restore_relation_backing(
    relation: Relation,
    has_call: Callable[[str, str], bool],
    has_symbol: Callable[[str], bool],
    owner_of: Callable[[SourceCodeReference], str],
) -> Relation | None:
    """Keep edgeless relations, keep evidence relations with a live in-pair edge, filter the rest to live in-pair calls.

    Why: evidence links (queue, REST, config) are not direct calls, so the call graph cannot confirm them.
    """
    edges = relation.all_edges or relation.key_edges
    if not edges:
        return relation
    if relation.evidence.strip() and not relation.is_static:
        if any(
            has_symbol(edge.source.qualified_name)
            and has_symbol(edge.target.qualified_name)
            and not _filed_elsewhere(edge, relation, owner_of)
            for edge in edges
        ):
            return relation
        return None

    def backs_this_pair(edge: RelationEdge) -> bool:
        return has_call(edge.source.qualified_name, edge.target.qualified_name) and not _filed_elsewhere(
            edge, relation, owner_of
        )

    all_edges = [edge for edge in relation.all_edges if backs_this_pair(edge)]
    key_edges = [edge for edge in relation.key_edges if backs_this_pair(edge)]
    if not (all_edges or key_edges):
        return None
    return relation.model_copy(update={"all_edges": all_edges, "key_edges": key_edges})


def _backing_edge_pairs(
    relation: Relation, canonical_name: Callable[[SourceCodeReference], str] = _QUALIFIED_NAME
) -> set[tuple[str, str]]:
    """The (source, target) method pairs supporting this relation — the calls under the arrow."""
    edges = relation.all_edges or relation.key_edges
    return {(canonical_name(edge.source), canonical_name(edge.target)) for edge in edges}


def _relation_edges_unmoved(
    rebuilt: Relation, previous: Relation, canonical_name: Callable[[SourceCodeReference], str] = _QUALIFIED_NAME
) -> bool:
    """True when a rebuilt pair carries the same call edges the baseline did.

    Compares the set of (source, target) qualified-name pairs, not call-site lines: a call
    that merely shifted rows still connects the same two symbols, so the architectural label
    the reader already saw is still accurate. An edgeless (runtime/config) pair returns False
    so it falls through to the endpoint-change gate rather than matching on an empty set.
    """
    rebuilt_edges = _backing_edge_pairs(rebuilt, canonical_name)
    return bool(rebuilt_edges) and rebuilt_edges == _backing_edge_pairs(previous, canonical_name)


def _edge_touches_changed_method(edge: RelationEdge, changed_members: set[str]) -> bool:
    return edge.source.qualified_name in changed_members


def _restore_baseline_orientation(relation: Relation, baseline_by_pair: dict) -> Relation:
    """Put an ungrounded relation back the way round the reader last saw it.

    Why only ungrounded ones: a statically-backed relation takes its direction from real CFG
    edges, so the arrow means something and must not be touched. A runtime/config relation has
    no call to fix it, so the model picks an orientation afresh each run — and a swap keyed on
    the ordered pair reads as one relation deleted and another added. On the reported case
    (CodeBoarding-action#65) two of the five changed edges were exactly that: the same two
    component pairs with their arrows reversed and relabelled.

    Applied only when the fresh relation carries no backing edges at all, because an edge is
    what would make the direction a claim rather than a phrasing — flipping a relation that has
    one would point its edges the wrong way.
    """
    if relation.is_static or relation.all_edges or relation.key_edges:
        return relation
    flipped = baseline_by_pair.get((relation.dst_id, relation.src_id))
    if flipped is None or flipped.is_static or flipped.all_edges or flipped.key_edges:
        return relation
    return relation.model_copy(
        update={
            "src_id": flipped.src_id,
            "dst_id": flipped.dst_id,
            "src_name": flipped.src_name,
            "dst_name": flipped.dst_name,
            "relation": flipped.relation,
            "evidence": flipped.evidence,
        }
    )


def _restore_baseline_wording(fresh: Relation, previous: Relation) -> Relation:
    """Restore baseline wording and highlighting onto fresh edge metadata."""
    wording = {"relation": previous.relation, "evidence": previous.evidence}
    if not previous.key_edges:
        return fresh.model_copy(update=wording)
    highlighted = {
        (edge.source.qualified_name, edge.target.qualified_name): edge.description for edge in previous.key_edges
    }

    def annotate(edge: RelationEdge) -> RelationEdge:
        edge_key = (edge.source.qualified_name, edge.target.qualified_name)
        return edge.model_copy(update={"description": highlighted[edge_key]}) if edge_key in highlighted else edge

    # Membership follows the rebuild — a baseline highlight whose edge is gone stays gone —
    # but an edge the baseline highlighted and the rebuild still has is highlighted again.
    restored = [
        edge for edge in fresh.all_edges if (edge.source.qualified_name, edge.target.qualified_name) in highlighted
    ]
    return fresh.model_copy(
        update={
            **wording,
            "key_edges": Relation.unique_edges([*map(annotate, fresh.key_edges), *map(annotate, restored)]),
        }
    )


def _commit_deleted_the_backing(rebuilt: Relation, previous: Relation, changed_members: set[str]) -> bool:
    """Return whether a changed source removed every baseline backing edge.

    A call belongs to its source method, so only lost edges from changed sources prove deletion.
    """
    baseline_edges = previous.all_edges or previous.key_edges
    if not baseline_edges or rebuilt.all_edges or rebuilt.key_edges or rebuilt.evidence.strip():
        return False
    return any(_edge_touches_changed_method(edge, changed_members) for edge in baseline_edges)


def preserve_unchanged_relations(
    rebuilt_relations: list[Relation],
    baseline_by_pair: dict[tuple[str, str], Relation],
    changed_component_ids: set[str],
    live_ids: set[str],
    has_call: Callable[[str, str], bool],
    changed_members: set[str] | None = None,
    gated_members: Collection[str] = (),
    *,
    has_symbol: Callable[[str], bool],
    owner_of: Callable[[SourceCodeReference], str],
    live_names: Mapping[str, str] = _NO_NAME_OVERRIDES,
    canonical_name: Callable[[SourceCodeReference], str] = _QUALIFIED_NAME,
    unattributed_change: bool = False,
) -> list[Relation]:
    """Keep a relation's wording when its backing call edges, keyed by ``(src_id, dst_id)``, did not move.

    Why: regeneration re-words every relation in scope, and a component's change flag is too coarse
    (any co-owned file edit sets it), so gating on the pair's own edges (compared by
    ``canonical_name``) keeps untouched connections stable. Call edges always come from the rebuild;
    a pair whose calls all vanished is dropped unless the rebuild has other evidence, a dropped
    baseline pair between live components is restored with its surviving calls, and
    ``unattributed_change`` (an edit outside any member body) clears the member gate.
    """

    def touches_change(src_id: str, dst_id: str) -> bool:
        return src_id in changed_component_ids or dst_id in changed_component_ids

    kept: list[Relation] = []
    rebuilt_pairs: set[tuple[str, str]] = set()
    adopted_baseline_pairs: set[tuple[str, str]] = set()
    baseline_by_backing: dict[frozenset[tuple[str, str]], list[tuple[tuple[str, str], Relation]]] | None = None
    for relation in rebuilt_relations:
        if (relation.src_id, relation.dst_id) not in baseline_by_pair:
            relation = _restore_baseline_orientation(relation, baseline_by_pair)
        pair = (relation.src_id, relation.dst_id)
        rebuilt_pairs.add(pair)
        previous = baseline_by_pair.get(pair)
        if previous is None:
            if baseline_by_backing is None:
                baseline_by_backing = {}
                if changed_members is not None:
                    for baseline_pair, baseline_relation in baseline_by_pair.items():
                        backing = frozenset(_backing_edge_pairs(baseline_relation, canonical_name))
                        if backing:
                            baseline_by_backing.setdefault(backing, []).append((baseline_pair, baseline_relation))
            # No baseline for this pair. The same untouched calls filed under new component
            # ids keep the baseline wording once; the baseline pair is not restored as well.
            matches = _untouched_baseline_matches(
                relation, baseline_by_backing, changed_members, unattributed_change, canonical_name
            )
            if matches:
                relation = _restore_baseline_wording(relation, matches[0][1])
                adopted_baseline_pairs.update(matched_pair for matched_pair, _baseline in matches)
                kept.append(relation)
                continue
            # A genuinely new connection into a changed area is kept; a fresh edge invented
            # between two untouched components is a re-attribution artifact and is dropped.
            if not touches_change(*pair):
                continue
            # The pair asserts no connection at all.
            if not relation.all_edges and not relation.key_edges and not relation.evidence.strip():
                continue
            kept.append(relation)
            continue
        if changed_members is not None and _commit_deleted_the_backing(relation, previous, changed_members):
            continue
        # The member gate only vouches for the names it saw. A repartition can reuse the
        # component pair for different calls, so the wording carries over only while the
        # rebuilt pair is still backed by the baseline's calls.
        pair_untouched = pair_untouched_by_change(relation, gated_members, previous) and _same_backing_calls(
            relation, previous, canonical_name
        )
        pair_has_edges = bool(relation.all_edges or relation.key_edges or previous.all_edges or previous.key_edges)
        pair_touched = bool(gated_members) and pair_has_edges and not pair_untouched
        if pair_untouched or (
            not pair_touched
            and (
                not touches_change(*pair)
                or _relation_edges_unmoved(relation, previous, canonical_name)
                or (not _backing_edge_pairs(relation) and not relation.evidence.strip())
            )
        ):
            relation = _restore_baseline_wording(relation, previous)
        kept.append(relation)
    for pair, relation in baseline_by_pair.items():
        if (
            pair in rebuilt_pairs
            or pair in adopted_baseline_pairs
            or pair[0] not in live_ids
            or pair[1] not in live_ids
        ):
            continue
        if touches_change(*pair) and not pair_untouched_by_change(relation, gated_members):
            continue
        restored = _restore_relation_backing(relation, has_call, has_symbol, owner_of)
        if restored is not None:
            kept.append(_with_live_names(restored, live_names))
    return drop_internal_self_relations(sorted(kept, key=lambda rel: (rel.src_id, rel.dst_id)))


def _untouched_baseline_matches(
    relation: Relation,
    baseline_by_backing: dict[frozenset[tuple[str, str]], list[tuple[tuple[str, str], Relation]]],
    changed_members: set[str] | None,
    unattributed_change: bool = False,
    canonical_name: Callable[[SourceCodeReference], str] = _QUALIFIED_NAME,
) -> list[tuple[tuple[str, str], Relation]]:
    """Baseline relations whose canonical call pairs equal this one's, when the commit left those names alone.

    Why: evidence on either side matches only when the commit changed nothing, because queue or config
    wording can depend on a changed helper or file that is not a backing endpoint.
    """
    backing = _backing_edge_pairs(relation)
    if not backing or changed_members is None:
        return []
    evidence_may_be_stale = bool(changed_members) or unattributed_change
    if evidence_may_be_stale and relation.evidence.strip():
        return []
    if any(source in changed_members or target in changed_members for source, target in backing):
        return []
    own_pair = (relation.src_id, relation.dst_id)
    return [
        (pair, previous)
        for pair, previous in baseline_by_backing.get(frozenset(_backing_edge_pairs(relation, canonical_name)), [])
        if pair != own_pair and not (evidence_may_be_stale and previous.evidence.strip())
    ]


def _same_backing_calls(
    rebuilt: Relation, previous: Relation, canonical_name: Callable[[SourceCodeReference], str] = _QUALIFIED_NAME
) -> bool:
    """True when the rebuilt pair is backed by the same calls as the baseline, both empty counting as equal."""
    return _backing_edge_pairs(rebuilt, canonical_name) == _backing_edge_pairs(previous, canonical_name)


def _with_live_names(relation: Relation, live_names: Mapping[str, str]) -> Relation:
    """Rebind a restored relation's endpoint names to its components' current names."""
    src_name = live_names.get(relation.src_id, relation.src_name)
    dst_name = live_names.get(relation.dst_id, relation.dst_name)
    if (src_name, dst_name) == (relation.src_name, relation.dst_name):
        return relation
    return relation.model_copy(update={"src_name": src_name, "dst_name": dst_name})


def _filed_elsewhere(edge: RelationEdge, relation: Relation, owner_of: Callable[[SourceCodeReference], str]) -> bool:
    """Whether the scope's owners no longer span the relation's pair, an unowned endpoint included.

    Why: pruning drops an edge with an unowned endpoint, so restoring on it would leave an edgeless relation.
    """
    return not edge_crosses_components(edge, owner_of, relation.src_id, relation.dst_id)


def _with_span_of(reference: SourceCodeReference, live: SourceCodeReference) -> SourceCodeReference:
    return reference.model_copy(
        update={
            "reference_file": live.reference_file,
            "reference_start_line": live.reference_start_line,
            "reference_end_line": live.reference_end_line,
        }
    )


def _same_file(node_file: str, reference_file: str) -> bool:
    """True when two spellings of a path (absolute or repo-relative) name the same file."""
    node_path, reference_path = normalize_repo_path(node_file), normalize_repo_path(reference_file)
    return (
        node_path == reference_path
        or node_path.endswith("/" + reference_path)
        or reference_path.endswith("/" + node_path)
    )

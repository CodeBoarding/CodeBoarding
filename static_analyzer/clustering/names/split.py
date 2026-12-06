"""Below the top level: each component takes the first split its own evidence supports.

In order: its sub-folders; families of file names; groups of files that call each other; one box
per file. Sub-folders are drawn whatever their size: they are the structure the repository's
authors chose, and the one a reader reshapes by moving code. Any other split is drawn only when
at least two of its children hold ``PART_FUNCTIONS`` functions; otherwise the component stays
closed, as does a component no split holds for.

Files moved in from a part that is not drawn (a tiny sibling folder, files that declare nothing)
are guests and never shape a split: it is drawn over the component's own files, then the guests
of each folder follow their links into a child. A box is
always a file or a group of whole files, because clusters, ownership and incremental updates all
work per file. Every split is written as rules that ``replay`` places files by, so a later run
moves no unchanged file.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

import networkx as nx
from networkx.algorithms.community import louvain_communities

from infra.clustering_ids import ScopeId
from static_analyzer.cfg import CallGraph
from static_analyzer.cfg.edge import EdgeKind
from static_analyzer.clustering.names.inventory import Unit, common_prefix
from static_analyzer.clustering.names.replay import replay
from static_analyzer.clustering.names.spec import (
    CALLS,
    FILES,
    FOLDERS,
    LEAF,
    NAMES,
    ComponentRule,
    Prefix,
    ScopeSpec,
    is_root,
)
from static_analyzer.clustering.names.tokens import ROLE_WORDS, stem, tokenize
from static_analyzer.config import CALLABLE_TYPES, CLASS_TYPES

PART_FUNCTIONS = 8
"""A split by names, calls or files is drawn only when at least two children hold this many
functions. Judges found such a split worth opening when it showed two substantial parts, whatever
the size of the box; the best cut was 7 to 9 in every fold. Folders are exempt: judges preferred
a folder split to the closed box 29 to 16, and 19 to 4 on boxes of 10 files or more."""
STEP_THROUGH = 0.8
"""A sub-folder holding this share of the functions and classes is opened in place. Classes count:
a sibling of records or interfaces is a part a reader looks for, though it holds few functions
(blind judges preferred counting them 20 to 8 on the 28 boxes it changes)."""
TINY = 2
"""A one-file folder with at most this many functions and this many classes, or a file of a fan
with at most this many functions, follows its links. A file of four records is no scrap (blind
judges preferred drawing it 15 to 1 on the 17 boxes it changes)."""
LIFT_MIN = 0.2
"""How much better than a random split of the same sizes the calls must stay inside the groups."""
CALLS_MARGIN = 0.15
"""How much more than the best name split call groups must keep inside, since names read easier.
Not when the name split's heaviest family is on a word of the folder it splits: on the 46 boxes
that changes in 45 repositories, blind judges preferred the call groups 29 to 17."""
MIN_EDGES = 5
"""Fewer edges than this inside a component say nothing about it either way."""
NAME_COVER = 0.6
CALLS_COVER = 0.75
"""Share of the functions the name families or call groups must hold: what they leave over is a
grab bag."""
CATCH_ALLS = ("Other files", "small files")
"""Labels of a names, calls or files split's part for what nothing explains."""


@dataclass
class Child:
    """A child of a split and what its rule will claim."""

    label: str
    members: list[Unit]
    prefixes: tuple[Prefix, ...] = ()
    """Folders, or file keys in a keyed rung, the child owns."""
    guests: tuple[Prefix, ...] = ()
    """Folders or file keys moved in from a part that is not drawn: owned, but never shaping a split below."""
    fallbacks: tuple[Prefix, ...] = ()
    """Folders whose otherwise unclaimed files come here: the loose files' own folder."""
    catch_all: bool = False
    """The part for what nothing explains: the loose files, "Other files", "small files"."""


Symbol = tuple[str, str]
"""``(language, qualified name)``: a name is unique within one language's graph only."""


@dataclass(frozen=True)
class Facts:
    """What the splits weigh, read once from the whole repository's graphs."""

    functions: Mapping[str, int]
    """File -> functions and methods it declares. Types count for nothing: a file of interfaces,
    records or DTOs weighs 0 in the size check, which folders skip."""
    file_of: Mapping[Symbol, str]
    callees: Mapping[Symbol, tuple[Symbol, ...]]
    """Symbol -> the symbols it calls, inherits from or references by type, once per edge, sorted."""
    links: Mapping[tuple[str, str], int]
    """The same edges between two files, keyed ``(calling file, called file)``, in sorted order:
    Louvain breaks ties by insertion order, which must follow the code, not how the graph was built."""
    classes: Mapping[str, int]
    """File -> classes, interfaces, records and enums it declares."""
    drawn: frozenset[str] = field(init=False)
    """Files that declare a function, method or class: what a component is drawn from. A part of
    files with none (``Program.cs`` top-level statements, a file of constants) draws nothing."""

    def __post_init__(self) -> None:
        object.__setattr__(self, "links", dict(sorted(self.links.items())))
        object.__setattr__(
            self, "drawn", frozenset(f for f, n in [*self.functions.items(), *self.classes.items()] if n)
        )

    @classmethod
    def of(cls, graphs: Mapping[str, CallGraph], links: Mapping[tuple[str, str], int]) -> Facts:
        functions: Counter[str] = Counter()
        classes: Counter[str] = Counter()
        file_of: dict[Symbol, str] = {}
        callees: dict[Symbol, list[Symbol]] = defaultdict(list)
        for language, graph in graphs.items():
            for name, node in graph.nodes.items():
                if not node.file_path:
                    continue
                file_of[(language, name)] = node.file_path
                if node.type in CALLABLE_TYPES:
                    functions[node.file_path] += 1
                elif node.type in CLASS_TYPES:
                    classes[node.file_path] += 1
            for edge in graph.edges:
                callees[(language, edge.get_source())].append((language, edge.get_destination()))
            for ref in graph.reference_edges:
                if ref.kind in (EdgeKind.INHERITS, EdgeKind.TYPEREF):
                    callees[(language, ref.src)].append((language, ref.dst))
        kept = {a: tuple(sorted(b for b in bs if b in file_of and b != a)) for a, bs in callees.items() if a in file_of}
        return cls(functions, file_of, kept, links, classes)

    def stands(self, units: Sequence[Unit]) -> bool:
        """Whether a part is drawn as its own box: it declares something, and is no one file of at
        most ``TINY`` functions and ``TINY`` classes."""
        one = units[0].unit_id if len(units) == 1 else ""
        small = bool(one) and self.functions.get(one, 0) <= TINY and self.classes.get(one, 0) <= TINY
        return not small and any(unit.unit_id in self.drawn for unit in units)


def follow(
    units: Iterable[Unit], candidates: Sequence[Iterable[Unit]], links: Mapping[tuple[str, str], int]
) -> int | None:
    """The candidate the units share the most links with, the first on a tie; ``None`` without any link."""
    mine = {unit.unit_id for unit in units}
    best, best_weight = None, 0
    for index, members in enumerate(candidates):
        weight = 0
        for other in members:
            for file in mine:
                weight += links.get((file, other.unit_id), 0) + links.get((other.unit_id, file), 0)
        if weight > best_weight:
            best, best_weight = index, weight
    return best


def split_scope(
    scope_id: ScopeId,
    units: Iterable[Unit],
    facts: Facts,
    guests: tuple[Prefix, ...] = (),
) -> ScopeSpec:
    """The rules of one component below the top level. ``guests`` are its own rule's: the folders or
    file keys moved in from parts that are not drawn, whose files follow their links and never
    shape a split."""
    scope = _Scope(units, facts, guests)
    picked = scope.choose()
    if picked is None:
        reason = "no split has evidence"
        if len(scope.units) == 1:
            reason = f"one file of its own and {len(scope.guests)} moved in" if scope.guests else "one file"
        return ScopeSpec(scope_id, rung=LEAF, leaf_reason=reason)
    rung, groups = picked
    sizes = sorted((scope.weight(child.members) for child in groups), reverse=True)
    if rung != FOLDERS and sizes[1] < PART_FUNCTIONS:
        reason = f"one part: the {rung} split's second-largest child holds {sizes[1]} functions"
        return ScopeSpec(scope_id, rung=LEAF, leaf_reason=reason)
    spec = ScopeSpec(scope_id, rung=rung)
    for child in scope.with_guests(rung, groups):
        spec.rules.append(
            ComponentRule(
                spec.next_id(),
                child.label,
                prefixes=child.prefixes,
                guests=child.guests,
                fallback_prefixes=child.fallbacks,
                origin=rung,
            )
        )
    return spec


def fold_undrawn(scope: ScopeSpec, units: Iterable[Unit], facts: Facts) -> ScopeSpec:
    """The scope with each part not drawn as its own box folded into the drawn part its files link
    to most, else the part for what nothing explains (the loose files of their folder, "Other files"
    or "small files"), else the first, which a sub-folder that declares something would mislabel:
    it stays a box. A folded part's folders (or, for files that sit in a folder holding other parts,
    their keys) become its host's guests, so the stored rules alone place every file and none shapes
    the split below. A split left with one part is a leaf."""
    if scope.is_leaf:
        return scope
    partition = replay(units, scope)
    members = {rule.component_id: partition.members.get(rule.component_id, []) for rule in scope.rules}
    declares = {r.component_id: any(u.unit_id in facts.drawn for u in members[r.component_id]) for r in scope.rules}
    # The part for what nothing explains takes the parts that link nowhere, so it stays if it declares anything.
    spare = [
        r for r in scope.rules if declares[r.component_id] and (r.name in CATCH_ALLS or not (r.prefixes or r.terms))
    ]
    drawn = [r for r in scope.rules if r in spare or facts.stands(members[r.component_id])]
    hosts = {rule.component_id: rule for rule in drawn}
    named = next((rule.component_id for rule in spare if rule.name in CATCH_ALLS), None)
    folded = []
    for rule in (rule for rule in scope.rules if rule not in drawn and members[rule.component_id] and drawn):
        files = members[rule.component_id]
        found = follow(files, [members[host.component_id] for host in drawn], facts.links)
        fallen = replay(files, replace(scope, rules=spare)).assignment.get(files[0].unit_id) or named
        target = drawn[found].component_id if found is not None else fallen
        if target is None and rule.origin == FOLDERS and declares[rule.component_id]:
            continue
        folded.append(rule)
        host = hosts[target or drawn[0].component_id]
        members[host.component_id] = members[host.component_id] + files
        claims = (*rule.prefixes, *rule.guests)
        loose = [unit.key for unit in files if not any(unit.key[: len(claim)] == claim for claim in claims)]
        hosts[host.component_id] = replace(
            host,
            guests=tuple(dict.fromkeys((*host.guests, *claims, *loose))),
            fallback_prefixes=tuple(dict.fromkeys((*host.fallback_prefixes, *rule.fallback_prefixes))),
            terms=tuple(dict.fromkeys((*host.terms, *rule.terms))),
        )
    if not folded:
        return scope
    kept = [hosts.get(rule.component_id, rule) for rule in scope.rules if rule not in folded]
    if not is_root(scope.scope_id) and sum(1 for rule in kept if members[rule.component_id]) < 2:
        return ScopeSpec(scope.scope_id, rung=LEAF, leaf_reason="one part draws something")
    return replace(scope, rules=kept)


class _Scope:
    def __init__(self, units: Iterable[Unit], facts: Facts, guests: tuple[Prefix, ...]):
        ordered = sorted(units, key=lambda unit: unit.unit_id)
        self.entries = guests
        moved = [unit for unit in ordered if self.entry_of(unit) is not None]
        own = [unit for unit in ordered if unit not in moved]
        # A component made only of guests has no files of its own to keep them out of.
        self.units, self.guests = (own, moved) if own else (moved, [])
        self.facts = facts
        self.symbols = {(unit.language, name) for unit in self.units for name in unit.names}
        self.inside = [(a, b) for a in sorted(self.symbols) for b in facts.callees.get(a, ()) if b in self.symbols]

    def weight(self, units: Iterable[Unit]) -> int:
        return sum(self.facts.functions.get(unit.unit_id, 0) for unit in units)

    def declared(self, units: Iterable[Unit]) -> int:
        """Functions and classes: what a folder holds for a reader, types included."""
        return self.weight(units) + sum(self.facts.classes.get(unit.unit_id, 0) for unit in units)

    def lift(self, assign: Mapping[Symbol, int]) -> float | None:
        """1 - observed share of edges crossing children / the share a random split of the same sizes would cross."""
        inside = [(a, b) for a, b in self.inside if a in assign and b in assign]
        if len(inside) < MIN_EDGES:
            return None
        sizes = Counter(assign[name] for name in self.symbols if name in assign)
        total = sum(sizes.values())
        expected = 1 - sum((n / total) ** 2 for n in sizes.values())
        if expected <= 0:
            return None
        cross = sum(1 for a, b in inside if assign[a] != assign[b]) / len(inside)
        return round(1 - cross / expected, 3)

    def by_file(self, groups: list[Child]) -> dict[Symbol, int]:
        index = {unit.unit_id: i for i, child in enumerate(groups) for unit in child.members}
        return {symbol: index[file] for symbol in self.symbols if (file := self.facts.file_of.get(symbol)) in index}

    def choose(self) -> tuple[str, list[Child]] | None:
        """The first split the evidence supports, in a fixed order with fixed thresholds."""
        if len(self.units) < 2:
            return None
        folders = self.folders()
        if folders:
            return FOLDERS, folders
        candidates = []
        for which in ("feature", "role"):
            found = self.names(which)
            if found is not None and found[1] >= NAME_COVER:
                candidates.append((found[0], self.lift(self.by_file(found[0])), found[1], which, found[2]))
        scored = [c for c in candidates if c[1] is not None and c[1] >= LIFT_MIN]
        if scored:
            best = max(scored, key=lambda c: (c[1], c[3] == "feature"))
        else:
            # A fan: no calls to judge by, or calls no better than random. Families holding most
            # of the functions are the evidence, as long as the calls do not contradict them.
            fans = [c for c in candidates if c[1] is None or c[1] >= 0]
            best = max(fans, key=lambda c: (c[2], c[3] == "feature")) if fans else None
        calls = self.calls()
        if calls:
            lift = self.lift(self.by_file(calls))
            # Both bars hold: calls beat random by LIFT_MIN, and beat the best name split by the margin.
            # A name split whose heaviest family only restates the folder (activity files in
            # Activities/) names nothing the reader does not already see, so it earns no margin.
            bar = LIFT_MIN if not best or best[1] is None or best[4] else max(LIFT_MIN, best[1] + CALLS_MARGIN)
            if lift is not None and lift >= bar:
                return CALLS, calls
        if best:
            return NAMES, best[0]
        fan = self.fan()
        return (FILES, fan) if fan else None

    def entry_of(self, unit: Unit) -> Prefix | None:
        """The guest folder or key that claims ``unit``, the longest one."""
        return max((entry for entry in self.entries if unit.key[: len(entry)] == entry), key=len, default=None)

    def with_guests(self, rung: str, groups: list[Child]) -> list[Child]:
        """The guests of each guest entry join the child they share the most links with, which
        records the entry, so the entry's later files follow them. Guests with no link join the
        part for what nothing explains, as a file of the scope's own with no link would: the loose
        files, "Other files" or "small files", made for them if the split has none."""
        by_entry: dict[Prefix, list[Unit]] = defaultdict(list)
        for unit in self.guests:
            entry = self.entry_of(unit)
            by_entry[entry if entry is not None else unit.key].append(unit)
        for entry, units in sorted(by_entry.items()):
            index = follow(units, [child.members for child in groups], self.facts.links)
            if index is None:
                index = next((i for i, child in enumerate(groups) if child.catch_all), None)
            if index is None and rung in (FILES, NAMES):
                groups.append(Child("small files" if rung == FILES else "Other files", [], catch_all=True))
                index = len(groups) - 1
            child = groups[index or 0]
            child.members = child.members + units
            child.guests = tuple(dict.fromkeys((*child.guests, entry)))
        return groups

    def folders(self) -> list[Child] | None:
        """The sub-folders below the folder the files share, a dominant one opened in place."""
        files = self.units
        total = self.declared(files)
        base = common_prefix(files)
        depth = len(base)
        groups: dict[str, list[Unit]] = defaultdict(list)
        for unit in files:
            groups[unit.position[depth] if len(unit.position) > depth else ""].append(unit)
        changed = True
        while changed:
            changed = False
            for key, members in sorted(groups.items()):
                if not key or key.endswith("/") or not total or self.declared(members) < STEP_THROUGH * total:
                    continue
                level = len(key.split("/")) + depth
                prefix = key
                while True:
                    sub: dict[str, list[Unit]] = defaultdict(list)
                    for unit in members:
                        sub[prefix + "/" + unit.position[level] if len(unit.position) > level else prefix + "/"].append(
                            unit
                        )
                    if len(sub) == 1 and not next(iter(sub)).endswith("/"):
                        prefix, level = next(iter(sub)), level + 1
                        continue
                    break
                if len(sub) >= 2:
                    del groups[key]
                    groups.update(sub)
                    changed = True
                break
        if len(groups) < 2:
            return None
        prefixes = {key: [base + tuple(key.rstrip("/").split("/"))] if key.rstrip("/") else [base] for key in groups}
        if sum(1 for members in groups.values() if self.facts.stands(members)) < 2:
            # Scraps beside one folder, or files with nothing to draw (a Program.cs, a types.ts), are
            # no split of it: the files may still split another way. ``fold_undrawn`` folds them.
            return None
        # The loose files' folder holds every sibling folder: it is only their fallback, so it claims
        # the files directly in it and none a later sub-folder brings.
        children = [
            (
                Child(f"files in {k or 'this folder'}", members, fallbacks=tuple(prefixes[k]), catch_all=True)
                if not k or k.endswith("/")
                else Child(f"{k}/", members, prefixes=tuple(prefixes[k]))
            )
            for k, members in groups.items()
        ]
        return sorted(children, key=lambda child: (-self.weight(child.members), child.label))

    def names(self, which: str) -> tuple[list[Child], float, bool] | None:
        """Families sharing a file name's first non-role word (``feature``) or last word (``role``):
        the children, the share of the functions they hold, and whether the heaviest child is a
        family on a word of the folder the files share."""
        words = {unit.unit_id: [stem(w) for w in tokenize(Path(unit.key[-1]).stem)] for unit in self.units}
        raw: Counter[tuple[str, str]] = Counter()
        for unit in self.units:
            for token in tokenize(Path(unit.key[-1]).stem):
                raw[(stem(token), token.lower())] += 1
        shown: dict[str, str] = {}
        for (word, token), _ in sorted(raw.items(), key=lambda item: (-item[1], item[0])):
            shown.setdefault(word, token)
        freq = Counter(w for ws in words.values() for w in set(ws))
        shared = {w for w, n in freq.items() if n == len(self.units)}  # a word every file carries divides none
        groups: dict[str | None, list[Unit]] = defaultdict(list)
        for unit in self.units:
            ws = [w for w in words[unit.unit_id] if w not in shared and freq[w] >= 2 and len(shown.get(w, w)) >= 3]
            if which == "feature":
                ws = [w for w in ws if w not in ROLE_WORDS] or ws
                key = ws[0] if ws else None
            else:
                key = ws[-1] if ws else None
            groups[key].append(unit)
        named = [
            (f"{shown.get(k, k)} files", members)
            for k, members in groups.items()
            if k is not None and len(members) >= 2
        ]
        rest = [unit for k, members in groups.items() if k is None or len(members) < 2 for unit in members]
        if len(named) < 2 or sum(len(members) for _, members in named) < 3 * len(named):
            return None  # families of two are pairs, not groups worth a box
        total = self.weight(self.units)
        covered = sum(self.weight(members) for _, members in named) / total if total else 0.0
        if rest:
            named.append(("Other files", rest))
        word_of = {f"{shown.get(k, k)} files": k for k in groups if k is not None}
        children = self._keyed(named)
        base = common_prefix(self.units)
        folder = {stem(w) for w in tokenize(base[-1])} if base else set()
        return children, covered, word_of.get(children[0].label) in folder

    def calls(self) -> list[Child] | None:
        """Communities of the files' links (Louvain, seed 0) that hold most of the functions."""
        files = {unit.unit_id: unit for unit in self.units}
        graph = nx.Graph()
        graph.add_nodes_from(sorted(files))
        for (a, b), w in self.facts.links.items():
            if a in files and b in files:
                if graph.has_edge(a, b):
                    graph[a][b]["weight"] += w
                else:
                    graph.add_edge(a, b, weight=w)
        if graph.number_of_edges() < MIN_EDGES:
            return None
        named: list[tuple[str, list[Unit]]] = []
        lone: list[str] = []
        for community in sorted(louvain_communities(graph, weight="weight", seed=0), key=sorted):
            if len(community) < 2:
                lone.extend(community)
                continue
            hub = max(sorted(community), key=lambda f: graph.degree(f, weight="weight"))
            named.append((f"around {Path(files[hub].key[-1]).stem}", [files[f] for f in sorted(community)]))
        if len(named) < 2 or sum(self.weight(members) for _, members in named) < CALLS_COVER * self.weight(self.units):
            return None  # call groups must explain most of the code, not leave a grab bag beside them
        named.extend((files[file].key[-1], [files[file]]) for file in sorted(lone))
        return self._keyed(named)

    def fan(self) -> list[Child] | None:
        """One box per file; a file with almost nothing in it joins the file it is linked to most."""
        big = [unit for unit in self.units if self.facts.functions.get(unit.unit_id, 0) > TINY]
        if len(big) < 2:
            return None
        groups = [[unit] for unit in big]
        small = []
        for unit in self.units:
            if unit in big:
                continue
            index = follow([unit], groups, self.facts.links)
            if index is None:
                small.append(unit)
            else:
                groups[index].append(unit)
        named = [(members[0].key[-1], members) for members in groups]
        if small:
            named.append(("small files", small))
        return self._keyed(named, small_last=bool(small))

    def _keyed(self, named: list[tuple[str, list[Unit]]], small_last: bool = False) -> list[Child]:
        """Heaviest first (a fan's small files last); each child claims its units by their keys."""
        tail = named[-1:] if small_last else []
        ordered = sorted(named[: len(named) - len(tail)], key=lambda g: (-self.weight(g[1]), g[0])) + tail
        return [
            Child(
                label,
                members,
                prefixes=tuple(dict.fromkeys(u.key for u in members)),
                catch_all=label in CATCH_ALLS,
            )
            for label, members in ordered
        ]

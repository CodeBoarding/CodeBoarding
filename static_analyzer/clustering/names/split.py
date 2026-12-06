"""Below the top level: each component takes the first split its own evidence supports.

In order: its sub-folders; families of file names; groups of files that call each other; one box
per file. Sub-folders are drawn whatever their size: they are the structure the repository's
authors chose, and the one a reader reshapes by moving code. Any other split is drawn only when
at least two of its children hold ``PART_FUNCTIONS`` functions; otherwise the component stays
closed, as does a component no split holds for.

Files a folder split moved in from tiny sibling folders (guests) never shape a split: it is drawn
over the component's own files, then each guest folder follows its links into a child. A box is
always a file or a group of whole files, because clusters, ownership and incremental updates all
work per file. Every split is written as rules that ``replay`` places files by, so a later run
moves no unchanged file.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import networkx as nx
from networkx.algorithms.community import louvain_communities

from infra.clustering_ids import ScopeId
from static_analyzer.cfg import CallGraph
from static_analyzer.cfg.edge import EdgeKind
from static_analyzer.clustering.names.inventory import Unit, common_prefix
from static_analyzer.clustering.names.spec import (
    CALLS,
    FILES,
    FOLDERS,
    LEAF,
    NAMES,
    ComponentRule,
    Prefix,
    ScopeSpec,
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

Group = tuple[str, list[Unit], tuple[Prefix, ...]]
"""A child: its label, its units and the prefixes (folders, or file keys in a keyed rung) that claim them."""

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


def split_scope(scope_id: ScopeId, units: Iterable[Unit], facts: Facts, guests: tuple[Prefix, ...] = ()) -> ScopeSpec:
    """The rules of one component below the top level. ``guests`` are the folders of the files a
    folder split above moved in from tiny siblings: they follow their links, never shape a split."""
    scope = _Scope(units, facts, guests)
    picked = scope.choose()
    if picked is None:
        reason = "one file" if len(scope.units) == 1 else "no split has evidence"
        return ScopeSpec(scope_id, rung=LEAF, leaf_reason=reason)
    rung, groups = picked
    sizes = sorted((scope.weight(members) for _, members, _ in groups), reverse=True)
    if rung != FOLDERS and sizes[1] < PART_FUNCTIONS:
        reason = f"one part: the {rung} split's second-largest child holds {sizes[1]} functions"
        return ScopeSpec(scope_id, rung=LEAF, leaf_reason=reason)
    groups = scope.with_guests(rung, groups)
    spec = ScopeSpec(scope_id, rung=rung)
    for label, _, prefixes in groups:
        spec.rules.append(ComponentRule(spec.next_id(), label, prefixes=prefixes, origin=rung))
    return spec


class _Scope:
    def __init__(self, units: Iterable[Unit], facts: Facts, guests: tuple[Prefix, ...]):
        ordered = sorted(units, key=lambda unit: unit.unit_id)
        moved = [unit for unit in ordered if any(unit.position[: len(p)] == p for p in guests)]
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

    def by_file(self, groups: list[Group]) -> dict[Symbol, int]:
        index = {unit.unit_id: i for i, (_, members, _) in enumerate(groups) for unit in members}
        return {symbol: index[file] for symbol in self.symbols if (file := self.facts.file_of.get(symbol)) in index}

    def choose(self) -> tuple[str, list[Group]] | None:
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

    def with_guests(self, rung: str, groups: list[Group]) -> list[Group]:
        """Each guest folder joins the child it shares the most links with, else the first (heaviest)."""
        if not self.guests:
            return groups
        out = [(label, list(members), list(prefixes)) for label, members, prefixes in groups]
        by_folder: dict[Prefix, list[Unit]] = defaultdict(list)
        for unit in self.guests:
            by_folder[unit.position].append(unit)
        for folder, units in sorted(by_folder.items()):
            index = follow(units, [members for _, members, _ in out], self.facts.links) or 0
            _, members, prefixes = out[index]
            members.extend(units)
            prefixes.extend([folder] if rung == FOLDERS else [unit.key for unit in units])
        return [(label, members, tuple(dict.fromkeys(prefixes))) for label, members, prefixes in out]

    def folders(self) -> list[Group] | None:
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
        keys = sorted(groups)
        tiny = [
            k
            for k in keys
            if k
            and not k.endswith("/")
            and len(groups[k]) == 1
            and self.weight(groups[k]) <= TINY
            and self.facts.classes.get(groups[k][0].unit_id, 0) <= TINY
        ]
        hosts = [k for k in keys if k not in tiny]
        if sum(1 for k in hosts if any(unit.unit_id in self.facts.drawn for unit in groups[k])) < 2:
            # Scraps beside one folder, or files with nothing to draw (a Program.cs, a types.ts), are
            # no split of it: the files may still split another way.
            return None
        loose = next((k for k in hosts if not k or k.endswith("/")), None)
        for k in tiny:
            index = follow(groups[k], [groups[h] for h in hosts], self.facts.links)
            target = hosts[index] if index is not None else loose
            if target is not None:
                groups[target].extend(groups.pop(k))
                prefixes[target].extend(prefixes.pop(k))
        named: list[Group] = []
        for key, members in groups.items():
            label = f"{key}/" if key and not key.endswith("/") else f"files in {key or 'this folder'}"
            named.append((label, sorted(members, key=lambda unit: unit.unit_id), tuple(prefixes[key])))
        return sorted(named, key=lambda g: (-self.weight(g[1]), g[0]))

    def names(self, which: str) -> tuple[list[Group], float, bool] | None:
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
        return children, covered, word_of.get(children[0][0]) in folder

    def calls(self) -> list[Group] | None:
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

    def fan(self) -> list[Group] | None:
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

    def _keyed(self, named: list[tuple[str, list[Unit]]], small_last: bool = False) -> list[Group]:
        """Heaviest first (a fan's small files last); each child claims its units by their keys."""
        tail = named[-1:] if small_last else []
        ordered = sorted(named[: len(named) - len(tail)], key=lambda g: (-self.weight(g[1]), g[0])) + tail
        return [(label, members, tuple(dict.fromkeys(u.key for u in members))) for label, members in ordered]

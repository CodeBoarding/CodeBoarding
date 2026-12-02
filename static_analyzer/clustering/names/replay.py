"""One pure function from units and a scope's rules to a partition.

A unit's box depends on its own names and the rules alone, never on a statistic over the
collection, so a file added beside it cannot move it. Order of trial: the longest prefix
matching the unit's position (its key, in a keyed scope), a rule's guest folders included, then
the longest matching fallback prefix; what is left is unplaced and reported.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from static_analyzer.clustering.names.inventory import Unit
from static_analyzer.clustering.names.spec import KEYED_RUNGS, Prefix, ScopeSpec

PREFIX = "prefix"
FALLBACK = "fallback"
UNPLACED = "unplaced"
"""How a unit that no rule claims is reported; the drafting gives every scope a loose-files rule so none is."""


@dataclass
class Partition:
    scope_id: str
    assignment: dict[str, str] = field(default_factory=dict)
    """unit_id -> component_id, for every unit some rule claimed."""
    members: dict[str, list[Unit]] = field(default_factory=dict)
    """component_id -> its units, in the scope's rule order; the unplaced bucket included."""
    placed_by: dict[str, str] = field(default_factory=dict)
    """unit_id -> how it was placed: ``prefix``, ``fallback`` or ``unplaced``."""
    unplaced: list[Unit] = field(default_factory=list)
    """Units no rule claimed, whether or not the scope has a bucket to draw them in."""
    new_scopes: dict[Prefix, list[Unit]] = field(default_factory=dict)
    """Units no named prefix claimed, whether a fallback or nothing placed them, by the prefix at
    which their position leaves every prefix a rule owns. A group of two or more whose units are
    all new to the analysis is a new scope; a group under a prefix some rule already falls back
    to is that rule's residue."""

    def size(self, component_id: str) -> int:
        return len(self.members.get(component_id, ()))


def replay(units: Iterable[Unit], scope: ScopeSpec) -> Partition:
    partition = Partition(scope.scope_id, members={rule.component_id: [] for rule in scope.rules})
    components = scope.components
    primary = [(prefix, rule.component_id) for rule in components for prefix in rule.prefixes + rule.guests]
    fallback = [(prefix, rule.component_id) for rule in components for prefix in rule.fallback_prefixes]
    # An empty prefix (a root drawn as one box) claims every position; it must not hide the
    # directories added after it, so only a named prefix settles a unit.
    named = [(prefix, component_id) for prefix, component_id in primary if prefix]
    known = {prefix for prefix, _ in named}
    keyed = scope.rung in KEYED_RUNGS
    for unit in units:
        where = unit.key if keyed else unit.position
        component_id, how = _place(unit, where, primary, fallback)
        if how != PREFIX or _longest_match(where, named) is None:
            partition.new_scopes.setdefault(divergence(unit.position, known), []).append(unit)
        if component_id is None:
            partition.unplaced.append(unit)
            partition.placed_by[unit.unit_id] = UNPLACED
            continue
        partition.assignment[unit.unit_id] = component_id
        partition.members[component_id].append(unit)
        partition.placed_by[unit.unit_id] = how
    return partition


def _place(
    unit: Unit,
    where: Prefix,
    primary: list[tuple[Prefix, str]],
    fallback: list[tuple[Prefix, str]],
) -> tuple[str | None, str]:
    owner = _longest_match(where, primary)
    if owner is not None:
        return owner, PREFIX
    owner = _longest_match(unit.position, fallback)
    if owner is not None:
        return owner, FALLBACK
    return None, UNPLACED


def _longest_match(position: Prefix, prefixes: list[tuple[Prefix, str]]) -> str | None:
    best: str | None = None
    best_length = -1
    for prefix, component_id in prefixes:
        if len(prefix) > best_length and position[: len(prefix)] == prefix:
            best, best_length = component_id, len(prefix)
    return best


def divergence(position: Prefix, known: set[Prefix]) -> Prefix:
    """The first prefix of *position* that no known prefix passes through."""
    ancestors = {prefix[:length] for prefix in known for length in range(len(prefix) + 1)}
    for length in range(1, len(position) + 1):
        if position[:length] not in ancestors:
            return position[:length]
    return position

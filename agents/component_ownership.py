"""Derived component ownership data used to resolve relation endpoints."""

from __future__ import annotations

from dataclasses import dataclass

from agents.agent_responses import AnalysisInsights, SourceCodeReference


@dataclass(frozen=True)
class ComponentOwnershipIndex:
    """Resolve source references to their unique owning component."""

    candidates_by_leaf: dict[str, list[tuple[str, str]]]

    @classmethod
    def from_analysis(cls, analysis: AnalysisInsights) -> ComponentOwnershipIndex:
        candidates_by_leaf: dict[str, list[tuple[str, str]]] = {}
        for component in analysis.components:
            for file_methods in component.file_methods:
                for method in file_methods.methods:
                    candidates_by_leaf.setdefault(method.qualified_name.rsplit(".", 1)[-1], []).append(
                        (method.qualified_name, component.component_id)
                    )
        return cls(candidates_by_leaf)

    @classmethod
    def from_node_owners(cls, node_owners: dict[str, str]) -> ComponentOwnershipIndex:
        candidates_by_leaf: dict[str, list[tuple[str, str]]] = {}
        for qualified_name, component_id in node_owners.items():
            candidates_by_leaf.setdefault(qualified_name.rsplit(".", 1)[-1], []).append((qualified_name, component_id))
        return cls(candidates_by_leaf)

    def owner_of(self, reference: SourceCodeReference) -> str:
        """Return the unique owner of a canonical or suffix-qualified reference."""
        owners = {component_id for _candidate, component_id in self._matches(reference)}
        return owners.pop() if len(owners) == 1 else ""

    def indexed_name(self, reference: SourceCodeReference) -> str:
        """Return the one indexed spelling a reference denotes, else its own name.

        Why: analysis.json cites the spelling a component indexes, not a CFG alias of it.
        """
        names = {candidate for candidate, _component_id in self._matches(reference)}
        if reference.qualified_name in names or len(names) != 1:
            return reference.qualified_name
        return names.pop()

    def _matches(self, reference: SourceCodeReference) -> list[tuple[str, str]]:
        qualified_name = reference.qualified_name.replace(":", ".")
        return [
            (candidate, component_id)
            for candidate, component_id in self.candidates_by_leaf.get(qualified_name.rsplit(".", 1)[-1], ())
            if qualified_name == candidate.replace(":", ".")
            or qualified_name.endswith(f".{candidate.replace(':', '.')}")
            or candidate.replace(":", ".").endswith(f".{qualified_name}")
        ]

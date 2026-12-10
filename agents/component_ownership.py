"""Derived component ownership data used to resolve relation endpoints."""

from __future__ import annotations

from dataclasses import dataclass

from agents.agent_responses import AnalysisInsights, RelationEdge, SourceCodeReference


@dataclass(frozen=True)
class ComponentOwnershipIndex:
    """Resolve source references to the member they name and its owning component."""

    # Each member as (reference, owning component id), keyed by the last segment of its name.
    candidates_by_leaf: dict[str, list[tuple[SourceCodeReference, str]]]

    @classmethod
    def from_analysis(cls, analysis: AnalysisInsights) -> ComponentOwnershipIndex:
        candidates_by_leaf: dict[str, list[tuple[SourceCodeReference, str]]] = {}
        for component in analysis.components:
            for file_methods in component.file_methods:
                for method in file_methods.methods:
                    member = SourceCodeReference(
                        qualified_name=method.qualified_name,
                        reference_file=file_methods.file_path,
                        reference_start_line=method.start_line,
                        reference_end_line=method.end_line,
                    )
                    candidates_by_leaf.setdefault(_leaf(method.qualified_name), []).append(
                        (member, component.component_id)
                    )
        return cls(candidates_by_leaf)

    @classmethod
    def from_node_owners(cls, node_owners: dict[str, str]) -> ComponentOwnershipIndex:
        candidates_by_leaf: dict[str, list[tuple[SourceCodeReference, str]]] = {}
        for qualified_name, component_id in node_owners.items():
            candidates_by_leaf.setdefault(_leaf(qualified_name), []).append(
                (SourceCodeReference(qualified_name=qualified_name), component_id)
            )
        return cls(candidates_by_leaf)

    def owner_of(self, reference: SourceCodeReference) -> str:
        """Return the unique owner of a canonical or suffix-qualified reference."""
        owners = {component_id for _, component_id in self._matches(reference)}
        return owners.pop() if len(owners) == 1 else ""

    def canonical_edge(self, edge: RelationEdge) -> RelationEdge | None:
        """The edge with each end spelled as the one member it names, or None when an end names no single member.

        Why: analysis.json cites a member by its exact file and qualified name, while ownership also
        accepts a suffix or the ``Class:method`` spelling the response schema offers the model. An
        edge kept under such a spelling has an owner but nothing to cite, and fails the save.
        Only an index built ``from_analysis`` knows each member's file, so only that one spells ends.
        """
        source, target = self._member(edge.source), self._member(edge.target)
        if source is None or target is None:
            return None
        return edge.model_copy(update={"source": source, "target": target})

    def _member(self, reference: SourceCodeReference) -> SourceCodeReference | None:
        members = {(member.qualified_name, member.reference_file): member for member, _ in self._matches(reference)}
        if len(members) != 1:
            return None
        [member] = members.values()
        return member.model_copy()

    def _matches(self, reference: SourceCodeReference) -> list[tuple[SourceCodeReference, str]]:
        """Members the reference names: the exact one if any, otherwise those it is a suffix of or ends with."""
        qualified_name = _dotted(reference.qualified_name)
        candidates = self.candidates_by_leaf.get(_leaf(qualified_name), [])
        exact = [candidate for candidate in candidates if _dotted(candidate[0].qualified_name) == qualified_name]
        return exact or [
            candidate
            for candidate in candidates
            if qualified_name.endswith(f".{_dotted(candidate[0].qualified_name)}")
            or _dotted(candidate[0].qualified_name).endswith(f".{qualified_name}")
        ]


def _dotted(qualified_name: str) -> str:
    return qualified_name.replace(":", ".")


def _leaf(qualified_name: str) -> str:
    return _dotted(qualified_name).rsplit(".", 1)[-1]

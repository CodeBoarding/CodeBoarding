"""Call-graph edges, built from definitions.

Tree-sitter finds every call site in a file and the language server answers
``textDocument/definition`` at each; the implementation step then finishes the
polymorphic calls a base declaration stands in for.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path

from static_analyzer.engine.edge_build_context import EdgeBuildContext
from static_analyzer.engine.progress import ProgressLogger
from static_analyzer.config import NodeType
from static_analyzer.engine.lsp_constants import (
    CALLABLE_KINDS,
    CLASS_LIKE_KINDS,
    DISPATCHED_KINDS,
    REQUEST_BATCH_SIZE,
    RUNTIME_REFERENCE_KINDS,
)
from static_analyzer.engine.models import CallSite, ExternalCallSite, SymbolInfo
from static_analyzer.engine.protocols import EdgeBuildAdapter
from static_analyzer.engine.source_inspector import SourceInspector, dispatch_type_name
from static_analyzer.engine.symbol_table import SymbolTable
from static_analyzer.engine.utils import definition_location
from static_analyzer.graph_definitions import (
    CALL,
    IMPLEMENTATION,
    ITERATED,
    MEMBER_READ,
    MEMBER_WRITE,
    METHOD_GROUP,
    OVERRIDE,
    RECEIVER,
    RUNTIME_REFERENCE,
    potential_calls,
    resolve_declaration,
)
from static_analyzer.internal_references import is_self_or_container_edge, parent_qualified_name, simple_name

logger = logging.getLogger(__name__)

EdgeMap = dict[tuple[str, str], list[CallSite]]


@dataclass(frozen=True)
class ImplementationQuery:
    caller_qname: str
    target_qname: str
    target_file: Path
    target_line: int
    target_char: int
    call_site: CallSite
    # For a call on the running object, the class it runs in; empty for any other receiver.
    receiver_qname: str = ""


@dataclass(frozen=True)
class DefinitionResolution:
    edge_set: EdgeMap
    impl_queries_pending: list[ImplementationQuery]
    total_sites: int
    total_resolved: int


# Modifiers that mean a derived member does NOT take part in dispatch through
# the base: ``new`` hides, ``static`` and ``private`` cannot be reached at all.
_NON_DISPATCHING_MODIFIERS = frozenset({"new", "static", "private"})


@dataclass
class DispatchIndex:
    """What source says about inheritance, for servers that answer no hierarchy query."""

    subclasses: dict[str, list[SymbolInfo]]
    # Keyed by ``SymbolInfo.definition_location``: where a member's name is declared.
    modifiers: dict[tuple[str, int, int], frozenset[str]]
    ambiguous: set[str]
    # By the subclass's qualified name, then the base's dispatch name to each distinct
    # argument list it passes: ``{"JsonFormatter": {"Visitor`2": [["TextWriter", "bool"]]}}``.
    type_arguments: dict[str, dict[str, list[list[str]]]] = field(default_factory=dict)
    # Every callable symbol, by ``(declaring type, member name)``, so a base-typed call does not
    # rescan the repository per derived type.
    symbols: dict[str, SymbolInfo] = field(default_factory=dict, repr=False)
    member_index: dict[tuple[str, str], list[SymbolInfo]] = field(default_factory=dict, repr=False)
    # Declaring class by dispatch name, so composed substitutions can read an intermediate base's
    # own type parameters.
    types: dict[str, SymbolInfo] = field(default_factory=dict, repr=False)
    # Reverse of ``subclasses``: subclass qualified name -> base dispatch names, indexed once so
    # ``_spelled_under`` follows non-generic parent links without scanning every inheritance key.
    parents_by_subclass: dict[str, list[str]] = field(default_factory=dict, repr=False)
    _parents_indexed_from: int = field(default=-1, repr=False)

    # A declared generic type's own parameter names, by dispatch name; an owner the server names
    # without its parameters is answered from here.
    declared_type_parameters: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def dispatches_to(self, owner: SymbolInfo, member: SymbolInfo) -> bool:
        """Whether a call on *owner* can actually land on *member*, a same-named member of a derived type."""
        found = self.modifiers.get(member.definition_location)
        if owner.kind == NodeType.INTERFACE:
            # Implicit implementations carry no modifier at all, so the only
            # thing to exclude is a member that is not an implementation.
            return not ((found or frozenset()) & _NON_DISPATCHING_MODIFIERS)
        if found is None:
            return True
        return "override" in found or "explicit" in found

    def all_substitutions(self, subclass: SymbolInfo, owner: SymbolInfo) -> list[dict[str, str]]:
        """Every substitution map *owner*'s type parameters take under *subclass*.

        Composed through intermediate bases, generic or not, so ``Leaf : Mid`` answers for
        ``Mid : Base<int>`` and ``C : I<int>, I<string>`` keeps both mappings. Returns ``[{}]``
        where the chain passes no arguments or the arities disagree.
        """
        parameters = self._type_parameter_names(owner)
        if not parameters:
            return [{}]
        found: list[dict[str, str]] = []
        for spelled in self._spelled_under(subclass, self._dispatch_name(owner)):
            if len(parameters) != len(spelled):
                continue
            mapping = dict(zip(parameters, spelled, strict=True))
            if mapping not in found:
                found.append(mapping)
        return found or [{}]

    def substitutions(self, subclass: SymbolInfo, owner: SymbolInfo) -> dict[str, str]:
        """What *owner*'s type parameters stand for under *subclass*, which names it as a base.

        Composed through intermediate bases, generic or not, so ``Leaf : Mid`` answers for
        ``Mid : Base<int>`` too. Empty where the chain passes no arguments or the arities disagree.
        """
        return self.all_substitutions(subclass, owner)[0]

    def members(self, subclass: SymbolInfo, st: SymbolTable, name: str) -> list[SymbolInfo]:
        """*subclass*'s callable members declared under *name*, whatever their parameter list."""
        if not self.member_index and self.symbols:
            self.index_members()
        if not self.member_index:
            # A hand-built index carries no symbols to index; read the table instead.
            return _members_declared_under(st, subclass, name)
        return self.member_index.get((subclass.qualified_name, name), [])

    def index_members(self) -> None:
        """Fill ``member_index`` from ``symbols``, once, so each dispatch call is a lookup."""
        index = self.member_index
        index.clear()
        for qualified_name, symbol in self.symbols.items():
            if not _is_callable_kind(symbol.kind):
                continue
            owner = symbol.owner_qualified_name or _declaring_owner(qualified_name)
            member = qualified_name[len(owner) + 1 :] if owner else qualified_name
            index.setdefault((owner, _member_name_written(member)), []).append(symbol)

    def _type_parameter_names(self, owner: SymbolInfo) -> tuple[str, ...]:
        """The type parameters *owner* declares: from source where the server dropped them.

        The parameters live by dispatch name. A symbol the source fallback names bare (``Base``, no
        arity) is looked up by its simple name among the generic dispatch names.
        """
        written = _type_name(owner.name)
        if (found := self.declared_type_parameters.get(written)) is not None:
            return found
        if "`" not in written:
            # The source fallback names a generic type bare, so find its one suffixed dispatch name.
            suffixed = [name for name in self.declared_type_parameters if name.rpartition("`")[0] == written]
            if len(suffixed) == 1:
                return self.declared_type_parameters[suffixed[0]]
        return tuple(_type_parameter_names(owner.name))

    def _dispatch_name(self, owner: SymbolInfo) -> str:
        """The dispatch name *owner*'s bases are filed under, also when the symbol drops its arity."""
        written = _type_name(owner.name)
        if written in self.subclasses or any(written in arguments for arguments in self.type_arguments.values()):
            return written
        suffixed = [name for name in self.declared_type_parameters if name.rpartition("`")[0] == written]
        return suffixed[0] if len(suffixed) == 1 else written

    def _ensure_parents_index(self) -> None:
        """Index ``subclasses`` in reverse once per current entry count."""
        size = len(self.subclasses)
        if self._parents_indexed_from == size and (self.parents_by_subclass or size == 0):
            return
        self.index_parents()

    def index_parents(self) -> None:
        """Fill ``parents_by_subclass`` from ``subclasses``, once, for O(parents) traversal."""
        reverse: dict[str, list[str]] = {}
        seen_pairs: set[tuple[str, str]] = set()
        for base_name, subs in self.subclasses.items():
            for sub in subs:
                pair = (sub.qualified_name, base_name)
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                reverse.setdefault(sub.qualified_name, []).append(base_name)
        self.parents_by_subclass = reverse
        self._parents_indexed_from = len(self.subclasses)

    def _spelled_under(
        self, subclass: SymbolInfo, base_name: str, seen: frozenset[str] = frozenset()
    ) -> list[list[str]]:
        """The argument lists *subclass* passes to *base_name*, rewritten in the subclass's own terms."""
        if subclass.qualified_name in seen:
            return []
        found: list[list[str]] = []

        def record(spellings: list[str]) -> None:
            if spellings not in found:
                found.append(spellings)

        arguments = self.type_arguments.get(subclass.qualified_name, {})
        for direct in arguments.get(base_name, ()):
            record([_normalized_type(argument) for argument in direct])
        next_seen = seen | {subclass.qualified_name}
        for name, passed_lists in arguments.items():
            if name == base_name or name in self.ambiguous or (intermediate := self.types.get(name)) is None:
                continue
            inners = self._spelled_under(intermediate, base_name, next_seen)
            if not inners:
                continue
            parameters = self._type_parameter_names(intermediate)
            for passed in passed_lists:
                if len(parameters) != len(passed):
                    continue
                passed_here = dict(zip(parameters, (_normalized_type(argument) for argument in passed), strict=True))
                for inner in inners:
                    record([_substituted(spelling, passed_here) for spelling in inner])
        # A non-generic base entry still links two types, so follow it with nothing to rewrite.
        self._ensure_parents_index()
        for name in self.parents_by_subclass.get(subclass.qualified_name, ()):
            if name in arguments or name in self.ambiguous or name == base_name:
                continue
            intermediate = self.types.get(name)
            if intermediate is None or intermediate.qualified_name == subclass.qualified_name:
                continue
            for inner in self._spelled_under(intermediate, base_name, next_seen):
                record(inner)
        return found


class CallEdgeSink:
    """Every edge one resolved call site contributes, so each route to a target adds the same set.

    The target itself, the overrides a base-typed call dispatches to, the ``Add`` a collection
    initializer runs, the class a method belongs to, and the implementation query that finishes
    a polymorphic call.
    """

    def __init__(
        self, adapter: EdgeBuildAdapter, st: SymbolTable, inspector: SourceInspector, dispatch: DispatchIndex | None
    ) -> None:
        self.edges: EdgeMap = {}
        self.impl_queries: list[ImplementationQuery] = []
        self._adapter = adapter
        self._st = st
        self._inspector = inspector
        self._dispatch = dispatch

    def add(
        self,
        caller: SymbolInfo,
        target: SymbolInfo,
        call_site: CallSite,
        collection: bool = False,
        reference_only: bool = False,
    ) -> None:
        """Record the call from *caller* to *target*, unless the pair is not an edge at all."""
        if not _is_valid_edge(self._adapter, caller, target):
            if caller.graph_kind is None:
                return
            # Giving an arrow credit must not erase an existing edge as containment.
            caller = self._st.lift_to_callable(caller, use_graph_kind=False)
            if not _is_valid_edge(self._adapter, caller, target):
                return
        # Guards keep the innermost caller; only the credit line rolls up.
        attributed = self._st.attribution_symbol(caller)
        if not _is_valid_edge(self._adapter, attributed, target):
            if attributed.graph_kind is None:
                return
            attributed = caller

        _add_edge_call_site(self.edges, attributed.qualified_name, target.qualified_name, call_site)

        # A constructor, or a member named on the base, runs exactly the declaration resolved.
        dispatched = (
            not reference_only and target.kind in DISPATCHED_KINDS and not self._inspector.names_base_member(call_site)
        )
        receiver = self._self_receiver(caller, call_site) if dispatched else ""
        extra = _override_targets(target, self._st, self._dispatch, receiver) if dispatched else []
        if collection:
            extra.extend(_members_named(target, self._st, "Add"))
        if (self._adapter.is_callable(target.kind) or target.kind == NodeType.ENUM_MEMBER) and target.parent_chain:
            _, parent_kind = target.parent_chain[-1]
            if self._adapter.is_class_like(parent_kind):
                parent = self._st.symbols.get(
                    target.owner_qualified_name
                    if target.explicit_identity
                    else parent_qualified_name(target.qualified_name)
                )
                if parent is not None:
                    extra.append(parent)
        for other in extra:
            if _is_valid_edge(self._adapter, caller, other) and _is_valid_edge(self._adapter, attributed, other):
                _add_edge_call_site(self.edges, attributed.qualified_name, other.qualified_name, call_site)

        if dispatched:
            self.impl_queries.append(
                ImplementationQuery(
                    caller_qname=attributed.qualified_name,
                    target_qname=target.qualified_name,
                    target_file=target.file_path,
                    target_line=target.start_line,
                    target_char=target.start_char,
                    call_site=call_site,
                    receiver_qname=receiver,
                )
            )

    def _self_receiver(self, caller: SymbolInfo, call_site: CallSite) -> str:
        """The class *caller* runs in when *call_site* calls a member on the running object, else ``""``."""
        if not self._inspector.names_self_member(call_site):
            return ""
        # A call in a property or event accessor is credited to the class itself.
        if self._adapter.is_class_like(caller.kind):
            return caller.qualified_name
        qname = (
            caller.owner_qualified_name if caller.explicit_identity else parent_qualified_name(caller.qualified_name)
        )
        while qname:
            enclosing = self._st.symbols.get(qname)
            if enclosing is not None and self._adapter.is_class_like(enclosing.kind):
                return enclosing.qualified_name
            qname = parent_qualified_name(qname)
        return ""


class SymbolIndex:
    """The symbol table by position and by name, for resolving definition results."""

    def __init__(self, st: SymbolTable, inspector: SourceInspector) -> None:
        self._inspector = inspector
        self._by_position: dict[tuple[str, int, int], SymbolInfo] = {}
        self._by_name: dict[tuple[str, str], dict[tuple[str, int, int], SymbolInfo]] = {}
        self.callable_names: set[str] = set()
        """The names the table declares callables under."""
        redeclarations = (sym for symbols in st.file_symbols.values() for sym in symbols if sym.explicit_identity)
        for sym in chain(st.symbols.values(), redeclarations):
            position = sym.definition_location
            name = simple_name(sym.name if sym.explicit_identity else sym.qualified_name)
            self._keep_most_specific(self._by_position, position, sym)
            if sym.kind in CALLABLE_KINDS or sym.kind in CLASS_LIKE_KINDS:
                at = self._by_name.setdefault((str(sym.file_path), name), {})
                self._keep_most_specific(at, position, sym)
            if sym.kind in CALLABLE_KINDS:
                self.callable_names.add(name)
        self._files = {file for file, _, _ in self._by_position}

    def resolve(self, def_result: dict) -> SymbolInfo | None:
        """The symbol a definition result names, by ``resolve_declaration``."""
        location = definition_location(def_result)
        if location is None or str(location[0]) not in self._files:
            return None
        file_path, line, char = location
        file_key = str(file_path)
        return resolve_declaration(
            self._inspector,
            file_path,
            line,
            char,
            lambda at_line, at_char: self._by_position.get((file_key, at_line, at_char)),
            lambda name: list(self._by_name.get((file_key, name), {}).values()),
        )

    @staticmethod
    def _keep_most_specific(
        holder: dict[tuple[str, int, int], SymbolInfo], position: tuple[str, int, int], sym: SymbolInfo
    ) -> None:
        """Dual registrations share a position; the longest qualified name is the specific one."""
        held = holder.get(position)
        if held is None or len(sym.qualified_name) > len(held.qualified_name):
            holder[position] = sym


def build_edges_via_definitions(
    adapter: EdgeBuildAdapter,
    ctx: EdgeBuildContext,
    source_files: list[Path],
) -> EdgeMap:
    """Scan source for call sites, resolve each by definition, then expand polymorphic ones."""
    index = SymbolIndex(ctx.symbol_table, ctx.source_inspector)

    resolution = _resolve_definitions(adapter, ctx, source_files, index)
    if adapter.expands_virtual_dispatch:
        # Why: the dispatch index reads inheritance from these files alone, so an override
        # declared in a file another engine, or an earlier run, read is the merged graph's to add.
        ctx.external_call_sites.extend(
            ExternalCallSite(
                caller=query.caller_qname,
                file=str(query.target_file),
                line=query.target_line,
                character=query.target_char,
                call_site=query.call_site,
                kind=OVERRIDE,
                member=query.target_qname,
                receiver=query.receiver_qname,
            )
            for query in resolution.impl_queries_pending
        )

    total_impl_resolved = _resolve_implementations(
        adapter, ctx, resolution.edge_set, resolution.impl_queries_pending, index, source_files
    )

    total_iterated = 0
    if adapter.resolves_iterated_types:
        total_iterated = _resolve_iterated_types(adapter, ctx, resolution.edge_set, source_files, index)

    logger.info(
        "Phase 2 summary: %d call sites, %d def resolved, %d impl resolved, %d iterated, %d raw edges",
        resolution.total_sites,
        resolution.total_resolved,
        total_impl_resolved,
        total_iterated,
        len(resolution.edge_set),
    )
    return resolution.edge_set


def _resolve_iterated_types(
    adapter: EdgeBuildAdapter,
    ctx: EdgeBuildContext,
    edge_set: EdgeMap,
    source_files: list[Path],
    index: SymbolIndex,
) -> int:
    """Edge from a loop to the type it enumerates.

    ``foreach (var x in bag)`` calls ``GetEnumerator`` on whatever ``bag`` is,
    but the syntax names only the value. A type query is the one request that
    names the type, so this is the only route to the edge.
    """
    st = ctx.symbol_table
    resolved = 0

    for file_path in source_files:
        sites = ctx.source_inspector.find_iterated_expression_sites(file_path)
        if not sites:
            continue
        results = ctx.lsp.send_type_definition_batch([(file_path, site.lsp_line, site.lsp_column) for site in sites])
        for site, definitions in zip(sites, results):
            caller = _caller_at(ctx, file_path, site.lsp_line, site.lsp_column)
            if caller is None:
                continue
            attributed = st.attribution_symbol(caller)
            for result in definitions:
                target = index.resolve(result)
                if target is None:
                    _record_external_call_site(ctx, attributed.qualified_name, result, site, ITERATED)
                    continue
                if not _is_valid_edge(adapter, caller, target):
                    continue
                resolved += 1
                if not _is_valid_edge(adapter, attributed, target):
                    continue
                _add_edge_call_site(edge_set, attributed.qualified_name, target.qualified_name, site)
                # The loop calls the enumerator, so name it too when the
                # type declares one rather than inheriting it.
                for enumerator in _members_named(target, st, "GetEnumerator"):
                    if _is_valid_edge(adapter, caller, enumerator) and _is_valid_edge(adapter, attributed, enumerator):
                        _add_edge_call_site(edge_set, attributed.qualified_name, enumerator.qualified_name, site)
    return resolved


def _resolve_definitions(
    adapter: EdgeBuildAdapter,
    ctx: EdgeBuildContext,
    source_files: list[Path],
    index: SymbolIndex,
) -> DefinitionResolution:
    """Phase 2a: Resolve call sites via textDocument/definition."""
    st = ctx.symbol_table
    si = ctx.source_inspector
    total_files = len(source_files)
    total_sites = 0
    total_resolved = 0

    dispatch = _build_dispatch_index(adapter, ctx, source_files) if adapter.expands_virtual_dispatch else None
    sink = CallEdgeSink(adapter, st, si, dispatch)

    # What a call answered with a class runs, by that class.
    constructors: dict[str, list[SymbolInfo]] = {}
    if adapter.constructor_calls_resolve_to_class:
        for sym in st.symbols.values():
            constructed = adapter.constructed_class(sym)
            if constructed:
                constructors.setdefault(constructed, []).append(sym)

    pbar = ProgressLogger("Phase 2 (definitions)", total_files, unit="file")
    for file_path in source_files:
        potential = potential_calls(file_path, si, adapter, index.callable_names)
        call_sites = potential.call_sites
        if not call_sites:
            pbar.update(1)
            continue

        total_sites += len(call_sites)
        unresolved: list[CallSite] = []

        results = ctx.lsp.send_definition_batch([(file_path, site.lsp_line, site.lsp_column) for site in call_sites])
        for call_site, defs in zip(call_sites, results):
            position = (call_site.lsp_line, call_site.lsp_column)
            kind = potential.definition_kind_at(position)

            if not defs:
                if kind == CALL:
                    unresolved.append(call_site)
                continue

            caller = _caller_at(ctx, file_path, call_site.lsp_line, call_site.lsp_column)
            if caller is None:
                continue

            resolved_here = False
            for def_result in defs:
                target = index.resolve(def_result)
                if target is not None and kind == CALL and adapter.constructor_calls_resolve_to_class:
                    target = _constructor_called(adapter, target, constructors, si, call_site) or target
                if target is None:
                    _record_external_call_site(
                        ctx, st.attribution_symbol(caller).qualified_name, def_result, call_site, kind
                    )
                    continue
                total_resolved += 1
                resolved_here = True

                if kind == RUNTIME_REFERENCE and target.kind not in RUNTIME_REFERENCE_KINDS:
                    continue
                if kind == METHOD_GROUP and not (
                    adapter.is_callable(target.kind)
                    or adapter.is_class_like(target.kind)
                    or si.declares_function_value(target.file_path, target.start_line, target.start_char)
                ):
                    continue
                if kind in (MEMBER_READ, MEMBER_WRITE) and not adapter.is_callable(target.kind):
                    continue
                location = definition_location(def_result)
                if kind == MEMBER_WRITE and (location is None or not si.declares_setter(*location)):
                    continue

                sink.add(
                    caller,
                    target,
                    call_site,
                    collection=position in potential.collection,
                    reference_only=kind == RUNTIME_REFERENCE,
                )

            if not resolved_here and kind == CALL:
                unresolved.append(call_site)

        total_resolved += _resolve_through_receivers(ctx, index, sink, file_path, unresolved)

        pbar.set_postfix(edges=len(sink.edges), resolved=total_resolved)
        pbar.update(1)
    pbar.finish()

    return DefinitionResolution(
        edge_set=sink.edges,
        impl_queries_pending=sink.impl_queries,
        total_sites=total_sites,
        total_resolved=total_resolved,
    )


def _resolve_through_receivers(
    ctx: EdgeBuildContext,
    index: SymbolIndex,
    sink: CallEdgeSink,
    file_path: Path,
    unresolved: list[CallSite],
) -> int:
    """Edges for ``receiver.member(...)`` whose member left the repository but whose receiver did not.

    Why: a repository object typed as something external -- mermaid's ``log`` typed as
    ``console`` -- sends every definition query on the member into a type declaration, while
    the receiver still names the object that holds the member being run.
    """
    if not unresolved:
        return 0
    st = ctx.symbol_table
    by_receiver = ctx.source_inspector.receivers_of(file_path, unresolved)
    if not by_receiver:
        return 0

    positions = list(by_receiver)
    results = ctx.lsp.send_definition_batch([(file_path, line, column) for line, column in positions])
    resolved = 0
    for position, definitions in zip(positions, results):
        call_site, member = by_receiver[position]
        caller = _caller_at(ctx, file_path, call_site.lsp_line, call_site.lsp_column)
        if caller is None:
            continue
        for def_result in definitions:
            receiver = index.resolve(def_result)
            if receiver is None:
                _record_external_call_site(
                    ctx, st.attribution_symbol(caller).qualified_name, def_result, call_site, RECEIVER, member
                )
                continue
            target = st.symbols.get(f"{receiver.qualified_name}.{member}")
            if target is None:
                continue
            resolved += 1
            sink.add(caller, target, call_site)
    return resolved


def _resolve_implementations(
    adapter: EdgeBuildAdapter,
    ctx: EdgeBuildContext,
    edge_set: EdgeMap,
    impl_queries_pending: list[ImplementationQuery],
    index: SymbolIndex,
    source_files: list[Path],
) -> int:
    """Phase 2b: Resolve implementations for polymorphic call targets.

    Adds implementation edges to edge_set in-place. Returns total_impl_resolved.
    """
    st = ctx.symbol_table

    # A member is only implemented in a type deriving from its owner, so a class no source derives from has nothing
    # to find. Why: on JabRef 9 in 10 targets were such, and JDTLS took ~0.8s on each to say so, 2.3h in all.
    # An interface is always asked: a lambda implements one without naming it. Read like the dispatch index, the
    # known declarations' files too, so a warm start still sees a subclass in an unchanged file.
    derived: set[str] = set()
    if adapter.source_names_every_subtype:
        files = set(source_files) | {
            sym.file_path for sym in chain(st.symbols.values(), st.known) if adapter.is_class_like(sym.kind)
        }
        derived = set(chain.from_iterable(ctx.source_inspector.find_derived_type_names(f) for f in files))

    target_pos_to_callers: dict[tuple[str, int, int], list[tuple[str, CallSite]]] = {}
    underived = 0
    for query in impl_queries_pending:
        owner = st.symbols.get(parent_qualified_name(query.target_qname))
        if (
            adapter.source_names_every_subtype
            and owner is not None
            and adapter.is_class_like(owner.kind)
            and owner.kind != NodeType.INTERFACE
            # Source names a base without its type parameters; servers name a generic type with them.
            and owner.name.split("<")[0].strip() not in derived
        ):
            underived += 1
            continue
        tgt_key = (str(query.target_file), query.target_line, query.target_char)
        target_pos_to_callers.setdefault(tgt_key, []).append((query.caller_qname, query.call_site))

    targets = list(target_pos_to_callers)
    logger.info(
        "Phase 2b (implementations): %d unique targets from %d pending queries (%d on a class nothing derives from)",
        len(targets),
        len(impl_queries_pending),
        underived,
    )

    total_impl_resolved = 0
    # Why a round at a time here: on a large repository this is the longest phase, and progress is only
    # reported between rounds.
    pbar = ProgressLogger("Phase 2b (impl)", len(targets), unit="target")
    index_timeout = adapter.search_index_timeout
    start = 0
    while start < len(targets):
        # A server that builds its search index on its first search gets that search alone, with the time indexing
        # takes; the rounds after it are answered from the index.
        batch = targets[start : start + (1 if start == 0 and index_timeout else REQUEST_BATCH_SIZE)]
        impl_results = ctx.lsp.send_implementation_batch(
            [(Path(file), line, char) for file, line, char in batch], timeout=index_timeout if start == 0 else None
        )
        start += len(batch)
        for tgt_key, impls in zip(batch, impl_results):
            callers = target_pos_to_callers[tgt_key]
            for impl_result in impls:
                impl_sym = index.resolve(impl_result)
                if impl_sym is None:
                    for caller_qname, call_site in callers:
                        _record_external_call_site(ctx, caller_qname, impl_result, call_site, IMPLEMENTATION)
                    continue
                total_impl_resolved += 1

                for caller_qname, call_site in callers:
                    caller_sym = st.symbols.get(caller_qname)
                    if caller_sym and _is_valid_edge(adapter, caller_sym, impl_sym):
                        _add_edge_call_site(edge_set, caller_qname, impl_sym.qualified_name, call_site)

        pbar.set_postfix(edges=len(edge_set), resolved=total_impl_resolved)
        pbar.update(len(batch))
    pbar.finish()

    return total_impl_resolved


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _caller_at(ctx: EdgeBuildContext, file_path: Path, line: int, column: int) -> SymbolInfo | None:
    """The callable a call written at this position belongs to.

    A decoration runs where it is written but belongs to the member below it, so the lookup
    is redirected to that member's own position rather than guessed from the gap.
    """
    line, column = ctx.source_inspector.attribution_position(file_path, line, column)
    caller = ctx.symbol_table.find_containing_symbol(file_path, line, column)
    return ctx.symbol_table.lift_to_callable(caller) if caller else None


def _record_external_call_site(
    ctx: EdgeBuildContext, caller: str, answer: dict, call_site: CallSite, kind: str, member: str = ""
) -> None:
    """Keep an answer that landed in a file this engine never named, for the merged graph."""
    location = definition_location(answer)
    if location is None or str(location[0]) in ctx.symbol_table.file_symbols:
        return
    ctx.external_call_sites.append(
        ExternalCallSite(
            caller=caller,
            file=str(location[0]),
            line=location[1],
            character=location[2],
            call_site=call_site,
            kind=kind,
            member=member,
        )
    )


def _add_edge_call_site(edge_set: EdgeMap, source: str, destination: str, call_site: CallSite) -> None:
    sites = edge_set.setdefault((source, destination), [])
    if call_site not in sites:
        sites.append(call_site)


def _build_dispatch_index(
    adapter: EdgeBuildAdapter,
    ctx: EdgeBuildContext,
    source_files: list[Path],
) -> DispatchIndex:
    """Inheritance and member modifiers, read from source, for virtual-dispatch expansion."""
    st = ctx.symbol_table
    classes_by_file: dict[str, dict[str, SymbolInfo]] = {}
    declaring_files: dict[str, set[tuple[str, int]]] = {}
    for sym in st.symbols.values():
        if not adapter.is_class_like(sym.kind):
            continue
        name = _type_name(sym.name)
        classes_by_file.setdefault(str(sym.file_path), {}).setdefault(name, sym)
        declaring_files.setdefault(name, set()).add((str(sym.file_path), sym.start_line))

    # A base is only ever its simple name in source, so a name two namespaces
    # both declare cannot be told apart — and expanding it would wire every
    # subclass of one to calls on the other.
    ambiguous = {name for name, sites in declaring_files.items() if len(sites) > 1}
    # First declaring site per name; an ambiguous name is never looked up here.
    types: dict[str, SymbolInfo] = {}
    for declared in classes_by_file.values():
        for name, sym in declared.items():
            types.setdefault(name, sym)

    subclasses: dict[str, list[SymbolInfo]] = {}
    modifiers: dict[tuple[str, int, int], frozenset[str]] = {}
    type_arguments: dict[str, dict[str, list[list[str]]]] = {}
    # Why the known declarations' files too: on a warm start a subclass declared in an unchanged file
    # still overrides what a changed file calls.
    read = set(source_files)
    known_files = sorted({sym.file_path for sym in st.known if adapter.is_class_like(sym.kind)} - read)
    for file_path in [*source_files, *known_files]:
        declared = classes_by_file.get(str(file_path))
        if not declared:
            continue
        for (line, char), found in ctx.source_inspector.find_member_modifiers(file_path).items():
            modifiers[(str(file_path), line, char)] = found
        for type_name, bases, arguments in ctx.source_inspector.find_type_bases_with_arguments(file_path):
            sub = declared.get(type_name)
            if sub is None:
                continue
            for base in bases:
                if base not in ambiguous:
                    subclasses.setdefault(base, []).append(sub)
            if arguments:
                target = type_arguments.setdefault(sub.qualified_name, {})
                for base_name, arg_lists in arguments.items():
                    entries = target.setdefault(base_name, [])
                    for arg_list in arg_lists:
                        if arg_list not in entries:
                            entries.append(arg_list)
    if ambiguous:
        logger.info("Skipped %d ambiguous base type name(s) for virtual dispatch", len(ambiguous))
    index = DispatchIndex(
        subclasses=subclasses,
        modifiers=modifiers,
        ambiguous=ambiguous,
        type_arguments=type_arguments,
        symbols=st.symbols,
        types=types,
        declared_type_parameters=ctx.source_inspector.declared_type_parameters,
    )
    index.index_members()
    index.index_parents()
    return index


def _members_named(target: SymbolInfo, st: SymbolTable, name: str) -> list[SymbolInfo]:
    """Overloads of *name* declared on *target*."""
    found: list[SymbolInfo] = []
    for owner in _member_owner_prefixes(target):
        prefix = f"{owner}.{name}"
        for qualified_name, symbol in st.symbols.items():
            if not qualified_name.startswith(prefix):
                continue
            # Only that member, not a longer name starting with it.
            if qualified_name[len(prefix) :].startswith(("(", "<")):
                found.append(symbol)
        if found:
            break
    return found


def _member_owner_prefixes(target: SymbolInfo) -> list[str]:
    """Qualified-name prefixes a member of *target* may be filed under.

    A class whose name matches its file collapses into the file's segment, so
    ``InlineValidator<T>`` in ``InlineValidator.cs`` owns ``...InlineValidator.Add``
    rather than ``...InlineValidator.InlineValidator<T>.Add``.
    """
    prefixes = [target.qualified_name]
    parent = parent_qualified_name(target.qualified_name)
    simple = target.qualified_name[len(parent) + 1 :].split("<", 1)[0] if parent else ""
    if parent and simple and parent.split(".")[-1] == simple:
        prefixes.append(parent)
    return prefixes


def _override_targets(
    target: SymbolInfo,
    st: SymbolTable,
    dispatch: DispatchIndex | None,
    receiver: str = "",
) -> list[SymbolInfo]:
    """The overrides of *target* under every type deriving from its own, or only from *receiver* down.

    A call through a base-typed reference resolves to the base declaration,
    which for an abstract member has no body; the overrides are what actually run.
    A call on the running object of a derived *receiver* class runs only that class's chain.

    An override is matched by name and parameter list, not by the whole qualified name:
    C# spells an override's parameters with the types of the subclass's own arguments
    (``VisitScalar(TextWriter state, Value value)`` overriding
    ``VisitScalar(TState state, Value value)``), so the base's name never repeats verbatim.
    """
    if dispatch is None:
        return []
    owner_qname = target.owner_qualified_name or _declaring_owner(target.qualified_name)
    owner = st.symbols.get(owner_qname)
    if owner is None:
        return []
    owner_name = dispatch._dispatch_name(owner)
    bare_name = _type_name(owner.name)
    if bare_name in dispatch.ambiguous or not dispatch.subclasses.get(owner_name):
        return []

    member = target.qualified_name[len(owner_qname) + 1 :]
    signature = _member_signature(member)
    derived = _derived_types(dispatch, dispatch.subclasses[owner_name])
    narrowed = next((sub for sub in derived if sub.qualified_name == receiver), None)
    if narrowed is not None:
        derived = _derived_types(dispatch, [narrowed])
    found: list[SymbolInfo] = []
    seen: set[str] = set()
    for sub in derived:
        for subs in dispatch.all_substitutions(sub, owner):
            override = _overriding_member(dispatch, st, sub, signature, subs)
            if override is not None and dispatch.dispatches_to(owner, override) and override.qualified_name not in seen:
                seen.add(override.qualified_name)
                found.append(override)
    return found


def _overriding_member(
    dispatch: DispatchIndex,
    st: SymbolTable,
    sub: SymbolInfo,
    signature: "_MemberSignature",
    substitutions: dict[str, str],
) -> SymbolInfo | None:
    """*sub*'s member that overrides the member *signature* names, past the same name under another signature."""
    prefix = f"{sub.qualified_name}."
    base_types = [
        _canonical_parameter_type(parameter_type, dispatch, st)
        for parameter_type in _canonical_types(signature.parameter_types, signature.type_parameters, substitutions)
    ]
    for candidate in dispatch.members(sub, st, signature.name):
        written = _member_signature(candidate.qualified_name[len(prefix) :])
        if written.type_parameter_count != signature.type_parameter_count:
            continue
        if written.parameter_count != signature.parameter_count:
            continue
        candidate_types = [
            _canonical_parameter_type(parameter_type, dispatch, st)
            for parameter_type in _canonical_types(written.parameter_types, written.type_parameters, {})
        ]
        if candidate_types == base_types:
            return candidate
    return None


_BUILTIN_VALUE_TYPES = frozenset(
    {
        "bool",
        "byte",
        "sbyte",
        "char",
        "decimal",
        "double",
        "float",
        "int",
        "uint",
        "nint",
        "nuint",
        "long",
        "ulong",
        "short",
        "ushort",
        "System.Boolean",
        "System.Byte",
        "System.SByte",
        "System.Char",
        "System.Decimal",
        "System.Double",
        "System.Single",
        "System.Int32",
        "System.UInt32",
        "System.IntPtr",
        "System.UIntPtr",
        "System.Int64",
        "System.UInt64",
        "System.Int16",
        "System.UInt16",
        "Nullable",
        "System.Nullable",
    }
)
_BUILTIN_REFERENCE_TYPES = frozenset({"string", "object", "dynamic", "System.String", "System.Object"})
_BUILTIN_TYPE_ALIASES = {
    "System.Boolean": "bool",
    "System.Byte": "byte",
    "System.SByte": "sbyte",
    "System.Char": "char",
    "System.Decimal": "decimal",
    "System.Double": "double",
    "System.Single": "float",
    "System.Int32": "int",
    "System.UInt32": "uint",
    "System.IntPtr": "nint",
    "System.UIntPtr": "nuint",
    "System.Int64": "long",
    "System.UInt64": "ulong",
    "System.Int16": "short",
    "System.UInt16": "ushort",
    "System.String": "string",
    "System.Object": "object",
    "dynamic": "object",
}


def _canonical_parameter_type(parameter_type: str, dispatch: DispatchIndex, st: SymbolTable) -> str:
    """Strip reference nullability from a canonical parameter type while keeping passing mode."""
    head, sep, rest = parameter_type.partition(" ")
    if head in _PASSING_MODES and sep:
        return f"{head} {_strip_reference_nullability(rest, dispatch, st)}"
    return _strip_reference_nullability(parameter_type, dispatch, st)


def _strip_reference_nullability(type_expr: str, dispatch: DispatchIndex, st: SymbolTable) -> str:
    """Normalize C# built-in/nullable-value spellings and strip reference ``?``, recursively."""
    nullable = type_expr.endswith("?")
    core = type_expr.rstrip("?") if nullable else type_expr
    core = _BUILTIN_TYPE_ALIASES.get(core.removeprefix("global::"), core)
    if core.endswith("]") and "[" in core:
        bracket = _matching_open(core, len(core) - 1, "[", "]")
        if bracket is not None:
            inner = _strip_reference_nullability(core[:bracket], dispatch, st)
            suffix = core[bracket:]
            # Any C# array is a reference type, so outer `?` is a nullable annotation, not Nullable<T>.
            return f"{inner}{suffix}"
    if core.startswith("(") and core.endswith(")"):
        elements = _split_top_level(core[1:-1])
        rebuilt = ",".join(_strip_tuple_element_nullability(item, dispatch, st) for item in elements)
        return f"({rebuilt}){'?' if nullable else ''}"
    args_start = _trailing_angle_open(core)
    if args_start is not None:
        head = core[:args_start]
        args = _split_top_level(core[args_start + 1 : -1])
        rebuilt_args = [_strip_reference_nullability(arg, dispatch, st) for arg in args]
        if not nullable and len(rebuilt_args) == 1 and _is_nullable_value_wrapper(head, dispatch):
            return f"{rebuilt_args[0]}?"
        rebuilt = f"{head}<{','.join(rebuilt_args)}>"
        keep_q = nullable and not _is_known_reference_type(head, len(args), dispatch, st)
        return f"{rebuilt}{'?' if keep_q else ''}"
    keep_q = nullable and not _is_known_reference_type(core, 0, dispatch, st)
    return f"{core}{'?' if keep_q else ''}"


def _is_nullable_value_wrapper(head: str, dispatch: DispatchIndex) -> bool:
    """Return True when *head* names ``System.Nullable<T>`` rather than a user generic type."""
    bare = head.removeprefix("global::")
    if bare == "System.Nullable":
        return True
    return (
        bare == "Nullable"
        and "Nullable`1" not in dispatch.types
        and "Nullable`1" not in dispatch.declared_type_parameters
    )


def _strip_tuple_element_nullability(element: str, dispatch: DispatchIndex, st: SymbolTable) -> str:
    """Normalize the type part of a tuple element while keeping an optional trailing element name."""
    parts = element.rsplit(" ", 1)
    if len(parts) == 2 and re.fullmatch(r"@?[^\W\d]\w*", parts[1]):
        return f"{_strip_reference_nullability(parts[0], dispatch, st)} {parts[1]}"
    return _strip_reference_nullability(element, dispatch, st)


def _matching_open(text: str, close_index: int, open_char: str, close_char: str) -> int | None:
    """Return index of bracket matching *close_index*, or None if unbalanced."""
    depth = 0
    for idx in range(close_index, -1, -1):
        char = text[idx]
        depth += char == close_char
        depth -= char == open_char
        if depth == 0:
            return idx
    return None


def _trailing_angle_open(text: str) -> int | None:
    """Return index of trailing `<...>` argument list opener if *text* ends with `>`."""
    if not text.endswith(">"):
        return None
    return _matching_open(text, len(text) - 1, "<", ">")


def _split_top_level(text: str) -> list[str]:
    """Split comma-separated arguments respecting nested brackets."""
    if not text:
        return []
    parts: list[str] = []
    depth = 0
    start = 0
    for idx, char in enumerate(text):
        depth += char in "(<["
        depth -= char in ")>]"
        if char == "," and depth == 0:
            parts.append(text[start:idx])
            start = idx + 1
    parts.append(text[start:])
    return parts


def _is_known_reference_type(name: str, arity: int, dispatch: DispatchIndex, st: SymbolTable) -> bool:
    """Return True only when *name* positively identifies a C# reference type."""
    bare = name.removeprefix("global::")
    if bare in _BUILTIN_VALUE_TYPES:
        return False
    if arity == 0 and bare in _BUILTIN_REFERENCE_TYPES:
        return True
    if arity == 0 and bare in st.symbols:
        return st.symbols[bare].kind in (NodeType.CLASS, NodeType.INTERFACE)
    simple = bare.rsplit(".", 1)[-1]
    key = dispatch_type_name(simple, arity)
    if key in dispatch.ambiguous:
        return False
    sym = dispatch.types.get(key)
    if sym is None and arity == 0:
        sym = dispatch.types.get(simple)
    return sym is not None and sym.kind in (NodeType.CLASS, NodeType.INTERFACE)


def _canonical_types(
    types: list[str], method_type_parameters: tuple[str, ...], substitutions: dict[str, str]
) -> list[str]:
    """Parameter types with a method's own type parameters renamed by position and the class's substituted.

    An override may rename a method's type parameter (``U`` to ``V``), so only its position identifies
    it; one that shadows a class parameter takes its meaning, so position outranks substitution.
    """
    by_position = dict(
        zip(method_type_parameters, (f"!{ordinal}" for ordinal in range(len(method_type_parameters))), strict=True)
    )
    return [_substituted(parameter_type, {**substitutions, **by_position}) for parameter_type in types]


def _declaring_owner(qualified_name: str) -> str:
    """The type a member's qualified name declares it under.

    A parameter list may hold a qualified type (``M(System.String x)``), so the owner separator is
    the last dot before that list, not the last dot in the name.
    """
    before_parameters = qualified_name.split("(", 1)[0]
    owner, _, _ = before_parameters.rpartition(".")
    return owner


def _member_name_written(member: str) -> str:
    """The member's own name from the portion a qualified name writes it as."""
    name = member.split("(", 1)[0]
    return name.split("<", 1)[0]


def _is_callable_kind(kind: int) -> bool:
    """Whether a member of *kind* is called rather than read, so it can stand in for an overridden call."""
    return kind in CALLABLE_KINDS


def _members_declared_under(st: SymbolTable, sub: SymbolInfo, name: str) -> list[SymbolInfo]:
    """Every member of *sub* declared under *name*, whatever its parameter list."""
    prefix = f"{sub.qualified_name}.{name}"
    found: list[SymbolInfo] = []
    for qualified_name, symbol in st.symbols.items():
        if not qualified_name.startswith(prefix):
            continue
        # Only that member, not a longer name starting with it.
        if qualified_name[len(prefix) :].startswith(("(", "<")) or qualified_name == prefix:
            found.append(symbol)
    return found


def _substituted(parameter_type: str, substitutions: dict[str, str]) -> str:
    """*parameter_type* with type parameters replaced by their arguments, past alias-qualified names.

    ``global::T`` names a namespace type, never a type parameter, so a ``::`` before a token keeps it.
    """
    if not substitutions:
        return parameter_type

    def rewrite(found: re.Match[str]) -> str:
        if parameter_type[max(0, found.start() - 2) : found.start()] == "::":
            return found.group(0)
        return substitutions.get(found.group(0), found.group(0))

    return re.sub(r"@?[^\W\d]\w*", rewrite, parameter_type)


@dataclass(frozen=True)
class _MemberSignature:
    """A member's name, the type parameters it declares, and the parameter types it is written with."""

    name: str
    parameters: tuple[str, ...]
    type_parameters: tuple[str, ...] = ()

    @property
    def parameter_count(self) -> int:
        return len(self.parameters)

    @property
    def type_parameter_count(self) -> int:
        return len(self.type_parameters)

    @property
    def parameter_types(self) -> list[str]:
        """Each parameter's declared type, without the name it binds: ``TState state`` is ``TState``."""
        return [_parameter_type(parameter) for parameter in self.parameters]


def _member_signature(member: str) -> _MemberSignature:
    """The name, type parameters and parameter types a member portion of a qualified name ends with."""
    if member.endswith(")"):
        written = member.split("(", 1)[0]
        parameters = _split_parameters(member.split("(", 1)[1][:-1])
    else:
        written, parameters = member, ()
    name = written.split("<", 1)[0]
    # ``M<T>()`` and ``M()`` are different overloads, so the arity decides which one an override is.
    declared = _type_parameters(written[len(name) :])
    return _MemberSignature(name, parameters, declared)


def _type_parameters(written: str) -> tuple[str, ...]:
    """The type parameters a written ``<T, U>`` suffix declares, or none without one."""
    inside = written.strip()
    if not (inside.startswith("<") and inside.endswith(">")):
        return ()
    return _split_parameters(inside[1:-1])


def _split_parameters(written: str) -> tuple[str, ...]:
    """The individual parameters of a written parameter list, past nested commas."""
    inside = written.strip()
    if not inside:
        return ()
    parameters: list[str] = []
    depth = 0
    start = 0
    quote = ""
    index = 0
    while index < len(inside):
        char = inside[index]
        if quote:
            # A default value's literal may spell a delimiter; only its closing quote is structural.
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in "\"'":
            quote = char
            index += 1
            continue
        if char == "=" and inside[index + 1 : index + 2] != "=":
            # A default value's expression may spell any delimiter or a quoted literal; none of it
            # is structural, and the comparison drops it anyway, so cut it here.
            index = _skip_default_expression(inside, index + 1)
            continue
        depth += char in "(<["
        depth -= char in ")>]"
        if char == "," and depth == 0:
            parameters.append(inside[start:index].strip())
            start = index + 1
        index += 1
    parameters.append(inside[start:].strip())
    return tuple(parameter for parameter in parameters if parameter)


def _skip_default_expression(inside: str, start: int) -> int:
    """Index just past a default value's expression, so its operators delimit nothing."""
    depth = 0
    quote = ""
    for index in range(start, len(inside)):
        char = inside[index]
        if quote:
            if char == quote:
                quote = ""
            continue
        if char in "\"'":
            quote = char
            continue
        # A comma at depth zero hands the next parameter over; the expression cannot nest in it.
        if char in "(<[":
            depth += 1
        elif char in ")>]":
            if depth == 0:
                return index + 1
            depth -= 1
        elif char == "," and depth == 0:
            return index
    return len(inside)


# Spelling that precedes a parameter's type rather than being part of it. ``ref``/``out``/``in`` are
# kept, since C# overloads on them and one cannot override another.
_PARAMETER_PREFIXES = frozenset({"params", "this", "scoped", "readonly"})
# The passing modes a parameter may carry, which distinguish otherwise identical signatures.
_PASSING_MODES = frozenset({"ref", "out", "in"})


def _parameter_type(parameter: str) -> str:
    """A parameter's whole declared type and passing mode, without the name it binds."""
    written = _without_default(parameter).strip()
    if not written:
        return ""
    mode = ""
    while True:
        head, _, rest = written.partition(" ")
        if head in _PARAMETER_PREFIXES:
            written = rest.strip()
            continue
        if head in _PASSING_MODES and not mode:
            mode = head
            written = rest.strip()
            continue
        break
    # The name is the last identifier; everything before it is the type, spaces included,
    # because a function-pointer or tuple type spells legal internal ones.
    segments = written.split()
    if len(segments) > 1 and re.fullmatch(r"@?[^\W\d]\w*", segments[-1]):
        written = written[: written.rfind(segments[-1])].rstrip()
    declared = _normalized_type(written)
    return f"{mode} {declared}" if mode else declared


def _normalized_type(written: str) -> str:
    """Whitespace-insensitive where delimiters carry the structure; a tuple element's name keeps its space."""
    return re.sub(r"\s*([,<>[\]()])\s*", r"\1", " ".join(written.split()))


def _without_default(parameter: str) -> str:
    """*parameter* up to its default value's ``=``, past an ``=`` inside a literal."""
    quote = ""
    for index, char in enumerate(parameter):
        if quote:
            if char == quote:
                quote = ""
            continue
        if char in "\"'":
            quote = char
            continue
        if char == "=":
            return parameter[:index]
    return parameter


def _derived_types(dispatch: DispatchIndex, roots: list[SymbolInfo]) -> list[SymbolInfo]:
    """*roots* and every type deriving from them, each once."""
    found: list[SymbolInfo] = []
    seen: set[str] = set()
    stack = list(roots)
    while stack:
        sub = stack.pop()
        if sub.qualified_name in seen:
            continue
        seen.add(sub.qualified_name)
        found.append(sub)
        stack.extend(dispatch.subclasses.get(_type_name(sub.name), []))
    return found


def _type_name(name: str) -> str:
    """A type the server names, as source-read dispatch keys it: ``Pool<T, U>`` is ``Pool`2``."""
    bare, _, parameters = name.partition("<")
    depth = 0
    arity = 1 if parameters else 0
    for char in parameters:
        depth += char == "<"
        depth -= char == ">"
        arity += char == "," and depth == 0
    return dispatch_type_name(bare.strip(), arity)


def _constructor_called(
    adapter: EdgeBuildAdapter,
    target: SymbolInfo,
    constructors: dict[str, list[SymbolInfo]],
    si: SourceInspector,
    call_site: CallSite,
) -> SymbolInfo | None:
    """The constructor a call answered with its class runs: the one whose parameter count matches
    the arguments, else the first declared (the primary constructor, where default arguments
    usually sit). None keeps the edge on the class: a call the adapter does not read as a
    construction, or same-arity overloads that cannot be told apart.
    """
    callee = si.identifier_at(Path(call_site.file), call_site.lsp_line, call_site.lsp_column)
    if callee is None or not adapter.constructs(target, callee):
        return None
    candidates = sorted(constructors.get(target.qualified_name, ()), key=lambda sym: sym.definition_location)
    if len(candidates) <= 1:
        return candidates[0] if candidates else None
    arguments = si.call_argument_count(Path(call_site.file), call_site.lsp_line, call_site.lsp_column)
    matching = [sym for sym in candidates if _parameter_count(sym.qualified_name) == arguments]
    if len(matching) > 1:
        return None
    return matching[0] if matching else candidates[0]


def _type_parameter_names(name: str) -> list[str]:
    """A generic type's own type parameters, in the order it declares them: ``Pool<T, U>`` is ``T, U``."""
    _, _, parameters = name.partition("<")
    if not parameters:
        return []
    inside = parameters.rstrip(">").strip()
    if not inside:
        return []
    return [parameter.strip().split()[0] for parameter in inside.split(",") if parameter.strip()]


def _parameter_count(qualified_name: str) -> int | None:
    """Parameters in the ``(A, B)`` signature a callable's name ends with, or None without one."""
    if not qualified_name.endswith(")") or "(" not in qualified_name:
        return None
    inside = qualified_name[qualified_name.index("(") + 1 : -1].strip()
    if not inside:
        return 0
    # The ``>`` of a function type's ``->`` closes nothing.
    inside = inside.replace("->", "")
    depth, count = 0, 1
    for char in inside:
        depth += char in "(<["
        depth -= char in ")>]"
        count += char == "," and depth == 0
    return count


def _is_valid_edge(adapter: EdgeBuildAdapter, caller: SymbolInfo, target: SymbolInfo) -> bool:
    """Check if an edge between caller and target is valid."""
    if is_self_or_container_edge(caller.qualified_name, target.qualified_name) and not adapter.declared_apart(
        caller, target
    ):
        return False
    if target.definition_location == caller.definition_location:
        return False
    if (str(target.file_path), target.start_line) == (str(caller.file_path), caller.start_line):
        return False
    return True

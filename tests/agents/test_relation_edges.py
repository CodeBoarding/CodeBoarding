from pathlib import Path

from agents.agent_responses import AnalysisInsights, Relation, RelationEdge, SourceCodeReference
from agents.component_ownership import ComponentOwnershipIndex
from agents.file_index_models import FileEntry, MethodEntry
from agents.relation_edges import (
    CfgCallLookup,
    _edge_touches_changed_method,
    index_relation_endpoints,
    rebind_edges_to_indexed_names,
    refresh_edges_from_calls,
)
from static_analyzer.cfg.call_graph import CallGraph
from static_analyzer.node import Node
from static_analyzer.config import NodeType


def test_index_relation_endpoints_keeps_analyzed_kind_and_merges_endpoint_spans() -> None:
    analyzed = MethodEntry(
        qualified_name="pkg.source",
        start_line=2,
        end_line=6,
        node_type=NodeType.FUNCTION.name,
        content_hash="source123",
    )
    target = MethodEntry(
        qualified_name="pkg.target",
        start_line=0,
        end_line=0,
        node_type=NodeType.CLASS.name,
    )
    target_start = SourceCodeReference(
        qualified_name="pkg.target",
        reference_file="target.py",
        reference_start_line=12,
    )
    target_end = SourceCodeReference(
        qualified_name="pkg.target",
        reference_file="target.py",
        reference_end_line=18,
    )
    analysis = AnalysisInsights(
        description="",
        components=[],
        components_relations=[
            Relation(
                relation="calls",
                src_name="Source",
                dst_name="Target",
                key_edges=[
                    RelationEdge(
                        source=SourceCodeReference(
                            qualified_name="pkg.source",
                            reference_file="source.py",
                            reference_start_line=1,
                            reference_end_line=20,
                        ),
                        target=target_start,
                    )
                ],
                all_edges=[
                    RelationEdge(
                        source=SourceCodeReference(qualified_name="pkg.source", reference_file="source.py"),
                        target=target_end,
                    )
                ],
            )
        ],
        files={
            "source.py": FileEntry(methods=[analyzed]),
            "target.py": FileEntry(methods=[target]),
        },
    )

    index_relation_endpoints(analysis, Path("/repo"))

    indexed_source = analysis.files["source.py"].methods[0]
    indexed_target = analysis.files["target.py"].methods[0]
    assert indexed_source.node_type == NodeType.FUNCTION.name
    assert (indexed_source.start_line, indexed_source.end_line) == (2, 6)
    assert indexed_source.content_hash == "source123"
    assert indexed_target.node_type == NodeType.CLASS.name
    assert (indexed_target.start_line, indexed_target.end_line) == (12, 18)


def test_index_relation_endpoints_does_not_invent_unknown_method_kinds() -> None:
    analysis = AnalysisInsights(
        description="",
        components=[],
        components_relations=[
            Relation(
                relation="calls",
                src_name="Source",
                dst_name="Target",
                key_edges=[
                    RelationEdge(
                        source=SourceCodeReference(
                            qualified_name="pkg.unknown",
                            reference_file="unknown.py",
                        ),
                        target=SourceCodeReference(qualified_name="external.call"),
                    )
                ],
            )
        ],
    )

    index_relation_endpoints(analysis, Path("/repo"))

    assert analysis.files == {}


# A call lives in its source method's body, so only the source can create or remove it.


def test_an_edited_caller_can_account_for_the_call() -> None:
    assert _edge_touches_changed_method(_changed_edge("pkg.caller", "pkg.callee"), {"pkg.caller"})


def test_an_edited_callee_cannot_account_for_the_call() -> None:
    # Editing a function's body does not change who calls it. Accepting this is what let a
    # one-function commit re-word relations whose call set was byte-identical.
    assert not _edge_touches_changed_method(_changed_edge("pkg.caller", "pkg.callee"), {"pkg.callee"})


def test_neither_end_changed_accounts_for_nothing() -> None:
    assert not _edge_touches_changed_method(_changed_edge("pkg.caller", "pkg.callee"), {"pkg.other"})


def test_a_new_call_to_an_untouched_function_still_counts() -> None:
    # The commonest way a real dependency appears: a caller edited to call something that
    # already existed. Requiring BOTH ends to change would suppress it.
    assert _edge_touches_changed_method(_changed_edge("pkg.caller", "pkg.old"), {"pkg.caller"})


def test_refresh_takes_the_call_from_the_edges_own_files() -> None:
    # A Python and a Go CFG can both hold pkg.caller -> other.target; the Go edge must not
    # pick up the Python call's files and spans.
    python_call = _located_edge("/repo/pkg.py", "/repo/other.py", 10)
    go_call = _located_edge("/repo/pkg.go", "/repo/other.go", 20)
    stale_go_edge = _located_edge("pkg.go", "other.go", 1)
    relation = Relation(relation="calls", src_name="A", dst_name="B", all_edges=[stale_go_edge])

    [refreshed] = refresh_edges_from_calls([relation], lambda _s, _t: [python_call, go_call], Path("/repo"))

    assert refreshed.all_edges[0].source.reference_file == "/repo/pkg.go"
    assert refreshed.all_edges[0].source.reference_start_line == 20


def test_cfg_call_lookup_resolves_aliases_and_ignores_self_calls():
    cfg = CallGraph(language="cpp")
    cfg.add_node(Node("ns.Engine.run", NodeType.FUNCTION, "engine.cpp", 1, 5))
    cfg.add_node(Node("ns.Parser.parse", NodeType.FUNCTION, "parser.cpp", 1, 5))
    cfg.add_node(Node("Parser.parse", NodeType.FUNCTION, "parser.cpp", 1, 5))
    cfg.add_edge("ns.Engine.run", "Parser.parse")
    cfg.add_edge("ns.Parser.parse", "Parser.parse")
    lookup = CfgCallLookup([cfg])

    assert lookup.has_call("ns.Engine.run", "Parser.parse")
    assert [edge.target.qualified_name for edge in lookup.live_calls("ns.Engine.run", "ns.Parser.parse")] == [
        "ns.Parser.parse"
    ]
    assert not lookup.has_call("ns.Parser.parse", "Parser.parse")
    assert lookup.has_symbol("Parser.parse")
    assert not lookup.has_symbol("missing.symbol")
    assert lookup.canonical_name("Parser.parse") == "ns.Parser.parse"
    assert lookup.canonical_name("missing.symbol") == "missing.symbol"


def test_cfg_call_lookup_canonicalizes_a_reference_in_its_own_language_cfg():
    # The C++ CFG aliases ``pkg.caller`` to its USR node, but the Python call's endpoint lives in caller.py.
    cpp = CallGraph(language="cpp")
    cpp.add_node(Node("pkg.caller[usr]", NodeType.FUNCTION, "/repo/caller.cpp", 1, 5))
    cpp.add_node(Node("pkg.caller", NodeType.FUNCTION, "/repo/caller.cpp", 1, 5))
    python = CallGraph(language="python")
    python.add_node(Node("pkg.caller", NodeType.FUNCTION, "/repo/pkg/caller.py", 1, 5))
    lookup = CfgCallLookup([cpp, python])

    py_ref = SourceCodeReference(qualified_name="pkg.caller", reference_file="pkg/caller.py")
    cpp_ref = SourceCodeReference(qualified_name="pkg.caller", reference_file="/repo/caller.cpp")
    assert lookup.canonical_reference(py_ref) == "pkg.caller"
    assert lookup.canonical_reference(cpp_ref) == "pkg.caller[usr]"
    assert lookup.canonical_reference(SourceCodeReference(qualified_name="pkg.caller")) == "pkg.caller[usr]"


def test_refresh_keeps_edge_when_several_calls_match_none_of_its_files(tmp_path):
    edge = RelationEdge(
        source=SourceCodeReference(qualified_name="a.f", reference_file="a.py", reference_start_line=1),
        target=SourceCodeReference(qualified_name="b.g", reference_file="b.py", reference_start_line=5),
    )
    relation = Relation(relation="calls", src_name="A", dst_name="B", all_edges=[edge], key_edges=[edge])

    def other_call(src_file: str, dst_file: str) -> RelationEdge:
        return RelationEdge(
            source=SourceCodeReference(qualified_name="a.f", reference_file=src_file, reference_start_line=40),
            target=SourceCodeReference(qualified_name="b.g", reference_file=dst_file, reference_start_line=50),
        )

    calls = [other_call("x.ts", "y.ts"), other_call("x.go", "y.go")]
    refreshed = refresh_edges_from_calls([relation], lambda _s, _t: calls, tmp_path)

    assert refreshed[0].all_edges == [edge]
    assert refreshed[0].key_edges == [edge]


def test_refresh_ignores_a_lone_call_reached_through_another_languages_alias(tmp_path):
    # The Python call is gone, but pkg.caller still resolves to a C++ pkg.caller[usr] call.
    # Copying its C++ files onto the Python names would cite a symbol no file indexes.
    edge = RelationEdge(
        source=SourceCodeReference(qualified_name="pkg.caller", reference_file="pkg.py", reference_start_line=1),
        target=SourceCodeReference(qualified_name="pkg.callee", reference_file="pkg.py", reference_start_line=5),
    )
    relation = Relation(relation="calls", src_name="A", dst_name="B", all_edges=[edge], key_edges=[edge])
    cpp_call = RelationEdge(
        source=SourceCodeReference(qualified_name="pkg.caller[usr]", reference_file="pkg.cpp", reference_start_line=40),
        target=SourceCodeReference(qualified_name="pkg.callee[usr]", reference_file="pkg.cpp", reference_start_line=50),
    )

    [refreshed] = refresh_edges_from_calls([relation], lambda _s, _t: [cpp_call], tmp_path)

    assert refreshed.all_edges == [edge]
    assert refreshed.key_edges == [edge]


def test_refresh_follows_a_lone_same_named_call_to_its_new_file(tmp_path):
    edge = RelationEdge(
        source=SourceCodeReference(qualified_name="pkg.caller", reference_file="old.py", reference_start_line=1),
        target=SourceCodeReference(qualified_name="pkg.callee", reference_file="old.py", reference_start_line=5),
    )
    relation = Relation(relation="calls", src_name="A", dst_name="B", all_edges=[edge])
    moved_call = RelationEdge(
        source=SourceCodeReference(qualified_name="pkg.caller", reference_file="new.py", reference_start_line=40),
        target=SourceCodeReference(qualified_name="pkg.callee", reference_file="new.py", reference_start_line=50),
    )

    [refreshed] = refresh_edges_from_calls([relation], lambda _s, _t: [moved_call], tmp_path)

    assert refreshed.all_edges[0].source.reference_file == "new.py"
    assert refreshed.all_edges[0].source.reference_start_line == 40


def test_refresh_follows_a_moved_source_whose_unchanged_target_is_an_alias(tmp_path):
    # ns.Engine.run moved from old.cpp to new.cpp; the target keeps its indexed alias in parser.cpp.
    edge = RelationEdge(
        source=SourceCodeReference(qualified_name="ns.Engine.run", reference_file="old.cpp", reference_start_line=1),
        target=SourceCodeReference(qualified_name="Parser.parse", reference_file="parser.cpp", reference_start_line=5),
    )
    relation = Relation(relation="calls", src_name="A", dst_name="B", all_edges=[edge], key_edges=[edge])
    live_call = RelationEdge(
        source=SourceCodeReference(qualified_name="ns.Engine.run", reference_file="new.cpp", reference_start_line=40),
        target=SourceCodeReference(
            qualified_name="ns.Parser.parse", reference_file="parser.cpp", reference_start_line=50
        ),
    )

    [refreshed] = refresh_edges_from_calls([relation], lambda _s, _t: [live_call], tmp_path)

    for edges in (refreshed.all_edges, refreshed.key_edges):
        [moved] = edges
        assert (moved.source.qualified_name, moved.source.reference_file) == ("ns.Engine.run", "new.cpp")
        assert (moved.target.qualified_name, moved.target.reference_file) == ("Parser.parse", "parser.cpp")
        assert moved.source.reference_start_line == 40


def test_refresh_ignores_a_lone_call_that_moves_an_aliased_endpoint(tmp_path):
    # The alias Parser.parse is indexed in parser.cpp only; citing it in another file cannot be saved.
    edge = RelationEdge(
        source=SourceCodeReference(qualified_name="ns.Engine.run", reference_file="engine.cpp", reference_start_line=1),
        target=SourceCodeReference(qualified_name="Parser.parse", reference_file="parser.cpp", reference_start_line=5),
    )
    relation = Relation(relation="calls", src_name="A", dst_name="B", all_edges=[edge])
    live_call = RelationEdge(
        source=SourceCodeReference(qualified_name="ns.Engine.run", reference_file="engine.cpp", reference_start_line=9),
        target=SourceCodeReference(
            qualified_name="ns.Parser.parse", reference_file="other.cpp", reference_start_line=50
        ),
    )

    [refreshed] = refresh_edges_from_calls([relation], lambda _s, _t: [live_call], tmp_path)

    assert refreshed.all_edges == [edge]


def test_rebind_retained_alias_edge_to_the_indexed_spelling(tmp_path):
    # A stored edge cites the C++ alias Engine.run; the component now indexes ns.Engine.run.
    edge = RelationEdge(
        source=SourceCodeReference(qualified_name="Engine.run", reference_file="engine.cpp", reference_start_line=1),
        target=SourceCodeReference(qualified_name="Parser.parse", reference_file="parser.cpp", reference_start_line=5),
    )
    relation = Relation(relation="calls", src_name="A", dst_name="B", all_edges=[edge], key_edges=[edge])
    ownership = ComponentOwnershipIndex.from_node_owners({"ns.Engine.run": "1", "Parser.parse": "2"})
    live_call = RelationEdge(
        source=SourceCodeReference(qualified_name="ns.Engine.run", reference_file="engine.cpp", reference_start_line=9),
        target=SourceCodeReference(qualified_name="Parser.parse", reference_file="parser.cpp", reference_start_line=20),
    )

    [rebound] = rebind_edges_to_indexed_names([relation], ownership.indexed_name)
    [refreshed] = refresh_edges_from_calls([rebound], lambda _s, _t: [live_call], tmp_path)

    for edges in (refreshed.all_edges, refreshed.key_edges):
        assert [(e.source.qualified_name, e.target.qualified_name) for e in edges] == [
            ("ns.Engine.run", "Parser.parse")
        ]
    assert refreshed.all_edges[0].source.reference_start_line == 9


def test_rebind_keeps_an_exactly_indexed_name():
    edge = RelationEdge(
        source=SourceCodeReference(qualified_name="pkg.caller", reference_file="pkg.py"),
        target=SourceCodeReference(qualified_name="a.run", reference_file="pkg.py"),
    )
    relation = Relation(relation="calls", src_name="A", dst_name="B", all_edges=[edge])
    ownership = ComponentOwnershipIndex.from_node_owners(
        {"pkg.caller": "1", "x.pkg.caller": "1", "a.run": "2", "b.run": "2"}
    )

    [rebound] = rebind_edges_to_indexed_names([relation], ownership.indexed_name)

    assert rebound.all_edges == [edge]


def test_rebind_drops_an_alias_matching_several_spellings_of_one_owner():
    # run matches a.run and b.run, both owned by component 2: the owner is unique but the
    # spelling is not, so analysis.json could not cite the edge.
    edge = RelationEdge(
        source=SourceCodeReference(qualified_name="pkg.caller", reference_file="pkg.py"),
        target=SourceCodeReference(qualified_name="run", reference_file="pkg.py"),
    )
    relation = Relation(relation="calls", src_name="A", dst_name="B", all_edges=[edge], key_edges=[edge])
    ownership = ComponentOwnershipIndex.from_node_owners({"pkg.caller": "1", "a.run": "2", "b.run": "2"})
    assert ownership.owner_of(edge.target) == "2"

    [rebound] = rebind_edges_to_indexed_names([relation], ownership.indexed_name)

    assert rebound.all_edges == []
    assert rebound.key_edges == []


def _changed_edge(source: str, target: str) -> RelationEdge:
    return RelationEdge(
        source=SourceCodeReference(qualified_name=source),
        target=SourceCodeReference(qualified_name=target),
    )


def _located_edge(source_file: str, target_file: str, line: int) -> RelationEdge:
    return RelationEdge(
        source=SourceCodeReference(
            qualified_name="pkg.caller", reference_file=source_file, reference_start_line=line, reference_end_line=line
        ),
        target=SourceCodeReference(
            qualified_name="other.target",
            reference_file=target_file,
            reference_start_line=line,
            reference_end_line=line,
        ),
    )

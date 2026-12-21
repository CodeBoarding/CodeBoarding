"""Tests for static_analyzer.engine.edge_builder — both strategies and helpers."""

import re
from pathlib import Path

import pytest
from unittest.mock import MagicMock, patch

from static_analyzer.engine.edge_builder import (
    DispatchIndex,
    EdgeMap,
    SymbolIndex,
    _is_valid_edge,
    _build_dispatch_index,
    _constructor_called,
    _override_targets,
    _parameter_count,
    build_edges_via_definitions,
)
from static_analyzer.config import NodeType
from static_analyzer.engine.edge_build_context import EdgeBuildContext
from static_analyzer.engine.models import CallSite, SymbolInfo
from static_analyzer.engine.source_inspector import SourceInspector
from static_analyzer.engine.symbol_table import SymbolTable
from static_analyzer.exceptions import StaticAnalysisFatalError
from static_analyzer.graph_definitions import IMPLEMENTATION, MEMBER_READ, OVERRIDE, RECEIVER

from static_analyzer.engine.adapters.kotlin_adapter import KotlinAdapter
from tests.static_analyzer.test_call_graph_builder import _TestAdapter


class _DefinitionsTestAdapter(_TestAdapter):
    @property
    def resolves_method_groups(self) -> bool:
        return True


class _DispatchingTestAdapter(_TestAdapter):
    @property
    def expands_virtual_dispatch(self) -> bool:
        return True


class _IndexingTestAdapter(_TestAdapter):
    @property
    def search_index_timeout(self) -> int | None:
        return 600


def _make_lsp() -> MagicMock:
    """One result list per query, the shape ``_send_batch`` guarantees its callers."""
    lsp = MagicMock()
    lsp.send_definition_batch.side_effect = lambda queries: [[] for _ in queries]
    lsp.send_implementation_batch.side_effect = lambda queries, **_: [[] for _ in queries]
    return lsp


def _make_ctx(lsp: MagicMock | None = None) -> tuple[EdgeBuildContext, _TestAdapter]:
    adapter = _TestAdapter()
    if lsp is None:
        lsp = _make_lsp()
    ctx = EdgeBuildContext(lsp, SymbolTable(adapter), SourceInspector())
    return ctx, adapter


def _sym(
    name: str,
    qname: str,
    kind: int,
    path: str,
    start_line: int,
    start_char: int = 0,
    end_line: int | None = None,
    end_char: int = 100,
    parent_chain: list[tuple[str, int]] | None = None,
) -> SymbolInfo:
    return SymbolInfo(
        name=name,
        qualified_name=qname,
        kind=kind,
        file_path=Path(path),
        start_line=start_line,
        start_char=start_char,
        end_line=end_line if end_line is not None else start_line + 10,
        end_char=end_char,
        parent_chain=parent_chain or [],
    )


# ---------------------------------------------------------------------------
# _is_valid_edge
# ---------------------------------------------------------------------------


ADAPTER = _TestAdapter()
KOTLIN = KotlinAdapter()


class TestIsValidEdge:
    def test_valid_edge(self):
        a = _sym("foo", "a.foo", NodeType.FUNCTION, "/p/a.py", 0)
        b = _sym("bar", "a.bar", NodeType.FUNCTION, "/p/a.py", 20)
        assert _is_valid_edge(ADAPTER, a, b) is True

    def test_rejects_same_name(self):
        a = _sym("foo", "a.foo", NodeType.FUNCTION, "/p/a.py", 0)
        assert _is_valid_edge(ADAPTER, a, a) is False

    def test_rejects_child_of_caller(self):
        parent = _sym("Cls", "a.Cls", NodeType.CLASS, "/p/a.py", 0, end_line=20)
        child = _sym("method", "a.Cls.method", NodeType.METHOD, "/p/a.py", 5, parent_chain=[("Cls", NodeType.CLASS)])
        assert _is_valid_edge(ADAPTER, parent, child) is False

    def test_rejects_parent_of_target(self):
        child = _sym("method", "a.Cls.method", NodeType.METHOD, "/p/a.py", 5, parent_chain=[("Cls", NodeType.CLASS)])
        parent = _sym("Cls", "a.Cls", NodeType.CLASS, "/p/a.py", 0, end_line=20)
        assert _is_valid_edge(ADAPTER, child, parent) is False

    def test_keeps_a_kotlin_file_level_sibling_whose_name_only_looks_nested(self):
        """Why: Kotlin names ``Api.kt``'s ``class Api`` after the file, so the file's other
        top-level declarations read as its members although they are written beside it."""
        api = _sym("Api", "src.Api", NodeType.CLASS, "/p/Api.kt", 2, 0, end_line=8, end_char=1)
        cache = _sym("Cache", "src.Api.Cache", NodeType.CLASS, "/p/Api.kt", 10, 0, end_line=12, end_char=1)
        assert _is_valid_edge(KOTLIN, api, cache) is True
        constructor = _sym(
            "Cache",
            "src.Api.Cache.Cache()",
            NodeType.CONSTRUCTOR,
            "/p/Api.kt",
            10,
            0,
            end_line=10,
            end_char=40,
            parent_chain=[("Cache", NodeType.CLASS)],
        )
        assert _is_valid_edge(KOTLIN, api, constructor) is True

    def test_other_languages_never_read_a_nested_name_as_declared_apart(self):
        """Why: elsewhere a short or missing range and parent chain must not turn containment into an edge."""
        cls = _sym("Cls", "a.Cls", NodeType.CLASS, "/p/a.py", 0, end_line=1)
        method = _sym("method", "a.Cls.method", NodeType.METHOD, "/p/a.py", 5)
        assert _is_valid_edge(ADAPTER, cls, method) is False
        assert _is_valid_edge(ADAPTER, method, cls) is False

    def test_rejects_a_member_written_in_another_file_of_its_class(self):
        cls = _sym("Cls", "a.Cls", NodeType.CLASS, "/p/a.cs", 0)
        part = _sym("method", "a.Cls.method", NodeType.METHOD, "/p/b.cs", 40, parent_chain=[("Cls", NodeType.CLASS)])
        assert _is_valid_edge(ADAPTER, cls, part) is False

    def test_rejects_a_member_even_where_the_server_gives_its_class_a_short_range(self):
        cls = _sym("Cls", "a.Cls", NodeType.CLASS, "/p/a.py", 0, end_line=1)
        method = _sym("method", "a.Cls.method", NodeType.METHOD, "/p/a.py", 5, parent_chain=[("Cls", NodeType.CLASS)])
        assert _is_valid_edge(ADAPTER, cls, method) is False

    def test_rejects_same_definition_location(self):
        a = _sym("foo", "a.foo", NodeType.FUNCTION, "/p/a.py", 10, 4)
        b = _sym("bar", "b.bar", NodeType.FUNCTION, "/p/a.py", 10, 4)
        assert _is_valid_edge(ADAPTER, a, b) is False

    def test_rejects_same_file_and_line(self):
        a = _sym("foo", "a.foo", NodeType.FUNCTION, "/p/a.py", 10, 0)
        b = _sym("bar", "a.bar", NodeType.FUNCTION, "/p/a.py", 10, 5)
        assert _is_valid_edge(ADAPTER, a, b) is False


# ---------------------------------------------------------------------------
# SymbolIndex.resolve
# ---------------------------------------------------------------------------


def _definition(path: str, line: int, char: int) -> dict:
    return {"uri": Path(path).as_uri(), "range": {"start": {"line": line, "character": char}}}


def _index(symbols: list[SymbolInfo], inspector: SourceInspector | None = None) -> SymbolIndex:
    table = SymbolTable(_TestAdapter())
    for sym in symbols:
        table.symbols[sym.qualified_name] = sym
    return SymbolIndex(table, inspector or SourceInspector())


class TestSymbolIndexResolve:
    def test_an_overload_signature_resolves_to_the_implementation_of_its_own_class(self, tmp_path: Path):
        f = tmp_path / "graph.ts"
        f.write_text(
            "class Node {\n  getModel(): number;\n  getModel(path?: string): number { return 1; }\n}\n"
            "class Edge {\n  getModel(path?: string): number { return 2; }\n}\n"
        )
        node = _sym("getModel", "graph.Node.getModel", NodeType.METHOD, str(f), 2, 2, 2, 46)
        edge = _sym("getModel", "graph.Edge.getModel", NodeType.METHOD, str(f), 5, 2, 5, 46)

        assert _index([node, edge]).resolve(_definition(str(f), 1, 2)) is node

    def test_a_name_bound_to_a_function_resolves_to_the_declaration_at_the_literal(self, tmp_path: Path):
        f = tmp_path / "panel.ts"
        f.write_text("var allocate = (Mod.allocate = function () {\n  return 0;\n});\n")
        literal = _sym("allocate", "panel.allocate.allocate", NodeType.FUNCTION, str(f), 0, 31, 2, 2)

        assert _index([literal]).resolve(_definition(str(f), 0, 20)) is literal

    def test_exact_match_with_location_format(self):
        sym = _sym("foo", "a.foo", NodeType.FUNCTION, "/p/a.py", 10, 4)
        assert _index([sym]).resolve(_definition("/p/a.py", 10, 4)) is sym

    def test_exact_match_with_location_link_format(self):
        sym = _sym("foo", "a.foo", NodeType.FUNCTION, "/p/a.py", 10, 4)
        result = _index([sym]).resolve(
            {
                "targetUri": Path("/p/a.py").as_uri(),
                "targetSelectionRange": {"start": {"line": 10, "character": 4}},
            }
        )
        assert result is sym

    def test_a_parameter_on_the_declaration_line_is_not_the_declaration(self, tmp_path: Path):
        source = tmp_path / "a.ts"
        source.write_text("export class Box { hold(item: string) {} }\n")
        method = _sym("hold", "a.Box.hold", NodeType.METHOD, str(source), 0, 19, 0, 41)
        box = _sym("Box", "a.Box", NodeType.CLASS, str(source), 0, 13, 0, 42)
        assert _index([box, method]).resolve(_definition(str(source), 0, 24)) is None

    def test_symbol_whose_declaration_ends_above_the_position_is_not_a_match(self, tmp_path: Path):
        source = tmp_path / "a.py"
        source.write_text("def head():\n    pass\n\n\ndef tail():\n    pass\n")
        head = _sym("head", "a.head", NodeType.FUNCTION, str(source), 0, 4, 1, 8)
        assert _index([head]).resolve(_definition(str(source), 4, 4)) is None

    def test_parameter_line_does_not_bind_to_the_neighbouring_function(self, tmp_path: Path):
        source = tmp_path / "handlers.py"
        source.write_text("def handle(\n    payload,\n):\n    return payload\n")
        function = _sym("handle", "handlers.handle", NodeType.FUNCTION, str(source), 0, 4, 3, 18)
        assert _index([function]).resolve(_definition(str(source), 1, 4)) is None

    def test_local_variable_line_does_not_bind_to_the_neighbouring_function(self, tmp_path: Path):
        source = tmp_path / "calc.py"
        source.write_text("def total(items):\n    subtotal = 0\n    return subtotal\n")
        function = _sym("total", "calc.total", NodeType.FUNCTION, str(source), 0, 4, 2, 20)
        assert _index([function]).resolve(_definition(str(source), 1, 4)) is None

    def test_a_parameter_named_like_a_declaration_is_not_it(self, tmp_path: Path):
        source = tmp_path / "render.py"
        source.write_text("def render(graph):\n    return graph\n\n\ndef graph():\n    return 1\n")
        function = _sym("graph", "render.graph", NodeType.FUNCTION, str(source), 4, 4, 5, 12)
        assert _index([function]).resolve(_definition(str(source), 0, 11)) is None

    def test_import_line_does_not_bind_to_the_neighbouring_function(self, tmp_path: Path):
        source = tmp_path / "app.py"
        source.write_text("from lib import helper\n\n\ndef run():\n    return helper()\n")
        function = _sym("run", "app.run", NodeType.FUNCTION, str(source), 3, 4, 4, 20)
        assert _index([function]).resolve(_definition(str(source), 0, 16)) is None

    def test_overload_signature_resolves_to_the_sole_declaration_of_that_name(self, tmp_path: Path):
        source = tmp_path / "teams.ts"
        source.write_text(
            "export function getTeams(id: string): Team[];\n"
            "export function getTeams(id: number): Team[];\n"
            "export function getTeams(id: unknown): Team[] {\n  return [];\n}\n"
        )
        implementation = _sym("getTeams", "teams.getTeams", NodeType.FUNCTION, str(source), 2, 16, 4, 1)
        assert _index([implementation]).resolve(_definition(str(source), 0, 16)) is implementation

    def test_a_signature_resolves_to_the_implementation_below_it_not_a_namesake(self, tmp_path: Path):
        source = tmp_path / "teams.ts"
        source.write_text(
            "export function getTeams(id: string): Team[];\n"
            "export function getTeams() {}\n"
            "class Api { getTeams() {} }\n"
        )
        free = _sym("getTeams", "teams.getTeams", NodeType.FUNCTION, str(source), 1, 16, 1, 29)
        method = _sym("getTeams", "teams.Api.getTeams", NodeType.METHOD, str(source), 2, 12, 2, 26)
        assert _index([free, method]).resolve(_definition(str(source), 0, 16)) is free

    def test_two_declarations_of_a_name_declared_where_no_implementation_follows_are_ambiguous(self, tmp_path: Path):
        source = tmp_path / "teams.ts"
        source.write_text(
            "function getTeams() {}\nclass Api { getTeams() {} }\ndeclare const x: { getTeams(): void };\n"
        )
        free = _sym("getTeams", "teams.getTeams", NodeType.FUNCTION, str(source), 0, 9, 0, 22)
        method = _sym("getTeams", "teams.Api.getTeams", NodeType.METHOD, str(source), 1, 12, 1, 26)
        assert _index([free, method]).resolve(_definition(str(source), 2, 19)) is None

    def test_dual_registration_at_one_position_is_one_declaration(self, tmp_path: Path):
        source = tmp_path / "teams.ts"
        source.write_text("export function getTeams(id: string): Team[];\nexport function getTeams() {}\n")
        short = _sym("getTeams", "teams.getTeams", NodeType.FUNCTION, str(source), 1, 16, 1, 29)
        long = _sym("getTeams", "teams.index.getTeams", NodeType.FUNCTION, str(source), 1, 16, 1, 29)
        assert _index([short, long]).resolve(_definition(str(source), 0, 16)) is long

    def test_name_at_definition_only_considers_callables_and_classes(self, tmp_path: Path):
        source = tmp_path / "config.py"
        source.write_text("DEBUG = True\n\n\nDEBUG = False\n")
        first = _sym("DEBUG", "config.DEBUG", NodeType.CONSTANT, str(source), 0, 0, 0, 5)
        assert _index([first]).resolve(_definition(str(source), 3, 0)) is None

    def test_adjacent_line_is_no_longer_a_match(self, tmp_path: Path):
        source = tmp_path / "a.py"
        source.write_text("@decorator\ndef foo():\n    pass\n")
        sym = _sym("foo", "a.foo", NodeType.FUNCTION, str(source), 1, 4, 2, 8)
        assert _index([sym]).resolve(_definition(str(source), 0, 0)) is None

    def test_annotation_line_above_a_method_still_resolves_by_name(self, tmp_path: Path):
        source = tmp_path / "Service.java"
        source.write_text("class Service {\n  @Override\n  public void run() {}\n}\n")
        method = _sym("run()", "Service.run()", NodeType.METHOD, str(source), 2, 14, 2, 22)
        assert _index([method]).resolve(_definition(str(source), 2, 14)) is method

    def test_returns_none_for_invalid_uri(self):
        assert _index([]).resolve({"uri": "invalid-uri", "range": {"start": {"line": 0, "character": 0}}}) is None

    def test_returns_none_for_missing_position(self):
        assert _index([]).resolve({"uri": Path("/p/a.py").as_uri(), "range": {}}) is None


# ---------------------------------------------------------------------------
# build_edges_via_definitions
# ---------------------------------------------------------------------------


class TestBuildEdgesViaDefinitions:
    def test_resolves_call_site_to_edge(self, tmp_path: Path):
        """Definition query resolves a call site -> produces an edge."""
        lsp = _make_lsp()
        ctx, adapter = _make_ctx(lsp)
        st = ctx.symbol_table

        src = tmp_path / "app.py"
        src.write_text("def main():\n    helper()\n\ndef helper():\n    pass\n")

        caller = _sym("main", "app.main", NodeType.FUNCTION, str(src), 0, 4, 1)
        callee = _sym("helper", "app.helper", NodeType.FUNCTION, str(src), 3, 4, 4)
        st._symbols["app.main"] = caller
        st._symbols["app.helper"] = callee
        st._file_symbols[str(src)] = [caller, callee]
        st._primary_file_symbols[str(src)] = [caller, callee]
        st.build_indices()

        # Call sites: main( at (0,4), helper( at (1,4), helper( def at (3,4)
        # helper( at (1,4) resolves to callee at (3,4)
        def def_batch(queries: list) -> list:
            return [
                (
                    [{"uri": src.as_uri(), "range": {"start": {"line": 3, "character": 4}}}]
                    if line == 1 and col == 4
                    else []
                )
                for _, line, col in queries
            ]

        lsp.send_definition_batch.side_effect = def_batch

        edges = build_edges_via_definitions(adapter, ctx, [src])
        assert ("app.main", "app.helper") in edges

    def test_a_definition_in_a_file_this_engine_never_named_is_kept_for_the_merge(self, tmp_path: Path):
        lsp = _make_lsp()
        ctx, adapter = _make_ctx(lsp)
        st = ctx.symbol_table

        src = tmp_path / "modules" / "app.py"
        src.parent.mkdir()
        src.write_text("def main():\n    helper()\n")
        other = tmp_path / "framework" / "lib.py"

        caller = _sym("main", "app.main", NodeType.FUNCTION, str(src), 0, 4, 1)
        st._symbols["app.main"] = caller
        st._file_symbols[str(src)] = [caller]
        st._primary_file_symbols[str(src)] = [caller]
        st.build_indices()

        lsp.send_definition_batch.side_effect = lambda queries: [
            [{"uri": other.as_uri(), "range": {"start": {"line": 7, "character": 4}}}] if line == 1 else []
            for _, line, _ in queries
        ]

        edges = build_edges_via_definitions(adapter, ctx, [src])

        assert edges == {}
        assert [(s.caller, s.file, s.line, s.character, s.kind) for s in ctx.external_call_sites] == [
            ("app.main", str(other), 7, 4, "call")
        ]
        assert (ctx.external_call_sites[0].call_site.line, ctx.external_call_sites[0].call_site.column) == (2, 5)

    def _main_calls_helper(self, ctx: EdgeBuildContext, lsp: MagicMock, tmp_path: Path) -> Path:
        st = ctx.symbol_table
        src = tmp_path / "app.py"
        src.write_text("def main():\n    helper()\n\ndef helper():\n    pass\n")
        caller = _sym("main", "app.main", NodeType.FUNCTION, str(src), 0, 4, 1)
        callee = _sym("helper", "app.helper", NodeType.FUNCTION, str(src), 3, 4, 4)
        st._symbols["app.main"] = caller
        st._symbols["app.helper"] = callee
        st._file_symbols[str(src)] = [caller, callee]
        st._primary_file_symbols[str(src)] = [caller, callee]
        st.build_indices()
        lsp.send_definition_batch.side_effect = lambda queries: [
            [{"uri": src.as_uri(), "range": {"start": {"line": 3, "character": 4}}}] if (line, col) == (1, 4) else []
            for _, line, col in queries
        ]
        return src

    def test_an_implementation_in_a_file_this_engine_never_named_is_kept_for_the_merge(self, tmp_path: Path):
        lsp = _make_lsp()
        ctx, adapter = _make_ctx(lsp)
        src = self._main_calls_helper(ctx, lsp, tmp_path)
        other = tmp_path / "plugins" / "impl.py"
        lsp.send_implementation_batch.side_effect = lambda queries, **_: [
            [{"uri": other.as_uri(), "range": {"start": {"line": 2, "character": 4}}}] for _ in queries
        ]

        build_edges_via_definitions(adapter, ctx, [src])

        assert [(s.caller, s.file, s.line, s.character, s.kind) for s in ctx.external_call_sites] == [
            ("app.main", str(other), 2, 4, IMPLEMENTATION)
        ]

    def test_a_dispatched_call_is_kept_for_the_overrides_other_files_declare(self, tmp_path: Path):
        """The dispatch index reads inheritance from these files alone."""
        lsp = _make_lsp()
        ctx, _ = _make_ctx(lsp)
        src = self._main_calls_helper(ctx, lsp, tmp_path)

        build_edges_via_definitions(_DispatchingTestAdapter(), ctx, [src])

        assert [(s.caller, s.kind, s.member) for s in ctx.external_call_sites] == [("app.main", OVERRIDE, "app.helper")]

    def test_a_receiver_in_a_file_this_engine_never_named_is_kept_for_the_merge(self, tmp_path: Path):
        lsp = _make_lsp()
        ctx, adapter = _make_ctx(lsp)
        st = ctx.symbol_table
        src = tmp_path / "app.ts"
        src.write_text("export function run() {\n    log.warn('x');\n}\n")
        other = tmp_path / "log.ts"
        caller = _sym("run", "app.run", NodeType.FUNCTION, str(src), 0, 16, 2)
        st._symbols["app.run"] = caller
        st._file_symbols[str(src)] = [caller]
        st._primary_file_symbols[str(src)] = [caller]
        st.build_indices()
        lsp.send_definition_batch.side_effect = lambda queries: [
            [{"uri": other.as_uri(), "range": {"start": {"line": 0, "character": 13}}}] if col == 4 else []
            for _, _line, col in queries
        ]

        build_edges_via_definitions(adapter, ctx, [src])

        receivers = [
            (s.caller, s.file, s.line, s.character, s.member) for s in ctx.external_call_sites if s.kind == RECEIVER
        ]
        assert receivers == [("app.run", str(other), 0, 13, "warn")]

    @pytest.mark.parametrize("known", [False, True])
    def test_a_member_read_is_probed_under_a_name_a_known_declaration_holds(self, tmp_path: Path, known: bool):
        """A warm start reads only the changed files; the getter is known from the cached graph."""
        lsp = _make_lsp()
        ctx, _ = _make_ctx(lsp)
        st = ctx.symbol_table
        src = tmp_path / "app.ts"
        src.write_text("export function run(box) {\n    const total = box.size + 1;\n    return total;\n}\n")
        other = tmp_path / "box.ts"
        caller = _sym("run", "app.run", NodeType.FUNCTION, str(src), 0, 16, 3)
        st._symbols["app.run"] = caller
        st._file_symbols[str(src)] = [caller]
        st._primary_file_symbols[str(src)] = [caller]
        if known:
            st.register_known([_sym("size", "box.Box.size", NodeType.METHOD, str(other), 1, 6, 3)])
        st.build_indices()
        lsp.send_definition_batch.side_effect = lambda queries: [
            [{"uri": other.as_uri(), "range": {"start": {"line": 1, "character": 6}}}] for _ in queries
        ]

        edges = build_edges_via_definitions(_DefinitionsTestAdapter(), ctx, [src])

        assert (("app.run", "box.Box.size") in edges) is known
        assert not any(site.kind == MEMBER_READ for site in ctx.external_call_sites)

    def test_a_call_into_a_known_declaration_resolves_here_and_asks_for_its_implementations(self, tmp_path: Path):
        """The implementation query a full build sends for the declaration, sent by the warm start's own phase."""
        lsp = _make_lsp()
        ctx, adapter = _make_ctx(lsp)
        st = ctx.symbol_table
        src = tmp_path / "app.py"
        src.write_text("def main():\n    helper()\n")
        other = tmp_path / "lib.py"
        caller = _sym("main", "app.main", NodeType.FUNCTION, str(src), 0, 4, 1)
        st._symbols["app.main"] = caller
        st._file_symbols[str(src)] = [caller]
        st._primary_file_symbols[str(src)] = [caller]
        st.register_known([_sym("helper", "lib.helper", NodeType.FUNCTION, str(other), 3, 4, 4)])
        st.build_indices()
        lsp.send_definition_batch.side_effect = lambda queries: [
            [{"uri": other.as_uri(), "range": {"start": {"line": 3, "character": 4}}}] if (line, col) == (1, 4) else []
            for _, line, col in queries
        ]

        edges = build_edges_via_definitions(adapter, ctx, [src])

        asked = [query for call in lsp.send_implementation_batch.call_args_list for query in call.args[0]]
        assert ("app.main", "lib.helper") in edges
        assert asked == [(other, 3, 4)]
        assert ctx.external_call_sites == []

    def test_no_call_sites_produces_empty(self, tmp_path: Path):
        """File with no call sites produces no edges."""
        lsp = _make_lsp()
        ctx, adapter = _make_ctx(lsp)

        src = tmp_path / "empty.py"
        src.write_text("# just a comment\n")

        edges = build_edges_via_definitions(adapter, ctx, [src])
        assert len(edges) == 0

    def test_a_failed_definition_batch_fails_the_build(self, tmp_path: Path):
        """Continuing would cache a graph missing every edge the batch would have named."""
        lsp = _make_lsp()
        ctx, adapter = _make_ctx(lsp)
        st = ctx.symbol_table

        src = tmp_path / "app.py"
        src.write_text("def main():\n    helper()\n")

        caller = _sym("main", "app.main", NodeType.FUNCTION, str(src), 0, 4, 1)
        st._symbols["app.main"] = caller
        st._file_symbols[str(src)] = [caller]
        st._primary_file_symbols[str(src)] = [caller]
        st.build_indices()

        lsp.send_definition_batch.side_effect = StaticAnalysisFatalError("2 of 2 requests went unanswered")

        with pytest.raises(StaticAnalysisFatalError, match="unanswered"):
            build_edges_via_definitions(adapter, ctx, [src])

    def test_constructor_adds_parent_class_edge(self, tmp_path: Path):
        """When definition resolves to a constructor, also adds edge to parent class."""
        lsp = _make_lsp()
        ctx, adapter = _make_ctx(lsp)
        st = ctx.symbol_table

        src = tmp_path / "app.py"
        src.write_text("def main():\n    Dog()\n\nclass Dog:\n    def __init__(self):\n        pass\n")

        caller = _sym("main", "app.main", NodeType.FUNCTION, str(src), 0, 4, 1)
        cls = _sym("Dog", "app.Dog", NodeType.CLASS, str(src), 3, 6, 5)
        ctor = _sym(
            "__init__",
            "app.Dog.__init__",
            NodeType.CONSTRUCTOR,
            str(src),
            4,
            8,
            5,
            parent_chain=[("Dog", NodeType.CLASS)],
        )
        st._symbols["app.main"] = caller
        st._symbols["app.Dog"] = cls
        st._symbols["app.Dog.__init__"] = ctor
        st._file_symbols[str(src)] = [caller, cls, ctor]
        st._primary_file_symbols[str(src)] = [caller, cls, ctor]
        st.build_indices()

        # Dog( at (1,4) resolves to __init__ at (4,8); other sites resolve to nothing
        def def_batch(queries: list) -> list:
            return [
                (
                    [{"uri": src.as_uri(), "range": {"start": {"line": 4, "character": 8}}}]
                    if line == 1 and col == 4
                    else []
                )
                for _, line, col in queries
            ]

        lsp.send_definition_batch.side_effect = def_batch

        edges = build_edges_via_definitions(adapter, ctx, [src])
        assert ("app.main", "app.Dog.__init__") in edges
        assert ("app.main", "app.Dog") in edges

    def test_implementation_queries_for_polymorphism(self, tmp_path: Path):
        """Implementation queries add edges for polymorphic dispatch."""
        lsp = _make_lsp()
        ctx, adapter = _make_ctx(lsp)
        st = ctx.symbol_table

        src = tmp_path / "app.py"
        src.write_text("def main():\n    speak()\n\ndef speak():\n    pass\n\ndef dog_speak():\n    pass\n")

        caller = _sym("main", "app.main", NodeType.FUNCTION, str(src), 0, 4, 1)
        target = _sym("speak", "app.speak", NodeType.METHOD, str(src), 3, 4, 4)
        impl = _sym("dog_speak", "app.dog_speak", NodeType.METHOD, str(src), 6, 4, 7)
        st._symbols["app.main"] = caller
        st._symbols["app.speak"] = target
        st._symbols["app.dog_speak"] = impl
        st._file_symbols[str(src)] = [caller, target, impl]
        st._primary_file_symbols[str(src)] = [caller, target, impl]
        st.build_indices()

        # speak( at (1,4) resolves to speak def at (3,4); others to nothing
        def def_batch(queries: list) -> list:
            return [
                (
                    [{"uri": src.as_uri(), "range": {"start": {"line": 3, "character": 4}}}]
                    if line == 1 and col == 4
                    else []
                )
                for _, line, col in queries
            ]

        lsp.send_definition_batch.side_effect = def_batch
        # Implementation for speak resolves to dog_speak
        lsp.send_implementation_batch.side_effect = lambda queries, **_: [
            [{"uri": src.as_uri(), "range": {"start": {"line": 6, "character": 4}}}] for _ in queries
        ]

        edges = build_edges_via_definitions(adapter, ctx, [src])
        assert ("app.main", "app.speak") in edges
        assert ("app.main", "app.dog_speak") in edges

    def test_a_server_that_indexes_on_its_first_search_gets_it_alone_with_time_to_index(self, tmp_path: Path):
        """JDTLS builds its search index on the first search; on JabRef that outlasted a round's timeout."""
        lsp = _make_lsp()
        ctx, _ = _make_ctx(lsp)
        adapter = _IndexingTestAdapter()
        st = ctx.symbol_table

        src = tmp_path / "app.py"
        src.write_text("def main():\n    speak()\n    bark()\n\ndef speak():\n    pass\n\ndef bark():\n    pass\n")

        caller = _sym("main", "app.main", NodeType.FUNCTION, str(src), 0, 4, 2)
        speak = _sym("speak", "app.speak", NodeType.METHOD, str(src), 4, 4, 5)
        bark = _sym("bark", "app.bark", NodeType.METHOD, str(src), 7, 4, 8)
        for sym in (caller, speak, bark):
            st._symbols[sym.qualified_name] = sym
        st._file_symbols[str(src)] = [caller, speak, bark]
        st._primary_file_symbols[str(src)] = [caller, speak, bark]
        st.build_indices()

        declared_at = {(1, 4): 4, (2, 4): 7}

        def def_batch(queries: list) -> list:
            return [
                (
                    [{"uri": src.as_uri(), "range": {"start": {"line": declared_at[(line, col)], "character": 4}}}]
                    if (line, col) in declared_at
                    else []
                )
                for _, line, col in queries
            ]

        lsp.send_definition_batch.side_effect = def_batch

        build_edges_via_definitions(adapter, ctx, [src])

        rounds = [(len(call.args[0]), call.kwargs["timeout"]) for call in lsp.send_implementation_batch.call_args_list]
        assert rounds == [(1, 600), (1, None)]

    def test_a_failed_implementation_batch_fails_the_build(self, tmp_path: Path):
        lsp = _make_lsp()
        ctx, adapter = _make_ctx(lsp)
        st = ctx.symbol_table

        src = tmp_path / "app.py"
        src.write_text("def main():\n    speak()\n\ndef speak():\n    pass\n")

        caller = _sym("main", "app.main", NodeType.FUNCTION, str(src), 0, 4, 1)
        target = _sym("speak", "app.speak", NodeType.METHOD, str(src), 3, 4, 4)
        st._symbols["app.main"] = caller
        st._symbols["app.speak"] = target
        st._file_symbols[str(src)] = [caller, target]
        st._primary_file_symbols[str(src)] = [caller, target]
        st.build_indices()

        # speak( at (1,4) resolves to speak def at (3,4)
        def def_batch(queries: list) -> list:
            return [
                (
                    [{"uri": src.as_uri(), "range": {"start": {"line": 3, "character": 4}}}]
                    if line == 1 and col == 4
                    else []
                )
                for _, line, col in queries
            ]

        lsp.send_definition_batch.side_effect = def_batch
        lsp.send_implementation_batch.side_effect = StaticAnalysisFatalError("1 of 1 requests went unanswered")

        with pytest.raises(StaticAnalysisFatalError, match="unanswered"):
            build_edges_via_definitions(adapter, ctx, [src])


# ---------------------------------------------------------------------------
# Generic call shapes: function-valued targets and the receiver fallback
# ---------------------------------------------------------------------------


def _definitions_ctx(lsp: MagicMock) -> tuple[EdgeBuildContext, _DefinitionsTestAdapter]:
    adapter = _DefinitionsTestAdapter()
    return EdgeBuildContext(lsp, SymbolTable(adapter), SourceInspector()), adapter


def _declared_at(
    source: str, symbols: list[tuple[str, str, NodeType]]
) -> list[tuple[tuple[str, str, NodeType], tuple[int, int]]]:
    """Each symbol with the position of its name in *source*, where a server puts it.

    A member is looked for inside its parent, by its full name, else by its bare name: a server
    may leave out what source writes, such as a parameter's attribute.
    """
    found: dict[str, int] = {}
    placed = []
    for name, qname, kind in symbols:
        parent, _, _ = qname.rpartition(".")
        keyword = r"(?:class|struct|interface)\s+" if kind in (NodeType.CLASS, NodeType.INTERFACE) else r"void\s+"
        bare = name.split("(", 1)[0].split("<", 1)[0]
        start = found.get(parent, 0)
        match = re.compile(keyword + "(" + re.escape(name) + r")(?![\w<])").search(source, start) or re.compile(
            keyword + "(" + re.escape(bare) + r")\b"
        ).search(source, start)
        assert match is not None, name
        found[qname] = offset = match.start(1)
        line = source.count("\n", 0, offset)
        placed.append(((name, qname, kind), (line, offset - (source.rfind("\n", 0, offset) + 1))))
    return placed


def _register(ctx: EdgeBuildContext, path: Path, symbols: list[SymbolInfo]) -> None:
    st = ctx.symbol_table
    for sym in symbols:
        st._symbols[sym.qualified_name] = sym
    st._file_symbols[str(path)] = symbols
    st._primary_file_symbols[str(path)] = symbols
    st.build_indices()


def _answer(lsp: MagicMock, answers: dict[tuple[int, int], tuple[int, int]], path: Path) -> None:
    """Resolve each queried position to the declaration position it maps to."""

    def batch(queries: list) -> list:
        return [
            (
                [{"uri": path.as_uri(), "range": {"start": {"line": at[0], "character": at[1]}}}]
                if (at := answers.get((line, col))) is not None
                else []
            )
            for _, line, col in queries
        ]

    lsp.send_definition_batch.side_effect = batch


class TestFunctionValuedTargets:
    def test_a_callback_bound_to_a_const_is_a_method_group_target(self, tmp_path: Path):
        lsp = _make_lsp()
        ctx, adapter = _definitions_ctx(lsp)
        src = tmp_path / "app.ts"
        src.write_text("const handler = () => 1;\n\nexport function run() {\n    subscribe(handler);\n}\n")

        run = _sym("run", "app.run", NodeType.FUNCTION, str(src), 2, 16, 4)
        handler = _sym("handler", "app.handler", NodeType.VARIABLE, str(src), 0, 6, 0, 23)
        _register(ctx, src, [run, handler])
        _answer(lsp, {(3, 14): (0, 6)}, src)

        assert ("app.run", "app.handler") in build_edges_via_definitions(adapter, ctx, [src])

    def test_a_constant_passed_as_an_argument_is_not_an_edge(self, tmp_path: Path):
        lsp = _make_lsp()
        ctx, adapter = _definitions_ctx(lsp)
        src = tmp_path / "app.ts"
        src.write_text("const LIMIT = 5;\n\nexport function run() {\n    subscribe(LIMIT);\n}\n")

        run = _sym("run", "app.run", NodeType.FUNCTION, str(src), 2, 16, 4)
        limit = _sym("LIMIT", "app.LIMIT", NodeType.VARIABLE, str(src), 0, 6, 0, 15)
        _register(ctx, src, [run, limit])
        _answer(lsp, {(3, 14): (0, 6)}, src)

        assert build_edges_via_definitions(adapter, ctx, [src]) == {}


class TestDispatchReadsKnownDeclarations:
    def test_a_subclass_known_only_from_the_cache_still_overrides(self, tmp_path: Path):
        """On a warm start the override lives in an unchanged file the build never opens."""
        base_file = tmp_path / "Base.cs"
        base_file.write_text('public class Base\n{\n    public virtual string Validate() => "";\n}\n')
        derived_file = tmp_path / "Derived.cs"
        derived_file.write_text('public class Derived : Base\n{\n    public override string Validate() => "x";\n}\n')
        ctx, adapter = _make_ctx()
        st = ctx.symbol_table
        base = _sym("Base", "Base", NodeType.CLASS, str(base_file), 0, 13, 3)
        st._symbols["Base"] = base
        st._file_symbols[str(base_file)] = [base]
        st._primary_file_symbols[str(base_file)] = [base]
        derived = _sym("Derived", "Derived", NodeType.CLASS, str(derived_file), 0, 13, 3)
        st.register_known([derived])

        dispatch = _build_dispatch_index(adapter, ctx, [base_file])

        assert dispatch.subclasses.get("Base") == [derived]


class TestOnlyDispatchedCallsExpand:
    def test_a_constructor_or_a_member_named_on_the_base_is_owed_no_implementation_query(self, tmp_path: Path):
        lsp = _make_lsp()
        ctx, adapter = _definitions_ctx(lsp)
        src = tmp_path / "app.ts"
        src.write_text(
            "class Model {\n"
            "  constructor() {}\n"
            '  describe() { return ""; }\n'
            "}\n"
            "class Series extends Model {\n"
            "  constructor() { super(); }\n"
            "  describe() { return super.describe(); }\n"
            "  show() { return this.describe(); }\n"
            "}\n"
        )
        model: list[tuple[str, int]] = [("Model", NodeType.CLASS)]
        series: list[tuple[str, int]] = [("Series", NodeType.CLASS)]
        _register(
            ctx,
            src,
            [
                _sym("Model", "app.Model", NodeType.CLASS, str(src), 0, 6, 3, 1),
                _sym("constructor", "app.Model.constructor", NodeType.CONSTRUCTOR, str(src), 1, 2, 1, 19, model),
                _sym("describe", "app.Model.describe", NodeType.METHOD, str(src), 2, 2, 2, 28, model),
                _sym("Series", "app.Series", NodeType.CLASS, str(src), 4, 6, 8, 1),
                _sym("constructor", "app.Series.constructor", NodeType.CONSTRUCTOR, str(src), 5, 2, 5, 29, series),
                _sym("describe", "app.Series.describe", NodeType.METHOD, str(src), 6, 2, 6, 42, series),
                _sym("show", "app.Series.show", NodeType.METHOD, str(src), 7, 2, 7, 37, series),
            ],
        )
        _answer(lsp, {(5, 18): (1, 2), (6, 28): (2, 2), (7, 23): (6, 2)}, src)

        edges = build_edges_via_definitions(adapter, ctx, [src])

        asked = {(line, col) for call in lsp.send_implementation_batch.call_args_list for _, line, col in call.args[0]}
        assert asked == {(6, 2)}
        assert ("app.Series.constructor", "app.Model.constructor") in edges
        assert ("app.Series.describe", "app.Model.describe") in edges


class TestCallsOnTheRunningObject:
    """``Destroy()`` inside ``Zap`` runs Zap's own chain, never a sibling's override."""

    _SOURCE = (
        "class Base\n"
        "{\n"
        "    public virtual void Destroy() { }\n"
        "}\n"
        "class Zap : Base\n"
        "{\n"
        "    void Tidy() { Destroy(); }\n"
        "    void Hit(Base other) { other.Destroy(); }\n"
        "}\n"
        "class Reflect : Base\n"
        "{\n"
        "    public override void Destroy() { }\n"
        "}\n"
    )

    def test_a_call_on_the_running_object_reaches_no_sibling_override(self, tmp_path: Path):
        edges, _ = self._build(tmp_path)

        assert ("Zap.Tidy", "Base.Destroy") in edges
        assert ("Zap.Tidy", "Reflect.Destroy") not in edges

    def test_a_call_on_a_base_typed_receiver_still_reaches_every_override(self, tmp_path: Path):
        edges, _ = self._build(tmp_path)

        assert ("Zap.Hit", "Reflect.Destroy") in edges

    def test_the_merged_graph_learns_which_class_the_call_ran_in(self, tmp_path: Path):
        _, ctx = self._build(tmp_path)

        overrides = {(s.caller, s.receiver) for s in ctx.external_call_sites if s.kind == OVERRIDE}
        assert overrides == {("Zap.Tidy", "Zap"), ("Zap.Hit", "")}

    def _build(self, tmp_path: Path) -> tuple[EdgeMap, EdgeBuildContext]:
        lsp = _make_lsp()
        ctx, _ = _make_ctx(lsp)
        src = tmp_path / "Spells.cs"
        src.write_text(self._SOURCE)
        base: list[tuple[str, int]] = [("Base", NodeType.CLASS)]
        zap: list[tuple[str, int]] = [("Zap", NodeType.CLASS)]
        reflect: list[tuple[str, int]] = [("Reflect", NodeType.CLASS)]
        _register(
            ctx,
            src,
            [
                _sym("Base", "Base", NodeType.CLASS, str(src), 0, 6, 3, 1),
                _sym("Destroy", "Base.Destroy", NodeType.METHOD, str(src), 2, 24, 2, 37, base),
                _sym("Zap", "Zap", NodeType.CLASS, str(src), 4, 6, 8, 1),
                _sym("Tidy", "Zap.Tidy", NodeType.METHOD, str(src), 6, 9, 6, 30, zap),
                _sym("Hit", "Zap.Hit", NodeType.METHOD, str(src), 7, 9, 7, 45, zap),
                _sym("Reflect", "Reflect", NodeType.CLASS, str(src), 9, 6, 12, 1),
                _sym("Destroy", "Reflect.Destroy", NodeType.METHOD, str(src), 11, 25, 11, 38, reflect),
            ],
        )
        _answer(lsp, {(6, 18): (2, 24), (7, 33): (2, 24)}, src)
        return build_edges_via_definitions(_DispatchingTestAdapter(), ctx, [src]), ctx


class TestCallsInAnAccessor:
    """A getter has no symbol of its own here, so its call is credited to the class it is in."""

    _SOURCE = (
        "class Base\n"
        "{\n"
        "    public virtual void Destroy() { }\n"
        "}\n"
        "class Zap : Base\n"
        "{\n"
        "    int Charge { get { Destroy(); return 1; } }\n"
        "}\n"
        "class Reflect : Base\n"
        "{\n"
        "    public override void Destroy() { }\n"
        "}\n"
    )

    def test_a_call_on_the_running_object_in_a_getter_reaches_no_sibling_override(self, tmp_path: Path):
        lsp = _make_lsp()
        ctx, _ = _make_ctx(lsp)
        src = tmp_path / "Spells.cs"
        src.write_text(self._SOURCE)
        base: list[tuple[str, int]] = [("Base", NodeType.CLASS)]
        reflect: list[tuple[str, int]] = [("Reflect", NodeType.CLASS)]
        _register(
            ctx,
            src,
            [
                _sym("Base", "Base", NodeType.CLASS, str(src), 0, 6, 3, 1),
                _sym("Destroy", "Base.Destroy", NodeType.METHOD, str(src), 2, 24, 2, 37, base),
                _sym("Zap", "Zap", NodeType.CLASS, str(src), 4, 6, 7, 1),
                _sym("Reflect", "Reflect", NodeType.CLASS, str(src), 8, 6, 11, 1),
                _sym("Destroy", "Reflect.Destroy", NodeType.METHOD, str(src), 10, 25, 10, 38, reflect),
            ],
        )
        _answer(lsp, {(6, 23): (2, 24)}, src)

        edges = build_edges_via_definitions(_DispatchingTestAdapter(), ctx, [src])

        assert ("Zap", "Base.Destroy") in edges
        assert ("Zap", "Reflect.Destroy") not in edges


class TestDispatchReadFromSource:
    """Source keys members by where their name is declared and generic types by arity; servers name types in full."""

    def test_a_new_member_hides_rather_than_overrides(self, tmp_path: Path):
        source = (
            "class Base { public virtual void Destroy() { } }\n"
            "class Shadow : Base { public new void Destroy() { } }\n"
            "class Reflect : Base { public override void Destroy() { } }\n"
        )
        symbols = [
            ("Base", "Base", NodeType.CLASS),
            ("Destroy()", "Base.Destroy()", NodeType.METHOD),
            ("Shadow", "Shadow", NodeType.CLASS),
            ("Destroy()", "Shadow.Destroy()", NodeType.METHOD),
            ("Reflect", "Reflect", NodeType.CLASS),
            ("Destroy()", "Reflect.Destroy()", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base.Destroy()") == {"Reflect.Destroy()"}

    def test_overrides_below_a_generic_base_are_found(self, tmp_path: Path):
        source = (
            "class Pool<T> { public virtual void Evict() { } }\n"
            "class IntPool : Pool<int> { public override void Evict() { } }\n"
            "class Cache<T> : Pool<T> { public override void Evict() { } }\n"
        )
        symbols = [
            ("Pool<T>", "Pool<T>", NodeType.CLASS),
            ("Evict()", "Pool<T>.Evict()", NodeType.METHOD),
            ("IntPool", "IntPool", NodeType.CLASS),
            ("Evict()", "IntPool.Evict()", NodeType.METHOD),
            ("Cache<T>", "Cache<T>", NodeType.CLASS),
            ("Evict()", "Cache<T>.Evict()", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Pool<T>.Evict()") == {
            "IntPool.Evict()",
            "Cache<T>.Evict()",
        }

    @pytest.mark.parametrize("override_first", [True, False], ids=["override-first", "new-first"])
    def test_each_overload_is_decided_by_its_own_modifiers(self, tmp_path: Path, override_first: bool):
        members = ["public override void M() { }", "public new void M(int x) { }"]
        source = (
            "class Base { public virtual void M() { } public virtual void M(int x) { } }\n"
            f"class Derived : Base {{ {' '.join(members if override_first else members[::-1])} }}\n"
        )
        symbols = [
            ("Base", "Base", NodeType.CLASS),
            ("M()", "Base.M()", NodeType.METHOD),
            ("M(int x)", "Base.M(int x)", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ("M()", "Derived.M()", NodeType.METHOD),
            ("M(int x)", "Derived.M(int x)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base.M()") == {"Derived.M()"}
        assert self._overrides(tmp_path, source, symbols, "Base.M(int x)") == set()

    @pytest.mark.parametrize("override_first", [True, False], ids=["override-first", "new-first"])
    def test_a_generic_and_a_plain_overload_are_decided_apart(self, tmp_path: Path, override_first: bool):
        members = ["public override void M<T>() { }", "public new void M() { }"]
        source = (
            "class Base { public virtual void M<T>() { } public virtual void M() { } }\n"
            f"class Derived : Base {{ {' '.join(members if override_first else members[::-1])} }}\n"
        )
        symbols = [
            ("Base", "Base", NodeType.CLASS),
            ("M<T>()", "Base.M<T>()", NodeType.METHOD),
            ("M()", "Base.M()", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ("M<T>()", "Derived.M<T>()", NodeType.METHOD),
            ("M()", "Derived.M()", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base.M<T>()") == {"Derived.M<T>()"}
        assert self._overrides(tmp_path, source, symbols, "Base.M()") == set()

    def test_a_plain_and_a_generic_type_of_one_name_are_distinct_bases(self, tmp_path: Path):
        source = (
            "class Base { public virtual void M() { } }\n"
            "class Base<T> { public virtual void M() { } }\n"
            "class Derived : Base { public override void M() { } }\n"
        )
        symbols = [
            ("Base", "Base", NodeType.CLASS),
            ("M()", "Base.M()", NodeType.METHOD),
            ("Base<T>", "Base<T>", NodeType.CLASS),
            ("M()", "Base<T>.M()", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ("M()", "Derived.M()", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base.M()") == {"Derived.M()"}
        assert self._overrides(tmp_path, source, symbols, "Base<T>.M()") == set()

    def test_generic_types_of_one_name_and_different_arity_are_distinct_subclasses(self, tmp_path: Path):
        source = (
            "class X { public virtual void M() { } }\n"
            "class B { public virtual void M() { } }\n"
            "class A<T> : X { public override void M() { } }\n"
            "class A<T, U> : B { public override void M() { } }\n"
        )
        symbols = [
            ("X", "X", NodeType.CLASS),
            ("M()", "X.M()", NodeType.METHOD),
            ("B", "B", NodeType.CLASS),
            ("M()", "B.M()", NodeType.METHOD),
            ("A<T>", "A<T>", NodeType.CLASS),
            ("M()", "A<T>.M()", NodeType.METHOD),
            ("A<T, U>", "A<T, U>", NodeType.CLASS),
            ("M()", "A<T, U>.M()", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "X.M()") == {"A<T>.M()"}
        assert self._overrides(tmp_path, source, symbols, "B.M()") == {"A<T, U>.M()"}

    def test_an_override_below_a_generic_subclass_of_a_same_named_base_is_found(self, tmp_path: Path):
        source = (
            "class Entity { public virtual void Validate() { } }\n"
            "class Entity<TKey> : Entity { }\n"
            "class Invoice : Entity<int> { public override void Validate() { } }\n"
        )
        symbols = [
            ("Entity", "Entity", NodeType.CLASS),
            ("Validate()", "Entity.Validate()", NodeType.METHOD),
            ("Entity<TKey>", "Entity<TKey>", NodeType.CLASS),
            ("Invoice", "Invoice", NodeType.CLASS),
            ("Validate()", "Invoice.Validate()", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Entity.Validate()") == {"Invoice.Validate()"}

    def test_an_override_that_substitutes_the_bases_type_parameters_is_found(self, tmp_path: Path):
        """A visitor's override is written with the subclass's arguments, not the base's parameters."""
        source = (
            "class Visitor<TState, TResult>\n"
            "{\n"
            "    protected abstract void VisitScalar(TState state, Value value);\n"
            "}\n"
            "class Rewriter<TState> : Visitor<TState, Value>\n"
            "{\n"
            "    protected override void VisitScalar(TState state, Value value) { }\n"
            "}\n"
            "class JsonFormatter : Visitor<TextWriter, bool>\n"
            "{\n"
            "    protected override void VisitScalar(TextWriter state, Value value) { }\n"
            "}\n"
        )
        symbols = [
            ("Visitor<TState, TResult>", "Visitor<TState, TResult>", NodeType.CLASS),
            (
                "VisitScalar(TState state, Value value)",
                "Visitor<TState, TResult>.VisitScalar(TState state, Value value)",
                NodeType.METHOD,
            ),
            ("Rewriter<TState>", "Rewriter<TState>", NodeType.CLASS),
            (
                "VisitScalar(TState state, Value value)",
                "Rewriter<TState>.VisitScalar(TState state, Value value)",
                NodeType.METHOD,
            ),
            ("JsonFormatter", "JsonFormatter", NodeType.CLASS),
            (
                "VisitScalar(TextWriter state, Value value)",
                "JsonFormatter.VisitScalar(TextWriter state, Value value)",
                NodeType.METHOD,
            ),
        ]

        assert self._overrides(
            tmp_path, source, symbols, "Visitor<TState, TResult>.VisitScalar(TState state, Value value)"
        ) == {
            "Rewriter<TState>.VisitScalar(TState state, Value value)",
            "JsonFormatter.VisitScalar(TextWriter state, Value value)",
        }

    def test_an_override_that_only_renames_a_parameter_is_found(self, tmp_path: Path):
        """Parameter names take no part in C# overriding, so a rename must not hide the override."""
        source = (
            "class Base { public virtual void Visit(string state) { } }\n"
            "class Derived : Base { public override void Visit(string s) { } }\n"
        )
        symbols = [
            ("Base", "Base", NodeType.CLASS),
            ("Visit(string state)", "Base.Visit(string state)", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ("Visit(string s)", "Derived.Visit(string s)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base.Visit(string state)") == {"Derived.Visit(string s)"}

    def test_each_override_of_a_generic_argument_overload_is_found(self, tmp_path: Path):
        """``Dictionary<string, int>`` and ``Dictionary<string, bool>`` are different signatures."""
        source = (
            "class Base\n"
            "{\n"
            "    public virtual void M(Dictionary<string, int> x) { }\n"
            "    public virtual void M(Dictionary<string, bool> x) { }\n"
            "}\n"
            "class Derived : Base\n"
            "{\n"
            "    public override void M(Dictionary<string, int> x) { }\n"
            "    public override void M(Dictionary<string, bool> x) { }\n"
            "}\n"
        )
        symbols = [
            ("Base", "Base", NodeType.CLASS),
            ("M(Dictionary<string, int> x)", "Base.M(Dictionary<string, int> x)", NodeType.METHOD),
            ("M(Dictionary<string, bool> x)", "Base.M(Dictionary<string, bool> x)", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ("M(Dictionary<string, int> x)", "Derived.M(Dictionary<string, int> x)", NodeType.METHOD),
            ("M(Dictionary<string, bool> x)", "Derived.M(Dictionary<string, bool> x)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base.M(Dictionary<string, int> x)") == {
            "Derived.M(Dictionary<string, int> x)"
        }
        assert self._overrides(tmp_path, source, symbols, "Base.M(Dictionary<string, bool> x)") == {
            "Derived.M(Dictionary<string, bool> x)"
        }

    def test_a_by_reference_override_is_not_the_by_value_one(self, tmp_path: Path):
        """C# overloads on ``ref``, and neither override stands in for the other."""
        source = (
            "class Base\n"
            "{\n"
            "    public virtual void M(int x) { }\n"
            "    public virtual void M(ref int x) { }\n"
            "}\n"
            "class Derived : Base\n"
            "{\n"
            "    public override void M(int x) { }\n"
            "    public override void M(ref int x) { }\n"
            "}\n"
        )
        symbols = [
            ("Base", "Base", NodeType.CLASS),
            ("M(int x)", "Base.M(int x)", NodeType.METHOD),
            ("M(ref int x)", "Base.M(ref int x)", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ("M(int x)", "Derived.M(int x)", NodeType.METHOD),
            ("M(ref int x)", "Derived.M(ref int x)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base.M(int x)") == {"Derived.M(int x)"}
        assert self._overrides(tmp_path, source, symbols, "Base.M(ref int x)") == {"Derived.M(ref int x)"}

    def test_a_qualified_parameter_type_keeps_the_owner_and_the_override(self, tmp_path: Path):
        """``M(System.String x)`` carries a dot that is not the owner separator."""
        source = (
            "class Base<T> { public virtual void M(T x) { } }\n"
            "class Derived : Base<System.String> { public override void M(System.String x) { } }\n"
        )
        symbols = [
            ("Base<T>", "Base<T>", NodeType.CLASS),
            ("M(T x)", "Base<T>.M(T x)", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ("M(System.String x)", "Derived.M(System.String x)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base<T>.M(T x)") == {"Derived.M(System.String x)"}

    def test_a_delimiter_inside_a_default_value_is_no_separator(self, tmp_path: Path):
        """A default value's literal may spell ``(`` or ``,`` without changing the signature."""
        source = (
            "class Base\n"
            "{\n"
            '    public virtual void M(string s = "(", int n = 0) { }\n'
            '    public virtual void M(string s = "(", bool b = false) { }\n'
            "}\n"
            "class Derived : Base\n"
            "{\n"
            '    public override void M(string s = "(", int n = 0) { }\n'
            '    public override void M(string s = "(", bool b = false) { }\n'
            "}\n"
        )
        symbols = [
            ("Base", "Base", NodeType.CLASS),
            ('M(string s = "(", int n = 0)', 'Base.M(string s = "(", int n = 0)', NodeType.METHOD),
            ('M(string s = "(", bool b = false)', 'Base.M(string s = "(", bool b = false)', NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ('M(string s = "(", int n = 0)', 'Derived.M(string s = "(", int n = 0)', NodeType.METHOD),
            ('M(string s = "(", bool b = false)', 'Derived.M(string s = "(", bool b = false)', NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, 'Base.M(string s = "(", int n = 0)') == {
            'Derived.M(string s = "(", int n = 0)'
        }
        assert self._overrides(tmp_path, source, symbols, 'Base.M(string s = "(", bool b = false)') == {
            'Derived.M(string s = "(", bool b = false)'
        }

    def test_a_method_type_parameter_shadows_the_class_one(self, tmp_path: Path):
        """``Base<T>.M<T>(T x)`` declares its own ``T``, so the class argument does not apply to it."""
        source = (
            "class Base<T> { public virtual void M<T>(T x) { } }\n"
            "class Derived : Base<int> { public override void M<T>(T x) { } }\n"
        )
        symbols = [
            ("Base<T>", "Base<T>", NodeType.CLASS),
            ("M<T>(T x)", "Base<T>.M<T>(T x)", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ("M<T>(T x)", "Derived.M<T>(T x)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base<T>.M<T>(T x)") == {"Derived.M<T>(T x)"}

    def test_a_property_does_not_stand_in_for_a_parameterless_method(self, tmp_path: Path):
        """A property named like the method is read, not called, so it is no override."""
        source = (
            "class Base { public virtual void M() { } }\n"
            "class Derived : Base { public int M { get; } public override void M() { } }\n"
        )
        symbols = [
            ("Base", "Base", NodeType.CLASS),
            ("M()", "Base.M()", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ("M", "Derived.M", NodeType.PROPERTY),
            ("M()", "Derived.M()", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base.M()") == {"Derived.M()"}

    def test_an_override_below_an_intermediate_generic_base_is_found(self, tmp_path: Path):
        """``Leaf : Mid<int>`` answers for ``Mid : Base<U>``: the arguments compose through the chain."""
        source = (
            "class Base<T> { public virtual void M(T x) { } }\n"
            "class Mid<U> : Base<U> { public override void M(U x) { } }\n"
            "class Leaf : Mid<int> { public override void M(int x) { } }\n"
        )
        symbols = [
            ("Base<T>", "Base<T>", NodeType.CLASS),
            ("M(T x)", "Base<T>.M(T x)", NodeType.METHOD),
            ("Mid<U>", "Mid<U>", NodeType.CLASS),
            ("M(U x)", "Mid<U>.M(U x)", NodeType.METHOD),
            ("Leaf", "Leaf", NodeType.CLASS),
            ("M(int x)", "Leaf.M(int x)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base<T>.M(T x)") == {
            "Mid<U>.M(U x)",
            "Leaf.M(int x)",
        }

    def test_an_override_below_a_plain_intermediate_type_is_found(self, tmp_path: Path):
        """``Leaf : Mid`` with ``Mid : Base<int>`` still composes: the link carries nothing to rewrite."""
        source = (
            "class Base<T> { public virtual void M(T x) { } }\n"
            "class Mid : Base<int> { }\n"
            "class Leaf : Mid { public override void M(int x) { } }\n"
        )
        symbols = [
            ("Base<T>", "Base<T>", NodeType.CLASS),
            ("M(T x)", "Base<T>.M(T x)", NodeType.METHOD),
            ("Mid", "Mid", NodeType.CLASS),
            ("Leaf", "Leaf", NodeType.CLASS),
            ("M(int x)", "Leaf.M(int x)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base<T>.M(T x)") == {"Leaf.M(int x)"}

    def test_an_unquoted_default_expression_is_no_delimiter(self, tmp_path: Path):
        """A default like ``1 > 0`` spells ``>``, which is an operator, not a type bracket."""
        source = (
            "class Base\n"
            "{\n"
            "    public virtual void M(bool x = 1 > 0, int y = 0) { }\n"
            "    public virtual void M(bool x = 1 > 0, bool y = false) { }\n"
            "}\n"
            "class Derived : Base\n"
            "{\n"
            "    public override void M(bool x = 1 > 0, int y = 0) { }\n"
            "    public override void M(bool x = 1 > 0, bool y = false) { }\n"
            "}\n"
        )
        symbols = [
            ("Base", "Base", NodeType.CLASS),
            ("M(bool x = 1 > 0, int y = 0)", "Base.M(bool x = 1 > 0, int y = 0)", NodeType.METHOD),
            ("M(bool x = 1 > 0, bool y = false)", "Base.M(bool x = 1 > 0, bool y = false)", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ("M(bool x = 1 > 0, int y = 0)", "Derived.M(bool x = 1 > 0, int y = 0)", NodeType.METHOD),
            ("M(bool x = 1 > 0, bool y = false)", "Derived.M(bool x = 1 > 0, bool y = false)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base.M(bool x = 1 > 0, int y = 0)") == {
            "Derived.M(bool x = 1 > 0, int y = 0)"
        }
        assert self._overrides(tmp_path, source, symbols, "Base.M(bool x = 1 > 0, bool y = false)") == {
            "Derived.M(bool x = 1 > 0, bool y = false)"
        }

    def test_a_source_read_generic_owner_substitutes(self, tmp_path: Path):
        """The parse-tree fallback names a generic owner bare; its parameters still rewrite."""
        source = (
            "class Visitor<TState>\n"
            "{\n"
            "    public virtual void Visit(TState x) { }\n"
            "}\n"
            "class Derived : Visitor<int>\n"
            "{\n"
            "    public override void Visit(int x) { }\n"
            "}\n"
        )
        symbols = [
            ("Visitor", "Visitor", NodeType.CLASS),
            ("Visit(TState x)", "Visitor.Visit(TState x)", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ("Visit(int x)", "Derived.Visit(int x)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Visitor.Visit(TState x)") == {"Derived.Visit(int x)"}

    def test_an_override_that_renames_a_method_type_parameter_is_found(self, tmp_path: Path):
        """An override may rename a method's type parameter; position, not spelling, identifies it."""
        source = (
            "class Base<T> { public virtual void M<U>(T x, U y) { } }\n"
            "class Derived : Base<int> { public override void M<V>(int x, V y) { } }\n"
        )
        symbols = [
            ("Base<T>", "Base<T>", NodeType.CLASS),
            ("M<U>(T x, U y)", "Base<T>.M<U>(T x, U y)", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ("M<V>(int x, V y)", "Derived.M<V>(int x, V y)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base<T>.M<U>(T x, U y)") == {"Derived.M<V>(int x, V y)"}

    def test_an_override_of_the_wrong_overload_is_not_its_sibling(self, tmp_path: Path):
        """``M<T>(T x)`` does not override ``M<U>(T x)``: its ``T`` is its own, not the class's."""
        source = (
            "class Base<T>\n"
            "{\n"
            "    public virtual void M<U>(T x) { }\n"
            "    public virtual void M<U>(U x) { }\n"
            "}\n"
            "class Derived<T> : Base<T>\n"
            "{\n"
            "    public override void M<U>(T x) { }\n"
            "    public override void M<T>(T x) { }\n"
            "}\n"
        )
        symbols = [
            ("Base<T>", "Base<T>", NodeType.CLASS),
            ("M<U>(T x)", "Base<T>.M<U>(T x)", NodeType.METHOD),
            ("M<U>(U x)", "Base<T>.M<U>(U x)", NodeType.METHOD),
            ("Derived<T>", "Derived<T>", NodeType.CLASS),
            ("M<U>(T x)", "Derived<T>.M<U>(T x)", NodeType.METHOD),
            ("M<T>(T x)", "Derived<T>.M<T>(T x)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base<T>.M<U>(T x)") == {"Derived<T>.M<U>(T x)"}
        assert self._overrides(tmp_path, source, symbols, "Base<T>.M<U>(U x)") == {"Derived<T>.M<T>(T x)"}

    def test_a_generic_argument_with_spaces_still_substitutes(self, tmp_path: Path):
        """A base argument spelled with spaces matches a parameter type written without them."""
        source = (
            "class Visitor<TState>\n"
            "{\n"
            "    public abstract void Visit(TState x);\n"
            "}\n"
            "class Derived : Visitor<Dictionary<string, int>>\n"
            "{\n"
            "    public override void Visit(Dictionary<string, int> x) { }\n"
            "}\n"
        )
        symbols = [
            ("Visitor<TState>", "Visitor<TState>", NodeType.CLASS),
            ("Visit(TState x)", "Visitor<TState>.Visit(TState x)", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ("Visit(Dictionary<string, int> x)", "Derived.Visit(Dictionary<string, int> x)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Visitor<TState>.Visit(TState x)") == {
            "Derived.Visit(Dictionary<string, int> x)"
        }

    def test_tuple_element_names_keep_their_types_apart(self, tmp_path: Path):
        """``(Status CodeValue, ...)`` and ``(StatusCode Value, ...)`` stay different signatures."""
        source = (
            "class Base\n"
            "{\n"
            "    public virtual void M((Status CodeValue, int Count) value) { }\n"
            "    public virtual void M((StatusCode Value, int Count) value) { }\n"
            "}\n"
            "class Derived : Base\n"
            "{\n"
            "    public override void M((Status CodeValue, int Count) value) { }\n"
            "    public override void M((StatusCode Value, int Count) value) { }\n"
            "}\n"
        )
        symbols = [
            ("Base", "Base", NodeType.CLASS),
            ("M((Status CodeValue, int Count) value)", "Base.M((Status CodeValue, int Count) value)", NodeType.METHOD),
            ("M((StatusCode Value, int Count) value)", "Base.M((StatusCode Value, int Count) value)", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            (
                "M((Status CodeValue, int Count) value)",
                "Derived.M((Status CodeValue, int Count) value)",
                NodeType.METHOD,
            ),
            (
                "M((StatusCode Value, int Count) value)",
                "Derived.M((StatusCode Value, int Count) value)",
                NodeType.METHOD,
            ),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base.M((Status CodeValue, int Count) value)") == {
            "Derived.M((Status CodeValue, int Count) value)"
        }
        assert self._overrides(tmp_path, source, symbols, "Base.M((StatusCode Value, int Count) value)") == {
            "Derived.M((StatusCode Value, int Count) value)"
        }

    def test_a_function_pointer_type_keeps_its_full_signature(self, tmp_path: Path):
        """``delegate* unmanaged[Cdecl]<int, void>`` keeps its argument apart from the bool one."""
        source = (
            "public unsafe class Base\n"
            "{\n"
            "    public virtual void M(delegate* unmanaged[Cdecl]<int, void> p) { }\n"
            "    public virtual void M(delegate* unmanaged[Cdecl]<bool, void> p) { }\n"
            "}\n"
            "public unsafe class Derived : Base\n"
            "{\n"
            "    public override void M(delegate* unmanaged[Cdecl]<int, void> p) { }\n"
            "    public override void M(delegate* unmanaged[Cdecl]<bool, void> p) { }\n"
            "}\n"
        )
        symbols = [
            ("Base", "Base", NodeType.CLASS),
            (
                "M(delegate* unmanaged[Cdecl]<int, void> p)",
                "Base.M(delegate* unmanaged[Cdecl]<int, void> p)",
                NodeType.METHOD,
            ),
            (
                "M(delegate* unmanaged[Cdecl]<bool, void> p)",
                "Base.M(delegate* unmanaged[Cdecl]<bool, void> p)",
                NodeType.METHOD,
            ),
            ("Derived", "Derived", NodeType.CLASS),
            (
                "M(delegate* unmanaged[Cdecl]<int, void> p)",
                "Derived.M(delegate* unmanaged[Cdecl]<int, void> p)",
                NodeType.METHOD,
            ),
            (
                "M(delegate* unmanaged[Cdecl]<bool, void> p)",
                "Derived.M(delegate* unmanaged[Cdecl]<bool, void> p)",
                NodeType.METHOD,
            ),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base.M(delegate* unmanaged[Cdecl]<int, void> p)") == {
            "Derived.M(delegate* unmanaged[Cdecl]<int, void> p)"
        }
        assert self._overrides(tmp_path, source, symbols, "Base.M(delegate* unmanaged[Cdecl]<bool, void> p)") == {
            "Derived.M(delegate* unmanaged[Cdecl]<bool, void> p)"
        }

    def test_an_alias_qualified_type_is_no_type_parameter(self, tmp_path: Path):
        """``global::T`` names a namespace type, so the class's ``T`` argument never rewrites it."""
        source = (
            "class T { }\n"
            "class Base<T> { public virtual void M(global::T x) { } }\n"
            "class Derived : Base<int> { public override void M(global::T x) { } }\n"
        )
        symbols = [
            ("T", "T", NodeType.CLASS),
            ("Base<T>", "Base<T>", NodeType.CLASS),
            ("M(global::T x)", "Base<T>.M(global::T x)", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ("M(global::T x)", "Derived.M(global::T x)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base<T>.M(global::T x)") == {"Derived.M(global::T x)"}

    def test_same_named_nested_types_in_one_file_decide_nothing(self, tmp_path: Path):
        source = (
            "class Base { public virtual void M() { } }\n"
            "class A { public class Child : Base { public override void M() { } } }\n"
            "class B { public class Child { public void M() { } } }\n"
        )
        symbols = [
            ("Base", "Base", NodeType.CLASS),
            ("M()", "Base.M()", NodeType.METHOD),
            ("A", "A", NodeType.CLASS),
            ("Child", "A.Child", NodeType.CLASS),
            ("M()", "A.Child.M()", NodeType.METHOD),
            ("B", "B", NodeType.CLASS),
            ("Child", "B.Child", NodeType.CLASS),
            ("M()", "B.Child.M()", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base.M()") == {"A.Child.M()"}

    def test_a_partial_type_in_another_file_does_not_decide_an_unmatched_overload(self, tmp_path: Path):
        # The server leaves out the parameter's attribute, so the override's signature finds no key of its own.
        source = (
            "class Base { public virtual void M(string s) { } public virtual void M(int n) { } }\n"
            "partial class Part : Base {\n"
            "  public override void M([NotNull] string s) { }\n"
            "  public new void M(int n) { }\n"
            "}\n"
        )
        symbols = [
            ("Base", "Base", NodeType.CLASS),
            ("M(string s)", "Base.M(string s)", NodeType.METHOD),
            ("Part", "Part", NodeType.CLASS),
            ("M(string s)", "Part.M(string s)", NodeType.METHOD),
        ]
        other = ("partial class Part { public new void M(char c) { } }\nclass Filler { }\n", [("Filler", "Filler")])

        assert self._overrides(tmp_path, source, symbols, "Base.M(string s)", other) == {"Part.M(string s)"}

    def test_verbatim_and_unicode_parameter_names_do_not_hide_overrides(self, tmp_path: Path):
        source = (
            "class Base { public virtual void M(int @event, string \u53d8\u91cf) { } }\n"
            "class Derived : Base { public override void M(int value, string other) { } }\n"
        )
        symbols = [
            ("Base", "Base", NodeType.CLASS),
            ("M(int @event, string \u53d8\u91cf)", "Base.M(int @event, string \u53d8\u91cf)", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ("M(int value, string other)", "Derived.M(int value, string other)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "Base.M(int @event, string \u53d8\u91cf)") == {
            "Derived.M(int value, string other)"
        }

    def test_nullable_reference_annotations_do_not_hide_overrides(self, tmp_path: Path):
        source = (
            "class Box { }\n"
            "interface IItem { }\n"
            "class Base<T> {\n"
            "    public virtual void A(string? s, Box? box, IItem? itemRef, int?[]? nums, List<string?> items) { }\n"
            "    public virtual void B(T? item) { }\n"
            "}\n"
            "class Derived : Base<string> {\n"
            "    public override void A(string s, Box box, IItem itemRef, int?[] nums, List<string> items) { }\n"
            "    public override void B(string item) { }\n"
            "}\n"
        )
        symbols = [
            ("Box", "Box", NodeType.CLASS),
            ("IItem", "IItem", NodeType.CLASS),
            ("Base<T>", "Base<T>", NodeType.CLASS),
            (
                "A(string? s, Box? box, IItem? itemRef, int?[]? nums, List<string?> items)",
                "Base<T>.A(string? s, Box? box, IItem? itemRef, int?[]? nums, List<string?> items)",
                NodeType.METHOD,
            ),
            ("B(T? item)", "Base<T>.B(T? item)", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            (
                "A(string s, Box box, IItem itemRef, int?[] nums, List<string> items)",
                "Derived.A(string s, Box box, IItem itemRef, int?[] nums, List<string> items)",
                NodeType.METHOD,
            ),
            ("B(string item)", "Derived.B(string item)", NodeType.METHOD),
        ]

        ctx, adapter = _make_ctx()
        src = tmp_path / "RefNullability.cs"
        src.write_text(source)
        registered = []
        for s, pos in _declared_at(source, symbols):
            name, qname, kind = s
            actual_kind = NodeType.INTERFACE if qname == "IItem" else kind
            registered.append(_sym(name, qname, actual_kind, str(src), *pos))
        _register(ctx, src, registered)
        dispatch = _build_dispatch_index(adapter, ctx, [src])
        st = ctx.symbol_table
        assert {
            sym.qualified_name
            for sym in _override_targets(
                st.symbols["Base<T>.A(string? s, Box? box, IItem? itemRef, int?[]? nums, List<string?> items)"],
                st,
                dispatch,
            )
        } == {"Derived.A(string s, Box box, IItem itemRef, int?[] nums, List<string> items)"}
        assert {sym.qualified_name for sym in _override_targets(st.symbols["Base<T>.B(T? item)"], st, dispatch)} == {
            "Derived.B(string item)"
        }

    def test_nullable_value_types_and_type_parameters_stay_distinct(self, tmp_path: Path):
        source = (
            "struct Flag { }\n"
            "enum Kind { None }\n"
            "class Base {\n"
            "    public virtual void V1(int? x) { }\n"
            "    public virtual void V2(Flag? f, Kind? k, (int A, int B)? t, Nullable<int> n) { }\n"
            "    public virtual void G<U>(U? u) { }\n"
            "}\n"
            "class Derived : Base {\n"
            "    public override void V1(int x) { }\n"
            "    public override void V2(Flag f, Kind k, (int A, int B) t, int n) { }\n"
            "    public override void G<V>(V u) { }\n"
            "}\n"
        )
        symbols = [
            ("Base", "Base", NodeType.CLASS),
            ("V1(int? x)", "Base.V1(int? x)", NodeType.METHOD),
            (
                "V2(Flag? f, Kind? k, (int A, int B)? t, Nullable<int> n)",
                "Base.V2(Flag? f, Kind? k, (int A, int B)? t, Nullable<int> n)",
                NodeType.METHOD,
            ),
            ("G<U>(U? u)", "Base.G<U>(U? u)", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ("V1(int x)", "Derived.V1(int x)", NodeType.METHOD),
            (
                "V2(Flag f, Kind k, (int A, int B) t, int n)",
                "Derived.V2(Flag f, Kind k, (int A, int B) t, int n)",
                NodeType.METHOD,
            ),
            ("G<V>(V u)", "Derived.G<V>(V u)", NodeType.METHOD),
        ]

        ctx, adapter = _make_ctx()
        src = tmp_path / "ValueNullability.cs"
        src.write_text(source)
        registered = [
            _sym("Flag", "Flag", NodeType.STRUCT, str(src), 0, 7),
            _sym("Kind", "Kind", NodeType.ENUM, str(src), 1, 5),
            *[_sym(*s, str(src), *pos) for s, pos in _declared_at(source, symbols)],
        ]
        _register(ctx, src, registered)
        dispatch = _build_dispatch_index(adapter, ctx, [src])
        st = ctx.symbol_table

        assert _override_targets(st.symbols["Base.V1(int? x)"], st, dispatch) == []
        assert (
            _override_targets(st.symbols["Base.V2(Flag? f, Kind? k, (int A, int B)? t, Nullable<int> n)"], st, dispatch)
            == []
        )
        assert _override_targets(st.symbols["Base.G<U>(U? u)"], st, dispatch) == []

    def test_equivalent_csharp_nullable_and_builtin_type_spellings_match(self, tmp_path: Path):
        base_m = "M(int? x, Nullable<Flag> flag, string? s, List<int?> xs, int?[] ys, dynamic d, List<dynamic> ds)"
        derived_m = (
            "M(System.Nullable<int> x, Flag? flag, System.String s, "
            "List<System.Nullable<System.Int32>> xs, System.Nullable<int>[] ys, object d, List<object> ds)"
        )
        source = (
            "struct Flag { }\n"
            "class Base<T> {\n"
            f"    public virtual void {base_m} {{ }}\n"
            "    public virtual void N(T? x, System.Nullable<T> y) { }\n"
            "}\n"
            "class Derived : Base<System.Int32> {\n"
            f"    public override void {derived_m} {{ }}\n"
            "    public override void N(Nullable<int> x, int? y) { }\n"
            "}\n"
        )
        symbols = [
            ("Base<T>", "Base<T>", NodeType.CLASS),
            (base_m, f"Base<T>.{base_m}", NodeType.METHOD),
            ("N(T? x, System.Nullable<T> y)", "Base<T>.N(T? x, System.Nullable<T> y)", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            (derived_m, f"Derived.{derived_m}", NodeType.METHOD),
            ("N(Nullable<int> x, int? y)", "Derived.N(Nullable<int> x, int? y)", NodeType.METHOD),
        ]

        ctx, adapter = _make_ctx()
        src = tmp_path / "NullableSpellings.cs"
        src.write_text(source)
        registered = [
            _sym("Flag", "Flag", NodeType.STRUCT, str(src), 0, 7),
            *[_sym(*s, str(src), *pos) for s, pos in _declared_at(source, symbols)],
        ]
        _register(ctx, src, registered)
        dispatch = _build_dispatch_index(adapter, ctx, [src])
        st = ctx.symbol_table

        assert {sym.qualified_name for sym in _override_targets(st.symbols[f"Base<T>.{base_m}"], st, dispatch)} == {
            f"Derived.{derived_m}"
        }
        assert {
            sym.qualified_name
            for sym in _override_targets(st.symbols["Base<T>.N(T? x, System.Nullable<T> y)"], st, dispatch)
        } == {"Derived.N(Nullable<int> x, int? y)"}

    def test_unicode_type_parameters_substitute_into_overrides(self, tmp_path: Path):
        base_m = "M(\u53d8\u91cf x, List<\u53d8\u91cf> xs)"
        source = (
            "class Base<\u53d8\u91cf> {\n"
            f"    public virtual void {base_m} {{ }}\n"
            "    public virtual void K<\u952e>(\u952e k) { }\n"
            "}\n"
            "class Derived : Base<int> {\n"
            "    public override void M(int x, List<int> xs) { }\n"
            "    public override void K<\u503c>(\u503c k) { }\n"
            "}\n"
        )
        symbols = [
            ("Base<\u53d8\u91cf>", "Base<\u53d8\u91cf>", NodeType.CLASS),
            (base_m, f"Base<\u53d8\u91cf>.{base_m}", NodeType.METHOD),
            ("K<\u952e>(\u952e k)", "Base<\u53d8\u91cf>.K<\u952e>(\u952e k)", NodeType.METHOD),
            ("Derived", "Derived", NodeType.CLASS),
            ("M(int x, List<int> xs)", "Derived.M(int x, List<int> xs)", NodeType.METHOD),
            ("K<\u503c>(\u503c k)", "Derived.K<\u503c>(\u503c k)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, f"Base<\u53d8\u91cf>.{base_m}") == {
            "Derived.M(int x, List<int> xs)"
        }
        assert self._overrides(tmp_path, source, symbols, "Base<\u53d8\u91cf>.K<\u952e>(\u952e k)") == {
            "Derived.K<\u503c>(\u503c k)"
        }

    def test_multiple_constructions_of_the_same_generic_interface_keep_each_override(self, tmp_path: Path):
        """A type implementing ``I<int>, I<string>`` resolves ``I<T>.M(T)`` to both overloads."""
        source = (
            "interface I<T> { void M(T x); }\n"
            "class C : I<int>, I<string>\n"
            "{\n"
            "    public void M(int x) { }\n"
            "    public void M(string x) { }\n"
            "    public void M(bool x) { }\n"
            "}\n"
        )
        symbols = [
            ("I<T>", "I<T>", NodeType.INTERFACE),
            ("M(T x)", "I<T>.M(T x)", NodeType.METHOD),
            ("C", "C", NodeType.CLASS),
            ("M(int x)", "C.M(int x)", NodeType.METHOD),
            ("M(string x)", "C.M(string x)", NodeType.METHOD),
            ("M(bool x)", "C.M(bool x)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "I<T>.M(T x)") == {
            "C.M(int x)",
            "C.M(string x)",
        }

    def test_composed_and_partial_multiple_constructions_keep_each_override(self, tmp_path: Path):
        """Multiple constructions compose through intermediate bases and merge across partial declarations."""
        source = (
            "interface I<T> { void M(T x); }\n"
            "class Mid<U> : I<U>, I<List<U>>\n"
            "{\n"
            "    public virtual void M(U x) { }\n"
            "    public virtual void M(List<U> x) { }\n"
            "}\n"
            "class Leaf : Mid<int>\n"
            "{\n"
            "    public override void M(int x) { }\n"
            "    public override void M(List<int> x) { }\n"
            "}\n"
            "partial class Part : I<int> { public void M(int x) { } }\n"
            "partial class Part : I<string> { public void M(string x) { } }\n"
        )
        symbols = [
            ("I<T>", "I<T>", NodeType.INTERFACE),
            ("M(T x)", "I<T>.M(T x)", NodeType.METHOD),
            ("Mid<U>", "Mid<U>", NodeType.CLASS),
            ("M(U x)", "Mid<U>.M(U x)", NodeType.METHOD),
            ("M(List<U> x)", "Mid<U>.M(List<U> x)", NodeType.METHOD),
            ("Leaf", "Leaf", NodeType.CLASS),
            ("M(int x)", "Leaf.M(int x)", NodeType.METHOD),
            ("M(List<int> x)", "Leaf.M(List<int> x)", NodeType.METHOD),
            ("Part", "Part", NodeType.CLASS),
            ("M(int x)", "Part.M(int x)", NodeType.METHOD),
            ("M(string x)", "Part.M(string x)", NodeType.METHOD),
        ]

        assert self._overrides(tmp_path, source, symbols, "I<T>.M(T x)") == {
            "Mid<U>.M(U x)",
            "Mid<U>.M(List<U> x)",
            "Leaf.M(int x)",
            "Leaf.M(List<int> x)",
            "Part.M(int x)",
            "Part.M(string x)",
        }

    def test_spelled_under_uses_parent_index_instead_of_scanning_subclasses(self, tmp_path: Path):
        """Composing through a non-generic parent uses ``parents_by_subclass`` without iterating ``subclasses``."""
        root = _sym("I<T>", "I<T>", NodeType.INTERFACE, str(tmp_path / "T.cs"), 0, 0)
        mid = _sym("Mid", "Mid", NodeType.CLASS, str(tmp_path / "T.cs"), 1, 0)
        leaf = _sym("Leaf", "Leaf", NodeType.CLASS, str(tmp_path / "T.cs"), 2, 0)

        class NoIterDict(dict):
            def __iter__(self):
                raise AssertionError("must not iterate subclasses during _spelled_under")

        subclasses = NoIterDict({"I`1": [mid], "Mid": [leaf], "Unrelated": []})
        index = DispatchIndex(
            subclasses=subclasses,
            modifiers={},
            ambiguous=set(),
            type_arguments={"Mid": {"I`1": [["int"]]}},
            types={"I`1": root, "Mid": mid, "Leaf": leaf},
            declared_type_parameters={"I`1": ("T",)},
        )
        index.index_parents()
        assert index.all_substitutions(leaf, root) == [{"T": "int"}]

    def _overrides(
        self,
        tmp_path: Path,
        source: str,
        symbols: list[tuple[str, str, NodeType]],
        target: str,
        other: tuple[str, list[tuple[str, str]]] | None = None,
    ) -> set[str]:
        ctx, adapter = _make_ctx()
        src = tmp_path / "Types.cs"
        src.write_text(source)
        _register(ctx, src, [_sym(*symbol, str(src), *position) for symbol, position in _declared_at(source, symbols)])
        files = [src]
        if other is not None:
            other_src = tmp_path / "Other.cs"
            other_src.write_text(other[0])
            _register(
                ctx, other_src, [_sym(name, qname, NodeType.CLASS, str(other_src), 1) for name, qname in other[1]]
            )
            files.append(other_src)
        dispatch = _build_dispatch_index(adapter, ctx, files)
        st = ctx.symbol_table
        return {sym.qualified_name for sym in _override_targets(st.symbols[target], st, dispatch)}


class TestOverrideTargets:
    """``Base`` is derived by ``Zap`` and ``Reflect``; ``ZapPlus`` derives ``Zap``; both leaves override ``Destroy``."""

    @pytest.mark.parametrize("receiver", ["", "Base", "Elsewhere"], ids=["no-receiver", "the-owner", "unrelated"])
    def test_any_receiver_not_below_the_owner_reaches_every_override(self, receiver: str):
        assert self._targets(receiver) == {"ZapPlus.Destroy", "Reflect.Destroy"}

    def test_a_derived_receiver_reaches_only_overrides_at_or_below_it(self):
        assert self._targets("Zap") == {"ZapPlus.Destroy"}

    def test_a_receiver_that_overrides_reaches_its_own_override(self):
        assert self._targets("Reflect") == {"Reflect.Destroy"}

    def _targets(self, receiver: str) -> set[str]:
        st = SymbolTable(_TestAdapter())
        path = "/repo/Spells.cs"
        base = _sym("Base", "Base", NodeType.CLASS, path, 0)
        zap = _sym("Zap", "Zap", NodeType.CLASS, path, 20)
        zap_plus = _sym("ZapPlus", "ZapPlus", NodeType.CLASS, path, 40)
        reflect = _sym("Reflect", "Reflect", NodeType.CLASS, path, 60)
        symbols = [
            base,
            _sym("Destroy", "Base.Destroy", NodeType.METHOD, path, 2),
            zap,
            zap_plus,
            _sym("Destroy", "ZapPlus.Destroy", NodeType.METHOD, path, 42),
            reflect,
            _sym("Destroy", "Reflect.Destroy", NodeType.METHOD, path, 62),
        ]
        for sym in symbols:
            st._symbols[sym.qualified_name] = sym
        dispatch = DispatchIndex(
            subclasses={"Base": [zap, reflect], "Zap": [zap_plus]},
            modifiers={sym.definition_location: frozenset({"override"}) for sym in symbols if sym.name == "Destroy"},
            ambiguous=set(),
        )
        return {sym.qualified_name for sym in _override_targets(st._symbols["Base.Destroy"], st, dispatch, receiver)}


class _SubtypesInSourceTestAdapter(_DefinitionsTestAdapter):
    @property
    def source_names_every_subtype(self) -> bool:
        return True


class TestImplementationQueriesNeedADerivedOwner:
    SOURCE = (
        "class Leaf {\n"
        "  void run() {}\n"
        "}\n"
        "interface Port {\n"
        "  void run();\n"
        "}\n"
        "class Use {\n"
        "  void go(Leaf l, Port p) { l.run(); p.run(); }\n"
        "}\n"
    )

    def _build(self, tmp_path: Path, adapter: _TestAdapter, source: str) -> tuple[set[tuple[int, int]], EdgeMap]:
        lsp = _make_lsp()
        ctx = EdgeBuildContext(lsp, SymbolTable(adapter), SourceInspector())
        src = tmp_path / "App.java"
        src.write_text(source)
        _register(
            ctx,
            src,
            [
                _sym("Leaf", "app.Leaf", NodeType.CLASS, str(src), 0, 6, 2, 1),
                _sym("run", "app.Leaf.run", NodeType.METHOD, str(src), 1, 7, 1, 15, [("Leaf", NodeType.CLASS)]),
                _sym("Port", "app.Port", NodeType.INTERFACE, str(src), 3, 10, 5, 1),
                _sym("run", "app.Port.run", NodeType.METHOD, str(src), 4, 7, 4, 13, [("Port", NodeType.INTERFACE)]),
                _sym("Use", "app.Use", NodeType.CLASS, str(src), 6, 6, 8, 1),
                _sym("go", "app.Use.go", NodeType.METHOD, str(src), 7, 7, 7, 48, [("Use", NodeType.CLASS)]),
            ],
        )
        _answer(lsp, {(7, 30): (1, 7), (7, 39): (4, 7)}, src)
        edges = build_edges_via_definitions(adapter, ctx, [src])
        asked = {(line, col) for call in lsp.send_implementation_batch.call_args_list for _, line, col in call.args[0]}
        return asked, edges

    def test_a_class_nothing_derives_from_is_not_asked_but_an_interface_is(self, tmp_path: Path):
        """On JabRef 9 in 10 targets sat in such a class, and asking JDTLS about each took 2.3h."""
        asked, edges = self._build(tmp_path, _SubtypesInSourceTestAdapter(), self.SOURCE)
        assert asked == {(4, 7)}
        assert ("app.Use.go", "app.Leaf.run") in edges

    def test_an_anonymous_subclass_keeps_its_base_asked(self, tmp_path: Path):
        source = self.SOURCE + "class Make { Leaf leaf = new Leaf() { void run() {} }; }\n"
        asked, _ = self._build(tmp_path, _SubtypesInSourceTestAdapter(), source)
        assert asked == {(1, 7), (4, 7)}

    def test_a_language_whose_source_hides_subtypes_is_always_asked(self, tmp_path: Path):
        asked, _ = self._build(tmp_path, _DefinitionsTestAdapter(), self.SOURCE)
        assert asked == {(1, 7), (4, 7)}


class TestMemberReads:
    def test_a_property_read_is_a_call_to_its_getter(self, tmp_path: Path):
        lsp = _make_lsp()
        ctx, adapter = _definitions_ctx(lsp)
        src = tmp_path / "app.py"
        src.write_text(
            "class Engine:\n    @property\n    def dirs(self):\n        return []\n\n\n"
            "def run(engine):\n    if engine.dirs:\n        return 1\n"
        )
        engine: list[tuple[str, int]] = [("Engine", NodeType.CLASS)]
        _register(
            ctx,
            src,
            [
                _sym("Engine", "app.Engine", NodeType.CLASS, str(src), 0, 6, 3, 17),
                _sym("dirs", "app.Engine.dirs", NodeType.METHOD, str(src), 2, 8, 3, 17, engine),
                _sym("run", "app.run", NodeType.FUNCTION, str(src), 6, 4, 8, 16),
            ],
        )
        _answer(lsp, {(7, 14): (2, 8)}, src)

        edges = build_edges_via_definitions(adapter, ctx, [src])

        assert ("app.run", "app.Engine.dirs") in edges
        assert ("app.run", "app.Engine") in edges

    def test_a_write_calls_a_setter_but_not_a_method_it_replaces(self, tmp_path: Path):
        lsp = _make_lsp()
        ctx, adapter = _definitions_ctx(lsp)
        src = tmp_path / "app.ts"
        src.write_text(
            "class Model {\n"
            "  set size(value: number) {}\n"
            "  render() {}\n"
            "}\n"
            "function run(model: Model) {\n"
            "  model.size = 3;\n"
            "  model.render = () => {};\n"
            "}\n"
        )
        model: list[tuple[str, int]] = [("Model", NodeType.CLASS)]
        _register(
            ctx,
            src,
            [
                _sym("Model", "app.Model", NodeType.CLASS, str(src), 0, 6, 3, 1),
                _sym("size", "app.Model.size", NodeType.METHOD, str(src), 1, 6, 1, 28, model),
                _sym("render", "app.Model.render", NodeType.METHOD, str(src), 2, 2, 2, 13, model),
                _sym("run", "app.run", NodeType.FUNCTION, str(src), 4, 9, 7, 1),
            ],
        )
        _answer(lsp, {(5, 8): (1, 6), (6, 8): (2, 2)}, src)

        edges = build_edges_via_definitions(adapter, ctx, [src])

        assert ("app.run", "app.Model.size") in edges
        assert ("app.run", "app.Model.render") not in edges

    def test_a_member_read_that_resolves_to_a_value_is_not_an_edge(self, tmp_path: Path):
        lsp = _make_lsp()
        ctx, adapter = _definitions_ctx(lsp)
        src = tmp_path / "app.py"
        src.write_text(
            "class Config:\n    dirs = []\n\ndef dirs():\n    return 1\n\n"
            "def run(config):\n    if config.dirs:\n        return 1\n"
        )
        _register(
            ctx,
            src,
            [
                _sym("Config", "app.Config", NodeType.CLASS, str(src), 0, 6, 1, 13),
                _sym("dirs", "app.Config.dirs", NodeType.VARIABLE, str(src), 1, 4, 1, 13, [("Config", NodeType.CLASS)]),
                _sym("dirs", "app.dirs", NodeType.FUNCTION, str(src), 3, 4, 4, 12),
                _sym("run", "app.run", NodeType.FUNCTION, str(src), 6, 4, 8, 16),
            ],
        )
        _answer(lsp, {(7, 14): (1, 4)}, src)

        edges = build_edges_via_definitions(adapter, ctx, [src])

        asked = {(line, col) for call in lsp.send_definition_batch.call_args_list for _, line, col in call.args[0]}
        assert (7, 14) in asked
        assert edges == {}


class TestReceiverMemberFallback:
    def test_a_member_call_that_leaves_the_repository_resolves_through_its_receiver(self, tmp_path: Path):
        lsp = _make_lsp()
        ctx, adapter = _definitions_ctx(lsp)
        src = tmp_path / "app.ts"
        src.write_text("export const log = { warn(m: string) {} };\n\nexport function run() {\n    log.warn('x');\n}\n")

        run = _sym("run", "app.run", NodeType.FUNCTION, str(src), 2, 16, 4)
        log = _sym("log", "app.log", NodeType.VARIABLE, str(src), 0, 13, 0, 41)
        warn = _sym("warn", "app.log.warn", NodeType.METHOD, str(src), 0, 21, 0, 39)
        _register(ctx, src, [run, log, warn])
        # The member resolves nowhere; only the receiver at (3, 4) answers.
        _answer(lsp, {(3, 4): (0, 13)}, src)

        assert ("app.run", "app.log.warn") in build_edges_via_definitions(adapter, ctx, [src])

    def test_a_receiver_that_holds_no_such_member_adds_nothing(self, tmp_path: Path):
        lsp = _make_lsp()
        ctx, adapter = _definitions_ctx(lsp)
        src = tmp_path / "app.ts"
        src.write_text("export const log = { info(m: string) {} };\n\nexport function run() {\n    log.warn('x');\n}\n")

        run = _sym("run", "app.run", NodeType.FUNCTION, str(src), 2, 16, 4)
        log = _sym("log", "app.log", NodeType.VARIABLE, str(src), 0, 13, 0, 41)
        info = _sym("info", "app.log.info", NodeType.METHOD, str(src), 0, 21, 0, 39)
        _register(ctx, src, [run, log, info])
        _answer(lsp, {(3, 4): (0, 13)}, src)

        assert build_edges_via_definitions(adapter, ctx, [src]) == {}

    def test_a_member_call_the_engine_already_resolved_is_not_asked_again(self, tmp_path: Path):
        lsp = _make_lsp()
        ctx, adapter = _definitions_ctx(lsp)
        src = tmp_path / "app.ts"
        src.write_text("export const log = { warn(m: string) {} };\n\nexport function run() {\n    log.warn('x');\n}\n")

        run = _sym("run", "app.run", NodeType.FUNCTION, str(src), 2, 16, 4)
        log = _sym("log", "app.log", NodeType.VARIABLE, str(src), 0, 13, 0, 41)
        warn = _sym("warn", "app.log.warn", NodeType.METHOD, str(src), 0, 21, 0, 39)
        _register(ctx, src, [run, log, warn])
        _answer(lsp, {(3, 8): (0, 21)}, src)

        build_edges_via_definitions(adapter, ctx, [src])
        queried = {(line, col) for call in lsp.send_definition_batch.call_args_list for _, line, col in call.args[0]}
        assert (3, 4) not in queried


class TestConstructorCalledThroughItsClass:
    """A server that answers a constructor call with the class leaves the constructor to be picked here."""

    SOURCE = (
        "class Box(val a: Int) {\n"
        "    constructor(a: Int, b: Int) : this(a + b)\n"
        "    fun copy() = Box(1, 2)\n"
        "    fun one() = Box(1)\n"
        "}\n"
    )

    def _setup(self, tmp_path: Path) -> tuple[SymbolInfo, dict[str, list[SymbolInfo]], SourceInspector, Path]:
        src = tmp_path / "Box.kt"
        src.write_text(self.SOURCE)
        box = _sym("Box", "Box", NodeType.CLASS, str(src), 0, 6)
        primary = _sym("Box", "Box.Box(Int)", NodeType.CONSTRUCTOR, str(src), 0, 9)
        secondary = _sym("Box", "Box.Box(Int, Int)", NodeType.CONSTRUCTOR, str(src), 1, 4)
        return box, {"Box": [secondary, primary]}, SourceInspector(), src

    def test_the_constructor_is_picked_by_argument_count(self, tmp_path: Path):
        box, constructors, si, src = self._setup(tmp_path)
        two = CallSite.from_lsp_position(str(src), 2, 17)
        one = CallSite.from_lsp_position(str(src), 3, 16)
        delegation = CallSite.from_lsp_position(str(src), 1, 34)
        picked = [_constructor_called(KOTLIN, box, constructors, si, site) for site in (two, one, delegation)]
        assert [sym.qualified_name if sym else None for sym in picked] == [
            "Box.Box(Int, Int)",
            "Box.Box(Int)",
            "Box.Box(Int)",
        ]

    def test_a_single_constructor_needs_no_count_and_a_class_without_one_stays(self, tmp_path: Path):
        box, constructors, si, src = self._setup(tmp_path)
        site = CallSite.from_lsp_position(str(src), 3, 16)
        only = constructors["Box"][1]
        assert _constructor_called(KOTLIN, box, {"Box": [only]}, si, site) is only
        assert _constructor_called(KOTLIN, box, {}, si, site) is None

    def test_a_synthetic_member_answered_with_the_class_is_not_a_construction(self, tmp_path: Path):
        src = tmp_path / "Mode.kt"
        src.write_text("enum class Mode(val on: Boolean) {\n    A(true);\n    fun all() = values()\n}\n")
        mode = _sym("Mode", "Mode", NodeType.ENUM, str(src), 0, 11)
        constructor = _sym("Mode", "Mode.Mode(Boolean)", NodeType.CONSTRUCTOR, str(src), 0, 15)
        site = CallSite.from_lsp_position(str(src), 2, 16)
        assert _constructor_called(KOTLIN, mode, {"Mode": [constructor]}, SourceInspector(), site) is None

    def test_a_call_answered_with_the_companion_runs_its_invoke(self, tmp_path: Path):
        src = tmp_path / "Rule.kt"
        src.write_text(
            "class Rule private constructor(val id: String) {\n"
            "    companion object {\n"
            "        operator fun invoke(id: String, n: Int): Rule = Rule(id)\n"
            "    }\n"
            "}\n"
            'fun make() = Rule("a", 1)\n'
        )
        companion = _sym("Companion", "Rule.Companion", NodeType.CLASS, str(src), 1, 4)
        invoke = _sym("invoke", "Rule.Companion.invoke(String, Int)", NodeType.METHOD, str(src), 2, 21)
        site = CallSite.from_lsp_position(str(src), 5, 13)
        constructors = {"Rule.Companion": [invoke]}
        assert _constructor_called(KOTLIN, companion, constructors, SourceInspector(), site) is invoke

    def test_same_arity_overloads_keep_the_edge_on_the_class(self, tmp_path: Path):
        src = tmp_path / "Packet.kt"
        src.write_text(
            "class Packet {\n    constructor(id: Int)\n    constructor(name: String)\n}\n" 'fun make() = Packet("x")\n'
        )
        packet = _sym("Packet", "Packet", NodeType.CLASS, str(src), 0, 6)
        by_id = _sym("Packet", "Packet.Packet(Int)", NodeType.CONSTRUCTOR, str(src), 1, 4)
        by_name = _sym("Packet", "Packet.Packet(String)", NodeType.CONSTRUCTOR, str(src), 2, 4)
        site = CallSite.from_lsp_position(str(src), 4, 13)
        assert _constructor_called(KOTLIN, packet, {"Packet": [by_id, by_name]}, SourceInspector(), site) is None

    def test_a_call_no_overload_matches_runs_the_primary_constructor(self, tmp_path: Path):
        """Why: default arguments fill the rest, and they usually sit on the primary constructor."""
        src = tmp_path / "Cfg.kt"
        src.write_text(
            "class Cfg(val a: Int, val b: Int = 0) {\n    constructor(s: String, t: String, u: String) : this(1)\n}\n"
            "fun make() = Cfg(1)\n"
        )
        cfg = _sym("Cfg", "Cfg", NodeType.CLASS, str(src), 0, 6)
        primary = _sym("Cfg", "Cfg.Cfg(Int, Int)", NodeType.CONSTRUCTOR, str(src), 0, 9)
        secondary = _sym("Cfg", "Cfg.Cfg(String, String, String)", NodeType.CONSTRUCTOR, str(src), 1, 4)
        site = CallSite.from_lsp_position(str(src), 3, 13)
        assert _constructor_called(KOTLIN, cfg, {"Cfg": [secondary, primary]}, SourceInspector(), site) is primary

    def test_an_unreadable_callee_keeps_the_edge_on_the_class(self, tmp_path: Path):
        box, constructors, si, src = self._setup(tmp_path)
        nowhere = CallSite.from_lsp_position(str(src), 4, 1)
        assert _constructor_called(KOTLIN, box, constructors, si, nowhere) is None

    def test_parameter_counts_read_the_signature(self):
        assert _parameter_count("a.B.f()") == 0
        assert _parameter_count("a.B.f(Map<String, Int>, (Int) -> Unit)") == 2
        assert _parameter_count("a.B.f((Int) -> Unit, String)") == 2
        assert _parameter_count("a.B") is None

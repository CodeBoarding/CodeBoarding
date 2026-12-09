"""Tests for static_analyzer.engine.source_inspector.SourceInspector."""

import re
from pathlib import Path
from unittest.mock import Mock

import pytest

from static_analyzer.config import NodeType
from static_analyzer.engine.models import CallSite
from static_analyzer.engine.source_inspector import SourceInspector


def _positions(sites: list[CallSite]) -> set[tuple[int, int]]:
    return {(site.line, site.column) for site in sites}


@pytest.mark.parametrize("suffix", ["cpp", "hpp", "cu", "cuh"])
def test_cpp_qualified_template_and_member_calls(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / f"sample.{suffix}"
    path.write_text("void run() {\n  ns::convert<int>(1);\n  object.run();\n  pointer->step();\n}\n")
    assert _positions(SourceInspector().find_call_sites(path)) == {(2, 7), (3, 10), (4, 12)}


@pytest.mark.parametrize("suffix", ["cu", "cuh"])
def test_cuda_launches_and_device_calls(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / f"sample.{suffix}"
    path.write_text(
        "__global__ void kernel(int* p) {\n  helper(p);\n}\n"
        "void launch(int* p) {\n  kernel<<<blocks(), 32>>>(p);\n  ns::kernel<int><<<1, 64>>>(p);\n}\n"
    )
    assert _positions(SourceInspector().find_call_sites(path)) == {(2, 3), (5, 3), (5, 12), (6, 7)}


def test_call_site_exposes_human_and_lsp_positions() -> None:
    site = CallSite.from_lsp_position(file="/tmp/app.py", line=0, column=4)

    assert site.line == 1
    assert site.column == 5
    assert site.human_line == 1
    assert site.human_column == 5
    assert site.lsp_line == 0
    assert site.lsp_column == 4


@pytest.mark.parametrize(
    "suffix,source",
    [
        ("py", "def f(x: Ignored):\n try: pass\n except (m.ExpectedOne, ExpectedTwo) as bound: pass\n"),
        ("py", "try: pass\nexcept* m.ExpectedOne as bound: pass\ntry: pass\nexcept: pass\n"),
        (
            "py",
            "def f(x):\n    match x:\n        case ExpectedOne(a=1, b=m.ExpectedTwo()):\n            pass\n"
            "        case E.VALUE | ExpectedThree() | [ExpectedFour(), *rest]:\n            pass\n"
            "        case ExpectedFive() as bound if guard:\n            pass\n        case capture:\n            pass\n",
        ),
        ("cs", "class C { void F(Ignored x) { try {} catch (N.ExpectedOne e) {} if (x is ExpectedTwo) {} } }"),
        ("cs", "class C { void F(object x) { if (x is not ExpectedOne) {} if (x is N.ExpectedTwo bound) {} } }"),
        (
            "cs",
            "class C { int F(object x) => x switch { E.ExpectedOne => 1, N.E.ExpectedTwo or E.ExpectedThree => 2,"
            " _ => 0 }; void G(object x) { switch (x) { case E.ExpectedFour: break;"
            " case E.ExpectedFive when x != null: break; case 5: break; } } }",
        ),
        ("java", "class C { void f(Ignored x) { try {} catch (N.ExpectedOne | ExpectedTwo bound) {} } }"),
        ("java", "class C { void f(Object x) { if (x instanceof N.ExpectedOne bound) {} } }"),
        (
            "java",
            "class C { void f(Object x) { switch (x) { case N.ExpectedOne b -> {} case ExpectedTwo t when t.ok() -> {}"
            " default -> {} } switch (x) { case ExpectedThree bound: break; } } }",
        ),
        ("kt", "fun f(x: Ignored) {\n try {} catch (bound: N.ExpectedOne) {}\n if (x !is ExpectedTwo) {}\n}"),
        ("kt", "fun f(x: Ignored) = when (x) { is N.ExpectedOne -> 1; !is ExpectedTwo -> 2; else -> 3 }"),
        ("php", "<?php function f(Ignored $x) { try {} catch (N\\ExpectedOne | ExpectedTwo $e) {} }"),
        ("php", "<?php function f($x) { if ($x instanceof N\\ExpectedOne) {} }"),
        ("ts", "function f(x: Ignored) { try {} catch (bound) { if (bound instanceof N.ExpectedOne) {} } }"),
        ("js", "function f() { try {} catch { } try {} catch (bound) { if (bound instanceof ExpectedOne) {} } }"),
        (
            "go",
            "package p\nfunc f(x error) { switch x.(type) { case *m.ExpectedOne, ExpectedTwo: }; _ = x.(*ExpectedThree) }",
        ),
        ("go", "package p\nfunc f(x any) { _ = x.([]ExpectedOne) }"),
        ("rs", "fn f(x: Ignored) { match x { [E::ExpectedOne, _] => (), _ => () } }"),
        ("rs", "fn f(x: Ignored) { match x { E::ExpectedOne => (), E::ExpectedTwo(_) => (), _ => () } }"),
        ("rs", "fn f(x: Ignored) { match x { E::ExpectedOne { field: E::ExpectedTwo(_) } => (), _ => () } }"),
        ("rs", "fn f(x: Ignored) { match x { bound @ E::ExpectedOne(E::ExpectedTwo) if guard => (), _ => () } }"),
        ("rs", "fn f(x: Ignored) { match x { ExpectedOne => (), [first, rest @ ..] => (), bound => () } }"),
        (
            "rs",
            "fn f(x: Ignored) { if let E::ExpectedOne(bound) = x {} while let E::ExpectedTwo = x {}"
            " let E::ExpectedThree(y) = x else { return }; let (a, b) = x; }",
        ),
    ],
)
def test_runtime_references_exclude_bindings_and_annotations(tmp_path: Path, suffix: str, source: str) -> None:
    path = tmp_path / f"sample.{suffix}"
    path.write_text(source)
    expected = {
        (source[: match.start()].count("\n") + 1, match.start() - source.rfind("\n", 0, match.start()))
        for match in re.finditer(r"Expected\w+", source)
    }
    inspector = SourceInspector()
    sites = inspector.find_runtime_reference_sites(path)
    assert _positions(sites) == expected
    assert not any(inspector.is_construction_site(site) for site in sites)


class TestGetSourceLine:
    def test_reads_existing_line(self, tmp_path: Path):
        f = tmp_path / "test.py"
        f.write_text("line0\nline1\nline2\n")
        si = SourceInspector()
        assert si.get_source_line(f, 0) == "line0"
        assert si.get_source_line(f, 1) == "line1"
        assert si.get_source_line(f, 2) == "line2"

    def test_returns_none_for_out_of_range(self, tmp_path: Path):
        f = tmp_path / "test.py"
        f.write_text("only one line")
        si = SourceInspector()
        assert si.get_source_line(f, 100) is None

    def test_returns_none_for_missing_file(self):
        si = SourceInspector()
        assert si.get_source_line(Path("/nonexistent/file.py"), 0) is None

    def test_caches_file_content(self, tmp_path: Path):
        f = tmp_path / "test.py"
        f.write_text("cached")
        si = SourceInspector()
        si.get_source_line(f, 0)
        # Modify file — cached version should still be returned
        f.write_text("modified")
        assert si.get_source_line(f, 0) == "cached"


class TestIsConstructionSite:
    """Which call sites run a constructor, for constructor expansion."""

    def _site(self, source: Path, line: int, column: int) -> CallSite:
        return CallSite.from_lsp_position(file=str(source), line=line, column=column)

    def test_java_new(self, tmp_path: Path):
        f = tmp_path / "Main.java"
        f.write_text("class Main {\n    void run() {\n        Dog dog = new Dog();\n    }\n}\n")
        assert SourceInspector().is_construction_site(self._site(f, 2, 22)) is True

    def test_a_member_call_is_not_a_construction(self, tmp_path: Path):
        f = tmp_path / "Main.java"
        f.write_text("class Main {\n    void run() {\n        dog.speak();\n    }\n}\n")
        assert SourceInspector().is_construction_site(self._site(f, 2, 12)) is False

    def test_an_argument_inside_a_construction_is_not_itself_one(self, tmp_path: Path):
        """The position has to be the type being constructed, not merely inside the `new`."""
        f = tmp_path / "Main.java"
        f.write_text("class Main {\n    void run() {\n        new Dog(cat.name());\n    }\n}\n")
        assert SourceInspector().is_construction_site(self._site(f, 2, 20)) is False

    def test_java_super_call(self, tmp_path: Path):
        f = tmp_path / "Cat.java"
        f.write_text("class Cat extends Animal {\n    Cat(String n) {\n        super(n);\n    }\n}\n")
        assert SourceInspector().is_construction_site(self._site(f, 2, 8)) is True

    def test_java_constructor_reference(self, tmp_path: Path):
        f = tmp_path / "Main.java"
        f.write_text("class Main {\n    void run() {\n        make(Dog::new);\n    }\n}\n")
        assert SourceInspector().is_construction_site(self._site(f, 2, 13)) is True

    def test_java_method_reference_is_not_a_construction(self, tmp_path: Path):
        f = tmp_path / "Main.java"
        f.write_text("class Main {\n    void run() {\n        each(Dog::speak);\n    }\n}\n")
        assert SourceInspector().is_construction_site(self._site(f, 2, 18)) is False

    def test_csharp_target_typed_new(self, tmp_path: Path):
        f = tmp_path / "Holder.cs"
        f.write_text("class Holder\n{\n    private Settings s = new(5);\n}\n")
        assert SourceInspector().is_construction_site(self._site(f, 2, 25)) is True

    def test_csharp_base_initializer(self, tmp_path: Path):
        f = tmp_path / "Derived.cs"
        f.write_text("class Derived : Settings\n{\n    public Derived(int n) : base(n) { }\n}\n")
        assert SourceInspector().is_construction_site(self._site(f, 2, 28)) is True

    def test_conservative_on_missing_file(self):
        site = CallSite.from_lsp_position(file="/nonexistent.java", line=0, column=0)
        assert SourceInspector().is_construction_site(site) is False


class TestFindCallSites:
    def test_finds_regular_calls(self, tmp_path: Path):
        f = tmp_path / "test.py"
        f.write_text("foo()\nbar(x)\n")
        si = SourceInspector()
        sites = si.find_call_sites(f)
        positions = _positions(sites)
        assert (1, 1) in positions  # foo
        assert (2, 1) in positions  # bar

    def test_finds_new_constructor(self, tmp_path: Path):
        f = tmp_path / "test.java"
        f.write_text("new Dog(name)\n")
        si = SourceInspector()
        sites = si.find_call_sites(f)
        assert (1, 5) in _positions(sites)  # Dog in "new Dog("

    def test_a_private_method_call_queries_the_member(self, tmp_path: Path):
        """``this`` resolves to the class, so querying there names no method at all."""
        f = tmp_path / "test.js"
        f.write_text("class A {\n  #save() {}\n  run() { this.#save(); }\n}\n")
        si = SourceInspector()
        assert (3, 16) in _positions(si.find_call_sites(f))  # #save

    def test_a_column_counts_utf16_units_not_bytes(self, tmp_path: Path):
        """A server reads the character as UTF-16; bytes would land past the callee."""
        f = tmp_path / "test.py"
        f.write_text("s = 'héllo wörld'; target()\n", encoding="utf-8")
        si = SourceInspector()
        assert (1, 20) in _positions(si.find_call_sites(f))  # target

    def test_a_call_inside_a_macro_invocation_is_a_site(self, tmp_path: Path):
        """A macro's arguments are one unparsed token sequence, so no call node is written."""
        f = tmp_path / "main.rs"
        f.write_text('fn main() {\n    println!("{}", cat.speak());\n}\n')
        si = SourceInspector()
        assert (2, 24) in _positions(si.find_call_sites(f))  # speak

    def test_a_bare_name_inside_a_macro_is_not_a_site(self, tmp_path: Path):
        f = tmp_path / "main.rs"
        f.write_text('fn main() {\n    println!("{}", label);\n}\n')
        si = SourceInspector()
        assert [(s.line, s.column) for s in si.find_call_sites(f)] == [(2, 5)]  # println! only

    def test_finds_method_reference(self, tmp_path: Path):
        f = tmp_path / "test.java"
        f.write_text("String::valueOf\n")
        si = SourceInspector()
        sites = si.find_call_sites(f)
        assert (1, 9) in _positions(sites)  # valueOf

    def test_skips_keywords(self, tmp_path: Path):
        f = tmp_path / "test.java"
        f.write_text("if (x) {\n    return foo();\n}\n")
        si = SourceInspector()
        sites = si.find_call_sites(f)
        # "if" and "return" are keywords, should be skipped
        positions = _positions(sites)
        assert (1, 1) not in positions  # "if" at 1,1
        assert (2, 12) in positions  # foo

    def test_skips_comments(self, tmp_path: Path):
        f = tmp_path / "test.java"
        f.write_text("// foo()\n/* bar()\n   baz() */\nclass A { void m(){ real(); } }\n")
        si = SourceInspector()
        sites = si.find_call_sites(f)
        assert (4, 21) in _positions(sites)  # real
        # Comment lines should be skipped entirely
        assert not any(site.line in (1, 2, 3) for site in sites)

    def test_finds_super_and_this(self, tmp_path: Path):
        f = tmp_path / "test.java"
        f.write_text("class A extends B { A(){ super(name); } }\nclass C { C(){ this(1); } }\n")
        si = SourceInspector()
        sites = si.find_call_sites(f)
        positions = _positions(sites)
        assert (1, 26) in positions  # super
        assert (2, 16) in positions  # this

    def test_deduplicates_positions(self, tmp_path: Path):
        f = tmp_path / "test.java"
        # "new Dog(" matches both call_pattern and new_pattern for Dog
        f.write_text("new Dog()\n")
        si = SourceInspector()
        sites = si.find_call_sites(f)
        # Dog position should appear only once
        dog_positions = [site for site in sites if (site.line, site.column) == (1, 5)]
        assert len(dog_positions) == 1

    def test_returns_empty_for_missing_file(self):
        si = SourceInspector()
        assert si.find_call_sites(Path("/nonexistent.py")) == []

    def test_generic_call(self, tmp_path: Path):
        f = tmp_path / "test.java"
        f.write_text("Collections.<String>sort(list)\n")
        si = SourceInspector()
        sites = si.find_call_sites(f)
        # "sort" should be found via the call pattern
        assert any(site.line == 1 for site in sites)

    def test_uses_shared_constants_for_module_suffixes(self, tmp_path: Path):
        f = tmp_path / "test.mjs"
        f.write_text("foo()\n")
        si = SourceInspector()

        assert (1, 1) in _positions(si.find_call_sites(f))


class TestFindDerivedTypeNames:
    def test_java_names_bases_anonymous_bodies_and_enum_constant_bodies(self, tmp_path: Path):
        """Each is a type an implementation of the base's members can be declared in."""
        f = tmp_path / "Shapes.java"
        f.write_text(
            "class Square extends Shape<Integer> implements java.io.Serializable {}\n"
            "class Use { Runnable r = new Task() { public void run() {} }; Object plain = new Plain(); }\n"
            "enum Op { PLUS { int apply() { return 1; } }, MINUS; int apply() { return 0; } }\n"
        )
        assert SourceInspector().find_derived_type_names(f) == {"Shape", "Serializable", "Task", "Op"}

    def test_a_qualified_generic_base_reduces_to_its_simple_name(self, tmp_path: Path):
        """How guice names a nested base; read whole, it hid the base's subclasses and their call edges."""
        f = tmp_path / "Entry.java"
        f.write_text("class Entry extends Outer.Factory<Map.Entry<K, V>> {}\n")
        assert SourceInspector().find_derived_type_names(f) == {"Factory"}

    def test_a_base_nested_in_a_generic_type_reduces_to_its_own_name(self, tmp_path: Path):
        """Reading up to the first ``<`` gave ``Outer``, and ``Inner``'s subclasses went unasked."""
        f = tmp_path / "Entry.java"
        f.write_text("class Entry extends Outer<String>.Inner<Integer> {}\n")
        assert SourceInspector().find_derived_type_names(f) == {"Inner"}

    def test_a_type_annotation_on_a_base_is_not_part_of_its_name(self, tmp_path: Path):
        """Read whole, ``@Marker Base`` hid ``Base``'s subclasses, and the calls through it lost their overrides."""
        f = tmp_path / "Child.java"
        f.write_text(
            "class Child extends @Marker Base implements @Tag(name = Names.ID) Shape, Outer.@Marker Inner<@Marker T> {}\n"
        )
        assert SourceInspector().find_derived_type_names(f) == {"Base", "Shape", "Inner"}


class TestFindTypeBases:
    def test_csharp_base_class(self, tmp_path: Path):
        f = tmp_path / "Animal.cs"
        f.write_text("abstract class Animal {}\nclass Dog : Animal {}\nclass Cat : Animal {}\n")
        si = SourceInspector()
        assert si.find_type_bases(f) == [("Dog", ["Animal"]), ("Cat", ["Animal"])]

    def test_csharp_generic_interface_keeps_its_arity(self, tmp_path: Path):
        f = tmp_path / "Repo.cs"
        f.write_text("class Repo : Base, IRepo<Task> {}\n")
        si = SourceInspector()
        assert si.find_type_bases(f) == [("Repo", ["Base", "IRepo`1"])]

    def test_csharp_generic_declaration_and_qualified_base_keep_their_arity(self, tmp_path: Path):
        f = tmp_path / "Pool.cs"
        f.write_text("class Pool<T, U> : Ns.Base<int, string> {}\n")
        si = SourceInspector()
        assert si.find_type_bases(f) == [("Pool`2", ["Base`2"])]

    def test_csharp_alias_qualified_base_keeps_its_arity(self, tmp_path: Path):
        f = tmp_path / "D.cs"
        f.write_text("class D : global::Base<int> {}\n")
        si = SourceInspector()
        assert si.find_type_bases(f) == [("D", ["Base`1"])]

    def test_csharp_comment_is_no_type_argument(self, tmp_path: Path):
        f = tmp_path / "D.cs"
        f.write_text("class D : Base</*c*/int> {}\n")
        si = SourceInspector()
        assert si.find_type_bases(f) == [("D", ["Base`1"])]

    def test_type_without_bases_is_omitted(self, tmp_path: Path):
        f = tmp_path / "Plain.cs"
        f.write_text("class Plain { void M(){} }\n")
        si = SourceInspector()
        assert si.find_type_bases(f) == []

    def test_positional_record_base_is_the_type_not_its_constructor_argument(self, tmp_path: Path):
        f = tmp_path / "Item.cs"
        f.write_text("record Item(int Id) : Entity(Id), IItem { }\n")
        si = SourceInspector()
        assert si.find_type_bases(f) == [("Item", ["Entity", "IItem"])]

    def test_java_keeps_every_implemented_interface(self, tmp_path: Path):
        f = tmp_path / "Dog.java"
        f.write_text("public class Dog extends Animal implements Walker, Runner {}\n")
        si = SourceInspector()
        assert si.find_type_bases(f) == [("Dog", ["Animal", "Walker", "Runner"])]

    def test_java_interface_extends_list(self, tmp_path: Path):
        f = tmp_path / "Cat.java"
        f.write_text("interface Cat extends Pet, Feline {}\n")
        si = SourceInspector()
        assert si.find_type_bases(f) == [("Cat", ["Pet", "Feline"])]


class TestFindMethodGroupSites:
    def test_handler_passed_as_an_argument_is_a_site(self, tmp_path: Path):
        f = tmp_path / "test.cs"
        f.write_text('class A { void M(){ app.MapGet("/items", GetAllItems); } }\n')
        si = SourceInspector()

        assert (1, 42) not in _positions(si.find_call_sites(f))
        assert (1, 42) in _positions(si.find_method_group_sites(f))

    def test_dotted_handler_resolves_to_the_member(self, tmp_path: Path):
        f = tmp_path / "test.cs"
        f.write_text('class A { void M(){ app.MapGet("/i", Handlers.Create); } }\n')
        si = SourceInspector()
        positions = _positions(si.find_method_group_sites(f))

        assert (1, 47) in positions  # Create
        assert (1, 38) not in positions  # Handlers, the type it hangs off

    def test_named_argument_skips_the_label(self, tmp_path: Path):
        f = tmp_path / "test.cs"
        f.write_text("class A { void M(){ Map(handler: GetAllItems); } }\n")
        si = SourceInspector()
        positions = _positions(si.find_method_group_sites(f))

        assert (1, 34) in positions  # GetAllItems
        assert (1, 25) not in positions  # handler:, the parameter name

    def test_type_mentioned_deeper_in_an_argument_is_not_a_site(self, tmp_path: Path):
        f = tmp_path / "test.cs"
        f.write_text('class A { void M(){ Log("{K}", OrderKind.Retail); Run(x.Where(o => o.T > Limits.Max)); } }\n')
        si = SourceInspector()
        positions = _positions(si.find_method_group_sites(f))

        assert (1, 32) not in positions  # OrderKind
        assert (1, 74) not in positions  # Limits

    def test_leaves_the_invocation_itself_to_find_call_sites(self, tmp_path: Path):
        f = tmp_path / "test.cs"
        f.write_text('class A { void M(){ app.MapGet("/items", GetAllItems); } }\n')
        si = SourceInspector()

        assert (1, 25) in _positions(si.find_call_sites(f))  # MapGet


class TestFindMemberModifiers:
    def test_reports_modifiers_per_declaring_type(self, tmp_path: Path):
        f = tmp_path / "Types.cs"
        f.write_text(
            "class Base { public virtual void V() {} }\n"
            "class Derived : Base {\n"
            "  public override void V() {}\n"
            "  public new void Plain() {}\n"
            "  void IThing.Run() {}\n"
            "}\n"
        )
        si = SourceInspector()
        modifiers = si.find_member_modifiers(f)

        assert modifiers[("Base", "V")] == frozenset({"public", "virtual"})
        assert modifiers[("Derived", "V")] == frozenset({"public", "override"})
        assert modifiers[("Derived", "Plain")] == frozenset({"public", "new"})
        assert modifiers[("Derived", "Run")] == frozenset({"explicit"})

    def test_each_overload_keeps_its_own_modifiers(self, tmp_path: Path):
        f = tmp_path / "Types.cs"
        f.write_text(
            "class Pool<T> {\n"
            "  public override void M() {}\n"
            "  private void M(int item) {}\n"
            "  public void N(int a) {}\n"
            "  public void N(string b) {}\n"
            "}\n"
        )
        si = SourceInspector()
        modifiers = si.find_member_modifiers(f)

        assert modifiers[("Pool`1", "M()")] == frozenset({"public", "override"})
        assert modifiers[("Pool`1", "M(intitem)")] == frozenset({"private"})
        assert ("Pool`1", "M") not in modifiers
        assert modifiers[("Pool`1", "N")] == frozenset({"public"})


class TestValueBindings:
    """Binding a callable to a name passes it as a value; each grammar spells it its own way."""

    def _sites(self, path: Path) -> set[tuple[int, int]]:
        return {(site.line, site.column) for site in SourceInspector().find_method_group_sites(path)}

    def test_python_assignment(self, tmp_path: Path):
        source = tmp_path / "app.py"
        source.write_text("def handler():\n    pass\n\n\ndef build():\n    callback = handler\n")

        assert (6, 16) in self._sites(source)

    def test_go_short_declaration(self, tmp_path: Path):
        source = tmp_path / "app.go"
        source.write_text("package main\n\nfunc handler() {}\n\nfunc build() {\n\tcb := handler\n\t_ = cb\n}\n")

        assert (6, 8) in self._sites(source)

    def test_rust_let(self, tmp_path: Path):
        source = tmp_path / "app.rs"
        source.write_text("fn handler() {}\n\nfn build() {\n    let cb = handler;\n    let _ = cb;\n}\n")

        assert (4, 14) in self._sites(source)

    def test_python_parameter_default(self, tmp_path: Path):
        source = tmp_path / "app.py"
        source.write_text("def handler():\n    pass\n\n\ndef run(callback=handler, typed: int = handler):\n    pass\n")

        assert {(5, 18), (5, 40)} <= self._sites(source)

    def test_typescript_class_field(self, tmp_path: Path):
        source = tmp_path / "app.ts"
        source.write_text("function handler() {}\n\nclass Widget {\n  private cb = handler;\n}\n")

        assert (4, 16) in self._sites(source)

    def test_javascript_class_field(self, tmp_path: Path):
        source = tmp_path / "app.js"
        source.write_text("function handler() {}\n\nclass Widget {\n  cb = handler;\n}\n")

        assert (4, 8) in self._sites(source)

    def test_go_var_and_const_declarations(self, tmp_path: Path):
        source = tmp_path / "app.go"
        source.write_text(
            "package main\n\nfunc handler() {}\n\nvar top = handler\n\nfunc build() {\n\tvar cb = handler\n\t_ = cb\n}\n"
        )

        assert {(5, 11), (8, 11)} <= self._sites(source)


class TestDeclaresFunctionValueGo:
    """gopls answers a method group with the variable a func literal was bound to."""

    def test_a_package_level_func_literal(self, tmp_path: Path):
        source = tmp_path / "app.go"
        source.write_text("package main\n\nvar handler = func() {}\n")

        assert SourceInspector().declares_function_value(source, 2, 4) is True

    def test_a_short_declaration_of_a_func_literal(self, tmp_path: Path):
        source = tmp_path / "app.go"
        source.write_text("package main\n\nfunc run() {\n\tcb := func() {}\n\t_ = cb\n}\n")

        assert SourceInspector().declares_function_value(source, 3, 1) is True


class TestParseErrorsAreReported:
    def test_a_file_the_grammar_cannot_parse_is_logged(self, tmp_path: Path, caplog):
        """A call the parser swallowed is an edge lost, and a silent loss is the worst kind."""
        source = tmp_path / "broken.py"
        source.write_text("def run(:\n    helper(\n")

        with caplog.at_level("WARNING"):
            SourceInspector().find_call_sites(source)

        assert any("error node" in record.getMessage() for record in caplog.records)


class TestDeclaredNameAt:
    def test_a_declaration_name_is_declared_here(self, tmp_path: Path):
        source = tmp_path / "app.ts"
        source.write_text("export function target() { return 1; }\n")

        assert SourceInspector().declared_name_at(source, 0, 16) == "target"

    def test_an_import_binding_is_not(self, tmp_path: Path):
        """A server answers at an import binding as readily as at a declaration.

        Reading the name there as one this file declares matches it to whatever the file
        happens to declare under the same name -- a different function entirely.
        """
        source = tmp_path / "app.ts"
        source.write_text('import { target as other } from "./b";\nexport function target() { return 2; }\n')

        assert SourceInspector().declared_name_at(source, 0, 9) == ""

    def test_a_python_aliased_import_is_not(self, tmp_path: Path):
        source = tmp_path / "app.py"
        source.write_text("from b import target as other\n\n\ndef target():\n    return 2\n")

        assert SourceInspector().declared_name_at(source, 0, 14) == ""

    def test_a_parameter_sharing_a_declarations_name_is_not(self, tmp_path: Path):
        source = tmp_path / "app.ts"
        source.write_text("export function render(graph: Graph) { return graph; }\nexport function graph() {}\n")

        assert SourceInspector().declared_name_at(source, 0, 23) == ""

    def test_a_column_past_an_astral_character_counts_utf16_units(self, tmp_path: Path):
        source = tmp_path / "app.ts"
        source.write_text('const s = "\U0001f600"; export function target() {}\n', encoding="utf-8")

        assert SourceInspector().declared_name_at(source, 0, 32) == "target"


class TestReturnedAndGroupedValues:
    """A callable handed back, or held in a literal, is passed as a value in each grammar's spelling."""

    def _sites(self, path: Path) -> set[tuple[int, int]]:
        return {(site.line, site.column) for site in SourceInspector().find_method_group_sites(path)}

    def test_python_yield(self, tmp_path: Path):
        source = tmp_path / "app.py"
        source.write_text("def gen():\n    yield handler\n")

        assert (2, 11) in self._sites(source)

    def test_go_keyed_literal_passes_its_values_not_its_keys(self, tmp_path: Path):
        source = tmp_path / "app.go"
        source.write_text(
            "package main\n\ntype Handlers struct{ Run func() }\n\n"
            "func build() Handlers {\n\treturn Handlers{Run: handler}\n}\n"
        )
        sites = self._sites(source)

        assert (6, 23) in sites  # handler
        assert (6, 18) not in sites  # Run, the key

    def test_rust_return(self, tmp_path: Path):
        source = tmp_path / "app.rs"
        source.write_text("fn build() -> fn() {\n    return handler;\n}\n")

        assert (2, 12) in self._sites(source)


class TestTreeCacheEviction:
    def _write_project(self, tmp_path: Path, count: int) -> list[Path]:
        """C#, so every file holds a construction site as well as a plain call."""
        files = []
        for i in range(count):
            f = tmp_path / f"Mod{i}.cs"
            f.write_text(
                f"class Mod{i} {{\n"
                f"    void Caller() {{\n"
                f"        var made = new Target{i}();\n"
                f"        Helper{i}(made);\n"
                "    }\n"
                "}\n"
            )
            files.append(f)
        return files

    def test_evicts_trees_past_the_budget(self, tmp_path: Path):
        files = self._write_project(tmp_path, 20)
        si = SourceInspector(tree_node_budget=1)

        for f in files:
            si._usage_index(f)

        stats = si.cache_stats()
        assert stats["parsed_files"] == 1
        assert stats["trees_evicted"] == 19
        # The derived index is what callers actually need, and it survives.
        assert stats["usage_files"] == 20

    def test_eviction_does_not_change_answers(self, tmp_path: Path):
        files = self._write_project(tmp_path, 20)
        unbounded = SourceInspector(tree_node_budget=10**9)
        evicting = SourceInspector(tree_node_budget=1)

        for f in files:
            sites = unbounded.find_call_sites(f)
            assert [site for site in sites if unbounded.is_construction_site(site)], f"no construction in {f.name}"
            assert evicting.find_call_sites(f) == sites
            for site in sites:
                assert evicting.is_construction_site(site) == unbounded.is_construction_site(site)
            assert evicting.get_file_lines(f) == unbounded.get_file_lines(f)

        assert evicting.cache_stats()["trees_evicted"] > 0
        assert unbounded.cache_stats()["trees_evicted"] == 0

    def test_reparses_after_eviction(self, tmp_path: Path):
        a, b = self._write_project(tmp_path, 2)
        si = SourceInspector(tree_node_budget=1)

        first = si.find_call_sites(a)
        si.find_call_sites(b)  # evicts a
        assert si.cache_stats()["trees_evicted"] == 1
        assert si.find_call_sites(a) == first

    def test_single_file_larger_than_budget_is_still_usable(self, tmp_path: Path):
        f = tmp_path / "big.py"
        f.write_text("\n".join(f"call{i}()" for i in range(200)))
        si = SourceInspector(tree_node_budget=1)

        assert len(si.find_call_sites(f)) == 200


def test_parse_error_counts_survive_eviction_without_duplicates(tmp_path: Path, caplog):
    broken = tmp_path / "broken.py"
    broken.write_text("def broken(:\n    call()\n")
    clean = tmp_path / "clean.py"
    clean.write_text("call()\n")
    si = SourceInspector(tree_node_budget=1)
    si.find_call_sites(broken)
    assert si.parsed_file_errors == {str(broken): 1}
    si.find_call_sites(clean)
    si.find_call_sites(broken)
    assert si.parsed_file_errors == {str(broken): 1, str(clean): 0}
    assert caplog.text.count("error node(s)") == 1
    samples = si.parse_error_samples[str(broken)]
    assert len(samples) == 1
    sample = samples[0]
    assert sample["syntax_trace"] == ["module", "function_definition", "parameters", ")"]
    assert sample["kind"] == "missing"
    assert (sample["start_line"], sample["start_byte_column"]) == (1, 12)
    assert sample["grammar"] == "tree-sitter-python"
    assert sample["grammar_version"] != "unknown"
    assert sample["tree_sitter_version"] != "unknown"
    assert sample["original_error_count"] == 1
    assert sample["retry_error_count"] is None
    assert sample["recovery_applied"] is False
    assert "broken" not in str(samples)


def test_parse_error_samples_are_bounded_without_truncating_counts(tmp_path: Path):
    si = SourceInspector()
    for i in range(10):
        path = tmp_path / f"broken{i}.py"
        path.write_text("def broken(:\n    call()\n" * 5)
        si.find_call_sites(path)
    assert sum(si.parsed_file_errors.values()) == 50
    assert sum(len(samples) for samples in si.parse_error_samples.values()) == 20
    assert max(len(samples) for samples in si.parse_error_samples.values()) == 3


@pytest.mark.parametrize("limit", [0, 1, 3])
def test_parse_error_samples_prefer_innermost_errors(tmp_path: Path, limit: int):
    path = tmp_path / "broken.py"
    path.write_text("def private_name(\n a = !\n b = !\n c = !\n")
    si = SourceInspector()
    parsed = si._parse(path)
    assert parsed is not None
    assert si.parsed_file_errors[str(path)] == 7

    samples = si._sample_parse_errors(parsed.tree, ".py", 7, None, limit)

    assert [(s["start_line"], s["start_byte_column"]) for s in samples] == [(2, 6), (3, 6), (4, 6)][:limit]
    assert all(s["end_byte_column"] == 7 for s in samples)
    assert all(s["kind"] == "error" and s["original_error_count"] == 7 for s in samples)
    if samples:
        assert samples[0]["syntax_trace"] == ["module", "ERROR", "ERROR", "ERROR", "ERROR"]
        assert samples[0]["trace_truncated"] is False
    assert "private_name" not in str(samples)
    assert si._sample_parse_errors(parsed.tree, ".py", 7, None, limit) == samples


def test_parse_error_samples_keep_whole_file_leaf_error(tmp_path: Path):
    path = tmp_path / "broken.py"
    path.write_text("def private_name(")
    si = SourceInspector()
    si.find_call_sites(path)

    samples = si.parse_error_samples[str(path)]
    assert len(samples) == 1
    assert samples[0]["syntax_trace"] == ["module", "ERROR"]
    assert (samples[0]["start_byte_column"], samples[0]["end_byte_column"]) == (1, 18)


def test_parse_error_samples_prefer_missing_descendant():
    outer = Mock(type="ERROR", is_missing=False)
    parameters = Mock(type="parameters", is_missing=False, has_error=True)
    missing = Mock(type=")", is_missing=True, has_error=True, children=[])
    outer.parent = None
    parameters.parent = outer
    missing.parent = parameters
    missing.start_point.row = missing.end_point.row = 0
    missing.start_point.column = missing.end_point.column = 12
    outer.start_point = missing.start_point
    outer.end_point = missing.end_point
    outer.children = [parameters]
    parameters.children = [missing]

    samples = SourceInspector._sample_parse_errors(Mock(root_node=outer), ".py", 2, None, 1)

    assert len(samples) == 1
    assert samples[0]["kind"] == "missing"
    assert samples[0]["syntax_trace"] == ["ERROR", "parameters", ")"]
    assert samples[0]["start_byte_column"] == samples[0]["end_byte_column"] == 13


class TestMethodGroupValuePositions:
    """A method named rather than called is control flow wherever it appears."""

    def _positions_for(self, tmp_path: Path, body: str) -> set:
        f = tmp_path / "test.cs"
        f.write_text(body)
        return _positions(SourceInspector().find_method_group_sites(f))

    def test_event_subscription_is_a_site(self, tmp_path: Path):
        positions = self._positions_for(tmp_path, "class A { void M(){ c.Received += OnMessage; } }\n")
        assert (1, 35) in positions  # OnMessage

    def test_event_unsubscription_is_a_site(self, tmp_path: Path):
        positions = self._positions_for(tmp_path, "class A { void M(){ c.Received -= OnMessage; } }\n")
        assert (1, 35) in positions

    def test_assignment_to_a_delegate_is_a_site(self, tmp_path: Path):
        positions = self._positions_for(tmp_path, "class A { void M(){ Action cb = HandleClick; } }\n")
        assert (1, 33) in positions  # HandleClick

    def test_returned_method_group_is_a_site(self, tmp_path: Path):
        positions = self._positions_for(tmp_path, "class A { Action M(){ return HandleClick; } }\n")
        assert (1, 30) in positions

    def test_expression_body_method_group_is_a_site(self, tmp_path: Path):
        positions = self._positions_for(tmp_path, "class A { Action P => HandleClick; }\n")
        assert (1, 23) in positions

    def test_ordinary_literal_assignment_is_not_queried(self, tmp_path: Path):
        assert self._positions_for(tmp_path, 'class A { void M(){ int x = 5; string s = "a"; } }\n') == set()

    def test_assignment_from_a_call_is_not_queried(self, tmp_path: Path):
        """The invocation is already a call site; the assignment adds nothing."""
        assert self._positions_for(tmp_path, "class A { void M(){ var y = Compute(); } }\n") == set()


class TestConditionalCompilationBodies:
    """C#'s default-interface idiom splits a member body across a ``#if``.

    tree-sitter cannot parse that shape: the subtree becomes ERROR and the call
    is emitted as a constructor declaration, so the call-site walk misses it.
    Serilog's ILogger hides 55 calls this way.
    """

    SPLIT_BODY = (
        "namespace N;\n"
        "public interface ILogger\n"
        "{\n"
        "    void Error<T>(string t, T v)\n"
        "#if FEATURE_DEFAULT_INTERFACE\n"
        "        => Write(1, t, v)\n"
        "#endif\n"
        "    ;\n"
        "    void Write(int l, string t, object v);\n"
        "}\n"
    )

    def test_call_inside_a_guarded_body_is_found(self, tmp_path: Path):
        f = tmp_path / "ILogger.cs"
        f.write_text(self.SPLIT_BODY)
        si = SourceInspector()
        assert (6, 12) in _positions(si.find_call_sites(f))  # Write(1, t, v)
        assert si.parsed_file_errors == {str(f): 0}
        assert si.parse_error_samples == {}

    def test_remaining_errors_report_preprocessor_recovery(self, tmp_path: Path):
        f = tmp_path / "ILogger.cs"
        f.write_text(self.SPLIT_BODY + "@@@\n")
        si = SourceInspector()
        si.find_call_sites(f)
        sample = si.parse_error_samples[str(f)][0]
        assert sample["kind"] == "error"
        assert sample["node_type"] == "ERROR"
        assert sample["syntax_trace"][-1] == "ERROR"
        assert sample["recovery_applied"] is True
        assert sample["original_error_count"] > sample["retry_error_count"] > 0
        assert sample["retry_error_count"] == si.parsed_file_errors[str(f)]

    def test_positions_still_match_the_original_bytes(self, tmp_path: Path):
        f = tmp_path / "ILogger.cs"
        f.write_text(self.SPLIT_BODY)
        si = SourceInspector()
        line = self.SPLIT_BODY.splitlines()[5]
        for site in si.find_call_sites(f):
            if site.line == 6:
                assert line[site.column - 1 :].startswith("Write")

    def test_a_hash_comment_language_is_left_alone(self, tmp_path: Path):
        # ``#`` opens a comment in Python; blanking those lines would be wrong.
        f = tmp_path / "mod.py"
        f.write_text("# call_me()\ndef f():\n    real()\n")
        si = SourceInspector()
        positions = _positions(si.find_call_sites(f))
        assert (3, 5) in positions
        assert not any(p[0] == 1 for p in positions)


class TestTargetTypedNew:
    """C# 9 ``new(...)`` puts the type on the assignment target, not the call site.

    Serilog uses it throughout its wiring, so without it the constructor call
    from one class to another is invisible.
    """

    def test_target_typed_new_is_a_call_site(self, tmp_path: Path):
        f = tmp_path / "Holder.cs"
        f.write_text(
            "namespace N;\nclass Cache { public Cache(int x) {} }\nclass Holder { readonly Cache _c = new(1); }\n"
        )
        si = SourceInspector()
        assert (3, 36) in _positions(si.find_call_sites(f))  # the `new` keyword

    def test_explicit_new_still_targets_the_type_name(self, tmp_path: Path):
        f = tmp_path / "Holder.cs"
        f.write_text(
            "namespace N;\nclass Cache { public Cache(int x) {} }\nclass Holder { readonly Cache _c = new Cache(1); }\n"
        )
        si = SourceInspector()
        assert (3, 40) in _positions(si.find_call_sites(f))  # `Cache`, not `new`


class TestConstructorDelegation:
    """``: this(...)`` and ``: base(...)`` are calls, and the server resolves
    them from the keyword rather than from any type name."""

    def test_this_initializer_is_a_call_site(self, tmp_path: Path):
        f = tmp_path / "S.cs"
        f.write_text("class S {\n    public S() : this(10) { }\n    public S(int x) { }\n}\n")
        si = SourceInspector()
        assert (2, 18) in _positions(si.find_call_sites(f))  # the `this` keyword

    def test_base_initializer_is_a_call_site(self, tmp_path: Path):
        f = tmp_path / "D.cs"
        f.write_text("class S { public S(int x) { } }\nclass D : S {\n    public D(int x) : base(x) { }\n}\n")
        si = SourceInspector()
        assert (3, 23) in _positions(si.find_call_sites(f))  # the `base` keyword


class TestCollectionInitializer:
    """``new Bag { 1, 2 }`` calls ``Bag.Add`` per element; ``new T { P = 1 }``
    assigns a property and calls nothing."""

    def test_collection_initializer_is_reported(self, tmp_path: Path):
        f = tmp_path / "C.cs"
        f.write_text("class C { void M() { var a = new Bag { 1, 2 }; } }\n")
        si = SourceInspector()
        assert (1, 34) in _positions(si.find_collection_initializer_sites(f))

    def test_object_initializer_is_not(self, tmp_path: Path):
        f = tmp_path / "C.cs"
        f.write_text("class C { void M() { var a = new Thing { Prop = 1 }; } }\n")
        si = SourceInspector()
        assert si.find_collection_initializer_sites(f) == []

    def test_plain_construction_is_not(self, tmp_path: Path):
        f = tmp_path / "C.cs"
        f.write_text("class C { void M() { var a = new Bag(); } }\n")
        si = SourceInspector()
        assert si.find_collection_initializer_sites(f) == []


class TestIteratedExpression:
    def test_foreach_collection_is_reported(self, tmp_path: Path):
        f = tmp_path / "C.cs"
        f.write_text("class C { void M(Bag bag) { foreach (int v in bag) { } } }\n")
        si = SourceInspector()
        assert (1, 47) in _positions(si.find_iterated_expression_sites(f))

    def test_member_access_collection_points_at_the_last_name(self, tmp_path: Path):
        f = tmp_path / "C.cs"
        f.write_text("class C { void M() { foreach (var x in Other.Items) { } } }\n")
        si = SourceInspector()
        positions = _positions(si.find_iterated_expression_sites(f))
        assert (1, 46) in positions  # `Items`, whose type is what gets enumerated


class TestFindDocumentSymbols:
    """The parse tree stands in for csharp-ls on a file it answers nothing for, so the
    symbols must be spelled the way the server spells them."""

    SOURCE = """using System;
namespace Polly.Utils;
internal static class Guard
{
    public static T NotNull<T>(T value, [CallerArgumentExpression("value")] string argumentName = "") where T : class => value;
    private readonly int _count, _other;
    public string Name { get; set; }
    public event EventHandler Changed;
    public Guard(int x) { }
    public int this[int i] => i;
    public static Guard operator +(Guard a, Guard b) => a;
    public static implicit operator int(Guard g) => 1;
    public void Run(pb::CodedOutputStream output, params string[] parts) { static int Local() => 1; }
    private class Inner { public void M() { } }
    public enum Kind { A, B }
}
"""

    def _symbols(self, tmp_path: Path, source: str = SOURCE, name: str = "Guard.cs") -> list[dict]:
        f = tmp_path / name
        f.write_text(source)
        return SourceInspector().find_document_symbols(f)

    @staticmethod
    def _flat(symbols: list[dict], depth: int = 0):
        for sym in symbols:
            yield depth, sym
            yield from TestFindDocumentSymbols._flat(sym.get("children", []), depth + 1)

    def test_nests_file_namespace_type_and_members(self, tmp_path: Path):
        symbols = self._symbols(tmp_path)
        shape = [(depth, sym["kind"], sym["name"]) for depth, sym in self._flat(symbols)]
        assert shape[:3] == [(0, 1, "Guard.cs"), (1, 3, "Polly.Utils"), (2, 5, "Guard")]
        assert symbols[0]["children"][0]["detail"] == "Polly.Utils"
        members = [(kind, name) for depth, kind, name in shape if depth == 3]
        assert members == [
            (6, 'NotNull<T>(T value, string argumentName = "")'),
            (8, "_count"),
            (8, "_other"),
            (7, "Name"),
            (24, "Changed"),
            (9, "Guard(int x)"),
            (7, "this[int i]"),
            (25, "operator +(Guard a, Guard b)"),
            (25, "operator int(Guard g)"),
            (6, "Run(CodedOutputStream output, params string[] parts)"),
            (5, "Inner"),
            (10, "Kind"),
        ]
        assert [(kind, name) for depth, kind, name in shape if depth == 4] == [(6, "M()"), (22, "A"), (22, "B")]

    def test_local_functions_are_not_symbols(self, tmp_path: Path):
        names = [sym["name"] for _, sym in self._flat(self._symbols(tmp_path))]
        assert not any(name.startswith("Local") for name in names)

    def test_selection_range_is_the_name(self, tmp_path: Path):
        symbols = self._symbols(tmp_path)
        method = next(sym for _, sym in self._flat(symbols) if sym["name"].startswith("NotNull"))
        assert method["selectionRange"]["start"] == {"line": 4, "character": 20}
        assert method["range"]["start"]["line"] == 4

    def test_block_namespaces_and_generic_types(self, tmp_path: Path):
        source = "namespace A.B { public interface IRepo<T> { T Get(int id); } public record Rec(int A); }\n"
        symbols = self._symbols(tmp_path, source, "Repo.cs")
        shape = [(depth, sym["kind"], sym["name"]) for depth, sym in self._flat(symbols)]
        assert shape == [(0, 1, "Repo.cs"), (1, 3, "A.B"), (2, 11, "IRepo<T>"), (3, 6, "Get(int id)"), (2, 5, "Rec")]

    def test_a_file_without_declarations_has_none(self, tmp_path: Path):
        assert self._symbols(tmp_path, "using System;\n", "GlobalUsings.cs") == []

    def test_only_csharp(self, tmp_path: Path):
        assert self._symbols(tmp_path, "class A {}\n", "A.java") == []

    def test_explicit_interface_members_keep_their_interface(self, tmp_path: Path):
        source = "class Bag : IFoo, IBar { void IFoo.M() { } void IBar.M() { } int IFoo.this[int i] => i; }\n"
        names = [
            sym["name"] for _, sym in self._flat(self._symbols(tmp_path, source, "Bag.cs")) if sym["kind"] in (6, 7)
        ]
        assert names == ["IFoo.M()", "IBar.M()", "IFoo.this[int i]"]

    def test_nested_block_namespaces_are_named_in_full(self, tmp_path: Path):
        source = "namespace A { namespace Common { class C { } } }\nnamespace B { namespace Common { class D { } } }\n"
        symbols = self._symbols(tmp_path, source, "N.cs")
        namespaces = [(sym["name"], sym["detail"]) for _, sym in self._flat(symbols) if sym["kind"] == 3]
        assert namespaces == [("A", "A"), ("A.Common", "A.Common"), ("B", "B"), ("B.Common", "B.Common")]

    def test_whitespace_inside_a_default_literal_is_kept(self, tmp_path: Path):
        source = 'class J { string Join(string separator = "  ", int\n    width = 2) => separator; }\n'
        names = [sym["name"] for _, sym in self._flat(self._symbols(tmp_path, source, "J.cs")) if sym["kind"] == 6]
        assert names == ['Join(string separator = "  ", int width = 2)']

    def test_checked_operators_are_distinct(self, tmp_path: Path):
        source = (
            "class V { public static V operator +(V a, V b) => a; public static V operator checked +(V a, V b) => a;"
            " public static explicit operator int(V v) => 1; }\n"
        )
        names = [sym["name"] for _, sym in self._flat(self._symbols(tmp_path, source, "V.cs")) if sym["kind"] == 25]
        assert names == ["operator +(V a, V b)", "operator checked +(V a, V b)", "operator int(V v)"]


class TestJsxElementSites:
    def test_rendering_a_component_is_a_call_site(self, tmp_path: Path):
        f = tmp_path / "app.tsx"
        f.write_text("export function App() {\n  return <Card x={1} />;\n}\n")
        si = SourceInspector()

        assert (2, 11) in _positions(si.find_call_sites(f))

    def test_a_dotted_element_name_resolves_to_its_last_part(self, tmp_path: Path):
        f = tmp_path / "app.tsx"
        f.write_text("export function App() {\n  return <ns.Card>{1}</ns.Card>;\n}\n")
        si = SourceInspector()
        positions = _positions(si.find_call_sites(f))

        assert (2, 14) in positions  # Card in the opening tag
        assert (2, 11) not in positions  # ns, the namespace it hangs off
        assert (2, 25) not in positions  # Card in the closing tag

    def test_a_jsx_attribute_expression_is_a_method_group(self, tmp_path: Path):
        f = tmp_path / "app.tsx"
        f.write_text("export function App() {\n  return <Card onClick={handler} x={1} />;\n}\n")
        si = SourceInspector()
        positions = _positions(si.find_method_group_sites(f))

        assert (2, 25) in positions  # handler
        assert (2, 16) not in positions  # onClick, the attribute name


class TestOptionalChaining:
    def test_a_php_nullsafe_member_call_is_a_call_site(self, tmp_path: Path):
        f = tmp_path / "app.php"
        f.write_text("<?php\nfunction label(?Task $t): string {\n    return $t?->getLabel() ?? 'none';\n}\n")
        si = SourceInspector()

        assert (3, 17) in _positions(si.find_call_sites(f))

    def test_typescript_optional_chaining_needs_no_entry_of_its_own(self, tmp_path: Path):
        f = tmp_path / "app.ts"
        f.write_text("export function label(t?: Task) {\n    return t?.getLabel();\n}\n")
        si = SourceInspector()

        assert (2, 15) in _positions(si.find_call_sites(f))


class TestMacroInvocation:
    def test_a_rust_macro_invocation_is_a_call_site(self, tmp_path: Path):
        f = tmp_path / "app.rs"
        f.write_text('fn run() {\n    debug!("x {}", 1);\n}\n')
        si = SourceInspector()

        assert (2, 5) in _positions(si.find_call_sites(f))

    def test_a_scoped_macro_resolves_to_its_last_segment(self, tmp_path: Path):
        f = tmp_path / "app.rs"
        f.write_text("fn run() {\n    crate::macros::ok!(2);\n}\n")
        si = SourceInspector()
        positions = _positions(si.find_call_sites(f))

        assert (2, 20) in positions  # ok
        assert (2, 12) not in positions  # macros, the module it hangs off


class TestDecoratorSites:
    def test_a_bare_python_decorator_is_a_call_site(self, tmp_path: Path):
        f = tmp_path / "app.py"
        f.write_text("@register\ndef run():\n    pass\n")
        si = SourceInspector()

        assert (1, 2) in _positions(si.find_call_sites(f))

    def test_a_dotted_decorator_resolves_to_the_member(self, tmp_path: Path):
        f = tmp_path / "app.py"
        f.write_text("@registry.add\ndef run():\n    pass\n")
        si = SourceInspector()
        positions = _positions(si.find_call_sites(f))

        assert (1, 11) in positions  # add
        assert (1, 2) not in positions  # registry

    def test_an_applied_decorator_is_counted_once(self, tmp_path: Path):
        f = tmp_path / "app.py"
        f.write_text("@cache(maxsize=2)\ndef run():\n    pass\n")
        si = SourceInspector()
        positions = [(site.line, site.column) for site in si.find_call_sites(f)]

        assert positions.count((1, 2)) == 1

    def test_a_typescript_decorator_is_a_call_site(self, tmp_path: Path):
        f = tmp_path / "app.ts"
        f.write_text("@Injectable\nexport class Service {}\n")
        si = SourceInspector()

        assert (1, 2) in _positions(si.find_call_sites(f))


class TestKeywordArgumentValues:
    def test_the_value_is_the_site_not_the_keyword(self, tmp_path: Path):
        f = tmp_path / "app.py"
        f.write_text("def run():\n    subscribe(key=handler)\n")
        si = SourceInspector()
        positions = _positions(si.find_method_group_sites(f))

        assert (2, 19) in positions  # handler
        assert (2, 15) not in positions  # key, the keyword


class TestDeclaresFunctionValue:
    @pytest.mark.parametrize(
        "suffix,source,expected",
        [
            ("java", "class C { Runnable task = () -> run(); void run() {} }", False),
            ("cpp", "auto task = []() { return 1; };", True),
            ("cu", "auto task = [] __device__ () { return 1; };", True),
        ],
    )
    def test_cpp_lambda_support_does_not_promote_java_fields(self, tmp_path: Path, suffix, source, expected):
        path = tmp_path / f"sample.{suffix}"
        path.write_text(source)
        assert SourceInspector().declares_function_value(path, 0, source.index("task")) is expected

    def test_an_arrow_bound_to_a_const(self, tmp_path: Path):
        f = tmp_path / "app.ts"
        f.write_text("const handler = () => 1;\n")
        si = SourceInspector()

        assert si.declares_function_value(f, 0, 6) is True

    def test_arrow_bindings_follow_wrappers_and_nested_declarations(self, tmp_path: Path):
        path = tmp_path / "app.ts"
        path.write_text(
            'export const label = "\U0001f9ed", a = (/* comment */ () => 1);\n'
            "const b = (() => 2) as () => number;\n"
            "let c = (() => 3) satisfies () => number;\n"
            "var d = <() => number>(() => 4);\n"
            "const e = (() => 5)!;\n"
            "const f = (<T>(x: T) => x)<string>;\n"
            "const value = (() => 5)()!;\n"
            "const object = { handler: () => 6 };\n"
            "function outer() { const a = () => 7; return a(); }\n",
            encoding="utf-8",
        )

        assert SourceInspector().arrow_bindings(path) == {
            (0, 27),
            (1, 6),
            (2, 4),
            (3, 4),
            (4, 6),
            (5, 6),
            (7, 17),
            (8, 25),
        }

    @pytest.mark.parametrize("extension", ["ts", "js"])
    def test_a_callback_array_is_not_a_function_binding(self, tmp_path: Path, extension: str):
        path = tmp_path / f"app.{extension}"
        path.write_text("export const handlers = [() => 1];\nexport const handler = (() => 2);\n")
        inspector = SourceInspector()

        assert inspector.arrow_bindings(path) == {(1, 13)}
        assert not inspector.declares_function_value(path, 0, 13)

    def test_a_function_in_an_object_literal(self, tmp_path: Path):
        f = tmp_path / "app.ts"
        f.write_text("const api = { load: function () {} };\n")
        si = SourceInspector()

        assert si.declares_function_value(f, 0, 14) is True

    def test_a_python_lambda_bound_to_a_name(self, tmp_path: Path):
        f = tmp_path / "app.py"
        f.write_text("double = lambda x: x * 2\n")
        si = SourceInspector()

        assert si.declares_function_value(f, 0, 0) is True

    def test_a_constant_is_not_a_function_value(self, tmp_path: Path):
        f = tmp_path / "app.ts"
        f.write_text("const LIMIT = 5;\n")
        si = SourceInspector()

        assert si.declares_function_value(f, 0, 6) is False

    def test_a_declared_function_is_not_a_function_value(self, tmp_path: Path):
        f = tmp_path / "app.ts"
        f.write_text("function handler() { return 1; }\n")
        si = SourceInspector()

        assert si.declares_function_value(f, 0, 9) is False

    def test_both_names_of_a_chained_assignment_map_to_the_one_literal(self, tmp_path: Path):
        f = tmp_path / "app.ts"
        f.write_text("var allocate = (Mod.allocate = function () {\n  return 0;\n});\n")

        assert SourceInspector().function_values(f) == {(0, 4): (0, 31), (0, 20): (0, 31)}

    def test_a_member_assigned_a_lambda(self, tmp_path: Path):
        f = tmp_path / "app.py"
        f.write_text("class A:\n    def __init__(self):\n        self.on_move = lambda event: event\n")

        assert SourceInspector().declares_function_value(f, 2, 13) is True


class TestReceiversOf:
    def test_each_call_on_a_bare_receiver_is_keyed_by_that_receiver(self, tmp_path: Path):
        f = tmp_path / "app.js"
        f.write_text("import { log } from './log';\nexport function run() {\n  log.warn('x');\n  log.info('y');\n}\n")
        si = SourceInspector()

        receivers = si.receivers_of(f, si.find_call_sites(f))

        assert {at: (site.lsp_line, site.lsp_column, member) for at, (site, member) in receivers.items()} == {
            (2, 2): (2, 6, "warn"),
            (3, 2): (3, 6, "info"),
        }

    def test_a_chained_receiver_is_not_a_bare_name(self, tmp_path: Path):
        f = tmp_path / "app.js"
        f.write_text("export function run() {\n  api.client.send('x');\n}\n")
        si = SourceInspector()

        assert si.receivers_of(f, si.find_call_sites(f)) == {}

    def test_a_plain_call_has_no_receiver(self, tmp_path: Path):
        f = tmp_path / "app.py"
        f.write_text("def run():\n    helper()\n")
        si = SourceInspector()

        assert si.receivers_of(f, si.find_call_sites(f)) == {}


class TestNamesBaseMember:
    def _bound(self, path: Path, source: str, line: int, column: int) -> bool:
        path.write_text(source)
        return SourceInspector().names_base_member(CallSite.from_lsp_position(str(path), line, column))

    def test_a_base_member_read_rather_than_called(self, tmp_path: Path):
        source = "class A extends B {\n  m() {\n    super.m.apply(this, arguments);\n  }\n}\n"

        assert self._bound(tmp_path / "a.ts", source, 2, 10)
        assert not self._bound(tmp_path / "a.ts", source, 2, 12)

    def test_typescript_super_member(self, tmp_path: Path):
        assert self._bound(tmp_path / "a.ts", "class A extends B {\n  m() {\n    super.m();\n  }\n}\n", 2, 10)

    def test_python_super_call_member(self, tmp_path: Path):
        assert self._bound(tmp_path / "a.py", "class A(B):\n    def m(self):\n        super().m()\n", 2, 16)

    def test_java_super_member(self, tmp_path: Path):
        assert self._bound(tmp_path / "A.java", "class A extends B {\n  void m() {\n    super.m();\n  }\n}\n", 2, 10)

    def test_csharp_base_member(self, tmp_path: Path):
        source = "class A : B\n{\n    void M()\n    {\n        base.M();\n    }\n}\n"
        assert self._bound(tmp_path / "A.cs", source, 4, 13)

    def test_php_parent_member(self, tmp_path: Path):
        source = "<?php\nclass A extends B {\n  function m() {\n    parent::m();\n  }\n}\n"
        assert self._bound(tmp_path / "a.php", source, 3, 12)

    def test_a_member_on_this_or_another_receiver_dispatches(self, tmp_path: Path):
        f = tmp_path / "a.ts"
        source = "class A extends B {\n  constructor() {\n    super();\n    this.m();\n    other.m();\n  }\n}\n"

        # ``super()`` itself constructs; the target's kind, not the receiver, rules that out.
        assert not self._bound(f, source, 2, 4)
        assert not self._bound(f, source, 3, 9)
        assert not self._bound(f, source, 4, 10)


class TestNamesSelfMember:
    _CSHARP = (
        "class A : B\n"
        "{\n"
        "    void Run(B other)\n"
        "    {\n"
        "        Destroy();\n"
        "        this.Destroy();\n"
        "        base.Destroy();\n"
        "        other.Destroy();\n"
        "        Make<int>();\n"
        "        System.Action act = () => Destroy();\n"
        "    }\n"
        "}\n"
    )

    @pytest.mark.parametrize(
        "line, column", [(4, 8), (5, 13), (8, 8), (9, 34)], ids=["bare", "this", "generic", "in-lambda"]
    )
    def test_a_csharp_call_on_the_running_object(self, tmp_path: Path, line: int, column: int):
        assert self._self(tmp_path / "A.cs", self._CSHARP, line, column)

    @pytest.mark.parametrize("line, column", [(6, 13), (7, 14)], ids=["base", "other"])
    def test_a_csharp_call_on_another_receiver(self, tmp_path: Path, line: int, column: int):
        assert not self._self(tmp_path / "A.cs", self._CSHARP, line, column)

    def test_only_csharp_reads_a_bare_call_as_one_on_the_running_object(self, tmp_path: Path):
        assert not self._self(tmp_path / "a.py", "def run():\n    helper()\n", 1, 4)

    def _self(self, path: Path, source: str, line: int, column: int) -> bool:
        path.write_text(source)
        return SourceInspector().names_self_member(CallSite.from_lsp_position(str(path), line, column))


class TestFindMemberSites:
    def test_reads_and_writes_under_a_listed_name(self, tmp_path: Path):
        f = tmp_path / "app.ts"
        f.write_text(
            "class Panel {\n"
            "  connect(fast: boolean) {\n"
            "    const bound = this.redraw.bind(this);\n"
            "    this.model.size = 3;\n"
            "    return fast ? this.redraw : this.other;\n"
            "  }\n"
            "}\n"
        )

        reads, writes = SourceInspector().find_member_sites(f, {"redraw", "size"})

        assert _positions(reads) == {(3, 24), (5, 24)}
        assert _positions(writes) == {(4, 16)}

    def test_a_python_attribute_read(self, tmp_path: Path):
        f = tmp_path / "app.py"
        f.write_text("def run(engine):\n    if engine.dirs:\n        return engine.name\n")

        reads, writes = SourceInspector().find_member_sites(f, {"dirs"})

        assert _positions(reads) == {(2, 15)}
        assert writes == []

    def test_a_member_named_in_a_type_is_not_read(self, tmp_path: Path):
        f = tmp_path / "app.ts"
        f.write_text(
            "type Icon = ReturnType<typeof graphic.createIcon>;\nfunction draw(make: typeof graphic.createIcon) {}\n"
        )

        assert SourceInspector().find_member_sites(f, {"createIcon"}) == ([], [])

    def test_a_python_annotation_is_not_read(self, tmp_path: Path):
        f = tmp_path / "app.py"
        f.write_text("def run(engine: mod.Engine) -> mod.Engine:\n    return engine\n")

        assert SourceInspector().find_member_sites(f, {"Engine"}) == ([], [])


class TestOverloadImplementations:
    def test_each_signature_maps_to_the_implementation_below_it(self, tmp_path: Path):
        f = tmp_path / "graph.ts"
        f.write_text(
            "class Node {\n"
            "  getModel(): number;\n"
            "  getModel(path: string): number;\n"
            "  getModel(path?: string): number { return 1; }\n"
            "}\n"
            "class Edge {\n"
            "  getModel(): number;\n"
            "  getModel(path?: string): number { return 2; }\n"
            "}\n"
            "export function make(a: string): void;\n"
            "export function make(a: any): void {}\n"
            "interface Api {\n"
            "  load(x: string): void;\n"
            "  load(x: number): void;\n"
            "}\n"
        )

        assert SourceInspector().overload_implementations(f) == {
            (1, 2): (3, 2),
            (2, 2): (3, 2),
            (6, 2): (7, 2),
            (9, 16): (10, 16),
        }


class TestDeclaresSetter:
    def test_a_typescript_set_accessor(self, tmp_path: Path):
        f = tmp_path / "m.ts"
        f.write_text("class M {\n  get size() { return 1; }\n  set size(v: number) {}\n}\n")
        si = SourceInspector()

        assert si.declares_setter(f, 2, 6) is True
        assert si.declares_setter(f, 1, 6) is False

    def test_a_python_property_setter(self, tmp_path: Path):
        f = tmp_path / "m.py"
        f.write_text(
            "class M:\n    @property\n    def size(self):\n        return 1\n\n"
            "    @size.setter\n    def size(self, value):\n        pass\n"
        )
        si = SourceInspector()

        assert si.declares_setter(f, 6, 8) is True
        assert si.declares_setter(f, 2, 8) is False


class TestKotlinCallSites:
    def _sites(self, tmp_path: Path, body: str) -> dict[tuple[int, int], str]:
        f = tmp_path / "Main.kt"
        f.write_text(body)
        si = SourceInspector()
        return {
            (s.lsp_line, s.lsp_column): (si.get_source_line(f, s.lsp_line) or "")[s.lsp_column :].split("(")[0]
            for s in si.find_call_sites(f)
        }

    def test_a_call_names_its_callee_and_a_member_call_its_member(self, tmp_path: Path):
        sites = self._sites(tmp_path, "fun main() {\n    run(1)\n    dog.speak()\n    a?.b().c()\n}\n")
        assert sites == {(1, 4): "run", (2, 8): "speak", (3, 7): "b", (3, 11): "c"}

    def test_a_trailing_lambda_does_not_name_the_call_it_follows_twice(self, tmp_path: Path):
        sites = self._sites(tmp_path, "fun main() {\n    with(dog) { speak() }\n}\n")
        assert sites == {(1, 4): "with", (1, 16): "speak"}

    def test_callable_references_are_sites_but_a_class_literal_is_not(self, tmp_path: Path):
        sites = self._sites(
            tmp_path,
            "fun main() {\n    val f = ::helper\n    val g = Dog::speak\n    val k = Dog::class\n"
            "    val h = this::speak\n    val j = this::class\n}\n",
        )
        assert set(sites) == {(1, 14), (2, 17), (4, 18)}

    def test_a_supertype_constructor_and_a_delegation_call_are_sites(self, tmp_path: Path):
        sites = self._sites(tmp_path, 'class Dog(n: String) : Animal(n) {\n    constructor() : this("Rex")\n}\n')
        assert set(sites) == {(0, 23), (1, 20)}

    def test_a_call_with_one_type_argument_is_not_read_as_a_comparison(self, tmp_path: Path):
        sites = self._sites(tmp_path, "fun main() {\n    val b = Box<Int>(1)\n    val c = a.make<Int>(x)\n}\n")
        assert set(sites) == {(1, 12), (2, 14)}

    def test_a_chained_comparison_shape_in_another_language_is_left_alone(self, tmp_path: Path):
        f = tmp_path / "m.js"
        f.write_text("const x = a < b > (c);\n")
        assert SourceInspector().find_call_sites(f) == []


class TestKotlinSplitConstructorHeader:
    SOURCE = (
        "class Outer : Base {\n"
        "  class Builder\n"
        "  internal constructor(val name: String) : Holder, Named<String> {\n"
        "    fun build() = make(name)\n"
        "  }\n"
        "  fun after() = later()\n"
        "}\n"
    )

    def test_the_rest_of_the_file_is_still_read_at_its_own_positions(self, tmp_path: Path):
        """A primary constructor on the line after its class name: tree-sitter-kotlin 1.1.0 lost the file after it."""
        f = tmp_path / "Outer.kt"
        f.write_text(self.SOURCE)
        si = SourceInspector()

        assert {(s.lsp_line, s.lsp_column) for s in si.find_call_sites(f)} == {(3, 18), (5, 16)}
        assert si.find_base_type_sites(f) == [((0, 6), [(0, 14)]), ((1, 8), [(2, 43), (2, 51)])]
        assert si.attribution_position(f, 3, 18) == (3, 18)

    def test_the_constructor_is_keyed_where_the_server_starts_it(self, tmp_path: Path):
        f = tmp_path / "Outer.kt"
        f.write_text(self.SOURCE)
        assert SourceInspector().kotlin_declarations(f).signatures[(2, 2)] == "(String)"


class TestKotlinDeclarations:
    def test_signatures_drop_type_arguments_and_package_qualifiers(self, tmp_path: Path):
        f = tmp_path / "Util.kt"
        f.write_text(
            "fun f(a: java.io.File, b: Map<String, List<Int>>?, vararg c: Int, d: (String) -> Unit) {}\n"
            "fun <T> List<T>.second(): T = this[1]\n"
        )
        signatures = SourceInspector().kotlin_declarations(f).signatures
        assert signatures[(0, 4)] == "(File, Map?, Int, (String) -> Unit)"
        assert signatures[(1, 16)] == "(List)"

    def test_a_nested_type_keeps_its_outer_type(self, tmp_path: Path):
        """Why: two overloads on ``A.Builder`` and ``B.Builder`` would otherwise share one name."""
        f = tmp_path / "Builders.kt"
        f.write_text(
            "fun A.Builder.tune(c: java.io.File) {}\n"
            "fun B.Builder.tune(c: java.io.File) {}\n"
            "fun entries(e: kotlin.collections.Map.Entry<String, Int>) {}\n"
        )
        signatures = SourceInspector().kotlin_declarations(f).signatures
        assert signatures[(0, 14)] == "(A.Builder, File)"
        assert signatures[(1, 14)] == "(B.Builder, File)"
        assert signatures[(2, 4)] == "(Map.Entry)"

    def test_a_function_type_inside_type_arguments_is_dropped_with_them(self, tmp_path: Path):
        f = tmp_path / "Rules.kt"
        f.write_text("fun rules(a: List<(Config) -> Rule>, b: Map<String, (Int) -> Unit>, c: () -> List<Int>) {}\n")
        signatures = SourceInspector().kotlin_declarations(f).signatures
        assert signatures[(0, 4)] == "(List, Map, () -> List)"

    def test_a_documented_constructor_is_also_keyed_at_its_kdoc(self, tmp_path: Path):
        """The server counts the KDoc as part of a secondary constructor, so its symbol starts there."""
        f = tmp_path / "Dog.kt"
        f.write_text("class Dog {\n  /** A puppy. */\n  constructor(age: Int)\n}\n")
        signatures = SourceInspector().kotlin_declarations(f).signatures
        assert signatures[(1, 2)] == signatures[(2, 2)] == "(Int)"

    def test_kinds_the_server_does_not_tell_apart(self, tmp_path: Path):
        f = tmp_path / "Kinds.kt"
        f.write_text(
            'interface I\nfun interface F {\n  fun g()\n}\nenum class E {\n  A,\n  B {\n    override fun toString() = "b"\n  }\n}\n'
        )
        kinds = SourceInspector().kotlin_declarations(f).kinds
        assert kinds == {
            (0, 10): NodeType.INTERFACE,
            (1, 14): NodeType.INTERFACE,
            (4, 11): NodeType.ENUM,
            (5, 2): NodeType.ENUM_MEMBER,
            (6, 2): NodeType.CLASS,
        }, "an entry with a body subclasses its enum, so it is a class"

    def test_an_unreadable_file_declares_nothing(self, tmp_path: Path):
        declarations = SourceInspector().kotlin_declarations(tmp_path / "Missing.kt")
        assert declarations.kinds == {} and declarations.signatures == {}


class TestKotlinTypeBases:
    def test_bases_name_the_type_not_its_arguments_or_package(self, tmp_path: Path):
        f = tmp_path / "A.kt"
        f.write_text("class A : java.io.Serializable, b.Base<Int>(), Iface by impl\nobject O : Iface\n")
        si = SourceInspector()
        assert si.find_type_bases(f) == [("A", ["Serializable", "Base", "Iface"]), ("O", ["Iface"])]
        assert si.find_base_type_sites(f) == [((0, 6), [(0, 18), (0, 34), (0, 47)]), ((1, 7), [(1, 11)])]

    def test_an_enum_entry_with_a_body_derives_from_its_enum(self, tmp_path: Path):
        f = tmp_path / "Mode.kt"
        f.write_text(
            'enum class Mode {\n  ON,\n  OFF {\n    override fun label() = "off"\n  };\n  open fun label() = "on"\n}\n'
        )
        si = SourceInspector()
        assert si.find_type_bases(f) == [("OFF", ["Mode"])]
        assert si.find_base_type_sites(f) == [((2, 2), [(0, 11)])]

    def test_a_super_member_is_named_on_the_base(self, tmp_path: Path):
        f = tmp_path / "Dog.kt"
        f.write_text("class Dog : Animal() {\n  override fun move() = super.move()\n}\n")
        site = CallSite.from_lsp_position(file=str(f), line=1, column=30)
        assert SourceInspector().names_base_member(site) is True


class TestCallArgumentCount:
    def test_arguments_and_a_trailing_lambda_are_counted(self, tmp_path: Path):
        f = tmp_path / "Calls.kt"
        f.write_text("fun f() {\n    g(1, 2)\n    h()\n    run(3) { it }\n}\nclass C(x: Int) : B(x, 1)\n")
        si = SourceInspector()
        assert si.call_argument_count(f, 1, 4) == 2
        assert si.call_argument_count(f, 2, 4) == 0
        assert si.call_argument_count(f, 3, 4) == 2
        assert si.call_argument_count(f, 5, 18) == 2

    def test_a_position_on_no_call_counts_nothing(self, tmp_path: Path):
        f = tmp_path / "Calls.kt"
        f.write_text("val x = 1\n")
        assert SourceInspector().call_argument_count(f, 0, 4) is None

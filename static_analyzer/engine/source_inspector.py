"""Source code reading and tree-sitter call-site detection utilities."""

from __future__ import annotations

import logging
import re
from collections import OrderedDict
from collections.abc import Callable, Collection
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from tree_sitter import Language as TreeSitterLanguage
from tree_sitter import Node as TreeSitterNode
from tree_sitter import Parser, Point, Tree

from static_analyzer.config import LANGUAGE_EXTENSIONS, SOURCE_EXTENSION_TO_LANGUAGE, Language, NodeType
from static_analyzer.engine.models import CallSite
from infra.tool_registry import kotlin_language

import tree_sitter_c_sharp
import tree_sitter_dart
import tree_sitter_cpp
import tree_sitter_cuda
import tree_sitter_go
import tree_sitter_java
import tree_sitter_javascript
import tree_sitter_php
import tree_sitter_python
import tree_sitter_rust
import tree_sitter_typescript

logger = logging.getLogger(__name__)

MAX_PARSE_ERROR_SAMPLES = 20
MAX_PARSE_ERRORS_PER_FILE = 3

LanguageFactory = Callable[[], object]

_LANGUAGE_FACTORY_BY_LANGUAGE: dict[Language, LanguageFactory] = {
    Language.PYTHON: tree_sitter_python.language,
    Language.JAVASCRIPT: tree_sitter_javascript.language,
    Language.GO: tree_sitter_go.language,
    Language.JAVA: tree_sitter_java.language,
    Language.KOTLIN: kotlin_language,
    Language.PHP: tree_sitter_php.language_php,
    Language.RUST: tree_sitter_rust.language,
    Language.CSHARP: tree_sitter_c_sharp.language,
    Language.DART: tree_sitter_dart.language,
    Language.CPP: tree_sitter_cpp.language,
}
_LANGUAGE_BY_SUFFIX: dict[str, LanguageFactory] = {
    suffix: _LANGUAGE_FACTORY_BY_LANGUAGE[language]
    for language, suffixes in LANGUAGE_EXTENSIONS.items()
    if language in _LANGUAGE_FACTORY_BY_LANGUAGE
    for suffix in suffixes
}
_LANGUAGE_BY_SUFFIX[".ts"] = tree_sitter_typescript.language_typescript
_LANGUAGE_BY_SUFFIX[".mts"] = tree_sitter_typescript.language_typescript
_LANGUAGE_BY_SUFFIX[".cts"] = tree_sitter_typescript.language_typescript
_LANGUAGE_BY_SUFFIX[".tsx"] = tree_sitter_typescript.language_tsx
_LANGUAGE_BY_SUFFIX[".cu"] = tree_sitter_cuda.language
_LANGUAGE_BY_SUFFIX[".cuh"] = tree_sitter_cuda.language

_CALL_NODE_TYPES = frozenset(
    {
        "call",
        "call_expression",
        "function_call_expression",
        "member_call_expression",
        "nullsafe_member_call_expression",
        "scoped_call_expression",
        "method_invocation",
        "invocation_expression",
        "explicit_constructor_invocation",
    }
)
# Kotlin's ``constructor_invocation`` is a supertype constructed in a class header: ``class Dog : Animal(1)``.
_CONSTRUCTOR_NODE_TYPES = frozenset({"object_creation_expression", "new_expression", "constructor_invocation"})
# Kotlin labels no part of a call, so the callee is its first named child.
_UNLABELLED_CALL_NODE_TYPES = frozenset({"call_expression"})
# C# target-typed ``new(...)``: no type name at the call site.
_IMPLICIT_CONSTRUCTOR_NODE_TYPES = frozenset({"implicit_object_creation_expression"})
# C# ``: this(...)`` / ``: base(...)`` and Kotlin ``: this(...)`` / ``: super(...)`` constructor delegation.
_CONSTRUCTOR_INITIALIZER_NODE_TYPES = frozenset({"constructor_initializer", "constructor_delegation_call"})
_CONSTRUCTOR_DELEGATION_KEYWORDS = frozenset({"this", "base", "super"})
# Applying an attribute runs its constructor.
_ATTRIBUTE_NODE_TYPES = frozenset({"attribute"})
# Braces holding ``Prop = value`` are an object initializer, not a collection one.
_OBJECT_INITIALIZER_NODE_TYPES = frozenset({"assignment_expression"})
# Loops whose ``right`` field is a value whose type gets enumerated.
_ITERATION_NODE_TYPES = frozenset({"foreach_statement", "for_each_statement", "enhanced_for_statement"})
_METHOD_REFERENCE_NODE_TYPES = frozenset({"method_reference", "callable_reference"})
# Kotlin's ``this::speak`` is a navigation whose suffix opens with ``::`` rather than a callable reference.
_NAVIGATION_SUFFIX_NODE_TYPES = frozenset({"navigation_suffix"})
# Expanding a macro runs its body, and the module declaring it is a real dependency.
_MACRO_INVOCATION_NODE_TYPES = frozenset({"macro_invocation"})
# Rendering an element runs its component; the closing tag is the same element named twice.
_JSX_ELEMENT_NODE_TYPES = frozenset({"jsx_opening_element", "jsx_self_closing_element"})
# Applying a decorator calls it. ``@cache(...)`` is already a call node, so only a bare
# name is a site of its own.
_DECORATOR_NODE_TYPES = frozenset({"decorator"})
# Everything a grammar writes above a declaration to decorate it.
_DECORATION_NODE_TYPES = frozenset({"decorator", "annotation", "marker_annotation", "attribute_list"})
_DECORATOR_NAME_NODE_TYPES = frozenset({"identifier", "attribute", "member_expression"})
# Values that are functions: ``const f = () => ...`` is as callable a target as a declared function.
_FUNCTION_LITERAL_NODE_TYPES = frozenset(
    {
        "arrow_function",
        "function_expression",
        "function",
        "generator_function",
        "lambda",
        "lambda_expression",
        "func_literal",
    }
)
# ``receiver.member``, in every grammar's spelling.
_MEMBER_ACCESS_NODE_TYPES = frozenset(
    {
        "member_expression",  # JavaScript, TypeScript
        "attribute",  # Python
        "member_access_expression",  # C#, PHP
        "field_access",  # Java
        "selector_expression",  # Go
        "field_expression",  # Rust
        "navigation_expression",  # Kotlin
        "unconditional_assignable_selector",  # Dart
        "conditional_assignable_selector",
        "cascade_selector",
    }
)
# Receivers naming the enclosing class's base: a member named on one is not dispatched.
_BASE_RECEIVER_NODE_TYPES = frozenset({"super", "base", "super_expression"})
# C# callees with no receiver, so the running object is it: ``M()``, ``M<T>()``.
_CSHARP_SELF_CALLEE_NODE_TYPES = frozenset({"identifier", "generic_name"})
# A member is written, not read, as the ``left`` of one of these.
_ASSIGNMENT_NODE_TYPES = frozenset(
    {"assignment", "assignment_expression", "augmented_assignment", "augmented_assignment_expression"}
)
# A member named in a type is not read at run time: ``ReturnType<typeof api.load>``, ``x: mod.Base``.
_TYPE_POSITION_NODE_TYPES = frozenset({"type", "type_annotation", "type_query"})
# Declarations without a body: an overload signature, completed by the implementation that follows it.
_SIGNATURE_NODE_TYPES = frozenset({"method_signature", "function_signature"})
# The last code point one UTF-16 unit holds; any above it takes a surrogate pair, two units.
_MAX_SINGLE_UTF16_UNIT_CODE_POINT = 0xFFFF
# Nodes that run a constructor. Java's `super(...)`/`this(...)` is a call node rather than a
# creation one, and `Dog::new` is a method reference that has to be told from `Dog::speak`.
_CONSTRUCTION_NODE_TYPES = (
    _CONSTRUCTOR_NODE_TYPES
    | _IMPLICIT_CONSTRUCTOR_NODE_TYPES
    | _CONSTRUCTOR_INITIALIZER_NODE_TYPES
    | _ATTRIBUTE_NODE_TYPES
    | frozenset({"explicit_constructor_invocation"})
)
_CALLABLE_USAGE_ANCESTORS = frozenset({"argument_list", "arguments"})
_NAME_NODE_TYPES = frozenset(
    {
        "identifier",
        "simple_identifier",  # Kotlin
        "name",
        "property_identifier",
        "private_property_identifier",  # ECMAScript ``#member``
        "field_identifier",
        "type_identifier",
        "super",
        "this",
    }
)
_GENERIC_TYPE_NODE_TYPES = frozenset({"generic_name", "generic_type"})
# A body the grammar leaves as an unparsed token sequence: Rust hands a macro's
# arguments over whole rather than parsing the calls written in them.
_OPAQUE_ARGUMENT_NODE_TYPES = frozenset({"token_tree"})
_CALL_TARGET_FIELD_NAMES = ("function", "constructor", "name", "field", "property", "attribute")
_CONSTRUCTOR_FIELD_NAMES = ("type", "name")
_ARGUMENT_NODE_TYPES = frozenset({"argument", "named_argument"})
# Node types that bind a name to a value, and the field the value sits in. C#'s declarator
# names no field, so there the value is the last child.
_VALUE_FIELD_BY_BINDING = {
    "assignment": "right",  # Python
    "assignment_expression": "right",  # C#, Java, JavaScript, TypeScript, PHP
    "assignment_statement": "right",  # Go
    "short_var_declaration": "right",  # Go
    "variable_declarator": "value",  # Java, JavaScript, TypeScript; C# names no field
    "let_declaration": "value",  # Rust
    "default_parameter": "value",  # Python
    "typed_default_parameter": "value",  # Python
    "field_definition": "value",  # JavaScript class field
    "public_field_definition": "value",  # TypeScript class field
    "var_spec": "value",  # Go
    "init_declarator": "value",  # C++
    "initialized_variable_definition": "value",  # Dart
}
# A binding, or an object literal's ``key: value``, can name a function literal.
_FUNCTION_VALUE_HOLDER_NODE_TYPES = frozenset(_VALUE_FIELD_BY_BINDING) | {"pair"}
# What a ``return``, a ``yield`` or C#'s expression body hands back is passed as a value.
_VALUE_BODY_NODE_TYPES = frozenset(
    {"return_statement", "return_expression", "yield", "yield_expression", "arrow_expression_clause", "function_body"}
)
_NAME_SHAPED_NODE_TYPES = frozenset(
    {
        "identifier",
        "member_access_expression",
        "generic_name",
        "qualified_name",
        "attribute",
        "member_expression",
        "scoped_identifier",
        "field_access",
        "selector_expression",
    }
)
# Grammar roles that inspect a type or variant at runtime, rather than construct it.
_RUNTIME_TYPE_FIELDS = {
    "except_clause": "value",
    "catch_clause": "type",
    "catch_declaration": "type",
    "instanceof_expression": "right",
    "type_assertion_expression": "type",
    "type_case": "type",
    "is_pattern_expression": "pattern",
    "declaration_pattern": "type",
    "type_pattern": "type",
    "recursive_pattern": "type",
    "let_condition": "pattern",
    "let_declaration": "pattern",
}
_RUNTIME_TYPE_GROUPS = frozenset({"catch_type", "match_pattern", "type_test", "constant_pattern", "case_pattern"})
# Why: Rust spells a pattern binding in lower case and a unit variant or constant in upper case.
_LOWERCASE_BINDING_SUFFIXES = frozenset({".rs"})
_TYPE_TEST_OPERATORS = frozenset({"instanceof", "is", "!is"})
_RUNTIME_REFERENCE_WRAPPERS = frozenset(
    {
        "slice_type",
        "slice_pattern",
        "tuple",
        "parenthesized_expression",
        "type_list",
        "catch_type",
        "type_test",
        "named_type",
        "pointer_type",
        "nullable_type",
        "match_pattern",
        "or_pattern",
        "reference_pattern",
        "tuple_struct_pattern",
        "constant_pattern",
        "negated_pattern",
        "binary_pattern",
        "parenthesized_pattern",
        "tuple_pattern",
        "case_pattern",
        "union_pattern",
        "list_pattern",
    }
)
_RUNTIME_REFERENCE_NAMES = _NAME_SHAPED_NODE_TYPES | frozenset(
    {"type_identifier", "name", "user_type", "scoped_type_identifier", "qualified_type"}
)
# Literals that hold a group of values, each of which can be a name: a dispatch table is
# written as one of these and every callable in it is reached through it.
_VALUE_GROUP_NODE_TYPES = frozenset(
    {
        "dictionary",  # Python
        "list",
        "tuple",
        "set",
        "pair",
        "keyword_argument",
        "object",  # JavaScript, TypeScript
        "array",
        "array_creation_expression",  # C#
        "expression_list",  # Go
        "composite_literal",
        "literal_value",
        "literal_element",
        "keyed_element",
        "array_expression",  # Rust
        "tuple_expression",
    }
)
_TYPE_DECLARATION_NODE_TYPES = frozenset(
    {
        "class_declaration",
        "interface_declaration",
        "record_declaration",
        "struct_declaration",
        "object_declaration",
        "class_specifier",
        "struct_specifier",
    }
)
_BASE_LIST_NODE_TYPES = frozenset(
    {"base_list", "superclass", "super_interfaces", "extends_interfaces", "base_class_clause"}
)
# Kotlin writes each supertype -- ``Animal``, ``Animal(1)``, ``Animal by impl`` -- as its own child of the
# declaration, wrapped around one ``user_type``.
_DELEGATION_SPECIFIER_NODE_TYPES = frozenset({"delegation_specifier"})
# Kotlin declarations, whose grammar labels no name: the name is the first name written directly under them.
_KOTLIN_NAMED_DECLARATION_NODE_TYPES = frozenset(
    {"class_declaration", "object_declaration", "companion_object", "function_declaration", "type_alias"}
)
_KOTLIN_USER_TYPE_NODE_TYPES = frozenset({"user_type"})
# Kotlin declarations the server names alike, told apart by their parameter types.
_KOTLIN_FUNCTION_NODE_TYPES = frozenset({"function_declaration"})
_KOTLIN_CONSTRUCTOR_NODE_TYPES = frozenset({"primary_constructor", "secondary_constructor"})
_KOTLIN_PARAMETER_NODE_TYPES = frozenset({"parameter", "class_parameter"})
# A primary constructor holds its parameters itself; a function or secondary constructor in a list.
_KOTLIN_PARAMETER_LIST_NODE_TYPES = frozenset({"function_value_parameters"})
# What a parameter writes besides its type.
_KOTLIN_PARAMETER_PART_NODE_TYPES = frozenset({"simple_identifier", "modifiers", "binding_pattern_kind"})
_ARGUMENT_HOLDER_NODE_TYPES = frozenset({"call_expression", "constructor_invocation", "constructor_delegation_call"})
_KOTLIN_DOC_COMMENT_NODE_TYPES = frozenset({"multiline_comment"})
_TYPE_ARGUMENTS = re.compile(r"<[^<>]*>")
# A package segment is lower case; an outer type's name before a nested one is kept, so
# ``PublicKeyCredentialEntry.Builder`` and ``PasswordCredentialEntry.Builder`` stay apart.
_KOTLIN_PACKAGE_QUALIFIER = re.compile(r"\b[a-z_][\w`]*\.(?=[\w`])")
# C# declarations csharp-ls reports as document symbols, and the LSP kind it gives each.
_CSHARP_NAMESPACE_NODE_TYPES = frozenset({"namespace_declaration", "file_scoped_namespace_declaration"})
_CSHARP_SYMBOL_KINDS: dict[str, int] = {
    "class_declaration": NodeType.CLASS,
    "record_declaration": NodeType.CLASS,
    "delegate_declaration": NodeType.CLASS,
    "struct_declaration": NodeType.STRUCT,
    "record_struct_declaration": NodeType.STRUCT,
    "interface_declaration": NodeType.INTERFACE,
    "enum_declaration": NodeType.ENUM,
    "enum_member_declaration": NodeType.ENUM_MEMBER,
    "method_declaration": NodeType.METHOD,
    "destructor_declaration": NodeType.METHOD,
    "constructor_declaration": NodeType.CONSTRUCTOR,
    "property_declaration": NodeType.PROPERTY,
    "indexer_declaration": NodeType.PROPERTY,
    "field_declaration": NodeType.FIELD,
    "event_field_declaration": NodeType.EVENT,
    "event_declaration": NodeType.EVENT,
    "operator_declaration": NodeType.OPERATOR,
    "conversion_operator_declaration": NodeType.OPERATOR,
}
_CSHARP_PARAMETER_LIST_NODE_TYPES = frozenset({"parameter_list", "bracketed_parameter_list"})
_CSHARP_TYPE_SYMBOL_NODE_TYPES = frozenset(
    {
        "class_declaration",
        "record_declaration",
        "delegate_declaration",
        "struct_declaration",
        "record_struct_declaration",
        "interface_declaration",
        "enum_declaration",
    }
)
_CSHARP_CALLABLE_MEMBER_NODE_TYPES = frozenset(
    {
        "method_declaration",
        "destructor_declaration",
        "constructor_declaration",
        "indexer_declaration",
        "operator_declaration",
        "conversion_operator_declaration",
    }
)
_CSHARP_LITERAL_NODE_TYPES = frozenset(
    {
        "string_literal",
        "verbatim_string_literal",
        "raw_string_literal",
        "character_literal",
        "interpolated_string_expression",
    }
)
_CSHARP_UNNAMED_MEMBER_NODE_TYPES = frozenset(
    {"indexer_declaration", "operator_declaration", "conversion_operator_declaration"}
)
# Java groups several bases under one node; C# wraps a record's base in its
# primary-constructor call, whose ``type`` field is the base itself.
_BASE_GROUP_NODE_TYPES = frozenset({"type_list"})
_MEMBER_DECLARATION_NODE_TYPES = frozenset(
    {"method_declaration", "property_declaration", "indexer_declaration", "event_declaration"}
)
_GENERIC_PARAMETER_LIST_NODE_TYPES = frozenset({"type_parameter_list", "type_argument_list"})
_QUALIFIED_NAME_NODE_TYPES = frozenset({"qualified_name", "alias_qualified_name"})
# Conditional-compilation lines, blanked (not removed) so byte offsets survive.
# Restricted to languages where ``#`` opens a directive rather than a comment.
_DIRECTIVE_LINE = re.compile(rb"(?m)^[ \t]*#[^\n]*")
_PREPROCESSOR_SUFFIXES = frozenset({".cs"})
# Ceiling on retained tree-sitter nodes. Trees are by far the largest thing this
# class touches — retaining one per file cost 2.2GB on a 5k-file C# repo — and
# the common path needs each exactly once, to build that file's usage index,
# which is cached separately and outlives the tree. Measured: going from
# unbounded to 500k costs no wall-clock, because nothing re-reads a tree.
TREE_NODE_BUDGET = 500_000


def dispatch_type_name(name: str, arity: int) -> str:
    """A type as virtual dispatch keys it: ``Pool`2`` for ``Pool<T, U>``.

    Why: ``Base`` and ``Base<T>`` are distinct types, and source names a base without its parameters.
    """
    return f"{name}`{arity}" if arity else name


def _error_node_count(tree: Tree) -> int:
    count = 0
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            count += 1
        stack.extend(node.children)
    return count


def _applied_inside_opaque_arguments(node: TreeSitterNode) -> bool:
    """Whether *node* is a name applied to a parenthesised group inside an opaque body.

    Why: ``println!("{}", cat.speak())`` keeps its arguments as one unparsed token sequence,
    but the server expands the macro and answers at the position all the same.
    """
    parent = node.parent
    if parent is None or parent.type not in _OPAQUE_ARGUMENT_NODE_TYPES:
        return False
    applied = node.next_sibling
    return (
        applied is not None
        and applied.type in _OPAQUE_ARGUMENT_NODE_TYPES
        and applied.text is not None
        and applied.text.startswith(b"(")
    )


def _line_start_offsets(content: bytes) -> tuple[int, ...]:
    """The byte offset at which each line of *content* begins."""
    offsets = [0]
    end = content.find(b"\n")
    while end != -1:
        offsets.append(end + 1)
        end = content.find(b"\n", end + 1)
    return tuple(offsets)


@dataclass(frozen=True)
class ParsedSource:
    content: bytes
    tree: Tree
    # Where every line of ``content`` begins, kept only for a file that needs the
    # conversion below.
    line_starts: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        # Why: tree-sitter counts a column in bytes, LSP in UTF-16 code units. The two
        # agree for an all-ASCII file, which is almost every file, so the offsets exist
        # only where they do not.
        if not self.content.isascii():
            object.__setattr__(self, "line_starts", _line_start_offsets(self.content))

    def lsp_position(self, point: Point) -> tuple[int, int]:
        """The line and character an LSP request must carry to name *point*."""
        if not self.line_starts or point.row >= len(self.line_starts):
            return point.row, point.column
        start = self.line_starts[point.row]
        prefix = self.content[start : start + point.column]
        if prefix.isascii():
            return point.row, point.column
        return point.row, sum(
            2 if ord(char) > _MAX_SINGLE_UTF16_UNIT_CODE_POINT else 1 for char in prefix.decode("utf8", "replace")
        )

    def byte_column(self, line: int, character: int) -> int:
        """The tree-sitter column that the LSP *character* of *line* falls at."""
        if not self.line_starts or line >= len(self.line_starts):
            return character
        end = self.line_starts[line + 1] if line + 1 < len(self.line_starts) else len(self.content)
        raw = self.content[self.line_starts[line] : end]
        if raw.isascii():
            return character
        column = units = 0
        for char in raw.decode("utf8", "replace"):
            if units >= character:
                break
            units += 2 if ord(char) > _MAX_SINGLE_UTF16_UNIT_CODE_POINT else 1
            column += len(char.encode("utf8"))
        return column + max(0, character - units)


@dataclass(frozen=True)
class KotlinDeclarations:
    """What the Kotlin server's document symbols leave out, by the LSP position each symbol starts at."""

    kinds: dict[tuple[int, int], NodeType]
    """Interfaces, enums and enum entries, which the server reports as plain classes."""
    signatures: dict[tuple[int, int], str]
    """Each function and constructor's parameter types, ``(Int, String)``, an extension's receiver first."""


@dataclass(frozen=True)
class SourceUsageIndex:
    construction_start_positions: set[tuple[int, int]]
    # Each name bound to a function literal, to where the literal starts.
    function_values: dict[tuple[int, int], tuple[int, int]]
    arrow_bindings: set[tuple[int, int]]
    base_member_positions: set[tuple[int, int]]
    self_member_positions: set[tuple[int, int]]
    setter_positions: set[tuple[int, int]]
    # Each overload signature's name, to the name of the implementation it overloads.
    overload_implementations: dict[tuple[int, int], tuple[int, int]]


class SourceInspector:
    """Reads source files and finds call sites from tree-sitter ASTs."""

    def __init__(self, tree_node_budget: int = TREE_NODE_BUDGET) -> None:
        self._file_content_cache: dict[str, list[str]] = {}
        # LRU, evicted against ``_tree_node_budget``. Ordered so the oldest tree
        # goes first; everything derived from a tree is cached in its own map.
        self._parsed_cache: OrderedDict[str, ParsedSource] = OrderedDict()
        self._parsed_nodes = 0
        self._tree_node_budget = tree_node_budget
        self._trees_evicted = 0
        self._parser_by_suffix: dict[str, Parser] = {}
        self._usage_index_cache: dict[str, SourceUsageIndex] = {}
        # Retained across tree eviction; paths stay local.
        self.parsed_file_errors: dict[str, int] = {}
        self.parse_error_samples: dict[str, list[dict]] = {}
        # A declared generic type's own parameter names, by dispatch name; the server drops them,
        # so a base's arguments know what they rewrite only through here.
        self.declared_type_parameters: dict[str, tuple[str, ...]] = {}

    def cache_stats(self) -> dict[str, int]:
        """Retained per-file cache sizes, for the memory checkpoint log."""
        usage_entries = sum(
            len(index.construction_start_positions)
            + len(index.function_values)
            + len(index.arrow_bindings)
            + len(index.base_member_positions)
            + len(index.self_member_positions)
            + len(index.setter_positions)
            + len(index.overload_implementations)
            for index in self._usage_index_cache.values()
        )
        return {
            "parsed_files": len(self._parsed_cache),
            "tree_nodes": self._parsed_nodes,
            "trees_evicted": self._trees_evicted,
            "line_files": len(self._file_content_cache),
            "lines": sum(len(lines) for lines in self._file_content_cache.values()),
            "usage_files": len(self._usage_index_cache),
            "usage_entries": usage_entries,
        }

    def get_source_line(self, file_path: Path, line: int) -> str | None:
        """Get a source line from cache, loading the file if needed."""
        lines = self.get_file_lines(file_path)
        if lines is None or line >= len(lines):
            return None
        return lines[line]

    def get_file_lines(self, file_path: Path) -> list[str] | None:
        """Get all lines of a file from cache, loading if needed."""
        file_key = str(file_path)
        if file_key not in self._file_content_cache:
            content = self._read_file_bytes(file_path)
            if content is None:
                return None
            self._file_content_cache[file_key] = content.decode(errors="replace").splitlines()
        return self._file_content_cache[file_key]

    def declared_name_at(self, file_path: Path, line: int, character: int) -> str:
        """The name of the callable or class declared at a zero-based position, or empty when none is.

        Why it must name a declaration with parameters or a body: a parameter, a local or an
        import binding can share its name with a declaration elsewhere in the file without being it.
        """
        parsed = self._parse(file_path)
        if parsed is None:
            return ""
        row, column = line, parsed.byte_column(line, character)
        name = parsed.tree.root_node.named_descendant_for_point_range((row, column), (row, column))
        declaration = name.parent if name is not None else None
        if (
            name is None
            or declaration is None
            or name.start_point != (row, column)
            or declaration.child_by_field_name("name") != name
            or (
                declaration.child_by_field_name("parameters") is None
                and declaration.child_by_field_name("body") is None
            )
        ):
            return ""
        return parsed.content[name.start_byte : name.end_byte].decode("utf8", "replace")

    def is_construction_site(self, site: CallSite) -> bool:
        """Whether the call at *site* runs a constructor.

        Why not permissive when the file cannot be parsed: this gates *synthesising*
        constructor edges, so an unreadable file should add none rather than one for every
        class a caller merely mentions.
        """
        usage_index = self._usage_index(Path(site.file))
        if usage_index is None:
            return False
        return (site.line - 1, site.column - 1) in usage_index.construction_start_positions

    def names_base_member(self, site: CallSite) -> bool:
        """Whether *site* names its member on the base class -- ``super.m()``, ``super.m.apply(...)`` -- so no override runs."""
        usage_index = self._usage_index(Path(site.file))
        return usage_index is not None and (site.lsp_line, site.lsp_column) in usage_index.base_member_positions

    def names_self_member(self, site: CallSite) -> bool:
        """Whether *site* calls a member on the running object -- C# ``M()``, ``this.M()`` -- so only its own type's overrides run."""
        usage_index = self._usage_index(Path(site.file))
        return usage_index is not None and (site.lsp_line, site.lsp_column) in usage_index.self_member_positions

    def find_call_sites(self, file_path: Path) -> list[CallSite]:
        """Find definition-query positions for identifiers used at call sites."""
        parsed = self._parse(file_path)
        if parsed is None:
            return []

        sites: list[CallSite] = []
        seen: set[tuple[int, int]] = set()
        for node in self._walk(parsed.tree.root_node):
            target = self._call_target_node(node)
            if target is None:
                continue
            pos = parsed.lsp_position(target.start_point)
            if pos in seen:
                continue
            seen.add(pos)
            sites.append(CallSite.from_lsp_position(file=str(file_path), line=pos[0], column=pos[1]))
        return sites

    def cpp_local_callables(self, file_path: Path) -> list[dict]:
        """Source ranges for lambdas and friend definitions missing from clangd's document outline."""
        parsed = self._parse(file_path)
        if parsed is None:
            return []
        symbols = []
        for node in self._walk(parsed.tree.root_node):
            detail = ""
            if node.type == "lambda_expression":
                name_node = node
                row, col = parsed.lsp_position(node.start_point)
                name = f"lambda@{row + 1}:{col + 1}"
            elif node.type == "function_definition" and node.parent and node.parent.type == "friend_declaration":
                declarator = node.child_by_field_name("declarator")
                if declarator is None:
                    continue
                name_node = declarator.child_by_field_name("declarator")
                if name_node is None:
                    continue
                name = parsed.content[name_node.start_byte : name_node.end_byte].decode("utf8")
                detail = parsed.content[declarator.start_byte : declarator.end_byte].decode("utf8")
            else:
                continue
            start = parsed.lsp_position(node.start_point)
            end = parsed.lsp_position(node.end_point)
            selected = parsed.lsp_position(name_node.start_point)
            symbols.append(
                {
                    "name": name,
                    "kind": NodeType.FUNCTION,
                    "detail": detail,
                    "range": {
                        "start": {"line": start[0], "character": start[1]},
                        "end": {"line": end[0], "character": end[1]},
                    },
                    "selectionRange": {
                        "start": {"line": selected[0], "character": selected[1]},
                        "end": {"line": selected[0], "character": selected[1] + 1},
                    },
                }
            )
        return symbols

    def cpp_has_automatic_storage(self, file_path: Path, line: int, character: int) -> bool:
        """Whether a local declaration owns its object until scope exit, rather than static/thread storage."""
        parsed = self._parse(file_path)
        if parsed is None:
            return False
        point = (line, parsed.byte_column(line, character))
        node = parsed.tree.root_node.named_descendant_for_point_range(point, point)
        while node is not None and node.type != "declaration":
            node = node.parent
        return node is not None and not any(
            child.type == "storage_class_specifier" and child.text in {b"static", b"thread_local", b"extern"}
            for child in node.children
        )

    def find_collection_initializer_sites(self, file_path: Path) -> list[CallSite]:
        """Creations whose braces hold elements rather than property assignments.

        ``new Bag { 1, 2 }`` calls ``Bag.Add`` once per element; the position is
        the creation's own, so the caller can hang the extra edges off whatever
        that resolves to.
        """
        parsed = self._parse(file_path)
        if parsed is None:
            return []

        sites: list[CallSite] = []
        seen: set[tuple[int, int]] = set()
        for node in self._walk(parsed.tree.root_node):
            if node.type not in _CONSTRUCTOR_NODE_TYPES | _IMPLICIT_CONSTRUCTOR_NODE_TYPES:
                continue
            initializer = node.child_by_field_name("initializer")
            if initializer is None or not any(
                child.type not in _OBJECT_INITIALIZER_NODE_TYPES for child in initializer.named_children
            ):
                continue
            target = self._call_target_node(node)
            if target is None:
                continue
            position = parsed.lsp_position(target.start_point)
            if position in seen:
                continue
            seen.add(position)
            sites.append(CallSite.from_lsp_position(file=str(file_path), line=position[0], column=position[1]))
        return sites

    def find_iterated_expression_sites(self, file_path: Path) -> list[CallSite]:
        """Positions of expressions being iterated over.

        Iterating a value calls ``GetEnumerator`` on its type, but the type is
        nowhere in the syntax — only the value is — so these positions are meant
        for a type query rather than the definition query the other sites use.
        """
        parsed = self._parse(file_path)
        if parsed is None:
            return []

        sites: list[CallSite] = []
        seen: set[tuple[int, int]] = set()
        for node in self._walk(parsed.tree.root_node):
            if node.type not in _ITERATION_NODE_TYPES:
                continue
            iterated = self._select_query_node(node.child_by_field_name("right"))
            if iterated is None:
                continue
            position = parsed.lsp_position(iterated.start_point)
            if position in seen:
                continue
            seen.add(position)
            sites.append(CallSite.from_lsp_position(file=str(file_path), line=position[0], column=position[1]))
        return sites

    def identifier_at(self, file_path: Path, line: int, character: int) -> str | None:
        """The name, or the ``this`` / ``super`` keyword, starting at a zero-based position."""
        parsed = self._parse(file_path)
        if parsed is None:
            return None
        column = parsed.byte_column(line, character)
        node = parsed.tree.root_node.descendant_for_point_range((line, column), (line, column))
        if node is None or node.start_point != (line, column) or node.child_count:
            return None
        return parsed.content[node.start_byte : node.end_byte].decode("utf8", "replace")

    def call_argument_count(self, file_path: Path, line: int, character: int) -> int | None:
        """How many arguments the call whose callee is at a zero-based position passes, a trailing lambda included.

        Why: a server that answers a constructor call with its class leaves the overload to be picked by arity.
        """
        parsed = self._parse(file_path)
        if parsed is None:
            return None
        row, column = line, parsed.byte_column(line, character)
        node = parsed.tree.root_node.named_descendant_for_point_range((row, column), (row, column))
        for _ in range(6):
            if node is None or node.type in _ARGUMENT_HOLDER_NODE_TYPES:
                break
            node = node.parent
        if node is None or node.type not in _ARGUMENT_HOLDER_NODE_TYPES:
            return None
        count, queue = 0, list(node.named_children)
        while queue:
            current = queue.pop(0)
            if current.type == "value_arguments":
                count += sum(1 for child in current.named_children if child.type == "value_argument")
            elif (
                current.type in ("annotated_lambda", "lambda_literal")
                and current.parent is not None
                and current.parent.type == "call_suffix"
            ):
                count += 1
            elif current.type == "call_suffix":
                queue.extend(current.named_children)
        return count

    def declares_function_value(self, file_path: Path, line: int, character: int) -> bool:
        """Whether the declaration at this position is a name bound to a function literal.

        Why: ``const handler = () => ...`` is a callable target a server reports as a
        variable, so a method group resolving to it would otherwise be discarded as a value.
        """
        return (line, character) in self.function_values(file_path)

    def function_values(self, file_path: Path) -> dict[tuple[int, int], tuple[int, int]]:
        """Each name the file binds to a function literal, mapped to where that literal starts."""
        usage_index = self._usage_index(file_path)
        return usage_index.function_values if usage_index is not None else {}

    def arrow_bindings(self, file_path: Path) -> set[tuple[int, int]]:
        """LSP positions of names bound to arrow functions."""
        usage_index = self._usage_index(file_path)
        return usage_index.arrow_bindings if usage_index is not None else set()

    def overload_implementations(self, file_path: Path) -> dict[tuple[int, int], tuple[int, int]]:
        """Each overload signature the file declares, by its name's position, to where its implementation is named."""
        usage_index = self._usage_index(file_path)
        return usage_index.overload_implementations if usage_index is not None else {}

    def declares_setter(self, file_path: Path, line: int, character: int) -> bool:
        """Whether the name declared at this position is a setter, which writing the member calls."""
        usage_index = self._usage_index(file_path)
        return usage_index is not None and (line, character) in usage_index.setter_positions

    def attribution_position(self, file_path: Path, line: int, character: int) -> tuple[int, int]:
        """The position that decides which declaration a call written here belongs to.

        Why: a decorator, annotation or attribute runs where it is written but belongs to the
        member it decorates, so the lookup is redirected to that member's name.
        """
        parsed = self._parse(file_path)
        if parsed is None:
            return (line, character)
        row, column = line, parsed.byte_column(line, character)
        node = self._smallest_named_node_covering_range(parsed.tree.root_node, row, column, column)
        while node is not None and node.type not in _DECORATION_NODE_TYPES:
            node = node.parent
        while node is not None and node.parent is not None:
            declared = self._declared_name(node.parent) or self._following_declaration_name(node)
            if declared is not None:
                return parsed.lsp_position(declared.start_point)
            node = node.parent
        return (line, character)

    def receivers_of(self, file_path: Path, sites: list[CallSite]) -> dict[tuple[int, int], tuple[CallSite, str]]:
        """The *sites* that call ``receiver.member(...)`` on a bare-name receiver, by the receiver's position.

        Why: when the member's own definition leaves the repository -- an object typed as
        ``console``, a re-export -- the receiver still names something this repository declares.
        """
        parsed = self._parse(file_path)
        if parsed is None or not sites:
            return {}

        wanted = {(site.lsp_line, site.lsp_column): site for site in sites}
        receivers: dict[tuple[int, int], tuple[CallSite, str]] = {}
        for node in self._walk(parsed.tree.root_node):
            if node.type not in _CALL_NODE_TYPES:
                continue
            access = node.child_by_field_name("function") or node.child_by_field_name("name")
            if access is None or access.type not in _MEMBER_ACCESS_NODE_TYPES:
                continue
            receiver = access.child_by_field_name("object")
            member = self._select_query_node(access)
            if receiver is None or receiver.type != "identifier" or member is None:
                continue
            site = wanted.get(parsed.lsp_position(member.start_point))
            if site is not None:
                name = parsed.content[member.start_byte : member.end_byte].decode("utf8", "replace")
                receivers[parsed.lsp_position(receiver.start_point)] = (site, name)
        return receivers

    def find_method_group_sites(self, file_path: Path) -> list[CallSite]:
        """Positions where naming a method passes it as a value rather than calling it.

        Covers arguments (``MapGet("/i", Handler)``), event subscription
        (``consumer.Received += OnMessage``), assignment, ``return`` and
        expression bodies. Kept separate from ``find_call_sites`` because the
        same shapes are also every ordinary argument and every ordinary
        assignment, so the caller has to discard whatever does not resolve to
        something callable.
        """
        parsed = self._parse(file_path)
        if parsed is None:
            return []

        sites: list[CallSite] = []
        seen: set[tuple[int, int]] = set()
        for node in self._walk(parsed.tree.root_node):
            for expression in self._method_group_candidates(node):
                target = self._select_query_node(expression)
                if target is None:
                    continue
                pos = parsed.lsp_position(target.start_point)
                if pos in seen:
                    continue
                seen.add(pos)
                sites.append(CallSite.from_lsp_position(file=str(file_path), line=pos[0], column=pos[1]))
        return sites

    def find_runtime_reference_sites(self, file_path: Path) -> list[CallSite]:
        """Types and variants inspected by handlers, type tests, and patterns, without invoking them."""
        parsed = self._parse(file_path)
        if parsed is None:
            return []
        lowercase_bindings = file_path.suffix.lower() in _LOWERCASE_BINDING_SUFFIXES
        positions: set[tuple[int, int]] = set()
        for node in self._walk(parsed.tree.root_node):
            field = _RUNTIME_TYPE_FIELDS.get(node.type)
            if field is not None:
                operands = node.children_by_field_name(field)
                if not operands and node.type == "type_pattern":
                    # Java's type pattern holds its type unlabelled, ahead of the binding.
                    operands = node.named_children[:-1]
            elif node.type in _RUNTIME_TYPE_GROUPS:
                operands = [node]
            elif node.type == "catch_block":
                operands = [child for child in node.named_children if child.type == "user_type"]
            elif node.type in {"binary_expression", "check_expression", "is_expression"} and any(
                child.type in _TYPE_TEST_OPERATORS for child in node.children
            ):
                operands = node.named_children[-1:]
            else:
                continue
            for operand in operands:
                for name in self._runtime_reference_names(operand):
                    if lowercase_bindings and name.type == "identifier" and not (name.text or b"")[:1].isupper():
                        continue
                    target = self._select_query_node(name)
                    if target is not None:
                        positions.add(parsed.lsp_position(target.start_point))
        return [
            CallSite.from_lsp_position(file=str(file_path), line=line, column=column)
            for line, column in sorted(positions)
        ]

    def find_member_sites(self, file_path: Path, names: Collection[str]) -> tuple[list[CallSite], list[CallSite]]:
        """Positions of the members read, and of the members written, under one of *names*.

        Why: reading a property runs its getter and writing one its setter, and a method read
        without a call is handed on -- ``this.redraw.bind(this)`` -- yet none of them is a call site
        or a position that passes a value. A member named in a type is not read at run time.
        """
        parsed = self._parse(file_path)
        if parsed is None or not names:
            return [], []

        if file_path.suffix == ".dart":
            names = {name.removesuffix("=") for name in names}
        reads: list[CallSite] = []
        writes: list[CallSite] = []
        stack = [parsed.tree.root_node]
        while stack:
            node = stack.pop()
            if node.type in _TYPE_POSITION_NODE_TYPES:
                continue
            stack.extend(reversed(node.children))
            bare_dart_name = (
                file_path.suffix == ".dart"
                and node.type == "identifier"
                and node.parent is not None
                and node.parent.type not in _MEMBER_ACCESS_NODE_TYPES
                and not node.parent.type.endswith("_signature")
                and node.parent.type not in {"formal_parameter", "class_definition"}
            )
            if node.type not in _MEMBER_ACCESS_NODE_TYPES and not bare_dart_name:
                continue
            member = self._select_query_node(node)
            if (
                member is None
                or parsed.content[member.start_byte : member.end_byte].decode("utf8", "replace") not in names
            ):
                continue
            pos = parsed.lsp_position(member.start_point)
            parent = node.parent
            if parent is not None and parent.type == "assignable_expression" and node == parent.named_children[-1]:
                node, parent = parent, parent.parent
            written = (
                parent is not None
                and parent.type in _ASSIGNMENT_NODE_TYPES
                and (parent.child_by_field_name("left") or parent.named_children[0]) == node
            )
            if parent is not None and parent.type == "cascade_section":
                written = any(
                    (child.type.endswith("assignment_operator") or child.type == "=")
                    and child.prev_named_sibling == node
                    for child in parent.children
                )
            (writes if written else reads).append(
                CallSite.from_lsp_position(file=str(file_path), line=pos[0], column=pos[1])
            )
        return reads, writes

    def find_type_bases_with_arguments(
        self, file_path: Path
    ) -> list[tuple[str, list[str], dict[str, list[list[str]]]]]:
        """``find_type_bases`` with each base's type argument lists, keyed by the base's dispatch name.

        Why separate: the parser already reads the arguments while building a base's dispatch name,
        and an override is written with the subclass's arguments substituted for the base's
        parameters -- ``Visitor<TState, TResult>``'s ``VisitScalar(TState, Value)`` appears in
        ``JsonFormatter : Visitor<TextWriter, bool>`` as ``VisitScalar(TextWriter, Value)``.
        A base named without arguments maps to nothing, since it substitutes nothing.
        """
        declared_parameters: dict[str, list[str]] = {}
        parsed = self._parse(file_path)
        if parsed is None:
            return []

        def text(node: TreeSitterNode) -> str:
            return parsed.content[node.start_byte : node.end_byte].decode("utf8", "replace")

        def arguments(node: TreeSitterNode) -> list[str]:
            # A qualified base (``N.Base<int>``) keeps its arguments under the name child, which
            # ``_generic_arity`` unwraps the same way.
            while node.type in _QUALIFIED_NAME_NODE_TYPES and (name := node.child_by_field_name("name")):
                node = name
            found = next((child for child in node.children if child.type in _GENERIC_PARAMETER_LIST_NODE_TYPES), None)
            if found is None:
                return []
            return [
                text(child) for child in found.named_children if child.type != "attribute_list" and not child.is_extra
            ]

        declarations: list[tuple[str, list[str], dict[str, list[list[str]]]]] = []
        for node in self._walk(parsed.tree.root_node):
            owner = self._kotlin_enum_entry_owner(node)
            if owner is not None:
                entry, enum = owner
                declarations.append((text(entry), [text(enum)], {}))
                continue
            if node.type not in _TYPE_DECLARATION_NODE_TYPES:
                continue
            name_node = self._declared_name(node)
            if name_node is None:
                continue
            declared_name = dispatch_type_name(text(name_node), self._generic_arity(node))
            # The server names a generic type without its parameters, so the parameters a base's
            # arguments rewrite are recorded beside the declaration that owns them — also for a
            # base nobody derives from in this file, which is the one declaring them.
            declared_parameters.setdefault(
                declared_name,
                [
                    text(parameter_name)
                    for param in self._type_parameter_nodes(node)
                    if (parameter_name := param.child_by_field_name("name")) is not None
                ],
            )
            bases: list[str] = []
            base_arguments: dict[str, list[list[str]]] = {}
            for base in self._base_type_nodes(node):
                base_name = dispatch_type_name(text(self._select_query_node(base) or base), self._generic_arity(base))
                bases.append(base_name)
                if named := arguments(base):
                    entries = base_arguments.setdefault(base_name, [])
                    if named not in entries:
                        entries.append(named)
            if bases:
                declarations.append((declared_name, bases, base_arguments))
        for declared_name, parameters in declared_parameters.items():
            if parameters:
                self.declared_type_parameters.setdefault(declared_name, tuple(parameters))
        return declarations

    def _method_group_candidates(self, node: TreeSitterNode) -> list[TreeSitterNode]:
        """Names in a position where naming something callable passes it as a value."""
        if node.type in {"constructor_tearoff", "dot_shorthand"} and any(
            child.type == "new" for child in node.children
        ):
            return [node]
        if node.type == "unconditional_assignable_selector" and any(
            child.type == "identifier" and child.text == b"new" for child in node.named_children
        ):
            # Dart's unnamed constructor tear-off has no member named "new" in the symbol table.
            return [node]
        if node.type in _CALLABLE_USAGE_ANCESTORS and self._parent_is_call_like(node):
            return [name for child in node.named_children for name in self._value_names(child)]

        if node.type == "jsx_expression" and node.parent is not None and node.parent.type == "jsx_attribute":
            # ``onClick={handler}`` passes the handler exactly as an argument would.
            return [name for child in node.named_children for name in self._value_names(child)]

        field = _VALUE_FIELD_BY_BINDING.get(node.type)
        if field is not None:
            candidate = node.child_by_field_name(field)
            if candidate is None and len(node.named_children) > 1:
                candidate = node.named_children[-1]
        elif node.type in _VALUE_BODY_NODE_TYPES:
            candidate = node.named_children[0] if node.named_children else None
        else:
            return []
        return self._value_names(candidate) if candidate is not None else []

    def _runtime_reference_names(self, node: TreeSitterNode) -> list[TreeSitterNode]:
        """Names in a matching operand; definition resolution rejects any that are bindings."""
        if node.type in _RUNTIME_REFERENCE_NAMES:
            return [node]
        if node.type == "as_pattern":
            return self._runtime_reference_names(node.named_children[0])
        if node.type == "dotted_name":
            # A bare name in a Python case pattern is a capture and a dotted one a value; only a class pattern names a type.
            return []
        if node.type == "class_pattern":
            return node.named_children[:1] + [
                name for child in node.named_children[1:] for name in self._runtime_reference_names(child)
            ]
        if node.type == "keyword_pattern":
            held = node.named_children[1:]
        elif node.type == "field_pattern":
            held = node.children_by_field_name("pattern")
        elif node.type == "captured_pattern":
            held = node.named_children[-1:]
        elif node.type == "struct_pattern":
            held = node.children_by_field_name("type")
            # Nested variants are dependencies too, but field names and bindings are not.
            held += [child for child in node.named_children if child.type.endswith("_pattern")]
        elif node.type in _RUNTIME_REFERENCE_WRAPPERS:
            held = [child for child in node.named_children if child != node.child_by_field_name("condition")]
        else:
            return []
        return [name for child in held for name in self._runtime_reference_names(child)]

    def _value_names(self, value: TreeSitterNode) -> list[TreeSitterNode]:
        """The names this value is, or holds, that could denote something callable.

        A bare name is one; a group of values (a dispatch table, a list of handlers, a labelled
        argument) is each of the names inside it. Anything else -- an arithmetic expression, a
        call, a string -- is a value in its own right and names nothing that is being passed.
        """
        if value.type in _NAME_SHAPED_NODE_TYPES:
            return [value]
        if value.type in _ARGUMENT_NODE_TYPES:
            held = value.named_children[-1:]
        elif value.type in _VALUE_GROUP_NODE_TYPES:
            # A labelled element -- ``key=handler``, ``run: handler`` -- passes its value, not its label.
            labelled = value.child_by_field_name("value")
            held = [labelled] if labelled is not None else value.named_children
        else:
            return []
        return [name for child in held for name in self._value_names(child)]

    @staticmethod
    def _following_declaration_name(node: TreeSitterNode) -> TreeSitterNode | None:
        """The name of the first sibling declared after *node*.

        Why: some grammars keep a decoration beside what it decorates rather than inside it.
        """
        parent = node.parent
        if parent is None:
            return None
        for sibling in parent.named_children:
            if sibling.start_byte >= node.end_byte:
                name = SourceInspector._declared_name(sibling)
                if name is not None:
                    return name
        return None

    @staticmethod
    def _read_file_bytes(file_path: Path) -> bytes | None:
        """Read a file's bytes. Deliberately uncached — both consumers (the
        parse tree and the decoded line list) cache their own derived product,
        so retaining the raw bytes as well just holds a third copy of the repo.
        """
        try:
            return file_path.read_bytes()
        except OSError:
            return None

    def _parse(self, file_path: Path) -> ParsedSource | None:
        file_key = str(file_path)
        cached = self._parsed_cache.get(file_key)
        if cached is not None:
            self._parsed_cache.move_to_end(file_key)
            return cached

        content = self._read_file_bytes(file_path)
        if content is None:
            return None
        parser = self._parser_for(file_path)
        if parser is None:
            return None

        suffix = file_path.suffix.lower()
        tree, original_errors, retry_errors = self._parse_tree(parser, content, suffix)
        parsed = ParsedSource(content=content, tree=tree)
        if file_key not in self.parsed_file_errors:
            errors = min(original_errors, retry_errors) if retry_errors is not None else original_errors
            self.parsed_file_errors[file_key] = errors
            if errors:
                # Why not fatal: syntax newer than the grammar costs calls inside the error, not the whole run.
                logger.warning("Parsed %s with %d error node(s); calls inside them are not seen", file_path, errors)
                remaining = MAX_PARSE_ERROR_SAMPLES - sum(len(samples) for samples in self.parse_error_samples.values())
                if remaining > 0:
                    self.parse_error_samples[file_key] = self._sample_parse_errors(
                        tree, suffix, original_errors, retry_errors, min(remaining, MAX_PARSE_ERRORS_PER_FILE)
                    )
        self._parsed_cache[file_key] = parsed
        self._parsed_nodes += parsed.tree.root_node.descendant_count
        self._evict_trees()
        return parsed

    @staticmethod
    def _parse_tree(parser: Parser, content: bytes, suffix: str) -> tuple[Tree, int, int | None]:
        """Parse *content*, retrying with conditional-compilation lines blanked.

        Why: a member body split across a ``#if`` — C#'s default-interface
        idiom, ``void Error<T>(...)`` then ``#if X`` then ``=> Write(...)`` —
        does not parse, and the call comes out as a constructor declaration
        inside an ERROR subtree, so the call-site walk cannot see it. Serilog's
        ILogger alone hides 55 calls that way. Blanking the directive lines
        keeps every other byte at its original offset, so positions still line
        up with what the language server was told about.
        """
        tree = parser.parse(content)
        original_errors = _error_node_count(tree) if tree.root_node.has_error else 0
        if not tree.root_node.has_error or suffix not in _PREPROCESSOR_SUFFIXES:
            return tree, original_errors, None
        blanked = _DIRECTIVE_LINE.sub(lambda m: b" " * len(m.group(0)), content)
        if blanked == content:
            return tree, original_errors, None
        retried = parser.parse(blanked)
        retry_errors = _error_node_count(retried)
        # Fewer errors wins rather than zero errors: blanking leaves both arms of
        # an ``#if``/``#else`` in place, so a file can improve enormously and
        # still not parse cleanly. Serilog's ILogger goes from 310 error nodes
        # and 18 invocations to 2 and 96.
        return retried if retry_errors < original_errors else tree, original_errors, retry_errors

    @staticmethod
    def _sample_parse_errors(
        tree: Tree, suffix: str, original_errors: int, retry_errors: int | None, limit: int
    ) -> list[dict]:
        """Capture bounded syntax traces without source text, identifiers, or paths."""
        factory = _LANGUAGE_BY_SUFFIX[suffix]
        grammar = (
            "tree-sitter-language-pack"
            if factory is kotlin_language
            else factory.__module__.split(".")[0].replace("_", "-")
        )
        versions = {}
        for package in ("tree-sitter", grammar):
            try:
                versions[package] = version(package)
            except PackageNotFoundError:
                versions[package] = "unknown"
        samples: list[dict] = []
        stack = [tree.root_node]
        while stack and len(samples) < limit:
            node = stack.pop()
            children = node.children
            # Tree-sitter caches subtree error flags; inspect only immediate children.
            has_error_descendant = any(
                child.has_error or child.type == "ERROR" or child.is_missing for child in children
            )
            if node.is_missing or (node.type == "ERROR" and not has_error_descendant):
                ancestry: list[str] = []
                ancestor: TreeSitterNode | None = node
                while ancestor is not None and len(ancestry) < 12:
                    ancestry.append(ancestor.type)
                    ancestor = ancestor.parent
                samples.append(
                    {
                        "file_extension": suffix,
                        "kind": "missing" if node.is_missing else "error",
                        "node_type": node.type,
                        "start_line": node.start_point.row + 1,
                        "start_byte_column": node.start_point.column + 1,
                        "end_line": node.end_point.row + 1,
                        "end_byte_column": node.end_point.column + 1,
                        "syntax_trace": list(reversed(ancestry)),
                        "trace_truncated": ancestor is not None,
                        "original_error_count": original_errors,
                        "retry_error_count": retry_errors,
                        "recovery_applied": retry_errors is not None and retry_errors < original_errors,
                        "grammar": grammar,
                        "grammar_version": versions[grammar],
                        "tree_sitter_version": versions["tree-sitter"],
                    }
                )
            stack.extend(reversed(children))
        return samples

    def _evict_trees(self) -> None:
        """Drop least-recently-parsed trees until the node budget is met."""
        while self._parsed_nodes > self._tree_node_budget and len(self._parsed_cache) > 1:
            _, evicted = self._parsed_cache.popitem(last=False)
            self._parsed_nodes -= evicted.tree.root_node.descendant_count
            self._trees_evicted += 1

    def _usage_index(self, file_path: Path) -> SourceUsageIndex | None:
        file_key = str(file_path)
        if file_key in self._usage_index_cache:
            return self._usage_index_cache[file_key]

        parsed = self._parse(file_path)
        if parsed is None:
            return None

        construction_start_positions: set[tuple[int, int]] = set()
        function_values: dict[tuple[int, int], tuple[int, int]] = {}
        arrow_bindings: set[tuple[int, int]] = set()
        base_member_positions: set[tuple[int, int]] = set()
        self_member_positions: set[tuple[int, int]] = set()
        setter_positions: set[tuple[int, int]] = set()
        overload_implementations: dict[tuple[int, int], tuple[int, int]] = {}
        language = SOURCE_EXTENSION_TO_LANGUAGE.get(file_path.suffix.lower())
        is_js_family = language in (Language.TYPESCRIPT, Language.JAVASCRIPT)
        is_csharp = language == Language.CSHARP
        for node in self._walk(parsed.tree.root_node):
            binding = self._function_value_binding(node, file_path, unwrap_value_groups=not is_js_family)
            if binding is not None:
                name, literal = binding
                position = parsed.lsp_position(name.start_point)
                function_values[position] = parsed.lsp_position(literal.start_point)
                if is_js_family and literal.type == "arrow_function":
                    arrow_bindings.add(position)

            setter = self._setter_name(node)
            if setter is not None:
                setter_positions.add(parsed.lsp_position(setter.start_point))

            overload = self._overload_implementation(node)
            if overload is not None:
                signature, implementation = overload
                overload_implementations[parsed.lsp_position(signature.start_point)] = parsed.lsp_position(
                    implementation.start_point
                )

            target = self._call_target_node(node)
            if target is not None and self._runs_a_constructor(node):
                construction_start_positions.add(parsed.lsp_position(target.start_point))

            # Named as a member access, or by a call that holds its receiver itself (``parent::m()``).
            member = (
                self._select_query_node(node)
                if node.type in _MEMBER_ACCESS_NODE_TYPES or node.type == "unconditional_assignable_selector"
                else None
            )
            if node.type in _CALL_NODE_TYPES:
                member = target
            if member is not None and self._names_base_receiver(node):
                base_member_positions.add(parsed.lsp_position(member.start_point))
            if is_csharp and target is not None and self._names_csharp_self_receiver(node):
                self_member_positions.add(parsed.lsp_position(target.start_point))

        usage_index = SourceUsageIndex(
            construction_start_positions=construction_start_positions,
            function_values=function_values,
            arrow_bindings=arrow_bindings,
            base_member_positions=base_member_positions,
            self_member_positions=self_member_positions,
            setter_positions=setter_positions,
            overload_implementations=overload_implementations,
        )
        self._usage_index_cache[file_key] = usage_index
        return usage_index

    def _function_value_binding(
        self, node: TreeSitterNode, file_path: Path, *, unwrap_value_groups: bool
    ) -> tuple[TreeSitterNode, TreeSitterNode] | None:
        """The name a binding declares and the function literal it binds that name to, when it binds one."""
        if node.type not in _FUNCTION_VALUE_HOLDER_NODE_TYPES:
            return None
        value = node.child_by_field_name(_VALUE_FIELD_BY_BINDING.get(node.type, "value"))
        # Go wraps single bindings in lists; JS/TS collections are not binding wrappers.
        if (
            unwrap_value_groups
            and value is not None
            and value.type in _VALUE_GROUP_NODE_TYPES
            and len(value.named_children) == 1
        ):
            value = value.named_children[0]
        # ``var a = (M.a = function () {})`` binds both names to the one literal.
        while value is not None:
            if value.type in _VALUE_FIELD_BY_BINDING:
                value = value.child_by_field_name(_VALUE_FIELD_BY_BINDING[value.type])
            elif value.type in {
                "parenthesized_expression",
                "as_expression",
                "satisfies_expression",
                "type_assertion",
                "non_null_expression",
                "instantiation_expression",
            }:
                children = [child for child in value.named_children if not child.is_extra]
                value = (children[-1] if value.type == "type_assertion" else children[0]) if children else None
            else:
                break
        if value is None or value.type not in _FUNCTION_LITERAL_NODE_TYPES:
            return None
        if value.type == "lambda_expression" and file_path.suffix.lower() not in LANGUAGE_EXTENSIONS[Language.CPP]:
            return None
        name = (
            node.child_by_field_name("name")
            or node.child_by_field_name("key")
            or node.child_by_field_name("left")
            or node.child_by_field_name("declarator")
        )
        if name is not None and name.type in _VALUE_GROUP_NODE_TYPES and len(name.named_children) == 1:
            name = name.named_children[0]
        # ``this.onMove = () => ...`` binds the member.
        if name is not None and name.type in _MEMBER_ACCESS_NODE_TYPES:
            name = self._select_query_node(name)
        return (name, value) if name is not None and name.type in _NAME_NODE_TYPES else None

    @staticmethod
    def _overload_implementation(node: TreeSitterNode) -> tuple[TreeSitterNode, TreeSitterNode] | None:
        """The name an overload signature declares and the name of the implementation it is completed by.

        Why the next declarations and not the file: overloads are written consecutively right above their
        implementation, and two classes in one file can both overload a member of the same name.
        """
        if node.type not in _SIGNATURE_NODE_TYPES:
            return None
        name = node.child_by_field_name("name")
        written = node.parent if node.parent is not None and node.parent.type == "export_statement" else node
        sibling = written.next_named_sibling
        while name is not None and sibling is not None:
            declaration = sibling.child_by_field_name("declaration") if sibling.type == "export_statement" else sibling
            declared = declaration.child_by_field_name("name") if declaration is not None else None
            if sibling.type == "comment":
                sibling = sibling.next_named_sibling
                continue
            if declared is None or declared.text != name.text:
                return None
            if declaration is not None and declaration.child_by_field_name("body") is not None:
                return name, declared
            sibling = sibling.next_named_sibling
        return None

    @staticmethod
    def _setter_name(node: TreeSitterNode) -> TreeSitterNode | None:
        """The name a setter declares: ``set title(value)``, or a definition decorated ``@title.setter``."""
        if node.type == "setter_signature":
            return next((child for child in node.named_children if child.type == "identifier"), None)
        if node.type == "method_definition" and any(child.type == "set" for child in node.children):
            return node.child_by_field_name("name")
        if node.type == "decorated_definition":
            definition = node.child_by_field_name("definition")
            decorators = [child for child in node.children if child.type == "decorator"]
            if definition is not None and any(d.text is not None and d.text.endswith(b".setter") for d in decorators):
                return definition.child_by_field_name("name")
        return None

    @staticmethod
    def _names_csharp_self_receiver(node: TreeSitterNode) -> bool:
        """Whether C# *node* invokes a member on the running object: ``M()``, ``M<T>()``, ``this.M()``."""
        if node.type != "invocation_expression":
            return False
        function = node.child_by_field_name("function")
        if function is None:
            return False
        if function.type in _CSHARP_SELF_CALLEE_NODE_TYPES:
            return True
        receiver = function.child_by_field_name("expression") if function.type == "member_access_expression" else None
        return receiver is not None and receiver.type == "this"

    @staticmethod
    def _names_base_receiver(node: TreeSitterNode) -> bool:
        """Whether *node* names its member on the base class: ``super.m``, ``super().m``, ``base.M``, ``parent::m()``."""
        if node.type == "unconditional_assignable_selector":
            previous = node.prev_named_sibling
            return previous is not None and previous.type == "super"
        access = node.child_by_field_name("function") or node
        field = access.child_by_field_name("field")
        if access.type == "qualified_identifier" or (field is not None and field.type == "qualified_identifier"):
            return True
        receiver = next(
            (found for field in ("object", "scope", "expression") if (found := access.child_by_field_name(field))),
            # C# leaves ``base`` in ``base.M`` under no field.
            access.children[0] if access.type in _MEMBER_ACCESS_NODE_TYPES and access.children else None,
        )
        if receiver is None:
            return False
        if receiver.type == "relative_scope":
            return receiver.text in (b"parent", b"self")
        if receiver.type in _CALL_NODE_TYPES:
            function = receiver.child_by_field_name("function")
            return function is not None and function.text == b"super"
        return receiver.type in _BASE_RECEIVER_NODE_TYPES

    def _parser_for(self, file_path: Path) -> Parser | None:
        suffix = file_path.suffix.lower()
        factory = _LANGUAGE_BY_SUFFIX.get(suffix)
        if factory is None:
            return None
        if suffix not in self._parser_by_suffix:
            language = factory()
            parser = Parser()
            parser.language = language if isinstance(language, TreeSitterLanguage) else TreeSitterLanguage(language)
            self._parser_by_suffix[suffix] = parser
        return self._parser_by_suffix[suffix]

    def _runs_a_constructor(self, node: TreeSitterNode) -> bool:
        """Whether this call node constructs, rather than merely naming, a type."""
        if node.type in _CONSTRUCTION_NODE_TYPES:
            return True
        # `Dog::new` constructs; `Dog::speak` does not.
        if node.type in _METHOD_REFERENCE_NODE_TYPES:
            return any(child.type == "new" for child in node.children)
        return False

    def _call_target_node(self, node: TreeSitterNode) -> TreeSitterNode | None:
        # Dart puts the callee before an argument selector, rather than inside a call node.
        if node.type == "argument_part":
            container = node.parent
            if container is not None and container.type == "selector":
                target = container.prev_named_sibling
            else:
                target = node.prev_named_sibling
            if target is not None and target.type == "selector":
                target = target.named_children[0] if target.named_children else None
            if target is not None and target.type in {
                "identifier",
                "unconditional_assignable_selector",
                "conditional_assignable_selector",
                "cascade_selector",
            }:
                return self._select_query_node(target)
            return None
        if node.type == "const_object_expression" or (
            node.type == "new_expression" and any(child.type == "type_identifier" for child in node.named_children)
        ):
            return next(
                (child for child in reversed(node.named_children) if child.type in {"identifier", "type_identifier"}),
                None,
            )
        if node.type in {"initializer_list_entry", "redirection"}:
            if any(child.type in {"super", "this"} for child in node.named_children):
                return next(
                    (child for child in reversed(node.named_children) if child.type in {"identifier", "super", "this"}),
                    None,
                )
        if node.type in _CALL_NODE_TYPES:
            function = (
                node.child_by_field_name("function")
                or node.child_by_field_name("constructor")
                or node.child_by_field_name("name")
            )
            if function is None and node.type in _UNLABELLED_CALL_NODE_TYPES and node.named_children:
                function = node.named_children[0]
                # ``run(x) { ... }`` hands a trailing lambda to the call inside, already a site of its own.
                if function.type in _UNLABELLED_CALL_NODE_TYPES:
                    return None
            return self._select_query_node(function)
        if node.type in _CONSTRUCTOR_NODE_TYPES:
            user_type = self._kotlin_user_type(node)
            if user_type is not None:
                return self._kotlin_type_name(user_type)
            for field_name in _CONSTRUCTOR_FIELD_NAMES:
                target = self._select_query_node(node.child_by_field_name(field_name))
                if target is not None:
                    return target
            return self._first_named_child_of_type(node, _NAME_NODE_TYPES)
        if node.type in _ATTRIBUTE_NODE_TYPES:
            # Applying an attribute constructs it, and the annotated member
            # genuinely depends on that type.
            return self._select_query_node(node.child_by_field_name("name"))
        if node.type in _CONSTRUCTOR_INITIALIZER_NODE_TYPES:
            # ``: this(...)`` / ``: base(...)`` — the keyword is what the server
            # resolves to the delegated constructor.
            return next((child for child in node.children if child.type in _CONSTRUCTOR_DELEGATION_KEYWORDS), None)
        if node.type in _IMPLICIT_CONSTRUCTOR_NODE_TYPES:
            # Target-typed ``new(...)``: the type lives on the assignment target,
            # so the only thing to query is the keyword itself. The server knows
            # what it infers to and answers with the constructor.
            return next((child for child in node.children if child.type == "new"), None)
        if node.type in _METHOD_REFERENCE_NODE_TYPES:
            # Kotlin's ``Dog::class`` is a class literal, not a reference to a callable.
            if any(child.type == "class" for child in node.children):
                return None
            return self._last_named_child_of_type(node, _NAME_NODE_TYPES)
        if node.type in _MEMBER_ACCESS_NODE_TYPES and node.named_children:
            suffix = node.named_children[-1]
            if suffix.type in _NAVIGATION_SUFFIX_NODE_TYPES and any(child.type == "::" for child in suffix.children):
                # ``this::class`` names no member, so its suffix holds no name.
                return next((child for child in suffix.named_children if child.type in _NAME_NODE_TYPES), None)
        if node.type in _MACRO_INVOCATION_NODE_TYPES:
            return self._select_query_node(node.child_by_field_name("macro"))
        if node.type in _JSX_ELEMENT_NODE_TYPES:
            return self._select_query_node(node.child_by_field_name("name"))
        if node.type in _DECORATOR_NODE_TYPES:
            named = node.named_children
            if named and named[0].type in _DECORATOR_NAME_NODE_TYPES:
                return self._select_query_node(named[0])
        if node.type in _NAME_NODE_TYPES and _applied_inside_opaque_arguments(node):
            return node
        return None

    def _select_query_node(self, node: TreeSitterNode | None) -> TreeSitterNode | None:
        if node is None:
            return None
        if node.type in {"constructor_tearoff", "dot_shorthand"}:
            keyword = next((child for child in node.children if child.type == "new"), None)
            if keyword is not None:
                return keyword
        for field_name in _CALL_TARGET_FIELD_NAMES:
            child = node.child_by_field_name(field_name)
            selected = self._select_query_node(child)
            if selected is not None:
                return selected
        if node.type in _GENERIC_TYPE_NODE_TYPES:
            return self._first_named_child_of_type(node, _NAME_NODE_TYPES)
        if node.type in _NAME_NODE_TYPES:
            return node
        return self._last_named_child_of_type(node, _NAME_NODE_TYPES)

    def find_type_bases(self, file_path: Path) -> list[tuple[str, list[str]]]:
        """Return ``(declared type name, base type names)`` for each type in the file.

        Why: csharp-ls answers neither ``textDocument/implementation`` nor
        ``typeHierarchy``, so the parse tree is the only place the inheritance
        needed to expand a virtual call into its overrides survives.
        """
        declarations: list[tuple[str, list[str]]] = []
        for name, bases, _ in self.find_type_bases_with_arguments(file_path):
            declarations.append((name, bases))
        return declarations

    def find_derived_type_names(self, file_path: Path) -> set[str]:
        """Every type name something in the file derives from.

        That is a declared type's bases, the type an anonymous class body extends, and the enum a Java enum constant
        with a body subclasses. Why: a member is only ever implemented in a type that derives from its owner, so an
        owner no file names here has no implementation to ask the server for.
        """
        parsed = self._parse(file_path)
        if parsed is None:
            return set()

        def simple_name(node: TreeSitterNode) -> str:
            # ``Outer<T>.@Nullable Factory<Map.Entry<K, V>>`` names ``Factory``: drop the type arguments, innermost
            # first, then the qualifier, then any annotation written before the name.
            written = parsed.content[node.start_byte : node.end_byte].decode("utf8", "replace")
            while _TYPE_ARGUMENTS.search(written):
                written = _TYPE_ARGUMENTS.sub("", written)
            return written.rsplit(".", 1)[-1].split()[-1]

        names: set[str] = set()
        for node in self._walk(parsed.tree.root_node):
            if node.type in _TYPE_DECLARATION_NODE_TYPES:
                names.update(simple_name(base) for base in self._base_type_nodes(node))
            if not any(child.type == "class_body" for child in node.named_children):
                continue
            if node.type == "object_creation_expression" and (created := node.child_by_field_name("type")):
                names.add(simple_name(created))
            elif node.type == "enum_constant" and node.parent is not None and node.parent.parent is not None:
                enum = node.parent.parent.child_by_field_name("name")
                if enum is not None:
                    names.add(simple_name(enum))
        return names

    def find_base_type_sites(self, file_path: Path) -> list[tuple[tuple[int, int], list[tuple[int, int]]]]:
        """Each type the file declares, by its name's position, with the positions naming its bases.

        Why positions: a base is written by its simple name, which several types can share, so only a
        definition query at the name tells which of them it is.
        """
        parsed = self._parse(file_path)
        if parsed is None:
            return []

        declarations: list[tuple[tuple[int, int], list[tuple[int, int]]]] = []
        for node in self._walk(parsed.tree.root_node):
            owner = self._kotlin_enum_entry_owner(node)
            if owner is not None:
                entry, enum = owner
                declarations.append((parsed.lsp_position(entry.start_point), [parsed.lsp_position(enum.start_point)]))
                continue
            if node.type not in _TYPE_DECLARATION_NODE_TYPES:
                continue
            name_node = self._declared_name(node)
            if name_node is None:
                continue
            bases = [
                parsed.lsp_position((self._select_query_node(base) or base).start_point)
                for base in self._base_type_nodes(node)
            ]
            if bases:
                declarations.append((parsed.lsp_position(name_node.start_point), bases))
        return declarations

    @staticmethod
    def _type_parameter_nodes(declaration: TreeSitterNode) -> list[TreeSitterNode]:
        """The ``type_parameter`` nodes a declaration's own ``<...>`` list names."""
        found = next(
            (child for child in declaration.children if child.type in _GENERIC_PARAMETER_LIST_NODE_TYPES), None
        )
        if found is None:
            return []
        return [child for child in found.named_children if child.type != "attribute_list" and not child.is_extra]

    @staticmethod
    def _generic_arity(node: TreeSitterNode) -> int:
        """How many type parameters a C# type declares, or type arguments a base type names."""
        while node.type in _QUALIFIED_NAME_NODE_TYPES and (name := node.child_by_field_name("name")) is not None:
            node = name
        found = next((child for child in node.children if child.type in _GENERIC_PARAMETER_LIST_NODE_TYPES), None)
        if found is None:
            return 0
        return sum(1 for child in found.named_children if child.type != "attribute_list" and not child.is_extra)

    @staticmethod
    def _base_type_nodes(declaration: TreeSitterNode) -> list[TreeSitterNode]:
        """The individual base types a type declaration names, past the wrappers grammars add."""
        nodes: list[TreeSitterNode] = []
        for child in declaration.children:
            if child.type in _DELEGATION_SPECIFIER_NODE_TYPES:
                user_type = SourceInspector._kotlin_user_type(child)
                name = SourceInspector._kotlin_type_name(user_type) if user_type is not None else None
                if name is not None:
                    nodes.append(name)
                continue
            if child.type not in _BASE_LIST_NODE_TYPES:
                continue
            for base in child.named_children:
                if base.type == "access_specifier":
                    continue
                if base.type in _BASE_GROUP_NODE_TYPES:
                    nodes.extend(base.named_children)
                else:
                    nodes.append(base.child_by_field_name("type") or base)
        return nodes

    @staticmethod
    def _kotlin_enum_entry_owner(node: TreeSitterNode) -> tuple[TreeSitterNode, TreeSitterNode] | None:
        """The names of a Kotlin enum entry with a body and of its enum, which that body subclasses."""
        if node.type != "enum_entry" or not any(child.type == "class_body" for child in node.named_children):
            return None
        entry = next((child for child in node.named_children if child.type in _NAME_NODE_TYPES), None)
        body = node.parent
        enum = SourceInspector._declared_name(body.parent) if body is not None and body.parent is not None else None
        return (entry, enum) if entry is not None and enum is not None else None

    @staticmethod
    def _declared_name(node: TreeSitterNode) -> TreeSitterNode | None:
        """The name a declaration declares; Kotlin's grammar labels none, so there it is the first name under it."""
        name = node.child_by_field_name("name")
        if name is not None or node.type not in _KOTLIN_NAMED_DECLARATION_NODE_TYPES:
            return name
        return next((child for child in node.named_children if child.type in _NAME_NODE_TYPES), None)

    @staticmethod
    def _kotlin_type_name(user_type: TreeSitterNode) -> TreeSitterNode | None:
        """The last segment of ``a.b.Base<T>``, which names the type; its arguments name other types."""
        names = [child for child in user_type.named_children if child.type in _NAME_NODE_TYPES]
        return names[-1] if names else None

    @staticmethod
    def _kotlin_user_type(node: TreeSitterNode) -> TreeSitterNode | None:
        """The outermost ``user_type`` under *node*, searched breadth first."""
        queue = list(node.named_children)
        while queue:
            current = queue.pop(0)
            if current.type in _KOTLIN_USER_TYPE_NODE_TYPES:
                return current
            queue.extend(current.named_children)
        return None

    def find_member_modifiers(self, file_path: Path) -> dict[tuple[int, int], frozenset[str]]:
        """C# modifiers on each member the file declares, keyed by the LSP position of the member's name.

        Why: whether a call can dispatch to a same-named member of a derived type
        is a modifier question — ``new``, ``static`` and plain redeclarations bind
        to the base — and no LSP request this engine makes carries modifiers.
        The name's position is where the server puts the member's symbol, so overloads,
        partial types and same-named types never share a key.
        """
        parsed = self._parse(file_path)
        if parsed is None:
            return {}

        def text(node: TreeSitterNode) -> str:
            return parsed.content[node.start_byte : node.end_byte].decode("utf8", "replace")

        modifiers: dict[tuple[int, int], frozenset[str]] = {}
        for member in self._walk(parsed.tree.root_node):
            if member.type not in _MEMBER_DECLARATION_NODE_TYPES:
                continue
            name_node = member.child_by_field_name("name")
            if name_node is None:
                continue
            found = {text(child) for child in member.children if child.type == "modifier"}
            if any(child.type == "explicit_interface_specifier" for child in member.children):
                found.add("explicit")
            modifiers[parsed.lsp_position(name_node.start_point)] = frozenset(found)
        return modifiers

    def kotlin_declarations(self, file_path: Path) -> KotlinDeclarations:
        """Kinds and signatures of the declarations a Kotlin file makes.

        Why: the server names overloads, and a class's constructors, all alike, so without
        the parameter types the second declaration of a name replaces the first. A
        constructor has no name of its own, so it is keyed where it starts, and also where
        the KDoc above it starts, since the server counts that comment as part of it.
        """
        kinds: dict[tuple[int, int], NodeType] = {}
        signatures: dict[tuple[int, int], str] = {}
        parsed = self._parse(file_path)
        if parsed is None:
            return KotlinDeclarations(kinds, signatures)

        def text(node: TreeSitterNode) -> str:
            return parsed.content[node.start_byte : node.end_byte].decode("utf8", "replace")

        def render_type(node: TreeSitterNode) -> str:
            # A function type's arrow is set aside first: its ``>`` would otherwise close a type argument.
            rendered = " ".join(text(node).split()).replace("->", "\0")
            while _TYPE_ARGUMENTS.search(rendered):
                rendered = _TYPE_ARGUMENTS.sub("", rendered)
            return _KOTLIN_PACKAGE_QUALIFIER.sub("", rendered).replace("\0", "->")

        def parameter_types(node: TreeSitterNode, receiver: TreeSitterNode | None) -> str:
            params = next(
                (child for child in node.named_children if child.type in _KOTLIN_PARAMETER_LIST_NODE_TYPES), node
            )
            types = [render_type(receiver)] if receiver is not None else []
            for param in params.named_children:
                if param.type not in _KOTLIN_PARAMETER_NODE_TYPES:
                    continue
                declared = next(
                    (child for child in param.named_children if child.type not in _KOTLIN_PARAMETER_PART_NODE_TYPES),
                    None,
                )
                if declared is not None:
                    types.append(render_type(declared))
            return f"({', '.join(types)})"

        for node in self._walk(parsed.tree.root_node):
            if node.type in _KOTLIN_FUNCTION_NODE_TYPES:
                name = self._declared_name(node)
                if name is None:
                    continue
                # An extension's receiver is the type written before the name: ``fun List<T>.second()``.
                receiver = next(
                    (
                        child
                        for child in node.named_children
                        if child.end_byte <= name.start_byte and child.type not in ("modifiers", "type_parameters")
                    ),
                    None,
                )
                signatures[parsed.lsp_position(name.start_point)] = parameter_types(node, receiver)
            elif node.type in _KOTLIN_CONSTRUCTOR_NODE_TYPES:
                signature = parameter_types(node, None)
                signatures[parsed.lsp_position(node.start_point)] = signature
                doc = node.prev_named_sibling
                if doc is not None and doc.type in _KOTLIN_DOC_COMMENT_NODE_TYPES and text(doc).startswith("/**"):
                    signatures[parsed.lsp_position(doc.start_point)] = signature
            elif node.type == "class_declaration":
                name = self._declared_name(node)
                if name is None:
                    continue
                if any(child.type == "interface" for child in node.children):
                    kinds[parsed.lsp_position(name.start_point)] = NodeType.INTERFACE
                elif any(child.type == "enum" for child in node.children):
                    kinds[parsed.lsp_position(name.start_point)] = NodeType.ENUM
            elif node.type == "enum_entry":
                name = next((child for child in node.named_children if child.type in _NAME_NODE_TYPES), None)
                if name is not None:
                    # An entry with a body subclasses its enum, so it is a class of its own.
                    with_body = self._kotlin_enum_entry_owner(node) is not None
                    kinds[parsed.lsp_position(name.start_point)] = NodeType.CLASS if with_body else NodeType.ENUM_MEMBER
        return KotlinDeclarations(kinds, signatures)

    def find_document_symbols(self, file_path: Path) -> list[dict]:
        """C# document symbols read from the parse tree, shaped like csharp-ls reports them.

        Why: csharp-ls answers nothing for a file that belongs to more than one project
        (a shared source file linked into several), so calls into it resolve to a
        position no symbol covers. Names follow the server's display form --
        ``Add<T>(this IList<T> items, int count = 0)`` -- so the two sources of a
        symbol table agree on how a member is spelled.
        """
        if file_path.suffix.lower() != ".cs":
            return []
        parsed = self._parse(file_path)
        if parsed is None:
            return []

        def text(node: TreeSitterNode) -> str:
            raw = parsed.content[node.start_byte : node.end_byte].decode("utf8", "replace")
            # Whitespace inside a literal is the literal; between tokens it is layout.
            return raw if node.type in _CSHARP_LITERAL_NODE_TYPES else " ".join(raw.split())

        def point(at: Point) -> dict[str, int]:
            line, character = parsed.lsp_position(at)
            return {"line": line, "character": character}

        def symbol(node: TreeSitterNode, name: str, kind: int, selection: TreeSitterNode, children: list[dict]) -> dict:
            return {
                "name": name,
                "kind": int(kind),
                "range": {"start": point(node.start_point), "end": point(node.end_point)},
                "selectionRange": {"start": point(selection.start_point), "end": point(selection.end_point)},
                "children": children,
            }

        def parameters(node: TreeSitterNode) -> str:
            rendered: list[str] = []
            # The grammar leaves a ``params`` parameter as loose tokens between the commas.
            loose: list[str] = []
            for child in node.children:
                if child.type in ("(", ")", "[", "]", ","):
                    if loose:
                        rendered.append(" ".join(loose))
                        loose = []
                    continue
                if child.type != "parameter":
                    loose.append(text(child))
                    continue
                parts = [
                    text(part) for part in child.children if part.type not in ("attribute_list", "equals_value_clause")
                ]
                default = next((part for part in child.children if part.type == "equals_value_clause"), None)
                if default is not None:
                    parts.extend(["=", *(text(value) for value in default.named_children[:1])])
                rendered.append(" ".join(parts))
            if loose:
                rendered.append(" ".join(loose))
            # The server prints types without their ``pb::`` alias qualifiers, but ``global::`` is
            # structural: it names a namespace type, and override matching must not rewrite it as a
            # type parameter of the declaring class.
            return re.sub(r"\b(?!global::)\w+::", "", ", ".join(rendered))

        def type_parameters(node: TreeSitterNode) -> str:
            params = node.child_by_field_name("type_parameters")
            if params is None:
                return ""
            names = [text(name) for param in params.named_children if (name := param.child_by_field_name("name"))]
            return f"<{', '.join(names)}>"

        def member_name(node: TreeSitterNode, name_node: TreeSitterNode | None) -> str:
            base = text(name_node) if name_node is not None else ""
            # ``void IFoo.M()`` and ``void IBar.M()`` are two members, as the server names them.
            explicit = next((child for child in node.children if child.type == "explicit_interface_specifier"), None)
            if explicit is not None:
                base = text(explicit) + base
            if node.type in ("method_declaration", "delegate_declaration"):
                base += type_parameters(node)
            params = next((child for child in node.children if child.type in _CSHARP_PARAMETER_LIST_NODE_TYPES), None)
            if node.type == "indexer_declaration":
                return f"{text(explicit) if explicit is not None else ''}this[{parameters(params) if params else ''}]"
            if node.type in ("operator_declaration", "conversion_operator_declaration"):
                # Everything between the ``operator`` keyword and the parameters names the
                # operator: ``+``, ``checked +``, or a conversion's target type.
                tokens = [child for child in node.children if child.type not in ("modifier", "attribute_list")]
                keyword = next((i for i, child in enumerate(tokens) if child.type == "operator"), len(tokens))
                after = tokens[keyword + 1 :]
                until = next((i for i, token in enumerate(after) if token.type in _CSHARP_PARAMETER_LIST_NODE_TYPES), 0)
                operator = " ".join(text(token) for token in after[:until])
                return f"operator {operator}({parameters(params) if params is not None else ''})"
            if node.type == "destructor_declaration":
                base = "~" + base
            if params is not None and node.type != "record_declaration":
                base += f"({parameters(params)})"
            return base

        def declarations(nodes: list[TreeSitterNode], enclosing: str = "") -> list[dict]:
            found: list[dict] = []
            for index, node in enumerate(nodes):
                if node.type in _CSHARP_NAMESPACE_NODE_TYPES:
                    name_node = node.child_by_field_name("name")
                    if name_node is None:
                        continue
                    body = node.child_by_field_name("body")
                    # A file-scoped namespace has no body: everything after it is inside it.
                    members = body.named_children if body is not None else nodes[index + 1 :]
                    # The server names a namespace in full, ``A.B`` for ``namespace A { namespace B``.
                    full_name = f"{enclosing}.{text(name_node)}" if enclosing else text(name_node)
                    namespace = symbol(node, full_name, NodeType.NAMESPACE, name_node, declarations(members, full_name))
                    namespace["detail"] = full_name
                    found.append(namespace)
                    if body is None:
                        break
                    continue
                kind = _CSHARP_SYMBOL_KINDS.get(node.type)
                if kind is None:
                    continue
                if node.type in ("field_declaration", "event_field_declaration"):
                    declaration = next(
                        (child for child in node.named_children if child.type == "variable_declaration"), None
                    )
                    for declarator in declaration.named_children if declaration is not None else []:
                        name_node = declarator.child_by_field_name("name")
                        if declarator.type == "variable_declarator" and name_node is not None:
                            found.append(symbol(node, text(name_node), kind, name_node, []))
                    continue
                name_node = node.child_by_field_name("name")
                if node.type in _CSHARP_CALLABLE_MEMBER_NODE_TYPES:
                    if name_node is None and node.type not in _CSHARP_UNNAMED_MEMBER_NODE_TYPES:
                        continue
                    found.append(symbol(node, member_name(node, name_node), kind, name_node or node, []))
                    continue
                if name_node is None:
                    continue
                children: list[dict] = []
                name = text(name_node)
                if node.type in _CSHARP_TYPE_SYMBOL_NODE_TYPES:
                    name += type_parameters(node)
                    body = node.child_by_field_name("body")
                    children = declarations(body.named_children) if body is not None else []
                found.append(symbol(node, name, kind, name_node, children))
            return found

        root = parsed.tree.root_node
        file_symbol = symbol(root, file_path.name, NodeType.FILE, root, declarations(root.named_children))
        return [file_symbol] if file_symbol["children"] else []

    @staticmethod
    def _parent_is_call_like(node: TreeSitterNode) -> bool:
        parent = node.parent
        if parent is None:
            return False
        return (
            parent.type in _CALL_NODE_TYPES or parent.type in _CONSTRUCTOR_NODE_TYPES or parent.type == "argument_part"
        )

    def _smallest_named_node_covering_range(
        self, node: TreeSitterNode, line: int, start_column: int, end_column: int
    ) -> TreeSitterNode | None:
        best: TreeSitterNode | None = None
        if not self._node_covers_range(node, line, start_column, end_column):
            return None
        candidates = [node]
        while candidates:
            candidate = candidates.pop()
            if candidate.is_named and (best is None or self._node_size(candidate) < self._node_size(best)):
                best = candidate
            candidates.extend(
                child for child in candidate.children if self._node_covers_range(child, line, start_column, end_column)
            )
        return best

    @staticmethod
    def _node_covers_range(node: TreeSitterNode, line: int, start_column: int, end_column: int) -> bool:
        start = node.start_point
        end = node.end_point
        if start.row > line or end.row < line:
            return False
        if start.row == line and start.column > start_column:
            return False
        if end.row == line and end.column < end_column:
            return False
        return True

    @staticmethod
    def _node_size(node: TreeSitterNode) -> int:
        return node.end_byte - node.start_byte

    def _first_named_child_of_type(self, node: TreeSitterNode, node_types: frozenset[str]) -> TreeSitterNode | None:
        for child in self._walk(node):
            if child is not node and child.type in node_types:
                return child
        return None

    def _last_named_child_of_type(self, node: TreeSitterNode, node_types: frozenset[str]) -> TreeSitterNode | None:
        result: TreeSitterNode | None = None
        for child in self._walk(node):
            if child is not node and child.type in node_types:
                result = child
        return result

    def _walk(self, node: TreeSitterNode):
        yield node
        for child in node.children:
            yield from self._walk(child)

"""Abstract base class for language-specific LSP adapters."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import ClassVar

from infra.repo_utils.ignore import RepoIgnoreManager
from static_analyzer.config import LANGUAGE_EXTENSIONS, Language, NodeType
from static_analyzer.engine.edge_build_context import EdgeBuildContext
from static_analyzer.engine.lsp_client import ErrorVerdict, LSPClient
from static_analyzer.engine.models import CallSite, SymbolInfo
from static_analyzer.engine.source_inspector import SourceInspector
from static_analyzer.lsp_client.diagnostics import FileDiagnosticsMap
from static_analyzer.engine.lsp_constants import (
    CALLABLE_KINDS,
    CLASS_LIKE_KINDS,
)
from infra.utils import get_config

logger = logging.getLogger(__name__)


class LanguageAdapter(ABC):
    """Strategy interface for language-specific behavior."""

    VERSION: ClassVar[int]
    """What this language's static analysis makes of the same source: bump it with a change to the adapter or its
    language's scanners that can alter the results. A warm start then rebuilds this language alone."""

    @property
    @abstractmethod
    def language(self) -> str:
        """Language name as it appears in results (e.g., 'Python', 'Go')."""

    @property
    @abstractmethod
    def language_enum(self) -> Language:
        """The :class:`Language` enum member this adapter handles.

        Drives :attr:`file_extensions` via ``LANGUAGE_EXTENSIONS`` so the
        per-language extension set lives in exactly one place.
        """

    @property
    def results_language(self) -> Language:
        """The bucket these results are stored under.

        Why not ``language_enum``: which member wins depends on the file mix, so the key would
        move when a repo gains its first ``.ts``.
        """
        return self.language_enum

    @property
    def file_extensions(self) -> tuple[str, ...]:
        """File extensions for this language.

        Derived from ``LANGUAGE_EXTENSIONS[self.language_enum]`` — override
        only if a subclass needs a narrower set than the canonical one.
        """
        return LANGUAGE_EXTENSIONS[self.language_enum]

    @property
    @abstractmethod
    def lsp_command(self) -> list[str]:
        """Command to start the LSP server."""

    @property
    def config_key(self) -> str:
        """Key used to look up this language in tool_registry / VSCODE_CONFIG.

        Defaults to ``language_id``.  Override when the config key differs
        (e.g. JavaScript shares the "typescript" config entry).
        """
        return self.language_id

    def get_lsp_command(self, project_root: Path) -> list[str]:
        """Get the LSP command with binary paths resolved from tool_registry.

        Looks up the resolved command for this language in the tool config
        (which checks ~/.codeboarding/servers/ then system PATH).  Falls
        back to the bare command names from ``lsp_command`` if the config
        has no entry for this language.
        """
        lsp_servers = get_config("lsp_servers")
        entry = lsp_servers.get(self.config_key)
        if entry and "command" in entry:
            return list(entry["command"])
        return self.lsp_command

    @property
    def language_id(self) -> str:
        """LSP language identifier for textDocument/didOpen."""
        return self.language.lower()

    def build_qualified_name(
        self,
        file_path: Path,
        symbol_name: str,
        symbol_kind: int,
        parent_chain: list[tuple[str, int]],
        project_root: Path,
        detail: str = "",
    ) -> str:
        """Build the original-casing qualified name for a symbol.

        ``project_root`` is the repository root: every adapter spells the path from there,
        segment for segment as it is on disk, so two files in one directory carry the same
        prefix whatever language they are. Default: ``module.parent1.parent2.symbol_name``
        where module is the dot-joined relative path without suffix. Override only for what
        a language means (Go receivers, Rust's implicit module files), never for layout.
        """
        rel = file_path.relative_to(project_root)
        module = ".".join(rel.with_suffix("").parts)
        if parent_chain:
            parents = ".".join(name for name, _ in parent_chain)
            return f"{module}.{parents}.{symbol_name}"
        return f"{module}.{symbol_name}"

    def build_reference_key(self, qualified_name: str) -> str:
        """Build the reference key from a qualified name.

        Preserves original casing so that references in the output match
        the symbol names as they appear in source code.
        """
        return qualified_name

    def extract_package(self, qualified_name: str) -> str:
        """Extract the package/module name from a qualified name.

        Default: first dot-separated component.  Override for languages with
        deeper package structures (TypeScript, PHP, Java).
        """
        return qualified_name.split(".")[0]

    def get_package_for_file(self, file_path: Path, project_root: Path) -> str:
        """Get the package name for a file based on its directory path.

        Root-level files use their stem as the package name to avoid lumping
        everything into a single pseudo-package.  Override for languages with
        different package conventions (e.g. Java src/main/java/...).
        """
        try:
            rel = file_path.relative_to(project_root)
        except ValueError:
            return "external"
        parent_parts = rel.parent.parts
        if parent_parts and parent_parts[0] != ".":
            return ".".join(parent_parts)
        return rel.stem

    def get_lsp_init_options(self, ignore_manager: RepoIgnoreManager | None = None) -> dict:
        """Return LSP initialization options specific to this language server."""
        return {}

    def get_lsp_heap_options(self, heap_bytes: int) -> dict:
        """Initialization options keeping the server's heap within *heap_bytes*; none where Core leaves it alone."""
        return {}

    def get_workspace_settings(self) -> dict | None:
        """Return settings to send via ``workspace/didChangeConfiguration``.

        Some LSP servers (e.g. Pyright) ignore ``initializationOptions``
        for certain configuration keys and only respond to settings
        delivered through ``workspace/didChangeConfiguration``.  Override
        this method to provide those settings.

        Returns ``None`` (the default) when no workspace settings are needed.
        """
        return None

    def get_lsp_default_timeout(self) -> int:
        """Return the default per-request timeout in seconds for the LSP client.

        Override for language servers that need more time to index large
        projects before they can respond to requests (e.g., csharp-ls
        loading a Roslyn workspace).  The default (60s) is suitable for
        most servers.
        """
        return 60

    def get_lsp_startup_timeout(self) -> int:
        """Return the seconds ``initialize`` may take.

        Override for servers that import the project's build before answering ``initialize``, so a
        long import does not also become the bound on every later request.
        """
        return self.get_lsp_default_timeout()

    @property
    def wait_for_workspace_ready(self) -> bool:
        """If True, call wait_for_server_ready() after LSP startup.

        Workspace-based servers (e.g., JDTLS, csharp-ls) need to finish
        loading projects before they can respond to requests.  When True,
        the analyzer blocks on wait_for_server_ready() after start().
        """
        return False

    @property
    def probe_before_open(self) -> bool:
        """If True, send the sync probe BEFORE bulk didOpen notifications.

        Workspace-based servers (e.g., csharp-ls) load all files from the
        solution/project automatically.  Sending hundreds of didOpen
        notifications before the workspace is ready can overwhelm them.
        When True, the call graph builder sends the sync probe first to
        wait for workspace loading, then opens files individually as
        needed for analysis.
        """
        return False

    @property
    def interleave_did_open_with_symbols(self) -> bool:
        """If True, probe first, then pair each didOpen with its documentSymbol request."""
        return False

    @property
    def workspace_owns_documents(self) -> bool:
        """If True, the server reads documents from the project, not from our didOpen.

        Such a server answers position queries for files we never opened, so symbols
        can be asked for before the documents are pushed.
        """
        return False

    def get_probe_timeout_minimum(self) -> int:
        """Return the minimum probe timeout in seconds for initial indexing.

        The call graph builder sends a sync probe before or after opening files
        to wait for the LSP server to finish indexing. Some servers
        (e.g., csharp-ls loading a Roslyn workspace) need significantly
        more time than the default 300s base.  Override to raise the floor.
        """
        return 0

    @property
    def fail_on_empty_symbols(self) -> bool:
        """If True, a non-empty project producing zero symbols is fatal."""
        return False

    def wait_for_diagnostics(self, client: LSPClient, project_root: Path) -> None:
        """Block until the LSP server is done publishing diagnostics for didOpen'd files.

        Default no-op: most LSPs (pyright, gopls, intelephense, JDTLS,
        TypeScript) publish diagnostics synchronously during didOpen
        handling, so by the time Phase 1/2 finishes everything is in the
        queue. Adapters whose servers publish *asynchronously* override
        this to either:
          (a) re-use ``wait_for_server_ready`` after ``reset_ready_signal``
              when the LSP has a real readiness signal that flips around
              didOpen processing (rust-analyzer's ``quiescent``); or
          (b) call ``client.wait_for_diagnostics_quiesce`` to debounce on
              publishDiagnostics activity when there is no signal at all
              (csharp-ls).
        """
        return None

    def error_verdict(self, error: dict) -> ErrorVerdict:
        """What an internal error answering a request means. Default: the request went unserved.

        Why per server: one that fails while reading a library's sources has still placed the target
        outside the repository, and one that races its own requests serves the same one when asked again.
        """
        return ErrorVerdict.FAILURE

    def validate_workspace_ready(self, client: LSPClient) -> None:
        """Raise if a ready signal represents an unusable workspace state."""
        return None

    @property
    def search_index_timeout(self) -> int | None:
        """Seconds the server's first search may take, for a server that builds its search index on it; None if not."""
        return None

    def get_lsp_env(self, project_root: Path | None = None, source_files: Sequence[Path] = ()) -> dict[str, str]:
        """Return extra environment variables for the LSP server process.

        *source_files* are the files the engine will analyse, for servers sized to them.
        """
        return {}

    def get_lsp_commands(self, project_root: Path) -> list[dict]:
        """``workspace/executeCommand`` params the server is sent once initialized, and again on a restart."""
        return []

    def rebuilds_for(self, changed_files: Collection[Path], project_root: Path) -> bool:
        """Whether a warm start over *changed_files* must re-analyse the whole project on a fresh server."""
        return False

    def workspace_folders(self, project_root: Path, source_files: Sequence[Path]) -> list[Path]:
        """Workspace folders to announce to the server in place of the project, or none."""
        return []

    def fallback_workspace_folders(
        self, client: LSPClient, project_root: Path, source_files: Sequence[Path]
    ) -> list[Path]:
        """Workspace folders to restart the server on when it could not load the project, or none.

        Why: a server that imports the project's build resolves nothing across files when that
        import fails, and can instead be handed a workspace that only names the source roots.
        """
        return []

    def prepare_project(self, project_root: Path) -> None:
        """Run any pre-LSP project preparation (e.g. dependency restore).

        Default no-op. C# overrides to run ``dotnet restore`` so csharp-ls
        sees a populated ``obj/project.assets.json`` and can resolve
        framework references; otherwise it floods diagnostics with
        ``CS0518: Predefined type System.X is not defined``.
        """
        return None

    @contextmanager
    def session(self) -> Iterator[None]:
        """Span an analysis's servers; on exit, once they are down, put back what the adapter changed in the repo."""
        yield

    def lift_import_filters(self, project_root: Path) -> bool:
        """Remove what the server's import did to hide repository sources; True if it needs restarting.

        Only inside ``session``, which puts the files back.
        """
        return False

    def discover_source_files(
        self, project_root: Path, ignore_manager: RepoIgnoreManager, nested_roots: Sequence[Path] = ()
    ) -> list[Path]:
        """Discover source files for this adapter under a project root.

        Walks the directory tree, skipping paths rejected by
        ``ignore_manager`` and files that don't match this adapter's
        extensions. ``nested_roots`` are directories another engine of the
        same adapter owns; their files belong to that engine alone.

        Returns a sorted list of absolute paths.
        """
        project_root = project_root.resolve()
        extensions = set(self.file_extensions)
        files: list[Path] = []
        skipped = {root.resolve() for root in nested_roots}

        for path in self._walk(project_root, ignore_manager, skipped):
            if path.suffix in extensions:
                files.append(path)

        files.sort()
        if files:
            logger.info("Found %d %s files in %s", len(files), self.language, project_root)
        return files

    def _walk(self, root: Path, ignore_manager: RepoIgnoreManager, skipped: Collection[Path] = ()) -> Iterator[Path]:
        """Walk directory tree, skipping paths rejected by RepoIgnoreManager."""
        try:
            entries = sorted(root.iterdir())
        except PermissionError:
            return

        for entry in entries:
            if ignore_manager.should_ignore(entry):
                continue
            if entry.is_dir():
                if entry.resolve() in skipped:
                    continue
                yield from self._walk(entry, ignore_manager, skipped)
            elif entry.is_file():
                yield entry

    def is_class_like(self, symbol_kind: int) -> bool:
        return symbol_kind in CLASS_LIKE_KINDS

    def is_callable(self, symbol_kind: int) -> bool:
        return symbol_kind in CALLABLE_KINDS

    def is_reference_worthy(self, symbol_kind: int) -> bool:
        return symbol_kind in (
            CALLABLE_KINDS
            | CLASS_LIKE_KINDS
            | {
                NodeType.VARIABLE,
                NodeType.CONSTANT,
                NodeType.PROPERTY,
                NodeType.FIELD,
                NodeType.ENUM_MEMBER,
            }
        )

    def should_track_for_edges(self, symbol_kind: int) -> bool:
        return symbol_kind in (CALLABLE_KINDS | CLASS_LIKE_KINDS | {NodeType.VARIABLE, NodeType.CONSTANT})

    @property
    def reports_enum_members_as_fields(self) -> bool:
        """Whether the server files an enum's members as fields, in a language whose enums hold nothing else."""
        return False

    @property
    def resolves_method_groups(self) -> bool:
        """Whether to also query names passed as values and members read without a call, keeping only
        what resolves to something callable -- ``app.MapGet("/items", GetAllItems)``, ``this.redraw.bind(this)``."""
        return True

    @property
    def expands_virtual_dispatch(self) -> bool:
        """Whether to add edges to overrides of a resolved call target, using
        inheritance read from source. Only needed when the server answers
        neither ``textDocument/implementation`` nor ``typeHierarchy``."""
        return False

    @property
    def source_names_every_subtype(self) -> bool:
        """Whether every type deriving from another names it in source, as
        ``SourceInspector.find_derived_type_names`` reads it. Then a member of a
        class nothing derives from is owed no ``textDocument/implementation``
        query. Not so where inheritance is implicit (Go) or not yet read (TS)."""
        return False

    @property
    def drain_probe_round_seconds(self) -> int | None:
        """Seconds after which the didOpen drain probe is asked again, or None to wait the whole budget
        on one request. Why: a server that drops a request arriving during a large didOpen burst still
        answers it when asked again."""
        return None

    @property
    def constructor_calls_resolve_to_class(self) -> bool:
        """Whether the server answers a constructor call with the class it constructs rather than the
        constructor. Why it matters: a call from inside that class would then read as containment."""
        return False

    def constructed_class(self, symbol: SymbolInfo) -> str | None:
        """The class a call answered with that class runs *symbol* for, or None. Read only where
        ``constructor_calls_resolve_to_class``. Default: a constructor's owner."""
        return symbol.owner_qualified_name if symbol.kind == NodeType.CONSTRUCTOR else None

    def constructs(self, target: SymbolInfo, callee: str) -> bool:
        """Whether a call naming *callee* that the server answered with the class *target* constructs
        it. Why: a synthetic member, such as an enum's ``values()``, is answered with the class too."""
        return callee == target.name

    def declared_apart(self, a: SymbolInfo, b: SymbolInfo) -> bool:
        """Whether two declarations whose qualified names nest are written apart, so an edge between
        them is not containment. Default: never."""
        return False

    @property
    def resolves_bases_by_definition(self) -> bool:
        """Whether a server without ``typeHierarchy`` has each base named in a type's header resolved
        by a definition query, rather than matched by its simple name against every type in the repository."""
        return False

    @property
    def resolves_bases_by_type_definition(self) -> bool:
        """Use type definitions instead of type hierarchy, following aliases to their underlying bases."""
        return False

    @property
    def resolves_iterated_types(self) -> bool:
        """Whether to resolve the type of an iterated expression, for servers
        that answer ``textDocument/typeDefinition``. Iterating a value calls
        ``GetEnumerator`` on its type, which no other request names."""
        return False

    @property
    def resolves_collection_initializers(self) -> bool:
        """Whether ``new Bag { a, b }`` should count as calling ``Bag.Add``
        once per element, rather than only constructing the type."""
        return False

    def refine_document_symbols(
        self,
        file_path: Path,
        symbols: list[dict],
        inspector: SourceInspector,
        client: LSPClient,
        diagnostics: FileDiagnosticsMap,
    ) -> list[dict]:
        """The server's symbols for a file, completed from source where they cannot tell declarations apart.

        Why: a server that names every overload alike files the second under the first one's
        qualified name. Unchanged by default.
        """
        return symbols

    def prepare_edges(self, ctx: EdgeBuildContext) -> None:
        """Prepare server documents needed to resolve calls against cached declarations."""

    def complete_edges(
        self,
        ctx: EdgeBuildContext,
        source_files: list[Path],
        edges: dict[tuple[str, str], list[CallSite]],
        project_root: Path,
    ) -> None:
        """Add compiler-resolved dependencies that position-based definition queries cannot express."""

    def record_document_symbols(self, file_path: Path, symbols: list[dict], project_root: Path) -> None:
        """Take note of a file's symbol tree before its names are built.

        Why: a name is built one symbol at a time and cannot see the rest of the file. Keyed
        by *project_root* as well, since one adapter instance serves every engine config and
        two of them can hold the same file with different symbols.
        """

    def read_document_symbols(self, file_path: Path, inspector: SourceInspector, client: LSPClient) -> list[dict]:
        """Symbols for a file the server answered nothing for; none by default.

        Why: a server that owns the workspace can decline a file it cannot map to one
        document, and calls into that file then resolve to positions no symbol covers.
        An empty answer means the file is left to the server: it gets opened and asked again.
        """
        return []

    @property
    def expands_constructors(self) -> bool:
        """Whether an edge to a class should also reach that class's constructors.

        Why: only where the server resolves ``new Foo()`` to the type, not the constructor.
        """
        return False

    @property
    def extra_client_capabilities(self) -> dict:
        """Vendor-specific keys to shallow-merge into the LSP ``initialize``
        capabilities (e.g. ``{"experimental": {...}}``). Default ``{}`` keeps
        the shared client free of language-specific opt-ins.
        """
        return {}

    def build_edge_name(
        self,
        file_path: Path,
        symbol_name: str,
        symbol_kind: int,
        parent_chain: list[tuple[str, int]],
        project_root: Path,
        detail: str = "",
    ) -> str:
        """Build the name used in call graph edges. Defaults to qualified_name."""
        return self.build_qualified_name(file_path, symbol_name, symbol_kind, parent_chain, project_root, detail)

    def get_all_packages(self, source_files: list[Path], project_root: Path) -> set[str]:
        """Get all packages that should appear in package dependencies.

        Default: dotted directory path (e.g. ``src.models`` for ``src/models/foo.py``).
        Root-level files use their stem as the package name.
        Override for languages that need different package extraction.
        """
        packages: set[str] = set()
        for f in source_files:
            rel = f.relative_to(project_root)
            parent_parts = rel.parent.parts
            if parent_parts and parent_parts[0] != ".":
                packages.add(".".join(parent_parts))
            else:
                packages.add(rel.stem)
        return packages

    @staticmethod
    def _extract_deep_package(qualified_name: str) -> str:
        """Extract package as all but the last two dot-separated components.

        For languages like TypeScript and PHP where the qualified name is
        ``dir1.dir2.file.Symbol`` and the package is ``dir1.dir2``.
        Falls back to the first component if fewer than 3 parts.
        """
        parts = qualified_name.split(".")
        if len(parts) >= 3:
            return ".".join(parts[:-2])
        if len(parts) >= 2:
            return parts[0]
        return qualified_name

    def _get_hierarchical_packages(self, source_files: list[Path], project_root: Path) -> set[str]:
        """Get all directory prefixes as packages (for TypeScript, PHP, etc.)."""
        packages: set[str] = set()
        for f in source_files:
            rel = f.relative_to(project_root)
            parts = list(rel.parts[:-1])
            for i in range(1, len(parts) + 1):
                packages.add(".".join(parts[:i]))
        return packages

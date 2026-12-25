"""Core algorithm for building call flow graphs using LSP."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Collection, Iterable
from pathlib import Path

from static_analyzer.engine.edge_build_context import EdgeBuildContext
from static_analyzer.engine.edge_builder import EdgeMap, build_edges_via_definitions
from static_analyzer.engine.progress import ProgressLogger
from static_analyzer.engine.hierarchy_builder import HierarchyBuilder
from static_analyzer.engine.language_adapter import LanguageAdapter
from static_analyzer.engine.lsp_client import LSPClient
from static_analyzer.engine.lsp_constants import DID_OPEN_BATCH_SIZE
from static_analyzer.engine.models import CallFlowGraph, LanguageAnalysisResult, SymbolInfo
from static_analyzer.engine.source_inspector import SourceInspector
from static_analyzer.engine.symbol_table import SymbolTable
from static_analyzer.lsp_client.diagnostics import FileDiagnosticsMap

logger = logging.getLogger(__name__)


def build_package_dependencies(
    adapter: LanguageAdapter,
    source_files: list[Path],
    repository: Path,
    edges: Iterable[tuple[Path, Path]],
) -> dict[str, dict]:
    """Infer package dependencies from live source files and cross-file edges."""
    packages = adapter.get_all_packages(source_files, repository)
    imports: dict[str, set[str]] = {package: set() for package in packages}
    imported_by: dict[str, set[str]] = {package: set() for package in packages}
    for source, destination in edges:
        src = adapter.get_package_for_file(source, repository)
        dst = adapter.get_package_for_file(destination, repository)
        if src != dst:
            if src in imports:
                imports[src].add(dst)
            if dst in imported_by:
                imported_by[dst].add(src)
    return {
        package: {"imports": sorted(imports[package]), "imported_by": sorted(imported_by[package])}
        for package in sorted(packages)
    }


def probe_timeout_for_files(total_files: int, adapter: LanguageAdapter) -> int:
    """Compute the scaled LSP sync-probe timeout for *total_files*."""
    _PROBE_STARTUP_BASE = 60  # seconds — LSP startup independent of file count
    _PROBE_PER_FILE = 2.0  # seconds — ceiling across OSes (Linux observed ~0.35s/file)
    _PROBE_MAX_TIMEOUT = 1800  # seconds — hard cap
    probe_timeout = int(min(_PROBE_STARTUP_BASE + total_files * _PROBE_PER_FILE, _PROBE_MAX_TIMEOUT))
    return max(probe_timeout, adapter.get_probe_timeout_minimum())


def send_sync_probe(
    lsp: LSPClient,
    source_files: list[Path],
    probe_timeout: int,
    label: str = "indexing",
    round_seconds: int | None = None,
) -> list[dict]:
    """Send a documentSymbol probe to wait for the LSP server to finish ``label``."""
    probe_result: list[dict] = []
    logger.info("Waiting for LSP server %s (timeout=%ds)...", label, probe_timeout)
    t_probe = time.monotonic()
    deadline = t_probe + probe_timeout
    round_seconds = round_seconds or probe_timeout
    rounds = math.ceil(probe_timeout / round_seconds) if source_files else 0
    for attempt in range(rounds):
        timeout = max(1, math.ceil(min(deadline - time.monotonic(), round_seconds)))
        try:
            probe_result = lsp.document_symbol(source_files[0], timeout=timeout)
            break
        except TimeoutError:
            if attempt == rounds - 1:
                raise
            logger.info("Still waiting for LSP server %s (%.0fs)...", label, time.monotonic() - t_probe)
    logger.info(
        "Sync probe: %.1fs (%d symbols)",
        time.monotonic() - t_probe,
        len(probe_result) if probe_result else 0,
    )
    return probe_result


def bulk_did_open(
    lsp: LSPClient,
    adapter: LanguageAdapter,
    source_files: list[Path],
    probe_timeout: int | None = None,
    *,
    ignore_open_errors: bool = False,
) -> list[dict]:
    """Open every file in *source_files*, then block until the server has drained them.

    Why the trailing probe: didOpen queues work proportional to the file count,
    so the next request pays for it, on the scaled timeout wherever it lands.
    """
    total = len(source_files)
    if total == 0:
        return []
    opened: list[Path] = []
    t_open_start = time.monotonic()
    pbar = ProgressLogger("Phase 0 (open)", total, unit="file")
    for i in range(0, total, DID_OPEN_BATCH_SIZE):
        batch = source_files[i : i + DID_OPEN_BATCH_SIZE]
        for file_path in batch:
            if ignore_open_errors:
                try:
                    lsp.did_open(file_path)
                except Exception:
                    logger.debug("Failed to open %s during bulk didOpen", file_path, exc_info=True)
                    continue
            else:
                lsp.did_open(file_path)
            opened.append(file_path)
        pbar.update(len(batch))
        time.sleep(0.1)
    pbar.finish()
    logger.info("did_open %d files: %.1fs", len(opened), time.monotonic() - t_open_start)
    if not opened:
        return []
    timeout = probe_timeout if probe_timeout is not None else probe_timeout_for_files(len(opened), adapter)
    return send_sync_probe(lsp, opened, timeout, "didOpen drain", adapter.drain_probe_round_seconds)


class CallGraphBuilder:
    """Builds a call flow graph using LSP document symbols and references."""

    def __init__(
        self,
        lsp_client: LSPClient,
        adapter: LanguageAdapter,
        project_root: Path,
        repository_path: Path,
    ) -> None:
        self._lsp = lsp_client
        self._adapter = adapter
        self._root = project_root.resolve()
        self._repository = repository_path.resolve()
        """Names are spelled from here, whichever nested solution or project the server was started on."""

        self._symbol_table = SymbolTable(adapter)
        self._source_inspector = SourceInspector()
        self._diagnostics: FileDiagnosticsMap = {}

    @property
    def symbol_table(self) -> SymbolTable:
        """Public access to the symbol table for result conversion."""
        return self._symbol_table

    def build(
        self,
        source_files: list[Path],
        skip_hierarchy: bool = False,
        known_declarations: Collection[SymbolInfo] = (),
    ) -> LanguageAnalysisResult:
        """Run the full analysis pipeline and return results.

        Args:
            source_files: List of source files to analyze.
            skip_hierarchy: If True, skip Phase 3 (class hierarchy). Default False:
                the hierarchy now feeds INHERITS reference edges that complete the
                graph for clustering (see ``EdgeKind``).
            known_declarations: Declarations of files this build does not read, resolvable
                but never output, so a call into one resolves as a full build resolves it.
        """
        t_pipeline = time.monotonic()

        self._discover_symbols(source_files)
        self._symbol_table.register_known(known_declarations)
        t_symbols_done = time.monotonic()
        logger.info("Phase 1 total (discover symbols): %.1fs", t_symbols_done - t_pipeline)

        self._symbol_table.build_indices()
        t_indices_done = time.monotonic()
        logger.info("Build indices: %.1fs", t_indices_done - t_symbols_done)

        ctx = EdgeBuildContext(self._lsp, self._symbol_table, self._source_inspector, diagnostics=self._diagnostics)
        self._adapter.prepare_edges(ctx)
        edge_set = build_edges_via_definitions(self._adapter, ctx, source_files)
        edge_set = self._postprocess_edges(edge_set)
        self._adapter.complete_edges(ctx, source_files, edge_set, self._root)
        t_edges_done = time.monotonic()
        logger.info("Phase 2 total (build edges): %.1fs, %d edges", t_edges_done - t_indices_done, len(edge_set))

        next_phase = 3
        hierarchy: dict[str, dict] = {}
        if skip_hierarchy:
            logger.info("Phase %d (hierarchy): skipped", next_phase)
        else:
            hierarchy_builder = HierarchyBuilder(self._lsp, self._symbol_table, self._source_inspector, self._adapter)
            hierarchy = hierarchy_builder.build()
            logger.info("Phase %d (hierarchy): %.1fs", next_phase, time.monotonic() - t_edges_done)
            next_phase += 1

        t_pre_pkgdeps = time.monotonic()
        symbols = self._symbol_table.symbols
        package_deps = build_package_dependencies(
            self._adapter,
            source_files,
            self._repository,
            (
                (symbols[src].file_path, symbols[dst].file_path)
                for src, dst in edge_set
                if src in symbols and dst in symbols
            ),
        )
        logger.info("Phase %d (package deps): %.1fs", next_phase, time.monotonic() - t_pre_pkgdeps)

        # Build references from primary symbols only (not unqualified aliases).
        references: dict[str, dict] = {}
        primary_qnames: set[str] = set()
        for syms in self._symbol_table.primary_file_symbols.values():
            for sym in syms:
                primary_qnames.add(sym.qualified_name)
        for qname in sorted(primary_qnames):
            sym = self._symbol_table.symbols[qname]
            if self._adapter.is_reference_worthy(sym.kind):
                ref_key = self._adapter.build_reference_key(qname)
                references[ref_key] = {
                    "name": sym.name,
                    "qualified_name": qname,
                    "kind": sym.kind,
                    "file": str(sym.file_path),
                    "line": sym.start_line + 1,
                }

        cfg = CallFlowGraph.from_edge_set(edge_set)
        abs_files = sorted(str(f.resolve()) for f in source_files)

        logger.info(
            "Pipeline complete: %d files, %d symbols, %d edges, %d hierarchy entries in %.1fs",
            len(source_files),
            len(self._symbol_table.symbols),
            len(edge_set),
            len(hierarchy),
            time.monotonic() - t_pipeline,
        )

        return LanguageAnalysisResult(
            references=references,
            hierarchy=hierarchy,
            cfg=cfg,
            package_dependencies=package_deps,
            source_files=abs_files,
            external_call_sites=ctx.external_call_sites,
            diagnostics=ctx.diagnostics,
            parsed_file_errors=self._source_inspector.parsed_file_errors,
            parse_error_samples=self._source_inspector.parse_error_samples,
        )

    def _probe_timeout(self, total_files: int) -> int:
        """Seconds to allow a synchronization probe to block on LSP indexing.

        Scales linearly with file count (no OS branching); the per-file ceiling
        is picked conservatively to cover gopls on AV-heavy Windows and APFS
        macOS without being loose enough to let a hung LSP waste CI minutes.
        Adapters can raise the floor via ``get_probe_timeout_minimum()`` (e.g.
        csharp-ls needs extra time to load a Roslyn workspace).
        """
        return probe_timeout_for_files(total_files, self._adapter)

    def _discover_symbols(self, source_files: list[Path]) -> None:
        """Phase 0+1: Synchronize with the server, open files, and extract symbols."""
        total = len(source_files)
        probe_timeout = self._probe_timeout(total)

        interleave_open = self._adapter.interleave_did_open_with_symbols
        owns_documents = self._adapter.workspace_owns_documents

        # Workspace-based servers can probe before didOpen. Some also need
        # request backpressure while creating overlays, so they interleave
        # each didOpen notification with the matching documentSymbol request.
        if owns_documents:
            # Symbols first, then open: a file the server cannot map to one document (a
            # source linked into several projects) answers nothing, and opening it makes
            # the server add a second copy to the project on that path, after which every
            # call into the file binds ambiguously. Such a file is read from source and
            # stays closed; a file the server merely does not know yet is opened and asked
            # again, as it always was.
            probe_result = self._send_sync_probe(source_files, probe_timeout)
        elif self._adapter.probe_before_open or interleave_open:
            probe_result = self._send_sync_probe(source_files, probe_timeout)
            if not interleave_open:
                probe_result = self._bulk_did_open(source_files, probe_timeout)
        else:
            probe_result = self._bulk_did_open(source_files, probe_timeout)

        # Phase 1: extract symbols from each file
        read_from_source: list[Path] = []
        opened_early: list[Path] = []
        pbar = ProgressLogger("Phase 1 (symbols)", total, unit="file")
        for idx, file_path in enumerate(source_files, 1):
            if interleave_open:
                self._lsp.did_open(file_path)
            # Reuse the sync probe result for the first file to avoid a
            # redundant document_symbol query (the probe can take minutes).
            # Interleaved adapters deliberately query again after didOpen so
            # that each overlay notification has a response barrier.
            should_reuse_probe = idx == 1 and not interleave_open
            if should_reuse_probe:
                symbols = probe_result
            elif interleave_open:
                symbols = self._lsp.document_symbol(file_path, timeout=probe_timeout)
            else:
                symbols = self._lsp.document_symbol(file_path)
            if not symbols and owns_documents:
                symbols = self._adapter.read_document_symbols(file_path, self._source_inspector, self._lsp)
                if symbols:
                    read_from_source.append(file_path)
                else:
                    opened_early.append(file_path)
                    self._lsp.did_open(file_path)
                    symbols = self._lsp.document_symbol(file_path)
            symbols = self._adapter.refine_document_symbols(
                file_path, symbols, self._source_inspector, self._lsp, self._diagnostics
            )
            self._adapter.record_document_symbols(file_path, symbols, self._repository)
            self._symbol_table.register_symbols(
                file_path,
                symbols,
                parent_chain=[],
                project_root=self._repository,
                function_values=self._source_inspector.function_values(file_path),
                arrow_bindings=self._source_inspector.arrow_bindings(file_path),
            )
            pbar.set_postfix(symbols=len(self._symbol_table.symbols))
            pbar.update(1)
        pbar.finish()
        if owns_documents:
            already = set(read_from_source) | set(opened_early)
            self._bulk_did_open([file_path for file_path in source_files if file_path not in already], probe_timeout)
        if read_from_source:
            logger.info(
                "Phase 1: %d file(s) compiled into more than one project were read from source",
                len(read_from_source),
            )

        logger.info("Discovered %d symbols across %d files", len(self._symbol_table.symbols), len(source_files))

    def _bulk_did_open(self, source_files: list[Path], probe_timeout: int) -> list[dict]:
        """Phase 0: open every file, then block until the server has drained them.

        Why the trailing probe: didOpen queues work proportional to the file count,
        so the next request pays for it, on the scaled timeout wherever it lands.
        """
        return bulk_did_open(self._lsp, self._adapter, source_files, probe_timeout)

    def _send_sync_probe(
        self, source_files: list[Path], probe_timeout: int, label: str = "indexing", round_seconds: int | None = None
    ) -> list[dict]:
        """Send a documentSymbol probe to wait for the LSP server to finish ``label``."""
        return send_sync_probe(self._lsp, source_files, probe_timeout, label, round_seconds)

    def _postprocess_edges(self, edge_set: EdgeMap) -> EdgeMap:
        """Deduplicate edges by definition location and expand constructor edges.

        Dual registration creates multiple qualified names for the same symbol
        at the same source position (e.g. ``module.Class.method`` and
        ``module.method``). Without dedup, we'd get duplicate edges like
        ``(A -> module.Class.method)`` AND ``(A -> module.method)``.

        This method:
        1. Groups edges by (src_position, dst_position) to collapse aliases.
        2. Keeps the edge with the longest qualified names (most specific form).
        3. Removes "alias self-edges" where src and dst are different qualified
           names but resolve to the same definition location.
        4. Expands class edges to include constructor edges.
        """
        st = self._symbol_table

        pos_to_edge: dict[tuple, tuple[str, str]] = {}
        edge_sites: EdgeMap = {}
        alias_self_edges = 0
        for src, dst in edge_set:
            src_sym = st.symbols.get(src)
            dst_sym = st.symbols.get(dst)
            if src_sym and dst_sym:
                if src_sym.definition_location == dst_sym.definition_location:
                    alias_self_edges += 1
                    continue
                edge_key = (src_sym.definition_location, dst_sym.definition_location)
                existing = pos_to_edge.get(edge_key)
                # Replace with the longest qualified names (most specific form,
                # e.g. "module.Class.method" wins over "module.method").
                kept_edge = existing or (src, dst)
                if existing is None or (len(src) + len(dst), src, dst) > (
                    len(existing[0]) + len(existing[1]),
                    existing[0],
                    existing[1],
                ):
                    pos_to_edge[edge_key] = (src, dst)
                    if existing is not None and existing in edge_sites:
                        edge_sites[(src, dst)] = edge_sites.pop(existing)
                    kept_edge = (src, dst)
                edge_sites.setdefault(kept_edge, [])
                for site in edge_set[(src, dst)]:
                    if site not in edge_sites[kept_edge]:
                        edge_sites[kept_edge].append(site)
            else:
                edge_key = (src, dst)
                if edge_key not in pos_to_edge:
                    pos_to_edge[edge_key] = (src, dst)
                edge_sites.setdefault((src, dst), [])
                for site in edge_set[(src, dst)]:
                    if site not in edge_sites[(src, dst)]:
                        edge_sites[(src, dst)].append(site)
        edge_set = {edge: edge_sites.get(edge, []) for edge in pos_to_edge.values()}
        if alias_self_edges:
            logger.info("Removed %d alias self-edges (same definition location)", alias_self_edges)

        # Constructor expansion: when a class has real constructors in the
        # symbol table, add edges to those constructors alongside the class edge.
        if not self._adapter.expands_constructors:
            return edge_set

        constructor_edges: EdgeMap = {}
        for src, dst in edge_set:
            dst_sym = st.symbols.get(dst)
            if not dst_sym or not self._adapter.is_class_like(dst_sym.kind):
                continue
            ctors = st.class_to_ctors.get(dst)
            if not ctors:
                continue
            # Only where the source constructs, and only where the server has not already
            # named the constructor itself. A definition query resolves `dog.speak()` to the
            # class as well as the method, and expanding there would invent a call for a line
            # that runs none; where the server did resolve `new Dog("Rex", 5)` to
            # `Dog(String, int)`, fanning the class edge out would add every other overload
            # beside it. Judged per site: one caller can construct on one line and call a
            # member on the next.
            resolved = {(site.file, site.line, site.column) for ctor in ctors for site in edge_set.get((src, ctor), [])}
            construction_sites = [
                site
                for site in edge_set[(src, dst)]
                if (site.file, site.line, site.column) not in resolved
                and self._source_inspector.is_construction_site(site)
            ]
            if not construction_sites:
                continue
            for ctor_name in ctors:
                ctor_key = (src, ctor_name)
                sites = constructor_edges.setdefault(ctor_key, list(edge_set.get(ctor_key, [])))
                for site in construction_sites:
                    if site not in sites:
                        sites.append(site)
        for edge, sites in constructor_edges.items():
            edge_set[edge] = sites

        return edge_set

import logging
import os
import threading
import time
from collections.abc import Collection, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from infra.install import ensure_language_servers
from infra.repo_utils.ignore import RepoIgnoreManager
from static_analyzer.analysis_cache import (
    FAILED,
    StaticAnalysisCache,
    held_languages,
    invalidate_files,
    moved_languages,
)
from static_analyzer.analysis_result import StaticAnalysisResults
from static_analyzer.cfg import CallGraph
from static_analyzer.config import AdapterName, Language
from static_analyzer.csharp_config_scanner import SOLUTION_GLOBS, CSharpConfigScanner, CSharpProjectConfig
from static_analyzer.dotnet_solution import solution_projects
from static_analyzer.engine.adapters import get_adapter
from static_analyzer.engine.call_graph_builder import CallGraphBuilder
from static_analyzer.engine.hierarchy_builder import link_declared_bases
from static_analyzer.engine.language_adapter import LanguageAdapter
from static_analyzer.engine.lsp_client import LSPClient
from static_analyzer.engine.lsp_constants import SERVER_NON_HEAP_BYTES
from static_analyzer.engine.lsp_recycler import per_engine_memory_budget
from static_analyzer.engine.models import ExternalCallSite
from static_analyzer.engine.result_converter import convert_to_codeboarding_format
from static_analyzer.engine.source_inspector import SourceInspector
from static_analyzer.engine.utils import uri_to_path
from static_analyzer.exceptions import StaticAnalysisFatalError
from static_analyzer.external_calls import link_external_call_sites, record_package_imports
from static_analyzer.graph_definitions import GraphIndex
from static_analyzer.incremental_orchestrator import update_cfg_for_changed_files
from static_analyzer.java_config_scanner import JavaConfigScanner
from static_analyzer.lsp_client.diagnostics import FileDiagnosticsMap
from static_analyzer.programming_language import ProgrammingLanguage
from static_analyzer.scanner import ProjectScanner
from static_analyzer.typescript_config_scanner import TypeScriptConfigScanner
from static_analyzer.workspace_dependencies import install_workspace_dependencies
from infra.monitoring.telemetry.events import track_lsp_result
from infra.tool_registry import ensure_node_on_path
from infra.utils import get_artifact_dir

logger = logging.getLogger(__name__)


@dataclass
class EngineConfig:
    """One adapter + project root the engine should run.

    ``source_files`` is non-empty only when a scanner has authoritatively
    resolved file membership (TypeScript via ``tsc --showConfig``, C# by what
    each root's solution lists); otherwise the adapter walks ``project_path``
    itself in ``_run_full_analysis``. A config whose membership resolved to no
    file is not created at all.
    """

    adapter: LanguageAdapter
    project_path: Path
    source_files: list[Path] = field(default_factory=list)
    # Retain discovery exclusions for incremental edits, including deleted files.
    excluded_roots: list[Path] = field(default_factory=list)
    # Configs a full pass or full re-analysis runs in its place, each on a server of its own.
    split: list["EngineConfig"] = field(default_factory=list)

    def owns(self, path: Path) -> bool:
        """Whether *path*, present or deleted, lies in this config's part of the repository."""
        return path.is_relative_to(self.project_path) and not any(
            path.is_relative_to(root) for root in self.excluded_roots
        )


TYPESCRIPT_SPLIT_MIN_FILES = 1000
"""TypeScript files from which the full pass runs one server per tsconfig project; below it one server starts once."""

MAX_CONCURRENT_ENGINES_ENV_VAR = "CODEBOARDING_MAX_CONCURRENT_ENGINES"
LSP_REQUEST_TIMEOUT_ENV_VAR = "CODEBOARDING_LSP_REQUEST_TIMEOUT"


def max_concurrent_engines() -> int:
    """How many engine LSP servers an analysis may run at once; 0 when unset.

    Why: when set, no server stays resident, so the editor's file queries refuse (see ``_live_clients``).
    """
    raw = os.environ.get(MAX_CONCURRENT_ENGINES_ENV_VAR, "").strip()
    if not raw:
        return 0
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Ignoring non-integer %s=%r; the bound stays off", MAX_CONCURRENT_ENGINES_ENV_VAR, raw)
        return 0
    if value < 0:
        logger.warning("Ignoring negative %s=%r; the bound stays off", MAX_CONCURRENT_ENGINES_ENV_VAR, raw)
        return 0
    return value


def lsp_request_timeout_override() -> int | None:
    """Seconds from ``CODEBOARDING_LSP_REQUEST_TIMEOUT``, or None when it is unset.

    Why it raises rather than falling back: the fallback is the adapter ceiling the
    operator set the variable to escape, so the run would time out as if ignored.
    """
    raw = os.environ.get(LSP_REQUEST_TIMEOUT_ENV_VAR, "").strip()
    if not raw:
        return None
    try:
        seconds = int(raw)
    except ValueError:
        raise ValueError(f"{LSP_REQUEST_TIMEOUT_ENV_VAR} must be a whole number of seconds, got {raw!r}") from None
    if seconds <= 0:
        raise ValueError(f"{LSP_REQUEST_TIMEOUT_ENV_VAR} must be a positive number of seconds, got {raw!r}")
    return seconds


def _adapter_names_for(programming_languages: list[ProgrammingLanguage]) -> list[str]:
    """Deduplicated engine-adapter names for the scanner's detected languages.

    Why: the scanner reports TypeScript, TSX, JavaScript and JSX separately, but one server
    serves them all, and one adapter per detected name indexes the same files into separate
    buckets that then cluster as separate codebases.
    """
    names: list[str] = []
    for pl in programming_languages:
        if not pl.is_supported_lang():
            logger.warning(f"Unsupported programming language: {pl.language}. Skipping.")
            continue
        adapter_name = _lang_to_adapter_name(pl.language)
        if adapter_name is None:
            logger.warning(f"No engine adapter for language: {pl.language}. Skipping.")
            continue
        if adapter_name not in names:
            names.append(adapter_name)
    # TypeScript's adapter already covers the JavaScript suffixes, so a second engine over
    # the same family would only duplicate it. JavaScript keeps its own when alone.
    if AdapterName.TYPESCRIPT in names and AdapterName.JAVASCRIPT in names:
        names.remove(AdapterName.JAVASCRIPT)
    return names


def _csharp_solution_members(csharp_projects: list[CSharpProjectConfig]) -> dict[Path, list[Path]]:
    """Per C# root, the project files its solution files list."""
    members: dict[Path, list[Path]] = {}
    for config in csharp_projects:
        solutions = [path for pattern in SOLUTION_GLOBS for path in config.root.glob(pattern)]
        members[config.root] = [project for solution in solutions for project in solution_projects(solution)]
    return members


def _create_engine_configs(
    programming_languages: list[ProgrammingLanguage],
    repository_path: Path,
    ignore_manager: RepoIgnoreManager,
) -> list[EngineConfig]:
    """Create one ``EngineConfig`` per sub-project from the detected languages.

    Handles monorepo support: for TypeScript/Java/C#, scans for multiple
    project configurations and emits one entry per sub-project.
    """
    configs: list[EngineConfig] = []

    for adapter_name in _adapter_names_for(programming_languages):
        try:
            adapter = get_adapter(adapter_name)
        except ValueError:
            logger.warning(f"Engine adapter not found for: {adapter_name}. Skipping.")
            continue

        try:
            if adapter_name in (AdapterName.TYPESCRIPT, AdapterName.JAVASCRIPT):
                ts_config_scanner = TypeScriptConfigScanner(repository_path, ignore_manager=ignore_manager)
                typescript_projects = ts_config_scanner.find_typescript_projects()

                if typescript_projects:
                    # One LSP rooted at the repo, fed the union of all
                    # leaf-tsconfig files. Why: tsserver attaches each
                    # ``didOpen`` file to its nearest enclosing tsconfig
                    # (Configured Project), and one server sees both ends
                    # of every cross-project call. A large monorepo's full
                    # pass runs one server per project instead, as one
                    # holding every project runs out of memory; the merge
                    # links the calls between them.
                    union: list[Path] = []
                    seen: set[Path] = set()
                    for project in typescript_projects:
                        for f in project.files:
                            if f not in seen:
                                seen.add(f)
                                union.append(f)
                    project_dirs = ", ".join(str(p.root.relative_to(repository_path)) for p in typescript_projects)
                    logger.info(
                        f"Creating engine config for {adapter_name} at repo root "
                        f"({len(union)} files across {len(typescript_projects)} tsconfig project(s): "
                        f"{project_dirs})"
                    )
                    # tsconfig membership is authoritative for what it covers, but it omits
                    # .js unless ``allowJs`` is set. One adapter owns the whole family, so top
                    # up with what no project claimed rather than analysing half a mixed repo.
                    unclaimed = ts_config_scanner.find_unclaimed_family_files(typescript_projects)
                    if unclaimed:
                        logger.info(f"Adding {len(unclaimed)} family file(s) claimed by no tsconfig")
                        union.extend(unclaimed)
                    split: list[EngineConfig] = []
                    if len(typescript_projects) > 1 and len(union) >= TYPESCRIPT_SPLIT_MIN_FILES:
                        # Largest first, so a project too large for one server fails the run before the rest ran.
                        for project in sorted(typescript_projects, key=lambda p: (-len(p.files), str(p.root))):
                            split.append(EngineConfig(adapter, repository_path, source_files=list(project.files)))
                        if unclaimed:
                            split.append(EngineConfig(adapter, repository_path, source_files=unclaimed))
                        logger.info(f"The {adapter_name} full pass runs {len(split)} servers in turn")
                    configs.append(EngineConfig(adapter, repository_path, source_files=union, split=split))
                else:
                    logger.info(f"No TypeScript config files found, using repository root for {adapter_name}")
                    configs.append(EngineConfig(adapter, repository_path))

            elif adapter_name == AdapterName.JAVA:
                java_config_scanner = JavaConfigScanner(repository_path, ignore_manager=ignore_manager)
                java_projects = java_config_scanner.scan()

                if java_projects:
                    for project_config in java_projects:
                        logger.info(
                            f"Creating engine config for Java ({project_config.build_system}) at: "
                            f"{project_config.root.relative_to(repository_path)}"
                        )
                        configs.append(EngineConfig(adapter, project_config.root))
                else:
                    logger.info("No Java projects detected")

            elif adapter_name == AdapterName.CSHARP:
                csharp_scanner = CSharpConfigScanner(repository_path, ignore_manager=ignore_manager)
                csharp_projects = csharp_scanner.scan()

                if csharp_projects:
                    members = _csharp_solution_members(csharp_projects)
                    for csharp_config in csharp_projects:
                        logger.info(
                            f"Creating engine config for CSharp ({csharp_config.project_type}) at: "
                            f"{csharp_config.root.relative_to(repository_path)}"
                        )
                        # A project a nested root's solution lists, and this root's solutions do not,
                        # is that engine's; naming it here as well would put it in the graph twice.
                        elsewhere = [
                            project.parent
                            for root, projects in members.items()
                            if root != csharp_config.root and root.is_relative_to(csharp_config.root)
                            for project in projects
                            if project not in members[csharp_config.root]
                        ]
                        source_files = adapter.discover_source_files(csharp_config.root, ignore_manager, elsewhere)
                        if not source_files:
                            logger.info(
                                f"Every C# file under {csharp_config.root} belongs to a nested solution; skipping"
                            )
                            continue
                        configs.append(
                            EngineConfig(
                                adapter, csharp_config.root, source_files=source_files, excluded_roots=elsewhere
                            )
                        )
                else:
                    logger.info("No C# projects detected")

            else:
                configs.append(EngineConfig(adapter, repository_path))

        except RuntimeError as e:
            logger.error(f"Failed to create engine config for {adapter_name}: {e}")

    return configs


def _lang_to_adapter_name(language: str) -> str | None:
    """Map a ProgrammingLanguage name to the engine adapter registry key."""
    mapping: dict[str, str] = {
        Language.PYTHON: AdapterName.PYTHON,
        Language.TYPESCRIPT: AdapterName.TYPESCRIPT,
        Language.JAVASCRIPT: AdapterName.JAVASCRIPT,
        Language.CSHARP: AdapterName.CSHARP,
        Language.DART: AdapterName.DART,
        Language.GO: AdapterName.GO,
        Language.JAVA: AdapterName.JAVA,
        Language.KOTLIN: AdapterName.KOTLIN,
        Language.PHP: AdapterName.PHP,
        Language.RUST: AdapterName.RUST,
        Language.CPP: AdapterName.CPP,
        # Scanner spellings with no ``Language`` member of their own.
        "c++": AdapterName.CPP,
        "c++ header": AdapterName.CPP,
        "cuda": AdapterName.CPP,
        "tsx": AdapterName.TYPESCRIPT,
        "jsx": AdapterName.JAVASCRIPT,
        "c#": AdapterName.CSHARP,
    }
    return mapping.get(language.lower())


class StaticAnalyzer:
    """Sole responsibility: Analyze the code using the engine LSP pipeline.

    Why ``resident_servers=False``: a one-shot run keeps one server up at a time, so its peak is one server's memory.
    """

    def __init__(self, repository_path: Path, resident_servers: bool = True):
        self.repository_path = repository_path.resolve()
        # How many servers an analysis runs at once, each for its own engine; 0 keeps one per config resident.
        self._server_slots = max_concurrent_engines() or (0 if resident_servers else 1)
        self.ignore_manager = RepoIgnoreManager(self.repository_path)
        self.programming_langs = ProjectScanner(self.repository_path).scan()
        ensure_language_servers({language.lsp_server_key for language in self.programming_langs})
        self._engine_configs = _create_engine_configs(self.programming_langs, self.repository_path, self.ignore_manager)
        self._engine_clients: list[tuple[EngineConfig, LSPClient]] = []
        # Each adapter's session, from start_clients until its servers are down.
        self._adapter_sessions = ExitStack()
        # (language, project) -> the failure preparation raised, or None.
        self._prepared_projects: dict[tuple[str, Path], Exception | None] = {}
        self._prepared_lock = threading.Lock()
        self.collected_diagnostics: dict[Language, FileDiagnosticsMap] = {}
        self._clients_started: bool = False
        self._cached_results: StaticAnalysisResults | None = None
        # Resolved here so an unusable value fails before any engine starts, where
        # the per-language handlers would turn it into "skip this language".
        self._request_timeout_override = lsp_request_timeout_override()
        if self._request_timeout_override is not None:
            logger.info("Per-request LSP timeout overridden to %ds", self._request_timeout_override)

    def __enter__(self) -> "StaticAnalyzer":
        self.start_clients()
        return self

    def __exit__(self, _exc_type: type | None, _exc_val: Exception | None, _exc_tb: object | None) -> None:
        self.stop_clients()

    def start_clients(self) -> None:
        """Start all engine LSP server processes.

        Call once before invoking analyze() or analyze_with_cluster_changes().
        Idempotent — safe to call even if clients are already running.

        A failing client is skipped and logged; ``RuntimeError`` is raised
        only when every configured client fails. A start that raises stops the
        servers it started and ends the adapters' sessions itself, because
        ``__exit__`` does not run when ``__enter__`` raises.
        """
        if self._clients_started:
            logger.info(f"Clients already started for {self.repository_path}, skipping start.")
            return
        for adapter in {id(config.adapter): config.adapter for config in self._engine_configs}.values():
            self._adapter_sessions.enter_context(adapter.session())
        try:
            self._start_engine_clients()
        except BaseException:
            self._stop_engine_clients()
            raise
        self._clients_started = True

    def _start_engine_clients(self) -> None:
        self._engine_clients = []
        if not self._engine_configs:
            logger.info(f"No supported languages detected in {self.repository_path}; no LSP clients to start.")
            return

        attempted: list[str] = []
        failed_languages: list[str] = []
        failed_details: list[str] = []

        for engine_config in self._engine_configs:
            adapter, project_path = engine_config.adapter, engine_config.project_path
            # Resolve file membership before paying for the server. A language
            # the scanner detected from a handful of stray files still costs a
            # full LSP process (tsserver + its node workers run ~350MB) that
            # then analyzes nothing. Also reused by ``_run_full_analysis``, so
            # the directory walk happens once per engine rather than twice.
            if not engine_config.source_files:
                engine_config.source_files = adapter.discover_source_files(project_path, self.ignore_manager)
            if not engine_config.source_files:
                logger.info(f"No {adapter.language} source files under {project_path}; skipping its LSP server.")
                continue

            attempted.append(adapter.language)
            if self._server_slots:
                # Each analysis starts the server it needs and stops it when done.
                continue
            try:
                self._engine_clients.append((engine_config, self._spawn_engine_client(engine_config)))
            except StaticAnalysisFatalError:
                raise
            except Exception as exc:
                logger.exception(
                    f"Failed to start engine LSP client for {adapter.language}; "
                    f"skipping this language and continuing"
                )
                failed_languages.append(adapter.language)
                failed_details.append(f"{adapter.language}: {exc}")

        if not attempted:
            logger.info(f"No source files for any detected language in {self.repository_path}; no LSP clients started.")
            return

        if self._server_slots:
            logger.info(
                "%d engine LSP client(s) will start during analysis, at most %d running at a time.",
                len(attempted),
                self._server_slots,
            )
            # Prepare everything now, while nothing is resident: a project must
            # not be analyzed before its siblings are restored.
            for engine_config in self._engine_configs:
                if not engine_config.source_files:
                    continue
                try:
                    self._prepare_project_once(engine_config)
                except Exception:
                    logger.exception(f"Failed to prepare {engine_config.project_path}; the full pass will report it")
            return

        if not self._engine_clients:
            details = f"; failures: {'; '.join(failed_details)}" if failed_details else ""
            raise RuntimeError(f"Failed to start any engine LSP client (attempted: {', '.join(attempted)}){details}")

        if failed_languages:
            details = f" Details: {'; '.join(failed_details)}." if failed_details else ""
            logger.warning(
                f"Proceeding with partial LSP coverage. "
                f"Failed: {', '.join(failed_languages)}. "
                f"Started: {', '.join(s.adapter.language for s, _ in self._engine_clients)}."
                f"{details}"
            )

    def _prepare_project_once(self, engine_config: EngineConfig) -> None:
        """Let the adapter prepare a project exactly once (e.g. ``dotnet restore``).

        Why once, and why up front under a concurrency cap: restore writes the
        ``obj/`` artifacts a sibling project's compilation resolves against, so
        an engine that runs before its siblings are restored loses cross-project
        edges. Preparing every project before the first server starts keeps the
        bounded pass resolving exactly what the unbounded one does.

        A failure is remembered and re-raised rather than retried: preparation
        installs SDKs into a shared directory, so several engines retrying it
        concurrently is worse than one engine reporting it.
        """
        key = (engine_config.adapter.language, engine_config.project_path)
        with self._prepared_lock:
            if key in self._prepared_projects:
                failure = self._prepared_projects[key]
                if failure is not None:
                    raise failure
                return
        outcome: Exception | None = None
        try:
            engine_config.adapter.prepare_project(engine_config.project_path)
        except Exception as exc:
            outcome = exc
            raise
        finally:
            with self._prepared_lock:
                self._prepared_projects[key] = outcome

    def _spawn_engine_client(self, engine_config: EngineConfig) -> LSPClient:
        """Start one engine's LSP server and return it ready for queries.

        The server is started on the workspace its adapter names (see ``workspace_folders``), and
        one that could not load the project is restarted once on the workspace its adapter
        describes instead (see ``fallback_workspace_folders``). One whose import hid repository
        sources is restarted once on what it imported (see ``lift_import_filters``).
        """
        adapter, project_path = engine_config.adapter, engine_config.project_path
        logger.info(f"Starting engine LSP client for {adapter.language} at {project_path}")
        self._prepare_project_once(engine_config)
        initial = adapter.workspace_folders(project_path, engine_config.source_files)
        # One command for every start: JDTLS's command names its workspace, so a restart reopens the projects it
        # imported instead of importing them, and their filters, again.
        command = adapter.get_lsp_command(project_path)
        engine_client = self._start_engine_client(engine_config, command, initial or None)
        try:
            fallback = adapter.fallback_workspace_folders(engine_client, project_path, engine_config.source_files)
            lifted = adapter.lift_import_filters(project_path)
        except Exception:
            engine_client.shutdown()
            raise
        if lifted:
            logger.info(f"{adapter.language} import hid sources in {project_path}; restarting without its filters")
            engine_client.shutdown()
            return self._start_engine_client(engine_config, command, initial or None)
        if not fallback or fallback == initial:
            return engine_client
        logger.warning(f"{adapter.language} server could not load {project_path}; restarting on {fallback}")
        engine_client.shutdown()
        return self._start_engine_client(engine_config, command, fallback)

    def _replace_client(self, engine_config: EngineConfig, engine_client: LSPClient) -> LSPClient:
        """Shut one engine's server down and swap a freshly spawned one into its place."""
        logger.warning(f"Replacing the {engine_config.adapter.language} server for {engine_config.project_path}")
        engine_client.shutdown()
        fresh = self._spawn_engine_client(engine_config)
        self._engine_clients = [(cfg, fresh if c is engine_client else c) for cfg, c in self._engine_clients]
        return fresh

    def _start_engine_client(
        self, engine_config: EngineConfig, command: list[str], workspace_folders: list[Path] | None = None
    ) -> LSPClient:
        """Launch the server, initialize it, and wait for its workspace where the adapter asks to."""
        adapter, project_path = engine_config.adapter, engine_config.project_path
        t_start = time.monotonic()
        # Servers run N at a time share the memory budget; one at a time, or resident, each may use all of it.
        heap = per_engine_memory_budget(self._server_slots) - SERVER_NON_HEAP_BYTES
        init_options = {**adapter.get_lsp_init_options(self.ignore_manager), **adapter.get_lsp_heap_options(heap)}
        extra_env = adapter.get_lsp_env(project_path, engine_config.source_files)
        # Node-based LSPs spawn child ``node`` processes by name; on
        # a Node-less host the embedded runtime's dir must be on PATH.
        ensure_node_on_path(command, extra_env)
        engine_client = LSPClient(
            command=command,
            project_root=project_path,
            init_options=init_options,
            default_timeout=self._request_timeout_override or adapter.get_lsp_default_timeout(),
            startup_timeout=adapter.get_lsp_startup_timeout(),
            collect_diagnostics=True,
            extra_env=extra_env,
            workspace_settings=adapter.get_workspace_settings(),
            extra_client_capabilities=getattr(adapter, "extra_client_capabilities", {}) or {},
            error_verdict=adapter.error_verdict,
            workspace_folders=workspace_folders,
            commands=adapter.get_lsp_commands(project_path),
        )
        try:
            engine_client.start()
            t_lsp_started = time.monotonic()
            logger.info(f"{adapter.language} LSP start: {t_lsp_started - t_start:.1f}s")

            # Some LSP servers (JDTLS, rust-analyzer) load workspace metadata
            # asynchronously and only respond to cross-file queries once that's
            # complete. Adapters opt in via ``wait_for_workspace_ready`` so the
            # language-name check doesn't keep growing.
            if adapter.wait_for_workspace_ready:
                engine_client.wait_for_server_ready()
                adapter.validate_workspace_ready(engine_client)
                logger.info(f"{adapter.language} workspace ready: {time.monotonic() - t_lsp_started:.1f}s")
        except Exception:
            try:
                engine_client.shutdown()
            except Exception:
                logger.exception(f"Error shutting down partially-started {adapter.language} client during cleanup")
            raise
        return engine_client

    def stop_clients(self) -> None:
        """Gracefully shut down all engine LSP server processes. Idempotent."""
        if not self._clients_started:
            return
        self._stop_engine_clients()
        self._clients_started = False
        self._cached_results = None

    def _stop_engine_clients(self) -> None:
        """Shut the servers down, then end the adapters' sessions.

        Why in that order: a live server would rebuild its project from the files a session puts back. A shutdown
        that is interrupted still ends them, with servers possibly up, so the repository is not left edited.
        """
        try:
            for engine_config, client in self._engine_clients:
                try:
                    client.shutdown()
                except Exception as e:
                    logger.error(f"Error shutting down engine LSP client for {engine_config.adapter.language}: {e}")
        finally:
            self._engine_clients = []
            self._adapter_sessions.close()

    def _live_clients(self, operation: str) -> list[tuple[EngineConfig, LSPClient]]:
        """The started engine clients, refusing callers when each server lives only for its own analysis.

        Why: every caller iterates the client list, and an empty one would read as a successful empty answer.
        """
        if self._engine_clients or not any(config.source_files for config in self._engine_configs):
            return self._engine_clients
        raise StaticAnalysisFatalError(
            f"{operation} needs resident LSP servers, but this analyzer starts each one only for its own analysis. "
            f"Construct it with resident_servers=True and leave {MAX_CONCURRENT_ENGINES_ENV_VAR} unset."
        )

    def _unstarted_configs(self, engines: Sequence[tuple[EngineConfig, LSPClient | None]]) -> list[EngineConfig]:
        """The configs with files and no entry in *engines*: the ones whose resident server failed to start."""
        return [
            config
            for config in self._engine_configs
            if config.source_files and not any(config is started for started, _ in engines)
        ]

    def collect_fresh_diagnostics(self) -> dict[Language, FileDiagnosticsMap]:
        """Read current diagnostics from all running LSP clients without re-analyzing.

        The LSP servers accumulate ``textDocument/publishDiagnostics`` notifications
        automatically after ``didChange``.  This method reads the collected
        diagnostics without triggering any new analysis work.
        """
        result: dict[Language, FileDiagnosticsMap] = {}
        for engine_config, client in self._live_clients("collect_fresh_diagnostics"):
            diags = client.get_collected_diagnostics()
            if diags:
                result[engine_config.adapter.results_language] = diags
        return result

    def get_diagnostics_generation(self) -> int:
        """Return the sum of diagnostics generation counters across all LSP clients."""
        return sum(
            client.get_diagnostics_generation() for _, client in self._live_clients("get_diagnostics_generation")
        )

    def load_cached_analysis(self, artifact_dir: Path | None = None) -> StaticAnalysisResults | None:
        """Rehydrate the on-disk run artifact for read-only reuse, or None if absent or of another version.

        Used by health/status consumers that reuse the last analysis's call
        graph without re-analyzing. *artifact_dir* defaults to
        ``<repository_path>/.codeboarding/`` (sibling of ``analysis.json``).
        Sets ``_cached_results`` so subsequent calls are free.
        """
        if self._cached_results is not None:
            return self._cached_results

        load_dir = Path(artifact_dir) if artifact_dir is not None else get_artifact_dir(self.repository_path)
        loaded = StaticAnalysisCache(load_dir, self.repository_path).load()
        cached_results = loaded[0] if loaded is not None else None
        if cached_results is not None:
            self._cached_results = cached_results
            self.collected_diagnostics = cached_results.diagnostics
        return cached_results

    def notify_file_changed(self, file_path: Path, content: str) -> None:
        """Notify the LSP server that the editor has saved new content for a file.

        Sends textDocument/didOpen with the new content to the appropriate
        engine LSP client based on file extension.

        Args:
            file_path: Absolute path to the changed file.
            content:   Full current text content of the file.
        """
        suffix = file_path.suffix
        for engine_config, client in self._live_clients("notify_file_changed"):
            adapter = engine_config.adapter
            if suffix in adapter.file_extensions:
                # Open + change to ensure the server has the latest content
                client.did_open(file_path)
                client.did_change(file_path, content)
                logger.debug(f"Sent didOpen+didChange for {file_path} to {adapter.language} engine LSP")

    def get_file_symbols(self, file_path: Path) -> list[dict]:
        """Query the LSP server for document symbols in a single file.

        Args:
            file_path: Absolute path to the file.

        Returns:
            Raw LSP ``DocumentSymbol[]`` response (possibly nested).
            Returns an empty list if no matching client is found.
        """
        suffix = file_path.suffix
        for engine_config, client in self._live_clients("get_file_symbols"):
            if suffix in engine_config.adapter.file_extensions:
                # Why: a replaced server starts with nothing open, and tsls answers an unopened document with [].
                if not engine_config.adapter.workspace_owns_documents:
                    client.did_open(file_path)
                symbols = client.document_symbol(file_path)
                logger.debug(f"Got {len(symbols)} symbols for {file_path}")
                return symbols
        return []

    def get_adapter_for_file(self, file_path: Path) -> tuple[LanguageAdapter, Path] | None:
        """Return the (adapter, project_root) pair that handles a given file extension."""
        suffix = file_path.suffix
        for engine_config, _ in self._live_clients("get_adapter_for_file"):
            if suffix in engine_config.adapter.file_extensions:
                return engine_config.adapter, engine_config.project_path
        return None

    def discover_file_dependencies(self, file_path: Path) -> list[str]:
        """Discover files that a source file depends on via call-site resolution.

        Uses ``SourceInspector`` to find call sites in the file, then resolves
        each call site to its definition location using the LSP server.

        Args:
            file_path: Absolute path to the source file.

        Returns:
            Deduplicated list of absolute file paths that the file depends on.
            Returns an empty list if no client serves the file; a failed query raises.
        """
        suffix = file_path.suffix
        engine = next(
            (
                (engine_config, client)
                for engine_config, client in self._live_clients("discover_file_dependencies")
                if suffix in engine_config.adapter.file_extensions
            ),
            None,
        )
        if engine is None:
            return []
        engine_config, client = engine

        call_sites = SourceInspector().find_call_sites(file_path)
        if not call_sites:
            return []

        queries = [(file_path, site.lsp_line, site.lsp_column) for site in call_sites]
        if not engine_config.adapter.workspace_owns_documents:
            client.did_open(file_path)
        results = client.send_definition_batch(queries)

        resolved = file_path.resolve()
        unique_paths: set[str] = set()
        for definitions in results:
            for defn in definitions:
                uri = defn.get("targetUri", defn.get("uri", ""))
                if not uri.startswith("file://"):
                    continue
                dep_path_obj = uri_to_path(uri)
                if dep_path_obj is None:
                    continue
                dep_path = str(dep_path_obj)
                if dep_path != str(resolved):
                    unique_paths.add(dep_path)

        logger.debug(f"Discovered {len(unique_paths)} dependencies for {file_path}")
        return list(unique_paths)

    def analyze(
        self,
        cache_dir: Path,
        skip_cache: bool = False,
        source_sha: str | None = None,
        *,
        source_file_hashes: dict[str, str],
    ) -> StaticAnalysisResults:
        """Analyze the repository, warm-starting from the SHA-tagged pkl when present.

        Flow:

        1. In-memory cache hit -> return.
        2. ``skip_cache=True`` -> full LSP analysis.
        3. Pkl present -> load it, scope the warm-start to the files whose content hash
           differs from the one the pkl recorded; re-LSP just those, and in full each
           language whose static key moved since, merge in memory. A pkl that recorded
           no hashes cannot say what changed, so every language is analysed again.
        4. No pkl -> full LSP.

        *source_file_hashes* is the caller's repo-relative fingerprint of the tree, taken
        before the run. The results record it, so the next warm start can diff against it.
        Required: a warm start without it could not tell what changed, so it would rebuild every language.

        Clients must be running before calling this method. Use ``start_clients()``
        or the context manager (``with StaticAnalyzer(...) as sa:``).
        """
        if not self._clients_started:
            raise RuntimeError(
                "LSP clients are not running. Call start_clients() or use StaticAnalyzer as a context manager "
                "('with StaticAnalyzer(...) as sa:') before calling analyze()."
            )

        if not skip_cache and self._cached_results is not None:
            logger.info("static_analysis_cache: outcome=memhit")
            return self._cached_results

        logger.info(f"analyze() called with skip_cache={skip_cache}, source_sha={'<set>' if source_sha else None}")

        cache = StaticAnalysisCache(cache_dir, self.repository_path)
        untouched: dict[str, str] | None = None  # the tag's keys, when the warm start had nothing to do

        if skip_cache:
            logger.info("static_analysis_cache: outcome=bypass (skip_cache=True)")
            results = self._run_full_lsp_pass()
        else:
            warm_start = cache.load()
            if warm_start is None:
                logger.info("static_analysis_cache: outcome=miss_absent")
                results = self._run_full_lsp_pass()
            else:
                cached_results, cached_sha, built_with = warm_start
                active = {config.adapter.config_key for config in self._engine_configs}
                recorded = cached_results.source_file_hashes
                if recorded is None:
                    # Why every language: a pkl that recorded no hashes cannot say which files changed.
                    changed_files: set[Path] = set()
                    moved = active
                else:
                    # Every change since the pkl and nothing else, by content. Why not the caller's changes: after a
                    # run that failed past saving the pkl, they name files the pkl already holds at their current
                    # content.
                    changed_files = {
                        self.repository_path / path
                        for path in recorded.keys() | source_file_hashes.keys()
                        if recorded.get(path) != source_file_hashes.get(path)
                    }
                    # A language marked failed moved only if its key did: the projects the cache lacks are retried
                    # alone.
                    moved = moved_languages(
                        {key: value.removeprefix(FAILED) for key, value in built_with.items()}, active
                    )
                if moved:
                    logger.info(f"Static analysis changed since the pkl for {sorted(moved)}; rebuilding them")
                logger.info(
                    "static_analysis_cache: outcome=warmstart (cached_sha=%s, current_sha=%s, changes=%s)",
                    cached_sha,
                    source_sha or "<none>",
                    "unknown, rebuilding every language" if recorded is None else len(changed_files),
                )
                results = self._update_cached_results(cached_results, changed_files, moved)
                untouched = built_with if not changed_files and not moved else None

        results.source_file_hashes = source_file_hashes
        # Why every language with files and none held, too: a server that failed to start never reached a pass.
        detected = {config.adapter.config_key for config in self._engine_configs if config.source_files}
        results.failed_languages |= detected - held_languages(results)
        if untouched is not None and not results.rebuilt_languages and not results.failed_languages:
            results.read_as_is = dict(untouched)
        self._validate_analysis_results(results)
        results.diagnostics = self.collected_diagnostics
        self._cached_results = results
        return results

    def _run_full_lsp_pass(self) -> StaticAnalysisResults:
        """Run a fresh LSP analysis for every started engine client.

        Cold path: nothing reusable on disk, so every language re-indexes.
        ``analyze()`` calls this only when the pkl is missing or the caller
        explicitly requested ``skip_cache=True``.
        """
        results = StaticAnalysisResults()
        cap = self._server_slots
        # Each config with its resident server, or with None for ``_analyse_config`` to start one.
        engines = [(cfg, None) for cfg in self._engine_configs if cfg.source_files] if cap else self._engine_clients
        # The ``lsp_servers`` keys of the configs left out. Why those whose resident server did not start, too: in a
        # monorepo a sibling project supplies the language, so ``analyze`` would not see the language as failed.
        left_out: set[str] = {config.adapter.config_key for config in self._unstarted_configs(engines)}

        def analyse_or_leave_out(
            engine_config: EngineConfig, client: LSPClient | None
        ) -> list[tuple[LanguageAdapter, dict]]:
            """A config that fails short of a fatal error is logged and left out, so the others still report."""
            t_start = time.monotonic()
            try:
                return self._analyse_config(engine_config, client)
            except StaticAnalysisFatalError:
                raise
            except Exception:
                adapter = engine_config.adapter
                logger.exception(f"Error during engine analysis for {adapter.language} in {engine_config.project_path}")
                left_out.add(adapter.config_key)
                track_lsp_result(
                    repo_path=self.repository_path,
                    language=adapter.language_enum.value,
                    loc=self._loc_for_adapter(adapter),
                    status="error",
                    duration_ms=round((time.monotonic() - t_start) * 1000),
                    analysis={},
                    diagnostics={},
                )
                return []

        if cap <= 1:
            # On the calling thread, so Ctrl-C stops the run instead of waiting out a pool thread.
            per_engine = [analyse_or_leave_out(engine_config, client) for engine_config, client in engines]
        else:
            logger.info("Running %d engine(s) with at most %d resident at a time", len(engines), cap)
            # Not ``with``: its ``__exit__`` waits without cancelling, so one
            # engine's fatal error would still drain every queued engine — a full
            # pass over a monorepo — before propagating. Cancel the queue, then
            # wait so each in-flight analysis still shuts its own client down.
            pool = ThreadPoolExecutor(max_workers=cap)
            try:
                futures = [pool.submit(analyse_or_leave_out, engine_config, None) for engine_config, _ in engines]
                for future in as_completed(futures):
                    future.result()
            finally:
                pool.shutdown(wait=True, cancel_futures=True)
            per_engine = [future.result() for future in futures]
        # In configuration order, not completion order: node and reference merges keep the first engine's entry
        # for a key two engines report (overlapping configs such as nested solution roots do), so completion
        # order would let two identical runs keep different nodes and produce different component IDs.
        self._absorb_and_link(results, [analysis for analyses in per_engine for analysis in analyses])

        summaries = []
        for language in results.get_languages():
            try:
                cfg = results.get_cfg(language)
                node_count = len(cfg.nodes)
                edge_count = len(cfg.edges)
            except ValueError:
                node_count = 0
                edge_count = 0
            summaries.append(
                f"{language.value}: {len(results.get_source_files(language))} files, "
                f"{sum(1 for _ in results.iter_reference_nodes(language))} references, "
                f"{node_count} nodes, {edge_count} edges"
            )
        logger.info("Static analysis complete: %s", "; ".join(summaries) or "no languages")
        results.failed_languages = frozenset(left_out)
        return results

    def _analyse_config(
        self, engine_config: EngineConfig, resident_client: LSPClient | None
    ) -> list[tuple[LanguageAdapter, dict]]:
        """Analyse one config fully, on its resident server or on one started for it and stopped after.

        A split config runs its parts in turn, each on a server of its own, with its resident server down meanwhile:
        one server at a time holds the memory budget. Any part failing fails the config.
        """
        adapter, project_path = engine_config.adapter, engine_config.project_path
        t_start = time.monotonic()
        if resident_client is not None and engine_config.split:
            resident_client.shutdown()  # replaced once the parts are done
        elif resident_client is not None and not resident_client.alive:
            # Why: an editor keeps its analyzer, so a server that died in an earlier run would fail every later one.
            resident_client = self._replace_client(engine_config, resident_client)
        server = None if engine_config.split else resident_client
        analyses: list[dict] = []
        try:
            for part in engine_config.split or [engine_config]:
                engine_client = server or self._spawn_engine_client(part)
                try:
                    logger.info(f"Starting engine analysis for {adapter.language} in {project_path}")
                    analyses.append(self._run_full_analysis(part, engine_client))
                    self._collect_diagnostics_for(part, engine_client, analyses[-1])
                finally:
                    if server is None:
                        engine_client.shutdown()
        finally:
            if resident_client is not None and engine_config.split:
                self._replace_client(engine_config, resident_client)
        logger.info(f"Engine analysis for {adapter.language} completed in {time.monotonic() - t_start:.1f}s")
        for analysis in analyses:
            track_lsp_result(
                repo_path=self.repository_path,
                language=adapter.language_enum.value,
                loc=self._loc_for_adapter(adapter),
                status="success",
                duration_ms=round((time.monotonic() - t_start) * 1000),
                analysis=analysis,
                diagnostics=self.collected_diagnostics.get(adapter.results_language, {}),
            )
        return [(adapter, analysis) for analysis in analyses]

    def _update_cached_results(
        self,
        cached_results: StaticAnalysisResults,
        changed_files: set[Path],
        moved: Collection[str] = (),
    ) -> StaticAnalysisResults:
        """Bring *cached_results* up to date in-memory, scoped to *changed_files*.

        Per language: scope the repo-wide set to each config's part of the repository, hand
        it to ``update_cfg_for_changed_files`` along with the language's cached state, and put
        the merged result back into a fresh ``StaticAnalysisResults``. A language with a
        config that must be analysed in full is re-analysed in full, as is one whose static key
        (its ``lsp_servers`` key in *moved*) is not the one that built the cache.
        """
        results = StaticAnalysisResults()
        engines = (
            [(config, None) for config in self._engine_configs if config.source_files]
            if self._server_slots
            else self._live_clients("warm-start")
        )
        # One dict per language, threaded through every engine config of that language and
        # absorbed once. Why: each config re-LSPs only the changed files under its own root,
        # so a config that took its own copy of the cache would hand back the nodes another
        # config had just invalidated, and the merge would resurrect deleted files.
        carried: dict[Language, dict] = {}
        left_out: set[str] = set()  # the ``lsp_servers`` keys of the configs left out
        for config in self._unstarted_configs(engines):
            # Same rule as a server that fails here: one the cache held stops the run, so the sweep below cannot take
            # its files for a removed project.
            language = config.adapter.results_language
            if language not in carried:
                carried[language] = self._extract_language_dict(cached_results, language)
            if any(config.owns(Path(path)) for path in carried[language].get("source_files", [])):
                raise RuntimeError(
                    f"The {config.adapter.language} server for {config.project_path} did not start, and the cache "
                    "holds its analysis; stopping the run"
                )
            left_out.add(config.adapter.config_key)
        planned: list[tuple[EngineConfig, LSPClient | None, set[Path] | None, bool]] = []
        for engine_config, resident_client in engines:
            adapter, project_path = engine_config.adapter, engine_config.project_path
            language = adapter.results_language
            if language not in carried:
                carried[language] = self._extract_language_dict(cached_results, language)
            # Why: a config whose server failed last time, or a language this pkl predates, has nothing to update, so
            # it is analysed in full; alone, since the cached bucket holds no node of its, not even of a renamed file.
            uncovered = bool(engine_config.source_files) and not any(
                engine_config.owns(Path(path)) for path in carried[language].get("source_files", [])
            )
            # Scoped to this config so a multi-language repo doesn't re-LSP every changed file per engine.
            config_changes = (
                None
                if uncovered or adapter.config_key in moved
                else {path for path in changed_files if engine_config.owns(path)}
            )
            if config_changes is not None and adapter.rebuilds_for(config_changes, project_path):
                logger.info(f"warmstart {adapter.language}: a change alters how imports resolve; rebuilding")
                config_changes = None
                if resident_client is not None:
                    # Why: a server resolves imports as the project was when it started; a stopped one is replaced.
                    resident_client.shutdown()
            planned.append((engine_config, resident_client, config_changes, uncovered))
        # Why the whole language when a config it holds is rebuilt: its configs share one cached bucket, so the
        # config's old nodes left in it would come back on the merge, and cutting them out would drop its siblings'
        # cached calls into it.
        rebuilding = {
            config.adapter.results_language
            for config, _, changes, uncovered in planned
            if changes is None and not uncovered
        }
        for language in rebuilding:
            del carried[language]
        for language, bucket in carried.items():
            configs = [config for config, *_ in planned if config.adapter.results_language == language]
            # Why: a full pass analyses no project whose config is gone, deleted files and all.
            orphaned = {
                Path(path)
                for path in bucket.get("source_files", [])
                if not any(config.owns(Path(path)) for config in configs)
            }
            if orphaned:
                carried[language] = invalidate_files(bucket, orphaned).analysis.to_dict()

        rebuilt: list[tuple[LanguageAdapter, dict]] = []
        answered: set[Language] = set()  # the languages with a config not left out
        for engine_config, resident_client, config_changes, uncovered in planned:
            adapter, project_path = engine_config.adapter, engine_config.project_path
            language = adapter.results_language
            # A full re-analysis is the full pass's, so a split config runs as its parts. Changed files stay on the
            # config's own server: tsserver loads only the projects of the files it opens.
            if language in rebuilding or uncovered:
                try:
                    rebuilt += self._analyse_config(engine_config, resident_client)
                except StaticAnalysisFatalError:
                    raise
                except Exception:
                    # Why stop when the cache held the config: its cached part predates this change, so kept it would
                    # pass for current and dropped it would read as every call removed. One the cache did not hold,
                    # left out before, is left out again as in the full pass, its siblings kept, to be tried next run.
                    if not uncovered:
                        logger.error(f"Could not analyse {adapter.language} again in {project_path}; stopping the run")
                        raise
                    logger.exception(f"Could not analyse {adapter.language} in {project_path}; leaving it out again")
                    left_out.add(adapter.config_key)
                continue
            if not config_changes:
                answered.add(language)  # nothing for a server to answer, so none is started: the cached state stands
                continue
            t_lang_start = time.monotonic()
            if resident_client is not None and not resident_client.alive:  # see ``_analyse_config``
                resident_client = self._replace_client(engine_config, resident_client)
            try:
                # A one-shot run starts each server for its own step and stops it after.
                engine_client = resident_client or self._spawn_engine_client(engine_config)
            except StaticAnalysisFatalError:
                raise
            except Exception:
                # Why stop, as for a rebuild over a config the cache held: kept, its cached part would pass for
                # current under the hashes recorded for the whole tree; dropped, the update would read its files as
                # deleted and prune their components.
                logger.error(f"Could not start the {adapter.language} server for {project_path}; stopping the run")
                raise
            try:
                logger.info(f"warmstart {adapter.language}: re-LSPing {len(config_changes)} changed file(s)")
                analysis = update_cfg_for_changed_files(
                    carried[language],
                    config_changes,
                    adapter,
                    project_path,
                    self.repository_path,
                    engine_client,
                    self.ignore_manager,
                )
                engine_client.check_alive()
                carried[language] = analysis
                answered.add(language)
                self._collect_diagnostics_for(engine_config, engine_client, analysis)
            finally:
                if resident_client is None:
                    engine_client.shutdown()
            track_lsp_result(
                repo_path=self.repository_path,
                language=adapter.language_enum.value,
                loc=self._loc_for_adapter(adapter),
                status="success",
                duration_ms=round((time.monotonic() - t_lang_start) * 1000),
                analysis=analysis,
                diagnostics=self.collected_diagnostics.get(adapter.results_language, {}),
            )
        adapters = {config.adapter.results_language: config.adapter for config, *_ in planned}
        # A language whose every config was left out is left out, as in the full pass.
        carried = {language: bucket for language, bucket in carried.items() if language in answered}
        for language, bucket in carried.items():
            # The cached diagnostics of files no server answered for this time, under any a server did answer for.
            collected = self.collected_diagnostics.setdefault(language, {})
            for path, diagnostics in (bucket.get("diagnostics") or {}).items():
                collected.setdefault(path, diagnostics)
        self._absorb_and_link(results, rebuilt + [(adapters[language], bucket) for language, bucket in carried.items()])
        results.incremental_base_results = cached_results
        results.rebuilt_languages = frozenset(adapter.results_language for adapter, _ in rebuilt)
        results.failed_languages = frozenset(left_out)
        return results

    def _extract_language_dict(self, cached_results: StaticAnalysisResults, language: Language) -> dict:
        """Project a single language's bucket out of ``StaticAnalysisResults`` into the dict shape ``update_cfg_for_changed_files`` expects."""
        try:
            cached_cfg = cached_results.get_cfg(language)
        except ValueError:
            cached_cfg = CallGraph(language=language)
        try:
            class_hierarchies = cached_results.get_hierarchy(language)
        except ValueError:
            class_hierarchies = {}
        try:
            package_relations = cached_results.get_package_dependencies(language)
        except ValueError:
            package_relations = {}
        cached_refs = list(cached_results.iter_reference_nodes(language))
        cached_source_files = [Path(p) for p in cached_results.get_source_files(language)]
        return {
            "call_graph": cached_cfg,
            "class_hierarchies": class_hierarchies,
            "package_relations": package_relations,
            "references": cached_refs,
            "source_files": cached_source_files,
            "diagnostics": cached_results.diagnostics.get(language, {}),
        }

    def _absorb_and_link(self, results: StaticAnalysisResults, analyses: list[tuple[LanguageAdapter, dict]]) -> None:
        """Absorb every engine's analysis, then finish the calls whose definitions lie in another engine's files.

        Why after all of them: only the merged graph holds every engine's nodes, so a call into
        another solution's project can find its target, whichever engine ran first.
        """
        for adapter, analysis in analyses:
            self._absorb_into_results(results, adapter.results_language, analysis)
        for language in results.get_languages():
            link_declared_bases(results.get_hierarchy(language), results.get_cfg(language))
        inspector = SourceInspector()
        for adapter, analysis in analyses:
            sites: list[ExternalCallSite] = analysis.get("external_call_sites", [])
            if not sites:
                continue
            language = adapter.results_language
            analysed_files = {str(path) for path in analysis.get("source_files", [])}
            # Why the references and callers too: an engine keeps a constant or a local only as an edge's end.
            endpoints = [*results.iter_reference_nodes(language), *analysis.get("external_callers", [])]
            index = GraphIndex(results.get_cfg(language), endpoints)
            linked = link_external_call_sites(index, sites, adapter, inspector, analysed_files)
            record_package_imports(results.get_package_dependencies(language), adapter, linked.edges)

    def _absorb_into_results(self, results: StaticAnalysisResults, language: Language, analysis: dict) -> None:
        """Stuff one language's analysis-dict into the shared ``StaticAnalysisResults``."""
        results.add_references(language, analysis.get("references", []))
        call_graph = analysis.get("call_graph") or CallGraph()
        results.add_cfg(language, call_graph)
        results.add_class_hierarchy(language, analysis.get("class_hierarchies", {}))
        results.add_package_dependencies(language, analysis.get("package_relations", {}))
        results.add_source_files(language, [str(f) for f in analysis.get("source_files", [])])

    def _collect_diagnostics_for(self, engine_config: EngineConfig, engine_client: LSPClient, analysis: dict) -> None:
        """Merge cached + live diagnostics for one adapter into ``self.collected_diagnostics``.

        Why: rust-analyzer / csharp-ls publish diagnostics asynchronously
        after ``didOpen``; ``adapter.wait_for_diagnostics`` is the
        per-adapter quiescence signal that prevents us from snapshotting an
        empty ``collected_diagnostics`` map.
        """
        adapter = engine_config.adapter
        cache_diags: dict = analysis.get("diagnostics") or {}
        t_wait = time.monotonic()
        adapter.wait_for_diagnostics(engine_client, engine_config.project_path)
        logger.debug(f"wait_for_diagnostics for {adapter.language}: {time.monotonic() - t_wait:.1f}s")
        live_diags = engine_client.get_collected_diagnostics()
        merged_diags: dict = dict(cache_diags)
        for fp, diags in live_diags.items():
            enrichment = [d for d in cache_diags.get(fp, []) if d.source == "codeboarding"]
            merged_diags[fp] = enrichment + diags
        if merged_diags:
            total = sum(len(d) for d in merged_diags.values())
            logger.info(
                f"Diagnostics for {adapter.language}: {len(merged_diags)} files, {total} items "
                f"(cache={len(cache_diags)}, live={len(live_diags)})"
            )
        # Merge, not replace: a monorepo yields several configs per language, and
        # replacing kept only whichever finished last -- which under the concurrency
        # bound is a different one run to run.
        self.collected_diagnostics.setdefault(adapter.results_language, {}).update(merged_diags)

    def _loc_for_adapter(self, adapter: LanguageAdapter) -> int:
        """Scanner LOC this adapter should have covered, family-folded like ``_adapter_names_for``."""
        configured = set(_adapter_names_for(self.programming_langs))
        total = 0
        for pl in self.programming_langs:
            mapped = _lang_to_adapter_name(pl.language)
            if mapped is None:
                continue
            # JavaScript LOC is read by the TypeScript engine whenever that one owns the family.
            if mapped == AdapterName.JAVASCRIPT and AdapterName.JAVASCRIPT not in configured:
                mapped = AdapterName.TYPESCRIPT
            if mapped == adapter.language:
                total += pl.size
        return total

    def _run_full_analysis(self, engine_config: EngineConfig, engine_client: LSPClient) -> dict:
        """Run a full analysis using the engine pipeline.

        Returns the dict shape expected by analyze():
            call_graph, class_hierarchies, package_relations, references, source_files, diagnostics

        Uses ``engine_config.source_files`` when the scanner authoritatively
        resolved file membership (currently TypeScript via ``tsc --showConfig``);
        otherwise the adapter walks ``engine_config.project_path`` and applies
        the ignore manager.
        """
        adapter, project_path = engine_config.adapter, engine_config.project_path
        source_files = engine_config.source_files or adapter.discover_source_files(project_path, self.ignore_manager)

        if not source_files:
            logger.warning(f"No source files found for {adapter.language} in {project_path}")
            return {
                "call_graph": CallGraph(language=adapter.language),
                "class_hierarchies": {},
                "package_relations": {},
                "references": [],
                "source_files": [],
                "diagnostics": {},
            }

        logger.info(f"Analyzing {len(source_files)} {adapter.language} files")

        t_build_start = time.monotonic()
        builder = CallGraphBuilder(
            engine_client,
            adapter,
            project_path,
            self.repository_path,
        )
        engine_result = builder.build(source_files)
        logger.info(f"CallGraphBuilder.build() for {adapter.language}: {time.monotonic() - t_build_start:.1f}s")
        # Why: the builder tolerates failed requests, so a server lost midway would otherwise yield a hollow graph.
        engine_client.check_alive()
        if adapter.fail_on_empty_symbols is True and not builder.symbol_table.symbols:
            raise StaticAnalysisFatalError(
                f"{adapter.language} analysis produced 0 symbols across {len(source_files)} source files in "
                f"{project_path}. This usually means the language server failed to load the workspace; "
                "not caching empty analysis."
            )

        t_convert = time.monotonic()
        result = convert_to_codeboarding_format(builder.symbol_table, engine_result, adapter, self.ignore_manager)
        logger.info(f"convert_to_codeboarding_format for {adapter.language}: {time.monotonic() - t_convert:.1f}s")
        return result

    def _validate_analysis_results(self, results: StaticAnalysisResults) -> None:
        """Reject empty results and empty required-language graphs before caching."""
        # Why: a language that fails is left out, so every one failing (a server that would not start) reads as empty.
        attempted = sorted({config.adapter.language for config in self._engine_configs if config.source_files})
        if attempted and not results.get_languages():
            raise RuntimeError(
                f"No language could be analysed (attempted: {', '.join(attempted)}); see the errors above"
            )
        # Configs, not clients: when each server lives only for its own analysis,
        # none are live by the time this runs.
        for engine_config in self._engine_configs:
            adapter = engine_config.adapter
            if adapter.fail_on_empty_symbols is not True:
                continue
            language = adapter.results_language
            source_files = results.get_source_files(language)
            if not source_files:
                continue
            try:
                node_count = len(results.get_cfg(language).nodes)
            except ValueError:
                node_count = 0
            if node_count == 0:
                raise StaticAnalysisFatalError(
                    f"{adapter.language} analysis has 0 symbols across {len(source_files)} source files. "
                    "Delete any stale .codeboarding/static_analysis.pkl after fixing the SDK/LSP issue; "
                    "not caching empty analysis."
                )


def get_static_analysis(
    repo_path: Path,
    cache_dir: Path,
    skip_cache: bool = False,
    source_sha: str | None = None,
    *,
    source_file_hashes: dict[str, str],
) -> StaticAnalysisResults:
    """CLI orchestrator: get static analysis results with full LSP lifecycle management.

    Starts LSP clients, runs analysis, and stops clients.

    Args:
        repo_path: Path to the repository to analyze.
        cache_dir: Directory for the pkl + sha pair. Pass
            ``get_artifact_dir(repo_path)`` for the canonical location, or a
            per-branch override.
        skip_cache: If True, bypass the SHA-tagged pkl warm-start and re-LSP
            the entire repository from scratch.
        source_sha: Canonical source-state identifier used in cache diagnostics.
        source_file_hashes: Repo-relative fingerprint of the tree taken before the run; see ``analyze``.

    Returns:
        StaticAnalysisResults reflecting the live source state.
    """
    install_workspace_dependencies(repo_path)  # before the analyzer: its tsconfig scan reads what ``extends`` names
    analyzer = StaticAnalyzer(repo_path, resident_servers=False)
    with analyzer:
        results = analyzer.analyze(
            cache_dir=cache_dir,
            skip_cache=skip_cache,
            source_sha=source_sha,
            source_file_hashes=source_file_hashes,
        )
    results.diagnostics = analyzer.collected_diagnostics
    return results

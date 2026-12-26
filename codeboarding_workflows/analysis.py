"""Scope-level analysis workflows.

Three scopes, one shared generator builder. Each function takes a local
repo path and the minimum context needed to run; they are source-agnostic
(see ``codeboarding_workflows.sources`` for local/remote materialization).
``update_analysis`` decides how much of an existing analysis a run reuses.
"""

import logging
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Concatenate

from filelock import FileLock, Timeout

from agents import LLM_VERSION
from agents.agent_responses import AnalysisInsights
from agents.content_hash import compute_source_tree_hash
from agents.llm_config import get_current_agent_model_ref
from agents.scope_ids import ROOT_SCOPE_ID
from codeboarding_workflows.fingerprint_diff import BaselineUnavailableError, detect_changes_from_fingerprint
from diagram_analysis import DiagramGenerator
from diagram_analysis.analysis_json import OUTPUT_VERSION, require_format_version
from diagram_analysis.diagram_generator import component_depth
from diagram_analysis.exceptions import UnreadableAnalysisError
from diagram_analysis.io_utils import (
    load_analysis_metadata,
    load_expandable_component_ids,
    load_full_analysis,
    restore_analysis,
    snapshot_analysis,
)
from diagram_analysis.run_context import DEFAULT_DEPTH_CAP, RunContext, RunPaths
from diagram_analysis.run_mode import Reuse
from infra.constants import ANALYSIS_FILENAME
from infra.repo_utils.change_detector import ChangeSet
from infra.monitoring.telemetry.schemas import Carry
from static_analyzer.analysis_cache import STATIC_ANALYSIS_TAG, StaticAnalysisCache, moved_languages
from static_analyzer.clustering import GROUPING_VERSION
from static_analyzer.clustering.exceptions import IncrementalCacheMissingError

logger = logging.getLogger(__name__)

__all__ = [
    "BaselineUnavailableError",
    "run_full",
    "run_partial",
    "run_incremental",
    "update_analysis",
]


RUN_LOCK_FILENAME = "analysis_run.lock"
RUN_LOCK_TIMEOUT = 60 * 60
# One instance per output directory: a ``FileLock`` is reentrant only through the same instance.
_run_locks: dict[Path, FileLock] = {}


def _exclusive[**P, R](workflow: Callable[Concatenate[RunPaths, P], R]) -> Callable[Concatenate[RunPaths, P], R]:
    """Run *workflow* alone in its output directory, so a failed run cannot undo another run's result."""

    @wraps(workflow)
    def locked(run_paths: RunPaths, *args: P.args, **kwargs: P.kwargs) -> R:
        output_dir = run_paths.output_dir.resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        lock = _run_locks.setdefault(output_dir, FileLock(output_dir / RUN_LOCK_FILENAME))
        try:
            lock.acquire(blocking=False)
        except Timeout:
            logger.warning("Another analysis is running in '%s'; waiting for it to finish.", output_dir)
            lock.acquire(timeout=RUN_LOCK_TIMEOUT)
        try:
            return workflow(run_paths, *args, **kwargs)
        finally:
            lock.release()

    return locked


def build_generator(
    run_paths: RunPaths,
    run_context: RunContext,
    depth_cap: int,
    monitoring_enabled: bool = False,
    static_analyzer=None,
    changes=None,
    force_full: bool = False,
    carry: Carry | None = Carry.NAMES,
    source_sha: str | None = None,
) -> DiagramGenerator:
    return DiagramGenerator(
        repo_location=run_paths.repo_path,
        temp_folder=run_paths.output_dir,
        repo_name=run_paths.project_name,
        output_dir=run_paths.output_dir,
        depth_cap=depth_cap,
        run_id=run_context.run_id,
        log_path=run_context.log_path,
        monitoring_enabled=monitoring_enabled,
        static_analyzer=static_analyzer,
        changes=changes,
        force_full_analysis=force_full,
        carry=carry,
        source_sha=source_sha,
    )


@_exclusive
def run_full(
    run_paths: RunPaths,
    run_context: RunContext,
    depth_cap: int = DEFAULT_DEPTH_CAP,
    monitoring_enabled: bool = False,
    force_full: bool = False,
    static_analyzer=None,
    source_sha: str | None = None,
    carry: Carry | None = Carry.NAMES,
) -> Path:
    """Full analysis scope — rebuild the whole diagram from scratch."""
    logger.info(f"Running FULL analysis workflow for repo '{run_paths.project_name}'.")
    generator = build_generator(
        run_paths,
        run_context,
        depth_cap=depth_cap,
        monitoring_enabled=monitoring_enabled,
        static_analyzer=static_analyzer,
        force_full=force_full,
        carry=carry,
        source_sha=source_sha,
    )
    # Progress saves land mid-run, so a failed run must not leave its partial analysis.json behind.
    before = snapshot_analysis(run_paths.output_dir)
    try:
        return generator.generate_analysis()
    except BaseException:
        if not generator.result_saved:
            restore_analysis(run_paths.output_dir, before)
        raise


@_exclusive
def run_partial(
    run_paths: RunPaths,
    run_context: RunContext,
    component_id: str,
) -> None:
    """Partial scope — regenerate a single component within an existing analysis.

    Raises ``BaselineUnavailableError`` when no ``analysis.json`` baseline
    this Core reads exists — partial updates a *component within* an existing
    analysis and has no meaningful behavior without one.
    """
    logger.info(
        f"Running PARTIAL analysis workflow for project '{run_paths.project_name}', component '{component_id}'."
    )

    metadata = _baseline_metadata(run_paths.output_dir)
    baseline_source_hash = str(metadata.get("source_tree_hash", ""))
    if not baseline_source_hash:
        raise BaselineUnavailableError(
            "Partial analysis requires a content-versioned source baseline. Run a full analysis first."
        )

    current_source_hash = compute_source_tree_hash(run_paths.repo_path)
    if current_source_hash != baseline_source_hash:
        raise BaselineUnavailableError(
            "Partial analysis requires an up-to-date source baseline. Run incremental analysis before expanding a component."
        )

    depth_cap = int(metadata["depth_cap"])
    root_analysis, sub_analyses = _load_baseline(run_paths.output_dir)
    preserved_expandable_ids = load_expandable_component_ids(run_paths.output_dir)

    component_to_analyze = None
    for component in root_analysis.components:
        if component.component_id == component_id:
            logger.info(f"Updating analysis for component: {component.name}")
            component_to_analyze = component
            break
    if component_to_analyze is None:
        for sub_analysis in sub_analyses.values():
            for component in sub_analysis.components:
                if component.component_id == component_id:
                    logger.info(f"Updating analysis for component: {component.name}")
                    component_to_analyze = component
                    break
            if component_to_analyze is not None:
                break

    if component_to_analyze is None:
        logger.error(f"Component with ID '{component_id}' not found in analysis")
        return

    generator = build_generator(
        run_paths, run_context, depth_cap=depth_cap, changes=ChangeSet(files=[]), source_sha=current_source_hash
    )
    # A component at the persisted cap needs one additional level prepared for expansion.
    generator.prepare_analysis(
        hierarchy_depth=depth_cap + 1,
        target_component=component_to_analyze,
        persisted_scopes={ROOT_SCOPE_ID: root_analysis, **sub_analyses},
    )

    _, sub_analysis, _ = generator.process_component(component_to_analyze)
    if sub_analysis is None:
        logger.error(f"Failed to generate sub-analysis for component '{component_id}'")
        return

    # Add the sub-analysis to the in-memory tree so global relations rebuild with
    # its subcomponents. Rebuild reads each sub's LLM relation labels, which live
    # only in memory (they aren't serialized), so it must run before the save.
    sub_analyses[component_id] = sub_analysis
    # Keep coverage and fingerprint artifacts unchanged: the tree is the one they describe.
    generator.finalize_and_save(
        root_analysis,
        sub_analyses,
        persist_side_artifacts=False,
        preserved_expandable_ids=preserved_expandable_ids,
    )
    logger.info(f"Updated component '{component_id}' in analysis.json")


def run_incremental(
    run_paths: RunPaths,
    run_context: RunContext,
    monitoring_enabled: bool = False,
    static_analyzer=None,
) -> Path:
    """Incremental scope at the stored depth: ``update_analysis`` without a depth cap."""
    return update_analysis(
        run_paths, run_context, monitoring_enabled=monitoring_enabled, static_analyzer=static_analyzer
    )[1]


@_exclusive
def update_analysis(
    run_paths: RunPaths,
    run_context: RunContext,
    depth_cap: int | None = None,
    monitoring_enabled: bool = False,
    static_analyzer=None,
) -> tuple[Reuse, Path]:
    """Bring the analysis in the output directory up to date with the tree, reusing every stage that still holds.

    Change detection is git-free: the tree's fingerprint against the one saved with the analysis. From what
    ``metadata.built_with`` records and the fingerprint, before anything starts:

    - the LLM version or the model moved: regroup, keeping ids and describing every component again;
    - the static-analysis tag or the grouping version moved: regroup, keeping the names that still hold;
    - nothing moved: return it as it is;
    - files, a language, the depth or only the writer: update it over the static cache, which asks the model only
      about what changed or opened. A language whose adapter ``VERSION`` moved (``static_keys``; a server bump
      that changes calls bumps it) is analysed again in full, alone; the members it now calls differently count as changed, so
      when it finds the same calls the analysis is only resaved. Files or a language changed with no such cache,
      or no fingerprint, leave nothing to diff against: regroup, keeping names.

    With ``depth_cap`` Core decides everything, and a missing or unreadable analysis is a full run that reuses
    whatever static cache the directory holds (the GitHub Action). Without it the stored depth stands, and every
    case above that needs a regroup or a full run raises ``BaselineUnavailableError`` or
    ``IncrementalCacheMissingError``: the IDE asks before an LLM run.
    """
    output_dir = run_paths.output_dir

    def regroup(carry: Carry, why: str) -> tuple[Reuse, Path]:
        if depth_cap is None:
            raise BaselineUnavailableError(f"{output_dir / ANALYSIS_FILENAME} cannot be updated: {why}.")
        logger.info(f"Regrouping the analysis in '{output_dir}' (carry {carry}): {why}.")
        path = run_full(
            run_paths,
            run_context,
            depth,
            monitoring_enabled=monitoring_enabled,
            static_analyzer=static_analyzer,
            carry=carry,
        )
        return Reuse.REGROUPED, path

    try:
        metadata = _baseline_metadata(output_dir)
        root_analysis, sub_analyses = _load_baseline(output_dir)
    except BaselineUnavailableError:
        if depth_cap is None:
            raise
        logger.info(f"No analysis to update in '{output_dir}'; running a full analysis.")
        path = run_full(
            run_paths, run_context, depth_cap, monitoring_enabled=monitoring_enabled, static_analyzer=static_analyzer
        )
        return Reuse.FULL, path
    stored_depth = int(metadata["depth_cap"])
    depth = depth_cap or stored_depth

    built_with = metadata.get("built_with")
    if built_with is None or (built_with["llm_version"], built_with["model"]) != (
        LLM_VERSION,
        get_current_agent_model_ref(),
    ):
        return regroup(Carry.IDS, "another version of CodeBoarding's LLM stage or another model built it")
    if (built_with["static_tag"], built_with["grouping_version"]) != (STATIC_ANALYSIS_TAG, GROUPING_VERSION):
        return regroup(Carry.NAMES, "another version of CodeBoarding's static analysis or grouping built it")
    try:
        changes = detect_changes_from_fingerprint(run_paths.repo_path, output_dir)
    except BaselineUnavailableError:
        if depth_cap is None:
            raise
        changes = None
    # A sub-analysis holds the level below its component, so one at the new depth or deeper goes.
    sub_analyses = {scope_id: sub for scope_id, sub in sub_analyses.items() if component_depth(scope_id) < depth}

    if changes is None:
        return regroup(Carry.NAMES, "it has no fingerprint of the tree it was built from")
    recorded_keys = built_with["static_keys"]
    moved = sorted(moved_languages(recorded_keys, recorded_keys.keys()))
    if not changes.files and not moved and depth == stored_depth and built_with["output_version"] == OUTPUT_VERSION:
        logger.info(f"Nothing changed since the analysis of '{run_paths.project_name}'; it stands as it is.")
        return Reuse.UNCHANGED, (output_dir / ANALYSIS_FILENAME).resolve()
    # Why the static cache: the update diffs the graph against the one the analysis was built over.
    cache = StaticAnalysisCache(output_dir, run_paths.repo_path)
    if changes.files and not cache.pkl_path.exists():
        return regroup(Carry.NAMES, "the static analysis it was built over is gone")
    # A moved language's calls are diffed against the cache, which a failed run may have rebuilt already.
    built_over = (cache.keys() or {}) if moved else {}
    if any(built_over.get(key) != recorded_keys[key] for key in moved):
        return regroup(Carry.NAMES, f"the static analysis of {moved} it was built over is gone")
    reuse = Reuse.DEPTH if depth != stored_depth else Reuse.INCREMENTAL if changes.files else Reuse.RESAVED
    logger.info(
        f"Updating the analysis of '{run_paths.project_name}' ({len(changes.files)} changed file(s), "
        f"static analysis moved for {moved or 'no language'}, depth {stored_depth} -> {depth})."
    )
    generator = build_generator(
        run_paths,
        run_context,
        depth_cap=depth,
        monitoring_enabled=monitoring_enabled,
        static_analyzer=static_analyzer,
        changes=changes,
    )
    # Progress saves land mid-run, so a failed run must not leave its partial analysis.json behind.
    before = snapshot_analysis(output_dir)
    try:
        if not root_analysis.components:
            logger.info("Baseline analysis has no components; running full analysis.")
            return Reuse.FULL, generator.generate_analysis()
        path = generator.generate_analysis_incremental(root_analysis, sub_analyses)
    except IncrementalCacheMissingError as error:
        restore_analysis(output_dir, before)
        if depth_cap is None:
            raise
        return regroup(Carry.NAMES, str(error))
    except BaseException:
        if not generator.result_saved:
            restore_analysis(output_dir, before)
        raise
    if reuse is Reuse.RESAVED and generator.members_with_moved_calls:
        reuse = Reuse.INCREMENTAL
    return reuse, path


def _baseline_metadata(output_dir: Path) -> dict:
    """The baseline's metadata; raises ``BaselineUnavailableError`` unless this Core can update the baseline."""
    try:
        metadata = load_analysis_metadata(output_dir)
        if metadata is not None:
            require_format_version(metadata)
    except UnreadableAnalysisError as error:
        raise BaselineUnavailableError(str(error)) from error
    if metadata is None:
        raise BaselineUnavailableError(f"No baseline analysis.json found in '{output_dir}'. Run a full analysis first.")
    return metadata


def _load_baseline(output_dir: Path) -> tuple[AnalysisInsights, dict[str, AnalysisInsights]]:
    """The root analysis and sub-analyses of a baseline ``_baseline_metadata`` accepted.

    Raises ``BaselineUnavailableError`` when its body is not one this Core can read.
    """
    try:
        baseline = load_full_analysis(output_dir)
    except UnreadableAnalysisError as error:
        raise BaselineUnavailableError(str(error)) from error
    if baseline is None:
        raise BaselineUnavailableError(f"analysis.json in '{output_dir}' was removed during the run.")
    return baseline

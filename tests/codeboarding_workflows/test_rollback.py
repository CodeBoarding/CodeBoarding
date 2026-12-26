"""A failed run leaves a diagram and a fingerprint of the same source, and never undoes another run's result."""

import json
import threading
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest

from agents import LLM_VERSION
from agents.agent_responses import AnalysisInsights
from agents.content_hash import hash_repo_source_files
from agents.llm_config import get_current_agent_model_ref
from agents.scope_ids import ROOT_SCOPE_ID
from codeboarding_workflows.analysis import BaselineUnavailableError, run_full, run_incremental, run_partial
from codeboarding_workflows.fingerprint_diff import detect_changes_from_fingerprint
from diagram_analysis.analysis_json import OUTPUT_VERSION, BuiltWith
from diagram_analysis.diagram_generator import DiagramGenerator
from diagram_analysis.run_context import RunContext, RunPaths
from infra.monitoring.telemetry.events import track_analysis
from static_analyzer.analysis_cache import STATIC_ANALYSIS_TAG
from static_analyzer.analysis_result import StaticAnalysisResults
from static_analyzer.clustering import GROUPING_VERSION
from static_analyzer.clustering.names.spec import ScopeSpec, TreeSpec

BASELINE = ("analysis.json", "fingerprint.json", "file_coverage.json", "static_analysis.pkl", "static_analysis.sha")
RUN_CONTEXT = RunContext(run_id="rid", log_path="logs/run.log")


@pytest.fixture
def paths(tmp_path: Path) -> RunPaths:
    repo = tmp_path.resolve() / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("A = 1\n")
    return RunPaths(repo_path=repo, output_dir=repo / ".codeboarding", project_name="repo")


@pytest.mark.parametrize("workflow", [run_full, run_incremental])
def test_an_interrupt_after_the_final_save_keeps_the_finished_analysis(paths: RunPaths, workflow: Callable) -> None:
    """Why: the old diagram beside the new fingerprint makes the next update find nothing changed."""
    _run_full(paths)
    (paths.repo_path / "a.py").write_text("A = 2\n")

    with (
        # An analysis without components is updated by ``generate_analysis`` in both workflows.
        patch.object(DiagramGenerator, "generate_analysis", track_analysis(_publish)),
        patch("infra.monitoring.telemetry.events.telemetry.capture", side_effect=_interrupt_the_final_flush),
        pytest.raises(KeyboardInterrupt),
    ):
        workflow(paths, RUN_CONTEXT)

    assert _description(paths.output_dir) == "A = 2\n"
    assert _changed(paths) == []


def test_a_final_save_that_fails_midway_leaves_the_update_to_do_again(paths: RunPaths) -> None:
    _run_full(paths)
    (paths.repo_path / "a.py").write_text("A = 2\n")

    with (
        patch.object(DiagramGenerator, "_write_file_coverage", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        _run_full(paths)

    assert _description(paths.output_dir) == "A = 1\n"
    assert _changed(paths) == ["a.py"]


@pytest.mark.parametrize("edits_another_file", [False, True])
def test_a_reverted_file_is_not_missed_after_a_save_without_its_fingerprint(
    paths: RunPaths, edits_another_file: bool
) -> None:
    """Why: the old fingerprint describes the reverted file again, and the saved diagram does not."""
    _run_full(paths)
    (paths.repo_path / "a.py").write_text("A = 2\n")
    with patch("diagram_analysis.diagram_generator.write_fingerprint"):
        _run_full(paths)
    (paths.repo_path / "a.py").write_text("A = 1\n")
    if edits_another_file:
        (paths.repo_path / "b.py").write_text("B = 1\n")

    assert "a.py" not in _changed(paths)
    with (
        patch.object(DiagramGenerator, "generate_analysis", _publish),
        pytest.raises(BaselineUnavailableError, match="fingerprint is of another tree"),
    ):
        run_incremental(paths, RUN_CONTEXT)


@pytest.mark.parametrize("has_baseline", [True, False])
def test_a_failed_run_keeps_the_result_of_a_run_that_overlaps_it(paths: RunPaths, has_baseline: bool) -> None:
    if has_baseline:
        _run_full(paths)
    (paths.repo_path / "a.py").write_text("A = 2\n")
    overlapping = threading.Thread(target=run_full, args=(paths, RUN_CONTEXT))

    def generate(generator: DiagramGenerator) -> Path:
        if threading.current_thread() is overlapping:
            return _publish(generator)
        overlapping.start()
        # Long enough for the overlapping run to publish, unless it waits for this one.
        overlapping.join(timeout=0.5)
        raise RuntimeError("first run")

    with patch.object(DiagramGenerator, "generate_analysis", generate):
        with pytest.raises(RuntimeError, match="first run"):
            run_full(paths, RUN_CONTEXT)
        overlapping.join(timeout=30)

    assert not overlapping.is_alive()
    assert _description(paths.output_dir) == "A = 2\n"
    assert set(_published(paths.output_dir)) == set(BASELINE)


@pytest.mark.parametrize(("workflow", "args"), [(run_incremental, ()), (run_partial, ("1",))])
def test_a_run_reads_its_baseline_only_once_the_run_before_it_ended(
    paths: RunPaths, workflow: Callable, args: tuple[str, ...]
) -> None:
    _run_full(paths)
    (paths.repo_path / "a.py").write_text("A = 2\n")
    first_run_ended = threading.Event()
    read_after_it_ended: list[bool] = []

    def read_metadata(_output_dir: Path) -> None:
        read_after_it_ended.append(first_run_ended.is_set())

    # It finds no baseline, so it ends with the error it raises for that.
    def run_second() -> None:
        with pytest.raises(RuntimeError, match="No baseline"):
            workflow(paths, RUN_CONTEXT, *args)

    second = threading.Thread(target=run_second)

    def generate(generator: DiagramGenerator) -> Path:
        path = _publish(generator)
        second.start()
        second.join(timeout=0.5)
        first_run_ended.set()
        return path

    with patch("codeboarding_workflows.analysis.load_analysis_metadata", side_effect=read_metadata):
        _run_full(paths, generate)
        second.join(timeout=30)

    assert read_after_it_ended == [True]


def _publish(generator: DiagramGenerator, *_baseline) -> Path:
    """Save an analysis described by the source of ``a.py`` through the real final save, static cache included."""
    generator.static_analysis = StaticAnalysisResults()
    generator.static_analysis.source_file_hashes = hash_repo_source_files(generator.repo_location)
    generator.source_sha = generator._source_tree_hash()
    generator._static_analysis_unsaved = True
    generator.built_with = BuiltWith(
        static_tag=STATIC_ANALYSIS_TAG,
        static_keys={},
        grouping_version=GROUPING_VERSION,
        llm_version=LLM_VERSION,
        model=get_current_agent_model_ref(),
        output_version=OUTPUT_VERSION,
    )
    generator.tree_spec = TreeSpec(scopes={ROOT_SCOPE_ID: ScopeSpec(ROOT_SCOPE_ID, [])})
    generator.file_coverage_data = {
        "analyzed_files": ["a.py"],
        "not_analyzed_files": [],
        "summary": {"total_files": 1, "analyzed": 1, "not_analyzed": 0, "not_analyzed_by_reason": {}},
    }
    source = (generator.repo_location / "a.py").read_text()
    root = AnalysisInsights(description=source, components=[], components_relations=[])
    return generator.finalize_and_save(root, {})


def _run_full(paths: RunPaths, generate: Callable[..., Path] = _publish) -> None:
    with patch.object(DiagramGenerator, "generate_analysis", generate):
        run_full(paths, RUN_CONTEXT)


def _published(output_dir: Path) -> dict[str, bytes]:
    return {name: (output_dir / name).read_bytes() for name in BASELINE if (output_dir / name).exists()}


def _description(output_dir: Path) -> str:
    return json.loads((output_dir / "analysis.json").read_text())["description"]


def _interrupt_the_final_flush(event: str, _properties: dict) -> None:
    if event == "analysis_completed":
        raise KeyboardInterrupt


def _changed(paths: RunPaths) -> list[str]:
    return [change.file_path for change in detect_changes_from_fingerprint(paths.repo_path, paths.output_dir).files]

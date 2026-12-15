"""Every new run names the source state it analysed; artifacts that named none still read."""

from pathlib import Path
from unittest.mock import patch

import pytest

from agents.agent_responses import AnalysisInsights
from codeboarding_workflows.analysis import run_full
from diagram_analysis.analysis_json import FileCoverageSummary
from diagram_analysis.io_utils import load_analysis_metadata, load_full_analysis, save_analysis
from diagram_analysis.run_context import RunContext, RunPaths
from infra.constants import ANALYSIS_FILENAME
from static_analyzer.analysis_cache import StaticAnalysisCache
from static_analyzer.exceptions import StaticAnalysisFatalError


def test_a_run_with_no_file_to_hash_fails_before_any_static_analysis(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "empty.py").write_text("")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with (
        patch("diagram_analysis.diagram_generator.ProjectScanner.scan", return_value=[]),
        patch("diagram_analysis.diagram_generator.get_static_analysis") as get_static_analysis,
        pytest.raises(StaticAnalysisFatalError, match="no source sha to record") as caught,
    ):
        run_full(
            RunPaths(repo_path=repo, output_dir=output_dir, project_name="repo"),
            RunContext(run_id="run", log_path="repo/run"),
        )

    assert str(repo) in str(caught.value)
    get_static_analysis.assert_not_called()
    assert not (output_dir / ANALYSIS_FILENAME).exists()
    assert not StaticAnalysisCache(output_dir, repo).pkl_path.exists()


def test_an_analysis_and_a_cache_that_recorded_no_sha_still_read(tmp_path: Path) -> None:
    save_analysis(
        AnalysisInsights(description="d", components=[], components_relations=[]),
        tmp_path,
        repo_dir=tmp_path,
        source_tree_hash="",
        repo_name="repo",
        sub_analyses={},
        file_coverage_summary=FileCoverageSummary(total_files=0, analyzed=0, not_analyzed=0),
        depth_cap=1,
        built_with=None,
        tree_spec={},
    )
    cache = StaticAnalysisCache(tmp_path, tmp_path)
    cache.pkl_path.write_bytes(b"")

    assert load_full_analysis(tmp_path) is not None
    metadata = load_analysis_metadata(tmp_path)
    assert metadata is not None and metadata["source_tree_hash"] == ""
    # A pkl without its tag is a cache miss, not an error.
    assert cache.source_sha() is None
    assert cache.load() is None

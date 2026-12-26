"""Static analysis is saved as soon as it is built, and every run that is not forced reuses what still holds.

A forced full run (``full --force``) ignores every cache. A regular full run warm-starts static analysis from
a pkl, re-analysing the languages whose static key moved. ``update_analysis`` reuses every stage whose recorded
version still holds; an incremental run over an unchanged tree starts nothing at all.
"""

import json
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agents import LLM_VERSION
from agents.agent_responses import AnalysisInsights, Component
from agents.content_hash import compute_source_tree_hash, hash_repo_source_files, tree_hash_from_file_hashes
from agents.llm_errors import LLMQuotaError
from codeboarding_cli.main import main
from agents.llm_config import get_current_agent_model_ref
from codeboarding_workflows.analysis import BaselineUnavailableError, run_full, run_incremental, update_analysis
from codeboarding_workflows.fingerprint_diff import detect_changes_from_fingerprint
from diagram_analysis.analysis_json import OUTPUT_VERSION, BuiltWith, FileCoverageSummary, RunRecord
from diagram_analysis.diagram_generator import DiagramGenerator
from diagram_analysis.io_utils import save_analysis, write_fingerprint
from diagram_analysis.run_context import RunContext, RunPaths
from diagram_analysis.run_mode import Reuse
from infra.monitoring.telemetry.schemas import Carry
from infra.repo_utils.ignore import RepoIgnoreManager
from static_analyzer import EngineConfig, StaticAnalyzer
from static_analyzer.analysis_cache import FAILED, STATIC_ANALYSIS_TAG, StaticAnalysisCache, held_languages, static_keys
from static_analyzer.analysis_result import StaticAnalysisResults
from static_analyzer.cfg import CallGraph
from static_analyzer.clustering import GROUPING_VERSION
from static_analyzer.clustering.exceptions import IncrementalCacheMissingError
from static_analyzer.clustering.names.spec import SPEC_VERSION
from static_analyzer.config import Language
from static_analyzer.engine.adapters.python_adapter import PythonAdapter
from static_analyzer.node import Node
from static_analyzer.scanner import ProjectScanner

RUN_CONTEXT = RunContext(run_id="rid", log_path="logs/run.log")
NO_COVERAGE = FileCoverageSummary(total_files=1, analyzed=1, not_analyzed=0, not_analyzed_by_reason={})


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    checkout = tmp_path.resolve() / "repo"
    checkout.mkdir()
    (checkout / "a.py").write_text("def a():\n    pass\n")
    return checkout


@pytest.fixture
def analysed(repo: Path) -> Path:
    """A finished analysis of ``repo`` by this build, with its static cache, sidecars and health report."""
    output_dir = repo / ".codeboarding"
    output_dir.mkdir()
    static_analysis = _with_hashes(built(repo), repo)
    StaticAnalysisCache(output_dir, repo).save(static_analysis, source_sha="sha")
    save_analysis(
        AnalysisInsights(
            description="root",
            components=[Component(name="A", description="", key_entities=[], component_id="1")],
            components_relations=[],
        ),
        output_dir,
        repo,
        source_tree_hash=compute_source_tree_hash(repo),
        record=RunRecord(
            2,
            BuiltWith(
                static_tag=STATIC_ANALYSIS_TAG,
                static_keys=static_keys(held_languages(static_analysis)),
                grouping_version=GROUPING_VERSION,
                llm_version=LLM_VERSION,
                model=get_current_agent_model_ref(),
                output_version=OUTPUT_VERSION,
            ),
        ),
        tree_spec={"version": SPEC_VERSION, "scopes": {"root": {"rules": []}}},
        sub_analyses={},
        repo_name="repo",
        file_coverage_summary=NO_COVERAGE,
    )
    write_fingerprint(output_dir, hash_repo_source_files(repo))
    (output_dir / "health").mkdir()
    (output_dir / "health" / "health_report.json").write_text('{"overall_score": 0.5}')
    return output_dir


def analyzer_over(repo: Path) -> StaticAnalyzer:
    """One Python engine over ``a.py`` whose server starts only when an analysis asks it something."""
    analyzer = object.__new__(StaticAnalyzer)
    analyzer.repository_path = repo
    analyzer.ignore_manager = RepoIgnoreManager(repo)
    analyzer.programming_langs = []
    analyzer._server_slots = 1
    analyzer._engine_configs = [EngineConfig(PythonAdapter(), repo, source_files=[repo / "a.py"])]
    analyzer._engine_clients = []
    analyzer.collected_diagnostics = {}
    analyzer._clients_started = True
    analyzer._cached_results = None
    return analyzer


def built(repo: Path) -> StaticAnalysisResults:
    """What a full LSP pass over ``a.py`` returns."""
    graph = CallGraph()
    graph.add_node(Node("a.a", 12, str(repo / "a.py"), 1, 2))
    results = StaticAnalysisResults()
    results.add_cfg(Language.PYTHON, graph)
    results.add_class_hierarchy(Language.PYTHON, {})
    results.add_package_dependencies(Language.PYTHON, {})
    results.add_references(Language.PYTHON, [])
    results.add_source_files(Language.PYTHON, [str(repo / "a.py")])
    return results


def run_full_failing_in_the_llm_stage(repo: Path, analyzer: StaticAnalyzer, force_full: bool = False) -> None:
    """``run_full`` with the real static-analysis stage; clustering and health are stubbed, the LLM is out of quota."""
    with ExitStack() as stack:
        stack.enter_context(patch("diagram_analysis.diagram_generator.ClusteringService"))
        stack.enter_context(patch("diagram_analysis.diagram_generator.ProjectScanner"))
        stack.enter_context(patch.object(DiagramGenerator, "_build_file_coverage", return_value={}))
        stack.enter_context(patch.object(DiagramGenerator, "_run_health_report"))
        stack.enter_context(
            patch.object(DiagramGenerator, "agent_init", side_effect=LLMQuotaError(RuntimeError("402")))
        )
        with pytest.raises(LLMQuotaError):
            run_full(
                RunPaths(repo_path=repo, output_dir=repo / ".codeboarding", project_name="repo"),
                RUN_CONTEXT,
                force_full=force_full,
                static_analyzer=analyzer,
            )


class TestTheStaticAnalysisOutlivesAFailedRun:
    def test_a_run_that_fails_in_the_llm_stage_leaves_the_pkl(self, repo: Path) -> None:
        first = analyzer_over(repo)
        with patch.object(first, "_run_full_lsp_pass", return_value=built(repo)):
            run_full_failing_in_the_llm_stage(repo, first)

        assert StaticAnalysisCache(repo / ".codeboarding", repo).load() is not None
        assert not (repo / ".codeboarding" / "analysis.json").exists()
        assert not (repo / ".codeboarding" / "fingerprint.json").exists()

    def test_the_retry_re_analyses_no_file_and_starts_no_server(self, repo: Path) -> None:
        first = analyzer_over(repo)
        with patch.object(first, "_run_full_lsp_pass", return_value=built(repo)):
            run_full_failing_in_the_llm_stage(repo, first)

        retry = analyzer_over(repo)
        with (
            patch.object(retry, "_run_full_lsp_pass") as full_pass,
            patch.object(retry, "_spawn_engine_client") as spawn,
            patch("static_analyzer.update_cfg_for_changed_files") as re_analyse,
        ):
            run_full_failing_in_the_llm_stage(repo, retry)

        full_pass.assert_not_called()
        spawn.assert_not_called()
        re_analyse.assert_not_called()

    def test_the_retry_re_analyses_only_the_file_that_moved(self, repo: Path) -> None:
        first = analyzer_over(repo)
        with patch.object(first, "_run_full_lsp_pass", return_value=built(repo)):
            run_full_failing_in_the_llm_stage(repo, first)
        (repo / "a.py").write_text("def a():\n    return 1\n")

        retry = analyzer_over(repo)
        with (
            patch.object(retry, "_spawn_engine_client"),
            patch(
                "static_analyzer.update_cfg_for_changed_files", side_effect=lambda cached, *_a, **_k: cached
            ) as re_analyse,
            patch.object(retry, "_collect_diagnostics_for"),
            patch("static_analyzer.track_lsp_result"),
        ):
            run_full_failing_in_the_llm_stage(repo, retry)

        assert re_analyse.call_args.args[1] == {repo / "a.py"}

    def test_an_incremental_run_that_fails_after_static_analysis_leaves_the_updated_pkl(
        self, repo: Path, analysed: Path
    ) -> None:
        """Why: the full run the failure asks for then starts static analysis from it."""
        (repo / "a.py").write_text("def a():\n    return 1\n")
        analyzer = analyzer_over(repo)
        with (
            patch.object(analyzer, "_spawn_engine_client"),
            patch("static_analyzer.update_cfg_for_changed_files", side_effect=lambda cached, *_a, **_k: cached),
            patch.object(analyzer, "_collect_diagnostics_for"),
            patch("static_analyzer.track_lsp_result"),
            patch("diagram_analysis.diagram_generator.ClusteringService", side_effect=RuntimeError("clustering")),
            pytest.raises(RuntimeError, match="clustering"),
        ):
            run_incremental(
                RunPaths(repo_path=repo, output_dir=analysed, project_name="repo"),
                RUN_CONTEXT,
                static_analyzer=analyzer,
            )

        loaded = StaticAnalysisCache(analysed, repo).load()
        assert loaded is not None and loaded[0].source_file_hashes == hash_repo_source_files(repo)


class TestForcedAndRegularFullRuns:
    def test_a_regular_full_run_warm_starts_from_a_pkl_this_engine_wrote(self, repo: Path) -> None:
        StaticAnalysisCache(repo / ".codeboarding", repo).save(_with_hashes(built(repo), repo), source_sha="sha")
        analyzer = analyzer_over(repo)
        with patch.object(analyzer, "_run_full_lsp_pass") as full_pass, patch.object(analyzer, "_spawn_engine_client"):
            run_full_failing_in_the_llm_stage(repo, analyzer)

        full_pass.assert_not_called()

    def test_a_forced_full_run_never_reads_the_pkl(self, repo: Path) -> None:
        StaticAnalysisCache(repo / ".codeboarding", repo).save(_with_hashes(built(repo), repo), source_sha="sha")
        analyzer = analyzer_over(repo)
        with (
            patch.object(analyzer, "_run_full_lsp_pass", return_value=built(repo)) as full_pass,
            patch.object(StaticAnalysisCache, "load") as load,
        ):
            run_full_failing_in_the_llm_stage(repo, analyzer, force_full=True)

        load.assert_not_called()
        full_pass.assert_called_once()

    def test_a_pkl_from_another_engine_is_rebuilt_from_scratch(self, repo: Path) -> None:
        output_dir = repo / ".codeboarding"
        StaticAnalysisCache(output_dir, repo).save(_with_hashes(built(repo), repo), source_sha="sha")
        tag = output_dir / "static_analysis.sha"
        tag.write_text(tag.read_text().replace(STATIC_ANALYSIS_TAG, "v1"))
        analyzer = analyzer_over(repo)
        with patch.object(analyzer, "_run_full_lsp_pass", return_value=built(repo)) as full_pass:
            run_full_failing_in_the_llm_stage(repo, analyzer)

        full_pass.assert_called_once()
        assert tag.read_text().startswith(f"{STATIC_ANALYSIS_TAG}\n")


class TestAnUnchangedTreeCostsNothing:
    def _incremental(self, repo: Path, output_dir: Path, capsys) -> dict:
        with (
            patch("codeboarding_cli.commands.incremental_analysis.bootstrap_environment"),
            patch.object(ProjectScanner, "scan", return_value=[]),
        ):
            main(["incremental", "--local", str(repo), "--output-dir", str(output_dir)])
        return json.loads(capsys.readouterr().out)

    def test_it_returns_the_analysis_as_an_incremental_run(self, repo: Path, analysed: Path, capsys) -> None:
        """Why: the Action reads ``mode`` and ``analysis_path`` from this payload."""
        assert self._incremental(repo, analysed, capsys) == {
            "analysis_path": str(analysed / "analysis.json"),
            "mode": "incremental",
            "requiresFullAnalysis": False,
            "reuse": "unchanged",
        }

    @pytest.mark.parametrize("artifact", ["analysis.json", "fingerprint.json", "health/health_report.json"])
    def test_it_rewrites_nothing(self, repo: Path, analysed: Path, capsys, artifact: str) -> None:
        before = (analysed / artifact).read_bytes()
        self._incremental(repo, analysed, capsys)
        assert (analysed / artifact).read_bytes() == before

    def test_it_builds_no_generator_and_so_starts_no_server_and_calls_no_llm(
        self, repo: Path, analysed: Path, capsys
    ) -> None:
        with patch("codeboarding_workflows.analysis.DiagramGenerator") as generator:
            self._incremental(repo, analysed, capsys)
        generator.assert_not_called()

    def test_a_changed_file_still_runs_the_update(self, repo: Path, analysed: Path, capsys) -> None:
        (repo / "a.py").write_text("def a():\n    return 1\n")
        with patch("codeboarding_workflows.analysis.DiagramGenerator") as generator:
            generator.return_value.generate_analysis_incremental.return_value = analysed / "analysis.json"
            self._incremental(repo, analysed, capsys)
        generator.return_value.generate_analysis_incremental.assert_called_once()


PYRIGHT = "node:20.18.1,pyright@1.1.400+1"


class TestAStaticKeyChangeRebuildsItsLanguage:
    """The tag records the static key (server and adapter version) of each language the pkl holds; a warm start
    rebuilds a language whose key moved.

    Why: a server's version is known only at run time (kotlin-lsp follows main's pin), so no tag bump can carry it.
    """

    def _saved_with(self, repo: Path, key: str) -> Path:
        output_dir = repo / ".codeboarding"
        with patch("static_analyzer.analysis_cache.static_keys", side_effect=lambda keys: dict.fromkeys(keys, key)):
            StaticAnalysisCache(output_dir, repo).save(_with_hashes(built(repo), repo), source_sha="sha")
        return output_dir

    def _warm_start_with(self, repo: Path, output_dir: Path, key: str) -> MagicMock:
        """The full re-analyses of a warm start over an unchanged tree, with *key* the static key now."""
        analyzer = analyzer_over(repo)
        with (
            patch("static_analyzer.analysis_cache.static_keys", side_effect=lambda keys: dict.fromkeys(keys, key)),
            patch.object(analyzer, "_spawn_engine_client"),
            patch.object(
                analyzer,
                "_run_full_analysis",
                return_value=analyzer._extract_language_dict(built(repo), Language.PYTHON),
            ) as rebuild,
            patch.object(analyzer, "_collect_diagnostics_for"),
            patch.object(analyzer, "_loc_for_adapter", return_value=0),
            patch.object(analyzer, "_validate_analysis_results"),
            patch("static_analyzer.track_lsp_result"),
        ):
            analyzer.analyze(cache_dir=output_dir, source_file_hashes=hash_repo_source_files(repo))
        return rebuild

    def test_the_tag_records_the_key_of_each_language_held(self, repo: Path) -> None:
        output_dir = self._saved_with(repo, PYRIGHT)

        assert (output_dir / "static_analysis.sha").read_text() == f"{STATIC_ANALYSIS_TAG}\npython={PYRIGHT}\nsha\n"

    def test_the_same_key_reuses_the_pkl(self, repo: Path) -> None:
        output_dir = self._saved_with(repo, PYRIGHT)

        self._warm_start_with(repo, output_dir, PYRIGHT).assert_not_called()

    def test_another_key_for_the_language_rebuilds_it(self, repo: Path) -> None:
        output_dir = self._saved_with(repo, PYRIGHT)

        self._warm_start_with(repo, output_dir, "node:20.18.1,pyright@1.1.401+1").assert_called_once()

    def test_a_tag_that_records_no_key_rebuilds(self, repo: Path) -> None:
        """Why: it cannot say what built the pkl."""
        output_dir = self._saved_with(repo, PYRIGHT)
        (output_dir / "static_analysis.sha").write_text(f"{STATIC_ANALYSIS_TAG}\nsha\n")

        self._warm_start_with(repo, output_dir, PYRIGHT).assert_called_once()


def _built_with(output_dir: Path, **moved) -> None:
    """Rewrite what the stored analysis records it was built with."""
    document = json.loads((output_dir / "analysis.json").read_text())
    document["metadata"]["built_with"].update(moved)
    (output_dir / "analysis.json").write_text(json.dumps(document))


def _python_built_with(output_dir: Path, key: str) -> None:
    """The stored analysis and its static cache were built with *key* for Python, as before an adapter bump."""
    _built_with(output_dir, static_keys={"python": key})
    tag = output_dir / "static_analysis.sha"
    lines = tag.read_text().splitlines()
    tag.write_text("\n".join(f"python={key}" if line.startswith("python=") else line for line in lines) + "\n")


class TestUpdateAnalysisReusesWhatStillHolds:
    """``update_analysis`` by what moved since the stored analysis was built: the decision table."""

    def _update(
        self, repo: Path, output_dir: Path, depth_cap: int | None = 2, moved_calls: frozenset[str] = frozenset()
    ) -> tuple[Reuse, MagicMock, MagicMock]:
        """*moved_calls*: the members the generator finds calling differently after rebuilding a language."""
        with (
            patch("codeboarding_workflows.analysis.run_full", return_value=output_dir / "full.json") as full,
            patch("codeboarding_workflows.analysis.build_generator") as build,
        ):
            build.return_value.generate_analysis_incremental.return_value = output_dir / "analysis.json"
            build.return_value.members_with_moved_calls = set(moved_calls)
            reuse, _ = update_analysis(
                RunPaths(repo_path=repo, output_dir=output_dir, project_name="repo"), RUN_CONTEXT, depth_cap=depth_cap
            )
        return reuse, full, build

    def _stored(self, output_dir: Path) -> dict:
        return json.loads((output_dir / "analysis.json").read_text())

    @pytest.mark.parametrize("pkl", [True, False], ids=["with the pkl", "without it"])
    def test_nothing_moved_returns_the_analysis_and_builds_nothing(self, repo: Path, analysed: Path, pkl: bool) -> None:
        """Why without the pkl: returning the analysis needs no static analysis, so losing it costs no LLM run."""
        if not pkl:
            (analysed / "static_analysis.pkl").unlink()

        reuse, full, build = self._update(repo, analysed)

        assert reuse == Reuse.UNCHANGED
        full.assert_not_called()
        build.assert_not_called()

    @pytest.mark.parametrize("pkl", [True, False], ids=["with the pkl", "without it"])
    def test_a_new_writer_saves_it_again_over_the_static_analysis(self, repo: Path, analysed: Path, pkl: bool) -> None:
        """Why without the pkl too: the save reruns health over the static analysis, which no file change keeps
        from being rebuilt, still with no LLM call."""
        _built_with(analysed, output_version=OUTPUT_VERSION - 1)
        if not pkl:
            (analysed / "static_analysis.pkl").unlink()

        reuse, full, build = self._update(repo, analysed)

        assert reuse == Reuse.RESAVED
        full.assert_not_called()
        build.return_value.generate_analysis_incremental.assert_called_once()

    @pytest.mark.parametrize("pkl", [True, False], ids=["with the pkl", "without it"])
    def test_a_shallower_depth_replays_the_analysis_without_the_levels_below_it(
        self, repo: Path, analysed: Path, pkl: bool
    ) -> None:
        if not pkl:
            (analysed / "static_analysis.pkl").unlink()
        root = AnalysisInsights(
            description="root",
            components=[Component(name="A", description="", key_entities=[], component_id="1")],
            components_relations=[],
        )
        child = AnalysisInsights(
            description="1",
            components=[Component(name="B", description="", key_entities=[], component_id="1.1")],
            components_relations=[],
        )
        with patch("codeboarding_workflows.analysis._load_baseline", return_value=(root, {"1": child})):
            reuse, full, build = self._update(repo, analysed, depth_cap=1)

        assert reuse == Reuse.DEPTH
        full.assert_not_called()
        assert build.call_args.kwargs["depth_cap"] == 1
        build.return_value.generate_analysis_incremental.assert_called_once_with(root, {})

    def test_a_deeper_depth_replays_the_analysis_from_the_static_cache(self, repo: Path, analysed: Path) -> None:
        reuse, full, build = self._update(repo, analysed, depth_cap=3)

        assert reuse == Reuse.DEPTH
        full.assert_not_called()
        assert build.call_args.kwargs["depth_cap"] == 3
        build.return_value.generate_analysis_incremental.assert_called_once()

    def test_a_changed_file_updates_it(self, repo: Path, analysed: Path) -> None:
        (repo / "a.py").write_text("def a():\n    return 1\n")

        reuse, _, build = self._update(repo, analysed)

        assert reuse == Reuse.INCREMENTAL
        assert [change.file_path for change in build.call_args.kwargs["changes"].files] == ["a.py"]

    @pytest.mark.parametrize("depth_cap", [2, 3], ids=["a changed file", "a deeper depth"])
    def test_an_update_without_the_static_cache_regroups_keeping_names(
        self, repo: Path, analysed: Path, depth_cap: int
    ) -> None:
        """Why: the update diffs the graph against the one the analysis was built over."""
        (repo / "a.py").write_text("def a():\n    return 1\n")
        (analysed / "static_analysis.pkl").unlink()

        reuse, full, build = self._update(repo, analysed, depth_cap=depth_cap)

        assert (reuse, full.call_args.kwargs["carry"]) == (Reuse.REGROUPED, Carry.NAMES)
        build.assert_not_called()
        with pytest.raises(BaselineUnavailableError, match="static analysis it was built over is gone"):
            self._update(repo, analysed, depth_cap=None)

    def test_without_the_fingerprint_core_still_decides(self, repo: Path, analysed: Path) -> None:
        """Why: with a depth cap nobody answers ``requiresFullAnalysis``; without one the IDE asks as before."""
        (analysed / "fingerprint.json").unlink()

        reuse, full, build = self._update(repo, analysed)

        assert (reuse, full.call_args.kwargs["carry"]) == (Reuse.REGROUPED, Carry.NAMES)
        build.assert_not_called()
        with pytest.raises(BaselineUnavailableError):
            self._update(repo, analysed, depth_cap=None)

    @pytest.mark.parametrize(
        ("moved", "carry"),
        [
            ({"model": "another/model"}, Carry.IDS),
            ({"llm_version": LLM_VERSION - 1}, Carry.IDS),
            ({"static_tag": "v1"}, Carry.NAMES),
            ({"grouping_version": GROUPING_VERSION - 1}, Carry.NAMES),
        ],
    )
    def test_a_moved_stage_regroups_it(self, repo: Path, analysed: Path, moved: dict, carry: str) -> None:
        _built_with(analysed, **moved)

        reuse, full, build = self._update(repo, analysed)

        assert reuse == Reuse.REGROUPED
        assert full.call_args.kwargs["carry"] == carry
        build.assert_not_called()

    def test_a_moved_adapter_is_found_before_anything_starts(self, repo: Path, analysed: Path) -> None:
        """Why: the key is the adapter's VERSION, so no file needs to change for the bump to be analysed."""
        _python_built_with(analysed, "0")

        reuse, full, build = self._update(repo, analysed)

        assert reuse == Reuse.RESAVED
        build.assert_called_once()
        full.assert_not_called()

    def test_a_language_the_stored_run_left_out_is_tried_again(self, repo: Path, analysed: Path) -> None:
        """Why: a server that failed once would otherwise stay missing, ``unchanged``, until a file changed."""
        _python_built_with(analysed, FAILED)

        reuse, full, build = self._update(repo, analysed)

        assert reuse == Reuse.RESAVED
        build.assert_called_once()
        full.assert_not_called()

    def test_a_moved_adapter_that_finds_other_calls_is_an_incremental_update(self, repo: Path, analysed: Path) -> None:
        _python_built_with(analysed, "0")

        reuse, full, _ = self._update(repo, analysed, moved_calls=frozenset({"a.a"}))

        assert reuse == Reuse.INCREMENTAL
        full.assert_not_called()

    def test_a_moved_adapter_with_no_static_cache_regroups_keeping_names(self, repo: Path, analysed: Path) -> None:
        """Why: without the graph the analysis was built over there are no calls to diff against."""
        _python_built_with(analysed, "0")
        (analysed / "static_analysis.pkl").unlink()

        reuse, full, build = self._update(repo, analysed)

        assert (reuse, full.call_args.kwargs["carry"]) == (Reuse.REGROUPED, Carry.NAMES)
        build.assert_not_called()

    def test_a_moved_adapter_whose_cache_a_failed_run_rebuilt_regroups_keeping_names(
        self, repo: Path, analysed: Path
    ) -> None:
        """Why: that cache holds the new server's calls already, so a diff against it would find none moved."""
        _built_with(analysed, static_keys={"python": "0"})

        reuse, full, build = self._update(repo, analysed)

        assert (reuse, full.call_args.kwargs["carry"]) == (Reuse.REGROUPED, Carry.NAMES)
        build.assert_not_called()

    def test_an_update_the_generator_ends_regroups_keeping_names(self, repo: Path, analysed: Path) -> None:
        """Why: the generator ends an incremental run it cannot diff (no tree spec); the tree it began is put back."""
        (repo / "a.py").write_text("def a():\n    return 1\n")
        before = (analysed / "analysis.json").read_bytes()
        moved = IncrementalCacheMissingError(analysed, "no tree specification")

        def fail(*_args):
            (analysed / "analysis.json").write_text("partial")
            raise moved

        with (
            patch("codeboarding_workflows.analysis.run_full", return_value=analysed / "full.json") as full,
            patch("codeboarding_workflows.analysis.build_generator") as build,
        ):
            build.return_value.generate_analysis_incremental.side_effect = fail
            paths = RunPaths(repo_path=repo, output_dir=analysed, project_name="repo")
            reuse, _ = update_analysis(paths, RUN_CONTEXT, depth_cap=2)
            with pytest.raises(IncrementalCacheMissingError):
                update_analysis(paths, RUN_CONTEXT)

        assert (reuse, full.call_args.kwargs["carry"]) == (Reuse.REGROUPED, Carry.NAMES)
        assert (analysed / "analysis.json").read_bytes() == before

    def test_an_analysis_recording_nothing_regroups_it_keeping_ids(self, repo: Path, analysed: Path) -> None:
        document = self._stored(analysed)
        document["metadata"]["built_with"] = None
        (analysed / "analysis.json").write_text(json.dumps(document))

        reuse, full, _ = self._update(repo, analysed)

        assert (reuse, full.call_args.kwargs["carry"]) == (Reuse.REGROUPED, Carry.IDS)

    def test_no_analysis_is_a_full_run(self, repo: Path) -> None:
        reuse, full, _ = self._update(repo, repo / ".codeboarding")

        assert reuse == Reuse.FULL
        full.assert_called_once()

    def test_without_a_depth_cap_a_run_that_needs_the_llm_asks_first(self, repo: Path, analysed: Path) -> None:
        """Why: the IDE asks before an LLM run; ``incremental`` never silently becomes full."""
        _built_with(analysed, model="another/model")
        with pytest.raises(BaselineUnavailableError):
            self._update(repo, analysed, depth_cap=None)
        with pytest.raises(BaselineUnavailableError):
            self._update(repo, repo / "elsewhere", depth_cap=None)

    def test_without_a_depth_cap_the_stored_depth_stands(self, repo: Path, analysed: Path) -> None:
        (repo / "a.py").write_text("def a():\n    return 1\n")

        reuse, _, build = self._update(repo, analysed, depth_cap=None)

        assert (reuse, build.call_args.kwargs["depth_cap"]) == (Reuse.INCREMENTAL, 2)


class TestARunWithNoChangedFileReadsTheStaticCacheAsItIs:
    """Why: an analyzer prepares every project (installs, restores, a retry of a server that failed) first."""

    def _static_analysis(
        self, repo: Path, output_dir: Path, regroup: bool = False
    ) -> tuple[StaticAnalysisResults, MagicMock]:
        generator = DiagramGenerator(
            repo_location=repo,
            temp_folder=repo.parent,
            repo_name="repo",
            output_dir=output_dir,
            depth_cap=2,
            run_id="rid",
            log_path="logs/run.log",
            changes=None if regroup else detect_changes_from_fingerprint(repo, output_dir),
        )
        with patch("diagram_analysis.diagram_generator.get_static_analysis") as analyse:
            return generator._get_static_with_new_analyzer(), analyse

    def test_it_builds_no_analyzer(self, repo: Path, analysed: Path) -> None:
        results, analyse = self._static_analysis(repo, analysed)

        analyse.assert_not_called()
        assert set(results.get_cfg(Language.PYTHON).nodes) == {"a.a"}

    def test_a_regroup_or_full_run_over_the_same_tree_builds_no_analyzer(self, repo: Path, analysed: Path) -> None:
        """Why: a new model or grouping, or a lost analysis.json, changes nothing the static analysis made."""
        _results, analyse = self._static_analysis(repo, analysed, regroup=True)

        analyse.assert_not_called()

    def test_the_run_after_one_that_saved_the_cache_and_stopped_builds_no_analyzer(
        self, repo: Path, analysed: Path
    ) -> None:
        """Why: a cancelled update saved the cache at today's tree; its edit is still new to ``analysis.json``."""
        (repo / "a.py").write_text("def a():\n    return 1\n")
        hashes = hash_repo_source_files(repo)
        results = StaticAnalysisResults()
        results.add_cfg(Language.PYTHON, CallGraph(language="python"))
        results.source_file_hashes = hashes
        StaticAnalysisCache(analysed, repo).save(results, source_sha=tree_hash_from_file_hashes(hashes))

        _results, analyse = self._static_analysis(repo, analysed)

        analyse.assert_not_called()

    def test_a_language_its_run_left_out_still_runs_it(self, repo: Path, analysed: Path) -> None:
        """Why: read as it is, a cache missing a language whose server failed would never try it again."""
        _python_built_with(analysed, FAILED)
        for regroup in (False, True):
            _results, analyse = self._static_analysis(repo, analysed, regroup)
            analyse.assert_called_once()

    def test_a_moved_adapter_or_a_changed_file_still_runs_it(self, repo: Path, analysed: Path) -> None:
        with patch("static_analyzer.analysis_cache.static_keys", return_value={"python": "moved"}):
            _results, analyse = self._static_analysis(repo, analysed)
        analyse.assert_called_once()

        (repo / "a.py").write_text("def a():\n    return 1\n")
        for regroup in (False, True):
            _results, analyse = self._static_analysis(repo, analysed, regroup)
            analyse.assert_called_once()


def _with_hashes(results: StaticAnalysisResults, repo: Path) -> StaticAnalysisResults:
    results.source_file_hashes = hash_repo_source_files(repo)
    return results

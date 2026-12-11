import json
import shutil
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pytest

from agents.agent_responses import AnalysisInsights, Component
from diagram_analysis.diagram_generator import DiagramGenerator
from diagram_analysis.exceptions import ScopeSemanticsError
from diagram_analysis.io_utils import save_analysis, write_fingerprint
from diagram_analysis.analysis_json import FileCoverageSummary
from diagram_analysis.run_mode import Reuse
from codeboarding_cli.main import main
from static_analyzer.clustering.names.spec import SPEC_VERSION
from static_analyzer.scanner import ProjectScanner
from tests.codeboarding_workflows.test_analysis import assert_holds_the_saved_tree, saving_generator

NO_COVERAGE = FileCoverageSummary(total_files=0, analyzed=0, not_analyzed=0)

LEGACY_ANALYSIS = Path(__file__).parents[1] / "fixtures" / "legacy_analysis.json"


@pytest.fixture
def stub_update_analysis(tmp_path: Path):
    """Patch the chain so ``run_from_args`` reaches ``update_analysis`` without running it.

    Detection is fully git-free and internal: the CLI passes only paths, run context and the depth cap
    asked for — no changed-file set, no git refs, no source hash.
    """
    with ExitStack() as stack:
        stack.enter_context(patch("codeboarding_cli.commands.incremental_analysis.bootstrap_environment"))
        rc = stack.enter_context(patch("codeboarding_cli.commands.incremental_analysis.RunContext"))
        rc.resolve.return_value.run_id = "rid"
        rc.resolve.return_value.log_path = "logs/run.log"
        update = stack.enter_context(
            patch(
                "codeboarding_cli.commands.incremental_analysis.update_analysis",
                return_value=(Reuse.INCREMENTAL, tmp_path / "analysis.json"),
            )
        )
        yield update


def test_incremental_calls_update_analysis_with_paths_only(tmp_path: Path, stub_update_analysis) -> None:
    main(["incremental", "--local", str(tmp_path)])

    stub_update_analysis.assert_called_once()
    run_paths = stub_update_analysis.call_args.args[0]
    assert run_paths.repo_path == tmp_path
    assert run_paths.output_dir == tmp_path / ".codeboarding"
    assert stub_update_analysis.call_args.kwargs["depth_cap"] is None


@pytest.mark.parametrize(
    ("reuse", "mode"),
    [(Reuse.UNCHANGED, "incremental"), (Reuse.DEPTH, "incremental"), (Reuse.REGROUPED, "full"), (Reuse.FULL, "full")],
)
def test_incremental_with_a_depth_cap_reports_what_it_reused(
    tmp_path: Path, stub_update_analysis, capsys, reuse: Reuse, mode: str
) -> None:
    """Why: the Action reads ``mode``, ``reuse`` and ``analysis_path`` from this payload."""
    stub_update_analysis.return_value = (reuse, tmp_path / "analysis.json")

    main(["incremental", "--local", str(tmp_path), "--depth-cap", "3"])

    assert stub_update_analysis.call_args.kwargs["depth_cap"] == 3
    assert json.loads(capsys.readouterr().out) == {
        "analysis_path": str(tmp_path / "analysis.json"),
        "mode": mode,
        "requiresFullAnalysis": False,
        "reuse": reuse.value,
    }


def test_incremental_llm_failure_crashes_instead_of_asking_for_a_full_run(
    tmp_path: Path, stub_update_analysis, capsys
) -> None:
    stub_update_analysis.side_effect = ScopeSemanticsError("root", telemetry_properties={})

    with pytest.raises(ScopeSemanticsError):
        main(["incremental", "--local", str(tmp_path)])

    assert "requiresFullAnalysis" not in capsys.readouterr().out


def test_a_baseline_in_an_older_format_asks_for_a_full_run(tmp_path: Path, capsys) -> None:
    """Why: the Action answers ``requiresFullAnalysis`` with a full run; anything else fails its job."""
    output_dir = tmp_path / ".codeboarding"
    output_dir.mkdir()
    shutil.copy(LEGACY_ANALYSIS, output_dir / "analysis.json")

    with patch("codeboarding_cli.commands.incremental_analysis.bootstrap_environment"):
        main(["incremental", "--local", str(tmp_path)])

    payload = json.loads(capsys.readouterr().out)
    assert payload["requiresFullAnalysis"] is True
    assert "predates format versioning" in payload["error"]


def test_the_full_run_asked_for_over_an_unreadable_analysis_rewrites_it(tmp_path: Path, capsys) -> None:
    """Why: a full run that needed the old file would leave the repository with no way out."""
    output_dir = tmp_path / ".codeboarding"
    output_dir.mkdir()
    (output_dir / "analysis.json").write_text("{not json")

    with (
        patch("codeboarding_cli.commands.incremental_analysis.bootstrap_environment"),
        patch("codeboarding_cli.commands.full_analysis.bootstrap_environment"),
        patch("codeboarding_workflows.analysis.DiagramGenerator", side_effect=saving_generator),
    ):
        main(["incremental", "--local", str(tmp_path)])
        assert json.loads(capsys.readouterr().out)["requiresFullAnalysis"] is True
        main(["full", "--local", str(tmp_path)])

    assert_holds_the_saved_tree(output_dir)


@pytest.fixture
def baseline_from_an_older_engine(tmp_path: Path):
    """A checkout and a seeded state directory whose analysis and pkl an older engine wrote.

    Only the LLM work and the tokei scan are stubbed, so ``run_from_args`` meets the real decision.
    """

    def seed(state: str) -> tuple[Path, Path]:
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        (checkout / "a.py").write_text("def a():\n    pass\n")
        output_dir = tmp_path / "_temp" / state
        output_dir.mkdir(parents=True)
        save_analysis(
            AnalysisInsights(
                description="root",
                components=[Component(name="A", description="", key_entities=[], component_id="1")],
                components_relations=[],
            ),
            output_dir,
            checkout,
            source_tree_hash="abc",
            depth_cap=4,
            built_with=None,
            tree_spec={
                "version": SPEC_VERSION,
                "scopes": {"root": {"rules": []}},
            },
            sub_analyses={},
            repo_name="repo",
            file_coverage_summary=NO_COVERAGE,
        )
        # An analysis that records no stage versions and a pkl in an older layout: an older engine built both.
        (output_dir / "fingerprint.json").write_text(json.dumps({"files": {"a.py": "0"}}))
        (output_dir / "static_analysis.pkl").write_bytes(b"not-a-real-pickle")
        (output_dir / "static_analysis.sha").write_text("v1\ndeadbeef\n")
        return checkout, output_dir

    with ExitStack() as stack:
        stack.enter_context(patch("codeboarding_cli.commands.incremental_analysis.bootstrap_environment"))
        rc = stack.enter_context(patch("codeboarding_cli.commands.incremental_analysis.RunContext"))
        rc.resolve.return_value.run_id = "rid"
        rc.resolve.return_value.log_path = "logs/run.log"
        stack.enter_context(patch.object(ProjectScanner, "scan", return_value=[]))
        generate = stack.enter_context(patch.object(DiagramGenerator, "generate_analysis", autospec=True))
        yield seed, generate


@pytest.mark.parametrize("state", ["codeboarding-sync/analysis", "codeboarding-review/base-state"])
def test_with_a_depth_cap_a_baseline_from_another_engine_is_regrouped(
    baseline_from_an_older_engine, state: str, capsys
) -> None:
    """Why: every engine release reaches CI unasked, and these are the two places the Action seeds a baseline."""
    seed, generate = baseline_from_an_older_engine
    checkout, output_dir = seed(state)
    generate.return_value = output_dir / "analysis.json"

    main(["incremental", "--local", str(checkout), "--output-dir", str(output_dir), "--depth-cap", "4"])

    assert json.loads(capsys.readouterr().out) == {
        "analysis_path": str(output_dir / "analysis.json"),
        "mode": "full",
        "requiresFullAnalysis": False,
        "reuse": "regrouped",
    }
    generator = generate.call_args.args[0]
    generate.assert_called_once()
    # The analyzer rebuilds the old engine's cache by its tag; forcing would also discard a cache it accepts.
    assert not generator.force_full_analysis
    # It records no stage versions, so not even the model is known: ids are kept, every component described again.
    assert (generator.depth_cap, generator.carry) == (4, "ids")


def test_without_a_depth_cap_a_baseline_from_another_engine_asks_for_a_full_run(
    baseline_from_an_older_engine, capsys
) -> None:
    """Why: the IDE asks before a run that spends the user's own credits; incremental never silently becomes full."""
    seed, generate = baseline_from_an_older_engine
    checkout, output_dir = seed("codeboarding-sync/analysis")

    main(["incremental", "--local", str(checkout), "--output-dir", str(output_dir)])

    assert json.loads(capsys.readouterr().out)["requiresFullAnalysis"] is True
    generate.assert_not_called()


def test_a_failed_full_run_does_not_ask_for_another(baseline_from_an_older_engine, capsys) -> None:
    """Why: ``requiresFullAnalysis`` would have the Action pay for the same full run a second time."""
    seed, generate = baseline_from_an_older_engine
    checkout, output_dir = seed("codeboarding-sync/analysis")
    generate.side_effect = RuntimeError("the full run failed")

    with pytest.raises(RuntimeError, match="the full run failed"):
        main(["incremental", "--local", str(checkout), "--output-dir", str(output_dir), "--depth-cap", "4"])

    assert "requiresFullAnalysis" not in capsys.readouterr().out

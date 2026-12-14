from pathlib import Path
from unittest.mock import MagicMock

import pytest

import infra.monitoring.telemetry.events as events
from infra.constants import CODEBOARDING_DIR_NAME, CODEBOARDINGIGNORE_FILENAME

from agents.agent_responses import AnalysisInsights, Component
from agents.content_hash import hash_method_body
from agents.file_index_models import FileMethodGroup, MethodEntry
from diagram_analysis.file_index import build_files_index, refresh_method_spans_from_cfg
from static_analyzer.analysis_result import StaticAnalysisResults
from static_analyzer.config import NodeType
from static_analyzer.cfg import CallGraph
from static_analyzer.node import Node


def _analysis_with_method(file_path: str, qname: str, start: int, end: int) -> AnalysisInsights:
    return AnalysisInsights(
        description="",
        components=[
            Component(
                name="C",
                description="d",
                key_entities=[],
                component_id="c1",
                file_methods=[
                    FileMethodGroup(
                        file_path=file_path,
                        methods=[
                            MethodEntry(qualified_name=qname, start_line=start, end_line=end, node_type="FUNCTION")
                        ],
                    )
                ],
            )
        ],
        components_relations=[],
    )


def _static_analysis_with_nodes(*nodes: Node) -> StaticAnalysisResults:
    cfg = CallGraph(nodes={node.fully_qualified_name: node for node in nodes})
    static_analysis = MagicMock(spec=StaticAnalysisResults)
    static_analysis.get_languages.return_value = ["python"]
    static_analysis.get_cfg.return_value = cfg
    return static_analysis


def test_build_files_index_hashes_carried_span(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text("def foo():\n    return 1\n", encoding="utf-8")
    analysis = _analysis_with_method("m.py", "foo", start=1, end=2)

    files = build_files_index(analysis, tmp_path)

    method = files["m.py"].methods[0]
    assert method.content_hash == hash_method_body(["def foo():", "    return 1"], 1, 2)
    assert method.content_hash != ""


def test_refresh_spans_then_index_reflects_live_cfg_span(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text("# added line\ndef foo():\n    return 1\n", encoding="utf-8")
    analysis = _analysis_with_method("m.py", "foo", start=1, end=2)
    static_analysis = _static_analysis_with_nodes(Node("foo", NodeType.FUNCTION, "m.py", 2, 3))

    refresh_method_spans_from_cfg(analysis, static_analysis, tmp_path)
    files = build_files_index(analysis, tmp_path)

    method = files["m.py"].methods[0]
    assert method.content_hash == hash_method_body(["# added line", "def foo():", "    return 1"], 2, 3)
    assert method.content_hash != ""


def test_refresh_spans_empty_hash_when_method_absent_from_live_cfg(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text("def something_else():\n    return 42\n", encoding="utf-8")
    analysis = _analysis_with_method("m.py", "foo", start=1, end=2)

    refresh_method_spans_from_cfg(analysis, _static_analysis_with_nodes(), tmp_path)
    files = build_files_index(analysis, tmp_path)

    assert files["m.py"].methods[0].content_hash == ""


def test_build_files_index_skips_ignored_files(tmp_path: Path) -> None:
    # The index is built before _strip_ignored runs, so an ignored file (a test module)
    # must be excluded here or it lingers in the saved files.
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_thing.py").write_text("def test_x():\n    return 1\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    analysis = AnalysisInsights(
        description="",
        components=[
            Component(
                name="C",
                description="d",
                key_entities=[],
                component_id="c1",
                file_methods=[
                    FileMethodGroup(
                        file_path="tests/test_thing.py",
                        methods=[
                            MethodEntry(
                                qualified_name="tests.test_thing.test_x", start_line=1, end_line=2, node_type="FUNCTION"
                            )
                        ],
                    ),
                    FileMethodGroup(
                        file_path="app.py",
                        methods=[MethodEntry(qualified_name="app.run", start_line=1, end_line=2, node_type="FUNCTION")],
                    ),
                ],
            )
        ],
        components_relations=[],
    )

    files = build_files_index(analysis, tmp_path)

    assert "tests/test_thing.py" not in files
    assert "app.py" in files


@pytest.mark.parametrize("overrun", [0, 1])
def test_build_files_index_reports_members_without_a_hash_per_language(tmp_path: Path, monkeypatch, overrun) -> None:
    sent: list[tuple[str, dict]] = []
    monkeypatch.setattr(events.telemetry, "capture", lambda event, props=None: sent.append((event, props or {})))
    (tmp_path / "IOrderQueries.cs").write_text("".join(f"// line {i}\n" for i in range(1, 11)), encoding="utf-8")
    (tmp_path / "helpers.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    (tmp_path / CODEBOARDING_DIR_NAME).mkdir()
    (tmp_path / CODEBOARDING_DIR_NAME / CODEBOARDINGIGNORE_FILENAME).write_text("ignored.py\n", encoding="utf-8")
    interface = _analysis_with_method("IOrderQueries.cs", "IOrderQueries", start=3, end=10 + overrun)
    # The same member listed by two components is one member.
    twice = _analysis_with_method("IOrderQueries.cs", "IOrderQueries", start=3, end=10 + overrun).components[0]
    helper = _analysis_with_method("helpers.py", "helper", start=1, end=2).components[0]
    # An ignored file is never hashed, so its out-of-range span is no failed attempt.
    ignored = _analysis_with_method("ignored.py", "gone", start=5, end=9).components[0]
    interface.components += [twice, helper, ignored]

    files = build_files_index(interface, tmp_path)

    assert (files["IOrderQueries.cs"].methods[0].content_hash == "") == bool(overrun)
    results = {props["language"]: props for event, props in sent if event == "member_hash_result"}
    assert {language: props["unhashed_member_count"] for language, props in results.items()} == {
        "csharp": overrun,
        "python": 0,
    }
    assert results["csharp"]["quality_status"] == ("warning" if overrun else "ok")
    assert results["python"]["quality_status"] == "ok"

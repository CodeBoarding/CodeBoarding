"""End to end: a full rerun carries ids and shows the model the old text, and writes none of it itself."""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

import infra.monitoring.telemetry.events as events
from infra.monitoring.telemetry.schemas import Carry
from agents.agent_responses import SourceCodeReference
from codeboarding_workflows.analysis import run_full
from agents.llm_renderers import render_scope_context
from agents.scope_analysis_agent import ScopeAnalysisResult, ScopeComponentSemantics, ScopeRelationSemantics
from agents.scope_ids import ROOT_SCOPE_ID
from diagram_analysis.diagram_generator import DiagramGenerator
from diagram_analysis.io_utils import load_full_analysis
from diagram_analysis.run_context import RunContext, RunPaths
from static_analyzer.analysis_result import StaticAnalysisResults
from static_analyzer.cfg import CallGraph
from static_analyzer.config import Language, NodeType
from static_analyzer.node import Node
from static_analyzer.scanner import ProjectScanner

V1 = {
    "billing": ["invoice", "tax", "ledger", "refund", "credit", "payout"],
    "shipping": ["parcel", "carrier", "label", "route", "depot"],
    "accounts": ["login", "session", "profile", "roles"],
}
# accounts outgrows billing (main would number it 1) while 4 of its 7 files stay; reports is new.
V2 = {**V1, "accounts": V1["accounts"] + ["audit", "token", "password"], "reports": ["daily", "monthly"]}
EDGES = [("billing.invoice.run", "shipping.parcel.run"), ("accounts.login.run", "billing.ledger.run")]
EDGES += [("reports.daily.run", "billing.tax.run")]
OLD_NAMES = {"billing": "Invoice Billing", "shipping": "Parcel Shipping", "accounts": "Account Access"}
OLD_LABELS = {("accounts", "billing"): "authorizes", ("billing", "shipping"): "hands orders to"}
CARRIED = {"billing": "1", "shipping": "2", "accounts": "3", "reports": "4"}


def _static(repo: Path, layout: dict[str, list[str]]) -> StaticAnalysisResults:
    graph = CallGraph(language="python")
    for package, modules in layout.items():
        for module in modules:
            path = repo / package / f"{module}.py"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("def run():\n    pass\n\ndef check():\n    pass\n")
            qualified = f"{package}.{module.replace('/', '.')}"
            graph.add_node(Node(f"{qualified}.run", NodeType.FUNCTION, str(path), 1, 2))
            graph.add_node(Node(f"{qualified}.check", NodeType.FUNCTION, str(path), 4, 5))
        for source, target in zip(modules, modules[1:]):
            graph.add_edge(f"{package}.{source.replace('/', '.')}.run", f"{package}.{target.replace('/', '.')}.check")
    for source, target in EDGES:
        if source in graph.nodes and target in graph.nodes:
            graph.add_edge(source, target)
    static = StaticAnalysisResults()
    static.add_cfg(Language.PYTHON, graph)
    static.add_references(Language.PYTHON, list(graph.nodes.values()))
    static.add_source_files(Language.PYTHON, sorted(str(path) for path in repo.rglob("*.py")))
    return static


class RecordingScopeAgent:
    """The model: records the rendered context and answers with fixed names per package, omitting the rest."""

    def __init__(self, repo: Path, names: dict[str, str], labels: dict | None = None, description: str = ""):
        self.repo, self.names, self.labels, self.description = repo, names, labels or {}, description
        self.contexts: dict[str, dict] = {}
        self.raw: list[str] = []

    def analyze(self, scope, analysis, *args, **kwargs):
        text = render_scope_context(scope, analysis, self.repo, *args, **kwargs)
        self.raw.append(text)
        self.contexts[scope.scope_id] = json.loads(text)
        members = {g.group_id: min(g.symbol_members_by_language["python"]) for g in scope.groups}
        package = {group_id: member.split(".")[0] for group_id, member in members.items()}
        named = [group_id for group_id in members if package[group_id] in self.names]
        return ScopeAnalysisResult(
            description=self.description,
            components=[
                ScopeComponentSemantics(
                    group_id=group_id,
                    name=self.names[package[group_id]],
                    description=f"{self.names[package[group_id]]}, as it was.",
                    key_entities=[SourceCodeReference(qualified_name=members[group_id])],
                )
                for group_id in named
            ],
            relations=[
                ScopeRelationSemantics(source_group_id=c.source_group_id, target_group_id=c.target_group_id, relation=l)
                for c in scope.connections
                if (l := self.labels.get((package[c.source_group_id], package[c.target_group_id])))
            ],
        )


def _generator(repo: Path, out: Path, depth: int = 1) -> DiagramGenerator:
    return DiagramGenerator(
        repo_location=repo, temp_folder=out, repo_name="repo", output_dir=out, depth_cap=depth, run_id="r", log_path="l"
    )


def _run(repo, out, layout, agent, carry=Carry.NAMES, depth=1, force=False):
    """One full run; returns components by package and their relations as package pairs -> label."""
    generator = _generator(repo, out, depth)
    generator._get_static_with_new_analyzer = Mock(return_value=_static(repo, layout))
    generator.scope_analysis_agent = agent
    generator.force_full_analysis = force
    generator.carry = carry
    generator.generate_analysis()
    loaded = load_full_analysis(out)
    assert loaded is not None
    root, _ = loaded
    by_package = {c.file_methods[0].file_path.split("/")[0]: c for c in root.components}
    package_of = {c.component_id: package for package, c in by_package.items()}
    relations = [r for r in root.components_relations if {r.src_id, r.dst_id} <= package_of.keys()]
    return by_package, {(package_of[r.src_id], package_of[r.dst_id]): r.relation for r in relations}


@pytest.fixture(autouse=True)
def no_tokei(monkeypatch):
    """The line count is not under test, and CI has no tokei."""
    monkeypatch.setattr(ProjectScanner, "scan", lambda self: [])


@pytest.fixture
def captured(monkeypatch):
    sent = []
    monkeypatch.setattr(events.telemetry, "capture", lambda event, props=None: sent.append((event, props or {})))
    monkeypatch.setattr(events.telemetry, "capture_exception", lambda exc, *, properties=None: None)
    monkeypatch.setattr(events.telemetry, "flush", lambda: None)
    return lambda command: [p for e, p in sent if e == "analysis_completed" and p["command"] == command][-1]


@pytest.fixture
def previous(tmp_path):
    """A saved V1 analysis; shipping's name carries the save's ` (2)` suffix and accounts' is an identifier."""
    repo, out = tmp_path / "repo", tmp_path / "out"
    out.mkdir(parents=True)
    _run(repo, out, V1, RecordingScopeAgent(repo, OLD_NAMES, OLD_LABELS, "Old root story."), carry=None)
    document = json.loads((out / "analysis.json").read_text())
    for component in document["components"]:
        component["name"] = {"2": "Parcel Shipping (2)", "3": "accounts_pkg"}.get(
            component["component_id"], component["name"]
        )
    (out / "analysis.json").write_text(json.dumps(document))
    return repo, out


def _rerun(tmp_path, previous, carry, names=OLD_NAMES | {"reports": "Report Builder"}, out="rerun"):
    repo, previous_out = previous
    (tmp_path / out).mkdir()
    for path in previous_out.iterdir():
        if path.is_file():
            (tmp_path / out / path.name).write_bytes(path.read_bytes())
    agent = RecordingScopeAgent(repo, names)
    return agent, *_run(repo, tmp_path / out, V2, agent, carry)


def test_names_rerun_shows_carried_groups_their_cleaned_old_text_and_writes_none_of_it(tmp_path, previous, captured):
    # The model reuses the two names it is shown, and omits accounts and every relation.
    answer = {"billing": "Invoice Billing", "shipping": "Parcel Shipping", "reports": "Report Builder"}
    agent, components, relations = _rerun(tmp_path, previous, Carry.NAMES, answer)
    telemetry = captured("generate_analysis")
    _, main_components, main_relations = _rerun(tmp_path, previous, None, answer, out="main")

    assert {package: c.component_id for package, c in components.items()} == CARRIED
    context = agent.contexts[ROOT_SCOPE_ID]
    groups = {group["group_id"]: group for group in context["groups"]}
    assert context["mode"] == "full" and context["existing_description"] == "Old root story."
    assert groups["1"]["existing"] == {
        "name": "Invoice Billing",
        "description": "Invoice Billing, as it was.",
        "key_entities": ["billing.credit.check"],
    }
    assert groups["2"]["existing"]["name"] == "Parcel Shipping"
    assert groups["3"]["existing"]["name"] is None and groups["3"]["existing"]["description"]  # identifier name
    assert groups["4"].get("existing") is None  # new group
    assert all(not group["name_locked"] and group["status"] == "changed" for group in context["groups"])
    assert all("changed" not in entry for group in context["groups"] for entry in group["files"])
    shown = [((r["source_group_id"], r["target_group_id"]), r["relation"]) for r in context["existing_relations"]]
    assert len(shown) == len(dict(shown))
    assert dict(shown)[("3", "1")] == "authorizes" and dict(shown)[("1", "2")] == "hands orders to"
    assert dict(shown)[("4", "1")] not in OLD_LABELS.values()
    # Nothing old is written: what the model omitted keeps its drafted value, as on main.
    assert components["accounts"].name == main_components["accounts"].name != "accounts_pkg"
    assert relations[("billing", "shipping")] == main_relations[("billing", "shipping")] != "hands orders to"
    assert (telemetry["carry"], telemetry["components_carried"], telemetry["names_reused"]) == ("names", 3, 2)


def test_ids_rerun_keeps_ids_but_shows_nothing_old(tmp_path, previous, captured):
    agent, components, _ = _rerun(tmp_path, previous, Carry.IDS)
    telemetry = captured("generate_analysis")

    assert {package: c.component_id for package, c in components.items()} == CARRIED
    context = agent.contexts[ROOT_SCOPE_ID]
    assert context.get("existing_description") is None
    assert all(group.get("existing") is None for group in context["groups"])
    assert not {r["relation"] for r in context["existing_relations"]} & set(OLD_LABELS.values())
    assert (telemetry["carry"], telemetry["components_carried"], telemetry["names_reused"]) == ("ids", 3, 0)


@pytest.mark.parametrize("carry, damaged", [(None, False), (Carry.NAMES, True)])
def test_carry_none_or_an_unreadable_previous_analysis_runs_exactly_like_main(
    tmp_path, previous, captured, carry, damaged
):
    if damaged:
        (previous[1] / "analysis.json").write_text("{not json")
    agent, components, _ = _rerun(tmp_path, previous, carry)
    telemetry = captured("generate_analysis")
    (tmp_path / "fresh").mkdir()
    main_agent = RecordingScopeAgent(previous[0], OLD_NAMES | {"reports": "Report Builder"})
    _run(previous[0], tmp_path / "fresh", V2, main_agent)

    assert components["accounts"].component_id == "1"  # size order, as on main
    assert agent.raw == main_agent.raw
    assert "carry" not in telemetry


def test_an_unchanged_names_rerun_still_sends_every_scope_to_the_model(tmp_path):
    """Why: the model decides what still holds, so no scope is skipped and no name is locked."""
    layout = {p: [f"{side}/m{i}" for side in ("core", "api") for i in range(5)] for p in ("billing", "shipping")}
    layout = {"billing": layout["billing"] + ["invoice"], "shipping": layout["shipping"] + ["parcel"]}
    repo, out = tmp_path / "repo", tmp_path / "out"
    out.mkdir(parents=True)
    names = {"billing": "Invoice Billing", "shipping": "Parcel Shipping"}
    first, second = RecordingScopeAgent(repo, names, OLD_LABELS), RecordingScopeAgent(repo, names)
    _run(repo, out, layout, first, carry=None, depth=2)
    _run(repo, out, layout, second, carry=Carry.NAMES, depth=2)

    assert len(first.contexts) > 1 and set(second.contexts) == set(first.contexts)
    assert all(not g["name_locked"] for context in second.contexts.values() for g in context["groups"])
    # The save keeps root relations only between the deepest components; the root pair still gets its old label.
    root_relations = second.contexts[ROOT_SCOPE_ID]["existing_relations"]
    assert [r["relation"] for r in root_relations if (r["source_group_id"], r["target_group_id"]) == ("1", "2")] == [
        "hands orders to"
    ]


def test_an_incremental_run_reports_no_carry_telemetry(previous, captured):
    repo, out = previous
    generator = _generator(repo, out)
    static = _static(repo, V1)
    static.incremental_base_results = _static(repo, V1)
    generator._get_static_with_new_analyzer = Mock(return_value=static)
    generator.scope_analysis_agent = RecordingScopeAgent(repo, OLD_NAMES)

    generator.generate_analysis_incremental(*load_full_analysis(out))

    assert not {"carry", "components_carried", "names_reused"} & set(captured("generate_analysis_incremental"))


def test_a_tree_specification_that_does_not_parse_still_carries_ids(tmp_path, previous):
    document = json.loads((previous[1] / "analysis.json").read_text())
    document["metadata"]["tree_spec"] = {"scopes": 5}
    (previous[1] / "analysis.json").write_text(json.dumps(document))

    _, components, _ = _rerun(tmp_path, previous, Carry.NAMES)

    assert {package: c.component_id for package, c in components.items()} == CARRIED


def test_a_rerun_that_drops_the_static_cache_still_carries_ids(tmp_path, previous):
    """Why: the engine-change recovery drops the static cache, and it is the rerun that most needs the old ids."""
    repo, previous_out = previous
    (tmp_path / "rerun").mkdir()
    for path in previous_out.iterdir():
        if path.is_file():
            (tmp_path / "rerun" / path.name).write_bytes(path.read_bytes())
    components, _ = _run(repo, tmp_path / "rerun", V2, RecordingScopeAgent(repo, OLD_NAMES), Carry.NAMES, force=True)

    assert {package: c.component_id for package, c in components.items()} == CARRIED


def test_run_full_hands_the_carry_mode_to_the_generator(tmp_path):
    with patch.object(DiagramGenerator, "generate_analysis", autospec=True) as generate:
        run_full(
            RunPaths(repo_path=tmp_path, output_dir=tmp_path, project_name="p"), RunContext("r", "l"), carry=Carry.IDS
        )

    [generator] = generate.call_args.args
    assert (generator.carry, generator.force_full_analysis) == (Carry.IDS, False)

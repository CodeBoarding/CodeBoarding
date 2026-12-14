"""Option C renderer contract: old text from a previous analysis changes nothing unless a full run shows it."""

from pathlib import Path

from agents.agent_responses import AnalysisInsights, Component, Relation, SourceCodeReference
from agents.llm_renderers import render_scope_context
from agents.llm_renderers.scope import Previous
from agents.scope_analysis_agent import ScopeAnalysisAgent
from static_analyzer.cfg import CallGraph
from static_analyzer.clustering import ClusterGroup, ClusterScopeResult
from static_analyzer.config import NodeType
from static_analyzer.node import Node
from tests.agents.test_scope_analysis_agent import RequestRecorder, ToolCallingFakeModel, _final, _inputs

MEMBERS = ("client.submit", "server.receive", "store.save")
OLD = Previous(
    components={
        "1": Component(
            name="Request Client",
            description="Sends requests.",
            key_entities=[SourceCodeReference(qualified_name="client.submit", reference_file="client.py")],
            component_id="1",
        )
    },
    relations={("1", "2"): "submits requests to"},
    descriptions={"root": "The old request path."},
)


def _render(incremental: bool = False, previous: Previous | None = None) -> str:
    graph = CallGraph(language="python")
    for name in MEMBERS:
        graph.add_node(Node(name, NodeType.FUNCTION, f"/repo/{name.split('.')[0]}.py", 1, 5))
    scope = ClusterScopeResult(
        scope_id="root",
        graphs_by_language={"python": graph},
        groups=[
            ClusterGroup(str(i), [i], symbol_members_by_language={"python": {name}})
            for i, name in enumerate(MEMBERS, start=1)
        ],
    )
    draft = AnalysisInsights(
        description="drafted",
        components=[
            Component(name=f"Group {i}", description="drafted", key_entities=[], component_id=str(i)) for i in (1, 2, 3)
        ],
        components_relations=[
            Relation(relation="calls", src_name="Group 1", dst_name="Group 2", src_id="1", dst_id="2"),
            Relation(relation="calls", src_name="Group 2", dst_name="Group 3", src_id="2", dst_id="3"),
        ],
    )
    changed = frozenset({"client.py"}) if incremental else frozenset()
    return render_scope_context(
        scope, draft, Path("/repo"), {"1", "2", "3"}, frozenset(), changed, incremental, previous=previous
    )


def test_empty_old_text_renders_byte_identical_and_incremental_ignores_it():
    empty = Previous({}, {}, {})

    assert _render(previous=empty) == _render()
    assert _render(incremental=True, previous=empty) == _render(incremental=True)
    assert _render(incremental=True, previous=OLD) == _render(incremental=True)


def test_scope_agent_passes_old_text_on_to_the_prompt():
    static_analysis, scope, analysis = _inputs()
    recorder = RequestRecorder()
    agent = ScopeAnalysisAgent(Path("/repo"), static_analysis, ToolCallingFakeModel(responses=[_final("Runner")]))
    agent.agent_monitoring_callback = recorder

    agent.analyze(
        scope,
        analysis,
        {"1"},
        previous=Previous(
            components={"1": Component(name="Job Runner", description="Runs jobs.", key_entities=[], component_id="1")},
            relations={},
            descriptions={scope.scope_id: "The old scheduler."},
        ),
    )

    prompt = str(recorder.requests[0][-1].content)
    assert "Job Runner" in prompt and "The old scheduler." in prompt

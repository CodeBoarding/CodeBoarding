"""Test relation projection and rendering from unified analyses."""

import json
import re
from pathlib import Path

import pytest

from agents.agent_responses import AnalysisInsights, Component, Relation, RelationEdge, SourceCodeReference
from diagram_analysis.analysis_json import build_unified_analysis_json, RunRecord
from output_generators.rendering import (
    FORMAT_EXTENSIONS,
    _RENDER_MANIFEST_FILENAME,
    _ancestor_in_level,
    _load_entries,
    project_relations_to_level,
    render,
    render_docs,
)


# ---------------------------------------------------------------------------
# project_relations_to_level — unit tests
# ---------------------------------------------------------------------------


def _rel(src_id: str, dst_id: str, label: str = "calls", edge_count: int = 1) -> Relation:
    edges = [
        RelationEdge(
            source=SourceCodeReference(qualified_name=f"{src_id}.source{i}"),
            target=SourceCodeReference(qualified_name=f"{dst_id}.target{i}"),
        )
        for i in range(edge_count)
    ]
    return Relation(
        relation=label,
        src_name=src_id,
        dst_name=dst_id,
        src_id=src_id,
        dst_id=dst_id,
        all_edges=edges,
    )


def test_ancestor_in_level_direct_hit():
    assert _ancestor_in_level("1.1.1", {"1.1.1", "2"}) == "1.1.1"


def test_ancestor_in_level_rolls_up():
    assert _ancestor_in_level("1.1.1", {"1", "2"}) == "1"
    assert _ancestor_in_level("1.1.1", {"1.1", "2"}) == "1.1"


def test_ancestor_in_level_outside():
    assert _ancestor_in_level("3.5", {"1", "2"}) is None


def test_project_root_only():
    rels = [_rel("1.1.1", "2.1.2"), _rel("3", "4.1")]
    out = project_relations_to_level(rels, {"1", "2", "3", "4"}, {})
    pairs = {(r.src_id, r.dst_id) for r in out}
    assert pairs == {("1", "2"), ("3", "4")}


def test_project_drops_self_edges_after_rollup():
    # Both endpoints collapse to "1" — would render as 1 -> 1, dropped.
    rels = [_rel("1.1.1", "1.2.1")]
    out = project_relations_to_level(rels, {"1", "2"}, {})
    assert out == []


def test_project_aggregates_duplicates():
    rels = [_rel("1.1.1", "2.1.1", edge_count=3), _rel("1.1.2", "2.1.2", edge_count=2)]
    out = project_relations_to_level(rels, {"1", "2"}, {})
    assert len(out) == 1
    assert out[0].src_id == "1" and out[0].dst_id == "2"
    assert out[0].edge_count == 5


def test_project_uses_id_to_name_map():
    rels = [_rel("1.1.1", "2.1.2")]
    out = project_relations_to_level(rels, {"1", "2"}, {"1": "API", "2": "Core"})
    assert out[0].src_name == "API" and out[0].dst_name == "Core"


def test_project_rolledup_label_is_input_order_deterministic():
    # Two differently-labeled leaf relations collapse to the same level pair (1->2).
    # project_relations_to_level keeps the first label seen, so the chosen label
    # depends entirely on input order. build_global_relations sorts its output by
    # (src_id, dst_id, relation), which is what makes this deterministic in the
    # real pipeline — assert that the label matches the sorted-first leaf ("reads"
    # < "writes") regardless of the order the caller happens to pass them in.
    a = _rel("1.1.1", "2.1.1", label="reads")
    b = _rel("1.1.2", "2.1.2", label="writes")
    sorted_input = sorted([b, a], key=lambda r: (r.src_id, r.dst_id, r.relation))

    forward = project_relations_to_level(sorted_input, {"1", "2"}, {})
    backward = project_relations_to_level(list(reversed(sorted_input)), {"1", "2"}, {})

    # The pipeline always feeds the (src_id, dst_id, relation)-sorted set, so the
    # winning label must be stable — pin it to the sorted-first leaf's label.
    assert len(forward) == 1
    assert forward[0].relation == "reads"
    # Same sorted input in reverse would flip the label — proving the sort in
    # build_global_relations is what guarantees determinism, not projection itself.
    assert backward[0].relation == "writes"


def test_project_drops_relations_outside_level():
    # 5.x is not part of the level at all — drop the edge.
    rels = [_rel("5.1", "5.2"), _rel("1.1", "5.1")]
    out = project_relations_to_level(rels, {"1", "2"}, {})
    assert out == []


def test_project_passes_through_existing_level_ids():
    # No roll-up needed when src/dst already match.
    rels = [_rel("1.1.1", "1.1.2"), _rel("1.1.1", "1.2.1")]
    out = project_relations_to_level(rels, {"1.1.1", "1.1.2", "1.2.1"}, {})
    pairs = {(r.src_id, r.dst_id) for r in out}
    assert pairs == {("1.1.1", "1.1.2"), ("1.1.1", "1.2.1")}


# ---------------------------------------------------------------------------
# End-to-end: render_docs from a fabricated depth-3 analysis.json
# ---------------------------------------------------------------------------


def _make_depth3_unified_json() -> dict:
    """Synthetic depth-3 analysis with only leaf-level relations at root, as the writer stores it.

    Mirrors the post-rebuild_global_relations shape: root carries the global
    leaf set; every nested scope is a plain tree with no per-level relations.
    """

    def component(component_id: str, name: str, description: str) -> Component:
        return Component(name=name, component_id=component_id, description=description, key_entities=[])

    def relation(label: str, src: Component, dst: Component, is_static: bool = True) -> Relation:
        return Relation(
            relation=label,
            src_name=src.name,
            dst_name=dst.name,
            src_id=src.component_id,
            dst_id=dst.component_id,
            is_static=is_static,
        )

    api, core, storage = (
        component("1", "API", "API root"),
        component("2", "Core", "Core"),
        component("3", "Storage", "Storage"),
    )
    public = component("1.1", "Public", "Public")
    rest, graphql = component("1.1.1", "REST", "REST"), component("1.1.2", "GraphQL", "GraphQL")
    auth = component("2.1", "Auth", "Auth")
    root = AnalysisInsights(
        description="fake project",
        components=[api, core, storage],
        # Only leaf-level relations — what rebuild_global_relations produces. The first is a
        # sibling edge inside Public (1.1.1 -> 1.1.2) that survives at the Public level.
        components_relations=[
            relation("delegates to", rest, graphql),
            relation("calls", rest, auth),
            relation("queries", rest, storage),
            relation("authenticates", graphql, auth, is_static=False),
        ],
    )

    def scope(description: str, *children: Component) -> AnalysisInsights:
        return AnalysisInsights(description=description, components=list(children), components_relations=[])

    sub_analyses = {
        "1": (scope("API root", public), [public]),
        "1.1": (scope("Public", rest, graphql), []),
        "2": (scope("Core", auth), []),
    }
    text = build_unified_analysis_json(
        root,
        [api, core],
        "fake",
        Path("/repo"),
        source_tree_hash="",
        record=RunRecord(3, None),
        sub_analyses=sub_analyses,
    )
    return json.loads(text)


def _extract_mermaid_nodes_and_edges(md_text: str) -> tuple[set[str], list[tuple[str, str]]]:
    """Return (declared node keys, [(src_key, dst_key), ...]) from a mermaid block."""
    nodes = set(re.findall(r"^\s*([A-Za-z0-9_]+)\[", md_text, flags=re.MULTILINE))
    edges = re.findall(r"^\s*([A-Za-z0-9_]+)\s*--\s*\"[^\"]*\"\s*-->\s*([A-Za-z0-9_]+)", md_text, flags=re.MULTILINE)
    return nodes, edges


def test_render_docs_root_has_no_phantom_nodes(tmp_path: Path):
    """The root overview.md must not reference component names that aren't declared as nodes."""
    analysis_path = tmp_path / "analysis.json"
    analysis_path.write_text(json.dumps(_make_depth3_unified_json()))

    render_docs(
        analysis_path,
        repo_name="fake",
        repo_ref="",
        temp_dir=tmp_path,
        format=".md",
        root_name="overview",
    )

    md = (tmp_path / "overview.md").read_text()
    # Just the first mermaid block — at the top of the file.
    nodes, edges = _extract_mermaid_nodes_and_edges(md.split("```")[1])
    # The root entry must declare API, Core, Storage as nodes.
    assert {"API", "Core", "Storage"}.issubset(nodes), nodes
    # Every edge endpoint must be a declared node — no phantoms.
    for src, dst in edges:
        assert src in nodes, f"Phantom src '{src}' not in declared nodes {nodes}"
        assert dst in nodes, f"Phantom dst '{dst}' not in declared nodes {nodes}"
    # And specifically — at least one edge must exist (rolled-up from the leaf set).
    assert edges, "Root mermaid has no edges; expected leaf relations to roll up to 1->2, 1->3"


def test_render_docs_sub_level_renders_sibling_edges(tmp_path: Path):
    """The Public sub-analysis ({1.1.1, 1.1.2}) must render the leaf sibling edge 1.1.1->1.1.2."""
    analysis_path = tmp_path / "analysis.json"
    analysis_path.write_text(json.dumps(_make_depth3_unified_json()))

    render_docs(
        analysis_path,
        repo_name="fake",
        repo_ref="",
        temp_dir=tmp_path,
        format=".md",
        root_name="overview",
    )

    public_md = (tmp_path / "Public.md").read_text()
    nodes, edges = _extract_mermaid_nodes_and_edges(public_md.split("```")[1])
    assert {"REST", "GraphQL"}.issubset(nodes)
    assert ("REST", "GraphQL") in edges, edges
    # No phantoms at sub-level either.
    for src, dst in edges:
        assert src in nodes and dst in nodes, (src, dst, nodes)


def test_load_entries_projects_per_level(tmp_path: Path):
    """``_load_entries`` should replace each entry's ``components_relations`` with the projected set."""
    analysis_path = tmp_path / "analysis.json"
    analysis_path.write_text(json.dumps(_make_depth3_unified_json()))

    entries = _load_entries(analysis_path)

    # Root entry is first, then sub-analyses in some order.
    fname, root_analysis, _ = entries[0]
    assert fname == "__root__"
    root_pairs = {(r.src_id, r.dst_id) for r in root_analysis.components_relations}
    # Leaf relations roll up at root: 1.1.1->2.1 and 1.1.2->2.1 both collapse to
    # 1->2 (aggregated); 1.1.1->3 collapses to 1->3; 1.1.1->1.1.2 collapses to a
    # 1->1 self-loop and is dropped.
    assert root_pairs == {("1", "2"), ("1", "3")}


@pytest.mark.parametrize(("output_format", "extension"), FORMAT_EXTENSIONS.items())
def test_render_reconciles_owned_files_and_preserves_unrelated_files(
    tmp_path: Path,
    output_format: str,
    extension: str,
) -> None:
    analysis_path = tmp_path / "analysis.json"
    analysis_path.write_text(json.dumps(_make_depth3_unified_json()))
    render(output_format, analysis_path=analysis_path, repo_name="fake", output_dir=tmp_path)

    stale_file = tmp_path / f"removed_component{extension}"
    stale_file.write_text("stale")
    manifest_path = tmp_path / _RENDER_MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text())
    manifest["outputs"][output_format].append(stale_file.name)
    manifest_path.write_text(json.dumps(manifest))
    untouched_file = tmp_path / f"keep{extension}"
    untouched_file.write_text("keep")

    render(output_format, analysis_path=analysis_path, repo_name="fake", output_dir=tmp_path)

    updated_manifest = json.loads(manifest_path.read_text())
    assert stale_file.name not in updated_manifest["outputs"][output_format]
    assert not stale_file.exists()
    assert (tmp_path / f"overview{extension}").is_file()
    assert untouched_file.read_text() == "keep"


def test_render_rst_expand_links_target_written_pages(tmp_path: Path) -> None:
    analysis_path = tmp_path / "analysis.json"
    analysis_path.write_text(json.dumps(_make_depth3_unified_json()))
    output_dir = tmp_path / "docs"

    render("rst", analysis_path=analysis_path, repo_name="fake", output_dir=output_dir)

    pages = {path.stem: path.read_text() for path in output_dir.glob("*.rst")}
    targets = [target for text in pages.values() for target in re.findall(r":doc:`Expand <([^>]+)>`", text)]
    assert sorted(targets) == ["API", "Core", "Public"]
    assert set(targets) <= set(pages)
    assert not any(":ref:`Expand" in text for text in pages.values())


def test_render_rejects_missing_analysis(tmp_path: Path) -> None:
    analysis_path = tmp_path / "analysis.json"

    with pytest.raises(FileNotFoundError, match=re.escape(f"Analysis file not found: {analysis_path}")):
        render("md", analysis_path=analysis_path, repo_name="fake", output_dir=tmp_path / "output")


@pytest.mark.parametrize(("output_format", "extension"), FORMAT_EXTENSIONS.items())
def test_render_refuses_to_overwrite_unowned_output(
    tmp_path: Path,
    output_format: str,
    extension: str,
) -> None:
    analysis_path = tmp_path / "analysis.json"
    analysis_path.write_text(json.dumps(_make_depth3_unified_json()))
    unowned_file = tmp_path / f"overview{extension}"
    unowned_file.write_text("user-owned")
    manifest_path = tmp_path / _RENDER_MANIFEST_FILENAME
    initial_manifest = json.dumps({"version": 1, "outputs": {output_format: []}})
    manifest_path.write_text(initial_manifest)

    with pytest.raises(FileExistsError, match="Refusing to overwrite unowned render output"):
        render(output_format, analysis_path=analysis_path, repo_name="fake", output_dir=tmp_path)

    assert unowned_file.read_text() == "user-owned"
    assert manifest_path.read_text() == initial_manifest


def test_render_rejects_filename_collisions_before_replacing_files(tmp_path: Path) -> None:
    analysis_path = tmp_path / "analysis.json"
    analysis_path.write_text(json.dumps(_make_depth3_unified_json()))
    existing_file = tmp_path / "existing.md"
    existing_file.write_text("keep after failed render")

    with pytest.raises(ValueError, match="Output filename collision"):
        render("md", analysis_path=analysis_path, repo_name="fake", output_dir=tmp_path, root_name="API")

    assert existing_file.read_text() == "keep after failed render"

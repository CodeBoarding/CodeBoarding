"""The path the pipeline uses: CallGraph -> units -> the top level split -> a scope below it split -> replay."""

from pathlib import Path

from infra.clustering_ids import ROOT_SCOPE_ID
from static_analyzer.cfg import CallGraph
from static_analyzer.clustering.names.inventory import units_from_graphs
from static_analyzer.clustering.names.replay import replay
from static_analyzer.clustering.names.spec import TreeSpec
from static_analyzer.clustering.names.split import Facts, split_scope
from static_analyzer.config import NodeType
from static_analyzer.node import Node
from tests.static_analyzer.names.conftest import rule_of, scope_of


def graph(language: str, files: dict[str, list[tuple[str, NodeType]]]) -> CallGraph:
    out = CallGraph(language=language)
    for path, symbols in files.items():
        for index, (name, kind) in enumerate(symbols):
            out.add_node(Node(name, kind, path, index * 3 + 1, index * 3 + 2))
    return out


def test_a_two_language_repo_drafts_replays_and_survives_json():
    python = graph(
        "python",
        {
            "/repo/backend/orders/models.py": [
                ("backend.orders.models.Order", NodeType.CLASS),
                ("backend.orders.models.Order.total", NodeType.METHOD),
            ],
            "/repo/backend/orders/views.py": [("backend.orders.views.list_orders", NodeType.FUNCTION)],
            "/repo/backend/catalog/models.py": [("backend.catalog.models.Item", NodeType.CLASS)],
            "/repo/backend/catalog/views.py": [("backend.catalog.views.list_items", NodeType.FUNCTION)],
            "/repo/backend/main.py": [("backend.main.run", NodeType.FUNCTION)],
        },
    )
    typescript = graph(
        "typescript",
        {
            "/repo/frontend/orders/OrderPage.tsx": [("frontend.orders.OrderPage.OrderPage", NodeType.FUNCTION)],
            "/repo/frontend/orders/OrderRow.tsx": [("frontend.orders.OrderRow.OrderRow", NodeType.FUNCTION)],
            "/repo/frontend/catalog/ItemPage.tsx": [("frontend.catalog.ItemPage.ItemPage", NodeType.FUNCTION)],
            "/repo/frontend/catalog/ItemCard.tsx": [("frontend.catalog.ItemCard.ItemCard", NodeType.FUNCTION)],
            "/repo/frontend/catalog/ItemList.tsx": [("frontend.catalog.ItemList.ItemList", NodeType.FUNCTION)],
        },
    )
    units = units_from_graphs({"python": python, "typescript": typescript}, Path("/repo"))
    assert [unit.language for unit in units] == ["python"] * 5 + ["typescript"] * 5

    facts = Facts.of({"python": python, "typescript": typescript}, {})
    spec = TreeSpec()
    # The repository has no parent to stay closed in: it opens on its folders, however small.
    spec.set_scope(split_scope(ROOT_SCOPE_ID, units, facts))
    root = scope_of(spec, ROOT_SCOPE_ID)
    assert sorted(rule.name for rule in root.components) == ["backend/", "frontend/"]
    backend = next(rule for rule in root.components if rule.name == "backend/")
    assert backend.prefixes == (("backend",),)

    partition = replay(units, root)
    by_unit = {unit_id: rule_of(root, component_id).name for unit_id, component_id in partition.assignment.items()}
    assert by_unit["/repo/frontend/orders/OrderRow.tsx"] == "frontend/"
    assert by_unit["/repo/backend/main.py"] == "backend/"

    spec.set_scope(split_scope(backend.component_id, partition.members[backend.component_id], facts))
    inside = scope_of(spec, backend.component_id)
    assert inside.rung == "folders"
    assert [rule.name for rule in inside.rules] == ["orders/", "catalog/", "files in this folder"]

    reloaded = spec.__class__.from_dict(spec.to_dict())
    again = replay(units, scope_of(reloaded, ROOT_SCOPE_ID))
    assert again.assignment == partition.assignment
    assert scope_of(reloaded, backend.component_id).rules == inside.rules

"""Replay is a pure function of a unit's names and the rules: nothing else may move a unit."""

from static_analyzer.clustering.names.replay import FALLBACK, PREFIX, replay
from static_analyzer.clustering.names.spec import ComponentRule, ScopeSpec
from tests.static_analyzer.names.conftest import unit


def scope(*rules: ComponentRule) -> ScopeSpec:
    return ScopeSpec("root", list(rules))


CATALOG = ComponentRule("1", "Catalog", prefixes=(("Catalog",),))
ORDER = ComponentRule("2", "Order", prefixes=(("Ordering",), ("OrderProcessor",)))
LOOSE = ComponentRule("3", "Loose files", fallback_prefixes=((),))


class TestPrefixes:
    def test_the_longest_matching_prefix_wins(self):
        deep = ComponentRule("9", "Catalog items", prefixes=(("Catalog", "API", "Model"),))
        f, g = "Catalog/API/Model/CatalogItem.cs", "Catalog/API/Apis/CatalogApi.cs"
        result = replay(
            [unit(f, "Catalog.API.Model.CatalogItem"), unit(g, "Catalog.API.Apis.CatalogApi")],
            scope(CATALOG, deep),
        )
        assert result.assignment == {f: "9", g: "1"}
        assert set(result.placed_by.values()) == {PREFIX}

    def test_a_prefix_never_matches_a_partial_segment(self):
        result = replay([unit("f", "Catalogue.X")], scope(CATALOG))
        assert result.unplaced[0].unit_id == "f"


class TestGuests:
    def test_a_guest_folder_places_its_files_like_a_prefix(self):
        holder = ComponentRule("1", "Catalog", prefixes=(("Catalog",),), guests=(("Tiny",),))
        result = replay([unit("Tiny/One.cs", "Tiny.One")], scope(holder, ORDER))
        assert result.assignment == {"Tiny/One.cs": "1"}
        assert result.placed_by["Tiny/One.cs"] == PREFIX


class TestFallbackAndUnplaced:
    def test_fallback_comes_after_every_prefix(self):
        result = replay([unit("Ordering/f", "Ordering.F"), unit("Shared/g", "Shared.Misc")], scope(ORDER, LOOSE))
        assert result.assignment == {"Ordering/f": "2", "Shared/g": "3"}
        assert result.placed_by["Shared/g"] == FALLBACK

    def test_without_a_bucket_an_unplaced_unit_is_only_reported(self):
        result = replay([unit("f", "Shipping.Api.Ship")], scope(CATALOG, ORDER))
        assert result.assignment == {}
        assert [u.unit_id for u in result.unplaced] == ["f"]

    def test_unplaced_units_are_grouped_where_they_leave_the_known_tree(self):
        f, g, h = "Shipping/Api/Ship.cs", "Shipping/Domain/Parcel.cs", "Loose.cs"
        units = [unit(f, "Shipping.Api.Ship"), unit(g, "Shipping.Domain.Parcel"), unit(h, "Loose")]
        result = replay(units, scope(CATALOG, ORDER))
        assert {key: [u.unit_id for u in members] for key, members in result.new_scopes.items()} == {
            ("Shipping",): [f, g],
            (): [h],
        }

    def test_members_follow_rule_order_and_include_empty_rules(self):
        result = replay([unit("Ordering/Api/X.cs", "Ordering.Api.X")], scope(CATALOG, ORDER))
        assert list(result.members) == ["1", "2"]
        assert result.size("1") == 0 and result.size("2") == 1


class TestNewScopes:
    def test_units_a_loose_rule_catches_still_surface_where_they_diverge(self):
        """A root with loose files must not hide a new top-level directory behind 'Loose files'."""
        shipping = [unit(f"Shipping/API/Ship{i}.cs", f"Shipping.API.Ship{i}") for i in range(3)]
        result = replay([unit("Program.cs", "Program"), *shipping], scope(CATALOG, ORDER, LOOSE))
        assert all(result.assignment[u.unit_id] == "3" for u in shipping)
        assert [u.unit_id for u in result.new_scopes[("Shipping",)]] == [u.unit_id for u in shipping]
        assert [u.unit_id for u in result.new_scopes[()]] == ["Program.cs"]

    def test_a_root_drawn_as_one_box_does_not_hide_the_directories_added_after_it(self):
        everything = ComponentRule("1", "All files", prefixes=((),))
        s0, s1 = "Shipping/Ship.cs", "Shipping/Dock.cs"
        result = replay([unit(s0, "Shipping.Ship.Run()"), unit(s1, "Shipping.Dock.Run()")], scope(everything))
        assert result.assignment == {s0: "1", s1: "1"}
        assert [u.unit_id for u in result.new_scopes[("Shipping",)]] == [s0, s1]

    def test_a_unit_a_prefix_claims_is_not_a_new_scope(self):
        result = replay(
            [
                unit("Catalog/API/Item.cs", "Catalog.API.Item"),
                unit("OrderProcessor/Totals.cs", "OrderProcessor.Totals"),
            ],
            scope(CATALOG, ORDER, LOOSE),
        )
        assert result.new_scopes == {}

    def test_divergence_is_measured_against_owned_prefixes_only(self):
        """A fallback prefix must not hide the directory a new unit diverges at."""
        residual = ComponentRule("4", "Application (residual)", fallback_prefixes=(("Beacon", "Application"),))
        feature = ComponentRule("5", "Incidents", prefixes=(("Beacon", "Application", "Incidents"),))
        f = "Beacon/Application/Billing/Invoice.cs"
        result = replay([unit(f, "Beacon.Application.Billing.Invoice")], scope(residual, feature))
        assert result.assignment == {f: "4"}
        assert list(result.new_scopes) == [("Beacon", "Application", "Billing")]


class TestPurity:
    def test_a_new_sibling_moves_nothing(self):
        before = [unit("a", "Catalog.API.Item"), unit("b", "Ordering.API.Order")]
        old = replay(before, scope(CATALOG, ORDER)).assignment
        after = before + [unit("c", "Shipping.API.Ship"), unit("d", "Catalog.API.Brand")]
        new = replay(after, scope(CATALOG, ORDER)).assignment
        assert {k: new[k] for k in old} == old

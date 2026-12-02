"""The top level: the frontier (or the files) grouped by kinship, folded toward the budget, and the guard."""

from dataclasses import replace

import pytest

from static_analyzer.clustering.names.frontier import BOX, LOOSE, Candidate
from static_analyzer.clustering.names.inventory import Unit
from static_analyzer.clustering.names.replay import Partition, replay
from static_analyzer.clustering.names.root import (
    BUDGET,
    CAP_SHARE,
    LIMIT,
    MIN_LINKS,
    MIN_UNITS,
    OTHER_NAME,
    PARTNER_SHARE,
    CandidateGroup,
    GroupingContext,
    _affinity,
    _rules_from_groups,
    draft_root,
)
from static_analyzer.clustering.names.spec import FILES, FRONTIER, ScopeSpec
from tests.static_analyzer.names.conftest import rule_of, units_from_layout


def draft(units: list[Unit], links: dict[tuple[str, str], int] | None = None) -> tuple[ScopeSpec, Partition]:
    scope = draft_root(units, links or {})
    return scope, replay(units, scope)


def project(name: str, count: int, *subdirs: str) -> dict[str, list[str]]:
    layout: dict[str, list[str]] = {}
    stem = name.split(".")[0]
    for index in range(count):
        sub = subdirs[index % len(subdirs)] if subdirs else ""
        prefix = f"{name}.{sub}" if sub else name
        layout[f"src/{name}/{sub}/{stem}Type{index}.cs"] = [
            f"{prefix}.{stem}Type{index}",
            f"{prefix}.{stem}Type{index}.Run()",
        ]
    return layout


def eshop() -> dict[str, list[str]]:
    return (
        project("Ordering.API", 12, "Apis", "Application")
        | project("Ordering.Domain", 4)
        | project("OrderProcessor", 3)
        | project("Catalog.API", 8, "Model", "Apis")
        | project("Basket.API", 4, "Model")
        | project("Webhooks.API", 5)
        | project("WebhookClient", 3)
        | project("PaymentProcessor", 3)
    )


def names_of(scope: ScopeSpec) -> list[str]:
    return [rule.name for rule in scope.rules]


class TestRootDraft:
    def test_kinship_groups_scopes_sharing_their_word(self):
        scope, partition = draft(units_from_layout(eshop(), "csharp"))
        assert scope.rung == FRONTIER
        # A merged box takes the name of its biggest member.
        assert names_of(scope) == ["Ordering.API", "Catalog.API", "Webhooks.API", "Basket.API", "PaymentProcessor"]
        ordering = rule_of(scope, "1")
        assert ordering.prefixes == (("src", "OrderProcessor"), ("src", "Ordering.API"), ("src", "Ordering.Domain"))
        assert ordering.terms == ("order",)
        assert partition.size("1") == 19

    def test_ids_follow_size_then_name(self):
        scope, _ = draft(units_from_layout(eshop(), "csharp"))
        assert [rule.component_id for rule in scope.rules] == ["1", "2", "3", "4", "5"]

    def test_the_root_frontier_takes_no_guard(self):
        """A two-file directory is a box; small boxes are the fold's to merge, not hidden."""
        layout = eshop() | project("Tiny.API", 2)
        scope, _ = draft(units_from_layout(layout, "csharp"))
        assert "Tiny.API" in names_of(scope)

    def test_a_transposed_root_places_loose_units_by_their_words(self):
        layout: dict[str, list[str]] = {}
        for feature in ("Incidents", "Metrics", "Teams"):
            for layer in ("Application", "Domain", "Infrastructure"):
                for index in range(2):
                    layout[f"Beacon.{layer}/{feature}/{feature}{index}.cs"] = [
                        f"Beacon.{layer}.{feature}.{feature}Thing{index}"
                    ]
        layout["Beacon.Application/IncidentResolvedMetricsHandler.cs"] = [
            "Beacon.Application.IncidentResolvedMetricsHandler",
            "Beacon.Application.IncidentResolvedMetricsHandler.Handle()",
        ]
        layout["Beacon.Application/Bootstrap.cs"] = [
            "Beacon.Application.Bootstrap",
            "Beacon.Application.Bootstrap.Run()",
        ]
        scope, partition = draft(units_from_layout(layout, "csharp"))
        by_name = {rule.name: rule.component_id for rule in scope.rules}
        assert partition.assignment["Beacon.Application/IncidentResolvedMetricsHandler.cs"] == by_name["Metrics"]
        assert partition.assignment["Beacon.Application/Bootstrap.cs"] == by_name["Beacon.Application (residual)"]

    def test_one_box_at_the_root_falls_through_to_its_files(self):
        layout = {
            f"converters/{fmt}_{index}.py": [
                f"converters.{fmt}_{index}.{fmt.capitalize()}Converter",
                f"converters.{fmt}_{index}.convert",
            ]
            for fmt in ("docx", "pdf", "pptx")
            for index in range(2)
        }
        scope, partition = draft(units_from_layout(layout))
        assert scope.rung == FILES
        assert names_of(scope) == ["docx_0", "pdf_0", "pptx_0"]
        assert all(partition.size(rule.component_id) == 2 for rule in scope.rules)

    def test_what_no_rule_claims_gets_a_bucket(self):
        layout = {
            f"converters/{fmt}_{role}.py": [f"converters.{fmt}_{role}.{fmt.capitalize()}{role.capitalize()}"]
            for fmt in ("docx", "pdf")
            for role in ("reader", "writer")
        }
        layout["converters/base.py"] = ["converters.base.Converter"]
        scope, partition = draft(units_from_layout(layout))
        loose = next(rule for rule in scope.rules if rule.is_fallback_only)
        assert partition.assignment["converters/base.py"] == loose.component_id
        assert partition.placed_by["converters/base.py"] == "fallback"

    def test_a_layered_root_without_a_grid_draws_its_layers_before_reading_words(self):
        """serilog's shape: every top-level directory is role-named and no feature recurs."""
        layout = project("Serilog", 40, "Core", "Events", "Configuration", "Parsing")
        scope, _ = draft(units_from_layout(layout, "csharp"))
        assert scope.rung == FRONTIER
        assert sorted(names_of(scope)) == ["Configuration", "Core", "Events", "Parsing"]

    def test_a_root_nothing_splits_is_one_box_never_a_refusal(self):
        layout = {f"{d}/x.py": [f"{d}.x.run"] for d in ("alpha", "beta", "gamma")}
        scope, partition = draft(units_from_layout(layout))
        assert names_of(scope) == ["All files"] and scope.rung == FRONTIER
        assert partition.size("1") == 3

    def test_loose_files_stay_their_own_small_box(self):
        """A last-resort rule is neither counted by the guard nor absorbed by a neighbour."""
        layout = project("Ordering.API", 40) | project("Catalog.API", 40)
        layout["src/Program.cs"] = ["Program", "Program.Main()"]
        scope, partition = draft(units_from_layout(layout, "csharp"))
        assert names_of(scope) == ["Catalog.API", "Ordering.API", "Loose files in src"]
        assert partition.assignment["src/Program.cs"] == "3"

    def test_a_root_of_one_box_plus_loose_files_reads_its_words(self):
        layout = {
            f"pkg/{fmt}_{role}.py": [f"pkg.{fmt}_{role}.{fmt.capitalize()}{role.capitalize()}"]
            for fmt in ("docx", "pdf")
            for role in ("reader", "writer")
        }
        layout["setup.py"] = ["setup.main"]
        scope, _ = draft(units_from_layout(layout))
        assert scope.rung == FILES and names_of(scope) == ["docx_reader", "pdf_reader", "Loose files"]

    def test_drafting_is_replaying(self):
        units = units_from_layout(eshop(), "csharp")
        scope, partition = draft(units)
        assert replay(units, scope).assignment == partition.assignment


class TestGroupingContract:
    def test_a_grouping_must_cover_every_candidate_once(self):
        candidates = boxes("alpha", "beta")
        with pytest.raises(ValueError, match="missing"):
            _rules_from_groups([CandidateGroup("alpha", ("box:alpha",))], candidates)

    def test_an_empty_group_is_refused_like_a_missing_key(self):
        candidates = boxes("alpha", "beta")
        groups = [CandidateGroup("all", tuple(c.key for c in candidates)), CandidateGroup("none", ())]
        with pytest.raises(ValueError, match="empty=\\['none'\\]"):
            _rules_from_groups(groups, candidates)


def boxes(*names: str) -> list[Candidate]:
    return [Candidate(f"box:{name}", BOX, name, prefixes=((name,),)) for name in names]


def context(
    sizes: dict[str, int], links: dict[tuple[str, str], int], *, floor: int = MIN_UNITS, unit_count: int = 0
) -> GroupingContext:
    return GroupingContext(
        unit_count or sum(sizes.values()),
        sizes={f"box:{name}": size for name, size in sizes.items()},
        links=_undirected(links),
        calls={(f"box:{a}", f"box:{b}"): count for (a, b), count in links.items()},
        floor=floor,
    )


def _undirected(links: dict[tuple[str, str], int]) -> dict[tuple[str, str], int]:
    """Both directions of a pair summed, the way the production context counts them."""
    summed: dict[tuple[str, str], int] = {}
    for (a, b), count in links.items():
        key = (min(f"box:{a}", f"box:{b}"), max(f"box:{a}", f"box:{b}"))
        summed[key] = summed.get(key, 0) + count
    return summed


def members_of(groups: list[CandidateGroup]) -> dict[str, tuple[str, ...]]:
    return {group.name: tuple(key.removeprefix("box:") for key in group.keys) for group in groups}


class TestFold:
    BIG = tuple(f"box{index}" for index in range(10))

    def test_over_budget_the_smallest_joins_its_closest_sibling_until_nothing_affine_is_left(self):
        sizes = dict.fromkeys(self.BIG, 5) | {"tiny": 2, "small": 3}
        links = {("tiny", "box0"): 3, ("small", "box1"): 3}
        groups = _affinity(boxes(*sizes), context(sizes, links))
        assert len(groups) == BUDGET + 1, "ten big boxes share no link: the fold stops short of the budget"
        assert members_of(groups)["box0"] == ("box0", "tiny")
        assert members_of(groups)["box1"] == ("box1", "small")

    def test_within_budget_only_a_candidate_below_the_floor_folds(self):
        sizes = {"alpha": 5, "beta": 5, "tiny": 2}
        links = {("alpha", "tiny"): 2, ("alpha", "beta"): 9}
        assert len(_affinity(boxes(*sizes), context(sizes, links))) == 3
        folded = _affinity(boxes(*sizes), context(sizes, links, floor=3))
        assert members_of(folded) == {"alpha": ("alpha", "tiny"), "beta": ("beta",)}

    def test_a_small_candidate_that_only_calls_others_is_an_application_and_stays(self):
        """PaymentProcessor calls the bus; nothing calls it. It is a service, not the bus's helper."""
        sizes = {"bus": 5, "orders": 5, "payment": 2}
        links = {("payment", "bus"): 6, ("orders", "bus"): 6}
        assert len(_affinity(boxes(*sizes), context(sizes, links, floor=3))) == 3

    def test_a_hub_is_nobody_s_closest_sibling(self):
        sizes = {"utils": 9, "billing": 5, "tiny": 2} | dict.fromkeys(self.BIG, 5)
        links = {("tiny", "utils"): 3, ("tiny", "billing"): 3} | {("utils", name): 10 for name in self.BIG}
        folded = _affinity(boxes(*sizes), context(sizes, links, floor=3))
        assert members_of(folded)["billing"] == ("billing", "tiny")

    def test_a_hub_neither_absorbs_a_sibling_nor_folds_into_one(self):
        """An event bus every service calls is drawn as its own box, and so is the smallest service."""
        sizes = {"bus": 4, "orders": 30, "catalog": 20, "basket": 6, "payment": 3, "webhooks": 12}
        links = {(name, "bus"): 6 for name in ("orders", "catalog", "basket", "payment", "webhooks")}
        assert len(_affinity(boxes(*sizes), context(sizes, links, floor=5))) == len(sizes)
        two_callers = {("orders", "bus"): 6, ("payment", "bus"): 6}
        folded = _affinity(boxes(*sizes), context(sizes, two_callers, floor=5))
        assert members_of(folded)["orders"] == ("orders", "bus"), "shared by two, the bus joins the larger caller"

    def test_a_fold_takes_the_sibling_it_links_to_most(self):
        """Fifteen links to a busy sibling outweigh three to a quiet one."""
        sizes = {"web": 20, "hybrid": 6, "components": 3, "orders": 20}
        links = {("web", "components"): 15, ("hybrid", "components"): 3, ("web", "orders"): 40}
        folded = _affinity(boxes(*sizes), context(sizes, links, floor=5))
        assert members_of(folded)["web"] == ("web", "components")

    def test_one_link_is_noise(self):
        sizes = {"alpha": 5, "tiny": 2}
        links = {("tiny", "alpha"): MIN_LINKS - 1}
        assert len(_affinity(boxes(*sizes), context(sizes, links, floor=3))) == 2

    def test_the_cap_sends_a_fold_to_the_next_sibling(self):
        sizes = {"big": 6, "mid": 3, "tiny": 2}
        links = {("big", "tiny"): 3, ("mid", "tiny"): 2}
        assert 6 + 2 > CAP_SHARE * 11 >= 3 + 2
        folded = _affinity(boxes(*sizes), context(sizes, links, floor=3))
        assert members_of(folded) == {"big": ("big",), "mid": ("mid", "tiny")}

    def test_kinship_comes_first_and_a_fold_keeps_every_word(self):
        sizes = {"Ordering": 8, "OrderProcessor": 2, "Basket": 5, "tiny": 2}
        links = {("Basket", "tiny"): 2}
        folded = _affinity(boxes(*sizes), context(sizes, links, floor=3))
        assert members_of(folded) == {"Ordering": ("Ordering", "OrderProcessor"), "Basket": ("Basket", "tiny")}
        assert next(group.terms for group in folded if group.name == "Ordering") == ("order",)


class TestPlacementByRole:
    """Small candidates are placed by what the calls say about them, before any fold."""

    def test_a_helper_called_by_one_sibling_goes_inside_it(self):
        sizes = {"cli": 20, "engine": 20, "core": 3}
        folded = _affinity(boxes(*sizes), context(sizes, {("cli", "core"): 4}, floor=5))
        assert members_of(folded)["cli"] == ("cli", "core")

    def test_a_hub_called_by_many_stays_whatever_its_size(self):
        sizes = {"bus": 3, "a": 20, "b": 20, "c": 20, "d": 20}
        links = {(name, "bus"): 3 for name in "abcd"}
        assert len(_affinity(boxes(*sizes), context(sizes, links, floor=5))) == 5

    def test_a_hub_under_three_units_joins_the_loose_files(self):
        sizes = {"log": 2, "a": 20, "b": 20, "c": 20, "d": 20}
        links = {(name, "log"): 3 for name in "abcd"}
        candidates = boxes(*sizes) + [Candidate("loose:", LOOSE, "", fallback_prefixes=((),))]
        ctx = context(sizes | {"loose:": 0}, links, floor=5)
        ctx.sizes["loose:"] = 2
        groups = {group.name: group.keys for group in _affinity(candidates, ctx)}
        assert groups["Loose files"] == ("loose:", "box:log")

    def test_a_project_root_is_never_a_helper(self):
        sizes = {"core": 40, "extensions": 3}
        ctx = context(sizes, {("core", "extensions"): 6}, floor=5)
        assert len(_affinity(boxes(*sizes), replace(ctx, projects=frozenset({"box:extensions"})))) == 2

    def test_shared_by_three_stays_and_by_two_joins_the_larger(self):
        sizes = {"a": 30, "b": 20, "c": 20, "shared": 3}
        by_three = {(name, "shared"): 2 for name in "abc"}
        assert len(_affinity(boxes(*sizes), context(sizes, by_three, floor=5))) == 4
        by_two = {("a", "shared"): 2, ("b", "shared"): 2}
        folded = _affinity(boxes(*sizes), context(sizes, by_two, floor=5))
        assert members_of(folded)["a"] == ("a", "shared")

    def test_a_hub_calling_a_small_sibling_does_not_own_it(self):
        """The event bus dispatches to every service's handlers; a service is its subscriber, not its helper."""
        sizes = {"bus": 11, "a": 30, "b": 30, "c": 30, "d": 30, "basket": 4}
        links = {(name, "bus"): 5 for name in "abcd"} | {("bus", "basket"): 6, ("basket", "bus"): 3}
        assert len(_affinity(boxes(*sizes), context(sizes, links, floor=5))) == len(sizes)

    def test_loose_files_tests_and_samples_own_no_helper(self):
        sizes = {"lib": 30, "samples": 20, "printer": 3}
        links = {("samples", "printer"): 9}
        assert len(_affinity(boxes(*sizes), context(sizes, links, floor=5))) == 3

    def test_a_candidate_with_no_links_joins_the_loose_files(self):
        sizes = {"a": 30, "b": 20, "stray": 2}
        candidates = boxes(*sizes) + [Candidate("loose:", LOOSE, "", fallback_prefixes=((),))]
        ctx = context(sizes, {("a", "b"): 5}, floor=5)
        ctx.sizes["loose:"] = 1
        groups = {group.name: group.keys for group in _affinity(candidates, ctx)}
        assert groups["Loose files"] == ("loose:", "box:stray")

    def test_two_one_link_callers_are_noise_not_a_shared_helper(self):
        sizes = {"a": 30, "b": 20, "helper": 3}
        links = {("a", "helper"): 1, ("b", "helper"): 1}
        assert len(_affinity(boxes(*sizes), context(sizes, links, floor=5))) == 3

    def test_a_helper_stays_when_its_owner_cannot_take_it_under_the_cap(self):
        sizes = {"big": 58, "helper": 4, "other": 38}
        links = {("big", "helper"): 6}
        assert len(_affinity(boxes(*sizes), context(sizes, links, floor=5))) == 3

    def test_what_three_siblings_call_is_shared_whoever_they_are(self):
        """Two hubs and one service call ``data``: it is shared, not the service's helper."""
        services = tuple(f"svc{index}" for index in range(6))
        sizes = dict.fromkeys(services, 30) | {"bus": 30, "core": 30, "data": 4}
        links = {(name, hub): 5 for name in services for hub in ("bus", "core")}
        links |= {("bus", "data"): 2, ("core", "data"): 2, ("svc0", "data"): 2}
        groups = _affinity(boxes(*sizes), context(sizes, links, floor=5))
        assert members_of(groups)["data"] == ("data",)
        one_service = {key: count for key, count in links.items() if key[1] != "data"} | {("svc0", "data"): 2}
        folded = _affinity(boxes(*sizes), context(sizes, one_service, floor=5))
        assert members_of(folded)["svc0"] == (
            "svc0",
            "data",
        ), "called by one service alone, it is that service's helper"


class TestBudgetAndLimit:
    def test_over_the_budget_a_real_component_folds_only_into_a_dominant_partner(self):
        """Webhooks must not join Catalog on the two links a shared helper brought along."""
        sizes = dict.fromkeys((f"s{i}" for i in range(9)), 20) | {"webhooks": 20, "bus": 10}
        links = {(name, "bus"): 30 for name in sizes if name != "bus"} | {("webhooks", "s0"): 2}
        groups = _affinity(boxes(*sizes), context(sizes, links, floor=5))
        assert len(groups) == len(sizes), "the bus is a hub and two links out of thirty-two are not a home"

    def test_a_small_candidate_joins_only_a_home_carrying_half_of_the_links_it_could_follow(self):
        """Both call the hub most; ``helper`` sends most of the rest to one box, ``shared`` spreads it."""
        big = tuple(f"box{index}" for index in range(9))
        sizes = dict.fromkeys(big, 20) | {"core": 5, "shared": 4, "helper": 4}
        links = {(name, "core"): 10 for name in big} | {("shared", "core"): 20, ("helper", "core"): 20}
        links |= {(name, "shared"): 2 for name in big[:4]}
        links |= {("box0", "helper"): 6, ("box1", "helper"): 2, ("box2", "helper"): 2}
        groups = _affinity(boxes(*sizes), context(sizes, links, floor=5))
        assert members_of(groups)["box0"] == ("box0", "helper")
        assert members_of(groups)["shared"] == ("shared",), "no box carries half of what it could follow"

    def test_two_small_candidates_join_only_on_a_real_share_of_the_links(self):
        """Kafka sends two fifths of its links to the small event bus and joins it; topology and data
        send each other a sliver beside hundreds to the hubs, and folding them would start a bag."""
        hubs = tuple(f"hub{index}" for index in range(6))
        sizes = dict.fromkeys(hubs, 30) | {"topology": 8, "data": 6, "eventbus": 9, "kafka": 5}
        links = {(a, b): 10 for a in hubs for b in hubs if a != b}
        links |= {("topology", hub): 50 for hub in hubs} | {("data", hub): 40 for hub in hubs}
        links |= {("topology", "data"): 12, ("hub0", "data"): 2, ("hub1", "data"): 2}
        links |= {("kafka", hub): 5 for hub in hubs} | {("kafka", "eventbus"): 20}
        links |= {("eventbus", hub): 3 for hub in hubs} | {("hub0", "eventbus"): 2, ("hub1", "eventbus"): 2}
        assert 12 < PARTNER_SHARE * (6 * 50 + 12) and 20 >= PARTNER_SHARE * (6 * 5 + 20)
        groups = _affinity(boxes(*sizes), context(sizes, links, floor=10))
        assert members_of(groups)["eventbus"] == ("eventbus", "kafka")
        assert members_of(groups)["topology"] == ("topology",) and members_of(groups)["data"] == ("data",)

    def test_a_candidate_under_three_units_follows_its_links_wherever_they_lead(self):
        big = tuple(f"box{index}" for index in range(9))
        sizes = dict.fromkeys(big, 20) | {"core": 5, "shared": 2}
        links = {(name, "core"): 10 for name in big} | {(name, "shared"): 2 for name in big[:3]}
        groups = _affinity(boxes(*sizes), context(sizes, links, floor=5))
        assert members_of(groups)["box0"] == ("box0", "shared")

    def test_a_consumer_takes_nothing_over_the_budget(self):
        sizes = dict.fromkeys((f"s{i}" for i in range(9)), 20) | {"samples": 20, "printer": 6}
        links = {("samples", "printer"): 12}
        groups = _affinity(boxes(*sizes), context(sizes, links, floor=5))
        assert len(groups) == len(sizes)

    def test_the_fold_may_return_more_than_the_limit_and_the_settle_pools_the_smallest(self):
        """The limit is applied after the fold: eighteen packages sharing no link draw as fifteen."""
        sizes = {f"pkg{i:02d}": 30 - i for i in range(18)}
        assert len(_affinity(boxes(*sizes), context(sizes, {}, floor=5))) == 18
        layout: dict[str, list[str]] = {}
        for index in range(18):
            layout |= project(f"Pkg{index:02d}", 30 - index)
        root, _ = draft(units_from_layout(layout, "csharp"))
        assert len(root.rules) == LIMIT
        pooled = next(rule for rule in root.rules if rule.name == OTHER_NAME)
        assert sorted(prefix[-1] for prefix in pooled.prefixes) == [f"Pkg{index}" for index in (14, 15, 16, 17)]

    def test_over_the_limit_the_pool_takes_the_smallest_hubs_too(self):
        """Sixteen packages call two three-file hubs: the pool takes the hubs and the two smallest packages."""
        layout: dict[str, list[str]] = {}
        for index in range(16):
            layout |= project(f"Pkg{index:02d}", 20 + index)
        layout |= project("Bus", 3) | project("Log", 3)
        links = {
            (f"src/Pkg{index:02d}//Pkg{index:02d}Type0.cs", f"src/{hub}//{hub}Type0.cs"): 3
            for index in range(16)
            for hub in ("Bus", "Log")
        }
        root, _ = draft(units_from_layout(layout, "csharp"), links)
        assert len(root.rules) == LIMIT
        pooled = next(rule for rule in root.rules if rule.name == OTHER_NAME)
        assert sorted(prefix[-1] for prefix in pooled.prefixes) == ["Bus", "Log", "Pkg00", "Pkg01"]

    def test_the_pool_leaves_room_for_the_loose_files(self):
        """Sixteen packages plus a root-level file: fourteen boxes, the pool and the loose files make fifteen."""
        layout: dict[str, list[str]] = {"src/Program.cs": ["Program"]}
        for index in range(16):
            layout |= project(f"Pkg{index:02d}", 30 + index)
        root, _ = draft(units_from_layout(layout, "csharp"))
        assert len(root.rules) == LIMIT
        assert [rule.name for rule in root.rules if rule.is_fallback_only] == ["Loose files in src"]


class TestDeterminism:
    def test_the_same_names_draft_the_same_tree(self):
        units = units_from_layout(eshop(), "csharp")
        assert draft_root(units, {}).to_dict() == draft_root(list(reversed(units)), {}).to_dict()

    def test_the_same_names_and_links_fold_the_same_tree(self):
        layout = eshop() | project("Tiny.API", 2)
        units = units_from_layout(layout, "csharp")
        paths = sorted(layout)
        links = {(paths[index], paths[-1 - index]): 2 + index % 3 for index in range(len(paths) // 2)}
        forward = draft_root(units, links).to_dict()
        backward = draft_root(list(reversed(units)), dict(reversed(links.items())))
        assert forward == backward.to_dict()

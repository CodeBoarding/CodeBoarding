"""Below the top level: the first split a component's own evidence supports, and when none does."""

from dataclasses import replace
from pathlib import Path

from static_analyzer.clustering.names.replay import replay
import random

from static_analyzer.clustering.names.spec import CALLS, FILES, FOLDERS, NAMES, ScopeSpec
from static_analyzer.clustering.names.inventory import Unit
from static_analyzer.clustering.names.split import Facts, Symbol, fold_undrawn, split_scope
from tests.static_analyzer.names.conftest import unit


def build(files: dict[str, int], links: dict[tuple[str, str], int] | None = None) -> tuple[list[Unit], Facts]:
    """``files``: path -> functions in it (none: one data class). Every symbol calls the next one in
    its file, and each link between two files is one call between their first symbols."""
    units: list[Unit] = []
    file_of: dict[Symbol, str] = {}
    callees: dict[Symbol, list[Symbol]] = {}
    functions: dict[str, int] = {}
    for path, count in files.items():
        stem = Path(path).stem
        names = [("python", f"{stem}.f{i}()") for i in range(count)] or [("python", f"{stem}.Model")]
        for name in names:
            file_of[name] = path
        for a, b in zip(names, names[1:]):
            callees.setdefault(a, []).append(b)
        functions[path] = count
        units.append(unit(path, *(name for _, name in names)))
    first = {u.unit_id: ("python", sorted(u.names)[0]) for u in units}
    for (caller, called), weight in (links or {}).items():
        callees.setdefault(first[caller], []).extend([first[called]] * weight)
    sorted_callees = {symbol: tuple(sorted(targets)) for symbol, targets in callees.items()}
    classes = {path: 1 for path, count in files.items() if not count}
    return units, Facts(functions, file_of, sorted_callees, dict(links or {}), classes)


def names_of(scope: ScopeSpec) -> list[str]:
    return [rule.name for rule in scope.rules]


class TestWhenAComponentStaysClosed:
    def test_a_split_by_files_with_one_substantial_part_is_not_drawn(self):
        """One folder, no families, no calls: the fan is one 20-function file and two of 3."""
        units, facts = build({"lib/engine.py": 20, "lib/opts.py": 3, "lib/consts.py": 3})
        scope = split_scope("1", units, facts)
        assert (
            scope.is_leaf and scope.leaf_reason == "one part: the files split's second-largest child holds 3 functions"
        )

    def test_two_substantial_parts_open_however_few_the_files(self):
        units, facts = build({"lib/http.py": 9, "lib/ws.py": 8})
        scope = split_scope("1", units, facts)
        assert scope.rung == FILES and names_of(scope) == ["http.py", "ws.py"]

    def test_scraps_beside_one_folder_leave_the_other_splits_to_try(self):
        """Two big files in x/ are a fan; a one-function y/ beside them is no folder split."""
        units, facts = build({"x/a.py": 20, "x/b.py": 20})
        assert split_scope("1", units, facts).rung == FILES
        units, facts = build({"x/a.py": 20, "x/b.py": 20, "y/c.py": 1})
        scope = split_scope("1", units, facts)
        assert scope.rung == FILES and not replay(units, scope).unplaced

    def test_one_file_stays_closed_however_large(self):
        """A box is a file or a group of whole files: clusters and incremental updates work per file."""
        scope = split_scope("1", *build({"lib/conn.py": 60}))
        assert scope.is_leaf and scope.leaf_reason == "one file"

    def test_a_component_no_split_holds_for_is_a_leaf_that_says_why(self):
        units, facts = build({f"util/{name}.py": 2 for name in ("alpha", "beta", "gamma", "delta")})
        scope = split_scope("1", units, facts)
        assert scope.is_leaf and scope.leaf_reason == "no split has evidence"


class TestFolders:
    def test_sub_folders_open_however_small_their_parts(self):
        """eShop's Basket.API: five folders of 1 to 7 functions and a Program.cs. The folders are
        the authors' structure, so they open though no part reaches ``PART_FUNCTIONS``."""
        units, facts = build(
            {
                "basket/Grpc/BasketService.cs": 7,
                "basket/Repositories/IBasketRepository.cs": 3,
                "basket/Repositories/RedisBasketRepository.cs": 4,
                "basket/Model/BasketItem.cs": 1,
                "basket/Model/CustomerBasket.cs": 2,
                "basket/Program.cs": 0,
            }
        )
        scope = split_scope("1", units, facts)
        assert scope.rung == FOLDERS
        assert names_of(scope) == ["Grpc/", "Repositories/", "Model/", "files in this folder"]

    def test_one_folder_beside_a_file_with_nothing_to_draw_is_no_folder_split(self):
        """Polly's Reactive/ beside a Program.cs of top-level statements: one part would draw
        nothing, so the folder split would be one child; the files split another way instead."""
        units, facts = build({"app/core/a.py": 10, "app/core/b.py": 10, "app/Program.cs": 0})
        assert split_scope("1", units, facts).rung == FOLDERS, "with Program.cs drawn, two parts"
        facts = replace(facts, classes={})
        scope = split_scope("1", units, facts)
        assert scope.rung == FILES and not replay(units, scope).unplaced

    def test_data_only_folders_open_though_they_weigh_nothing(self):
        """Folders of records or DTOs declare no functions; they still open into their folders."""
        units, facts = build({f"models/{d}/m{i}.cs": 0 for d in ("account", "manage") for i in range(4)})
        scope = split_scope("1", units, facts)
        assert scope.rung == FOLDERS and names_of(scope) == ["account/", "manage/"]

    def test_sub_folders_are_the_children_and_loose_files_their_own(self):
        units, facts = build(
            {"svc/api/a.py": 10, "svc/api/b.py": 10, "svc/db/c.py": 8, "svc/db/d.py": 8, "svc/main.py": 3}
        )
        scope = split_scope("1", units, facts)
        assert scope.rung == FOLDERS
        assert names_of(scope) == ["api/", "db/", "files in this folder"]
        assert [(rule.prefixes, rule.fallback_prefixes) for rule in scope.rules] == [
            ((("svc", "api"),), ()),
            ((("svc", "db"),), ()),
            ((), (("svc",),)),
        ], "the loose files hold every sibling folder, so their folder is only a fallback"
        assert sorted(unit.unit_id for unit in replay(units, scope).members[scope.rules[2].component_id]) == [
            "svc/main.py"
        ]

    def test_a_folder_holding_nearly_everything_is_opened_in_place(self):
        units, facts = build({"p/src/a/x.py": 20, "p/src/b/y.py": 20, "p/tools/t.py": 3})
        assert names_of(split_scope("1", units, facts)) == ["src/a/", "src/b/", "tools/"]

    def test_a_folder_beside_a_sibling_of_types_is_not_opened_in_place(self):
        """eShopOnWeb's BlazorAdmin (most of the functions) beside BlazorShared (records and
        interfaces): counting classes, BlazorAdmin holds no 80%, so the two stay side by side."""
        files = {"web/admin/pages/p.py": 30, "web/admin/services/s.py": 30, "web/shared/models.py": 5}
        units, facts = build(files)
        facts = replace(facts, classes={"web/shared/models.py": 12})
        assert names_of(split_scope("1", units, facts)) == ["admin/", "shared/"]

    def test_a_one_file_folder_of_types_is_a_part_not_a_scrap(self):
        """eShop's WebAppComponents: Catalog/CatalogItem.cs declares four records and no function;
        it is a part of its own, so the folder opens beside Services/."""
        files = {"c/Services/CatalogService.cs": 7, "c/Services/ICatalogService.cs": 6, "c/Catalog/CatalogItem.cs": 0}
        units, facts = build(files)
        facts = replace(facts, classes={"c/Catalog/CatalogItem.cs": 4})
        assert names_of(split_scope("1", units, facts)) == ["Services/", "Catalog/"]

    def test_a_tiny_folder_joins_the_sibling_it_calls_and_follows_it_down(self):
        units, facts = build(
            {"app/svc/a.py": 10, "app/svc/b.py": 10, "app/views/v.py": 10, "app/views/w.py": 10, "app/errors/e.py": 1},
            links={("app/svc/a.py", "app/errors/e.py"): 3},
        )
        scope = fold_undrawn(split_scope("1", units, facts), units, facts)
        assert names_of(scope) == ["svc/", "views/"]
        svc = scope.rules[0]
        assert (svc.prefixes, svc.guests) == ((("app", "svc"),), (("app", "errors"),))
        inside = replay(units, scope).members[svc.component_id]
        child = split_scope(svc.component_id, inside, facts, svc.guests)
        assert child.rung == FILES, "the moved file never makes svc/ look like two folders"
        assert [rule.guests for rule in child.rules] == [(("app", "errors"),), ()], "its folder goes down with it"

    def test_a_tiny_folder_with_no_link_and_no_loose_files_stays_a_box(self):
        """nango's providers/: one-file folders that call nothing are no part of the heaviest sibling."""
        units, facts = build(
            {"app/svc/a.py": 10, "app/svc/b.py": 10, "app/views/v.py": 10, "app/views/w.py": 10, "app/errors/e.py": 1}
        )
        scope = fold_undrawn(split_scope("1", units, facts), units, facts)
        assert names_of(scope) == ["svc/", "views/", "errors/"] and not any(rule.guests for rule in scope.rules)

    def test_a_tiny_folder_with_no_link_joins_the_loose_files_of_the_folder_it_sits_in(self):
        files = {"p/src/a/x.py": 20, "p/src/b/y.py": 20, "p/src/main.py": 3, "p/src/t/z.py": 1, "p/top.py": 1}
        units, facts = build(files)
        scope = fold_undrawn(split_scope("1", units, facts), units, facts)
        assert names_of(scope) == ["src/a/", "src/b/", "files in src/", "files in this folder"]
        assert scope.rules[2].guests == (("p", "src", "t"),)

    def test_a_part_that_draws_nothing_and_links_nowhere_joins_the_loose_files(self):
        """A folder of constants explains nothing the heaviest folder does: it goes where nothing explains."""
        files = {"app/svc/a.py": 10, "app/svc/b.py": 10, "app/views/v.py": 9, "app/main.py": 3}
        units, facts = build(files | {"app/consts/c.py": 0, "app/consts/d.py": 0})
        facts = replace(facts, classes={})
        scope = fold_undrawn(split_scope("1", units, facts), units, facts)
        assert names_of(scope) == ["svc/", "views/", "files in this folder"]
        assert scope.rules[2].guests == (("app", "consts"),)

    def test_two_sibling_folders_with_the_same_name_keep_distinct_labels(self):
        """src/ holds nearly everything, so it opens in place next to x/: its own x/ keeps its path."""
        units, facts = build({"p/src/x/a.py": 40, "p/src/z/c.py": 40, "p/x/b.py": 10})
        assert sorted(names_of(split_scope("1", units, facts))) == ["src/x/", "src/z/", "x/"]


class TestGuests:
    """Files a folder split above moved in from tiny sibling folders follow their links, never shape a split."""

    def test_a_guest_cannot_complete_a_name_family(self):
        own = {f"svc/{p}.py": 10 for p in ("alpha_one", "alpha_two", "alpha_three", "beta_one", "beta_two")}
        units, facts = build(own | {"tools/beta_three.py": 1})
        alone = split_scope("1", *build(own))
        with_guest = split_scope("1", units, facts, guests=(("tools", "beta_three.py"),))
        assert names_of(with_guest) == names_of(alone) + [
            "small files"
        ], "an unlinked guest joins no box it would mislabel"

    def test_a_guest_cannot_lift_a_child_to_the_size_that_opens_the_split(self):
        """A fan of own files of 8 and 7 functions stays closed, whatever a one-function guest beside the 7 adds."""
        units, facts = build({"svc/p.py": 8, "svc/q.py": 7, "tools/t.py": 1}, links={("tools/t.py", "svc/q.py"): 1})
        scope = split_scope("1", units, facts, guests=(("tools", "t.py"),))
        assert scope.is_leaf and scope.leaf_reason.startswith("one part")

    def test_the_guests_of_one_folder_move_together_and_their_folder_with_them(self):
        units, facts = build(
            {"a/x/p.py": 10, "a/x/q.py": 10, "a/y/r.py": 10, "a/y/s.py": 10, "t/u.py": 1, "t/v.py": 1},
            links={("t/u.py", "a/y/r.py"): 2, ("t/v.py", "a/x/p.py"): 1},
        )
        scope = split_scope("1", units, facts, guests=(("t",),))
        holding = [rule for rule in scope.rules if rule.guests]
        assert len(holding) == 1 and holding[0].name == "y/", "the folder moves as one, where most of its links go"
        assert holding[0].guests == (("t",),), "a later file in t/ follows its guests"
        assert not replay(units, scope).unplaced

    def test_a_guest_that_joins_a_tiny_folder_does_not_make_it_a_box(self):
        units, facts = build(
            {"a/x/p.py": 10, "a/x/q.py": 10, "a/y/r.py": 10, "a/y/s.py": 10, "a/t/e.py": 1, "g/h.py": 1},
            links={("g/h.py", "a/t/e.py"): 2, ("a/t/e.py", "a/x/p.py"): 1},
        )
        scope = fold_undrawn(split_scope("1", units, facts, guests=(("g",),)), units, facts)
        assert names_of(scope) == ["x/", "y/"] and scope.rules[0].guests == (("a", "t"), ("g",))

    def test_a_guest_that_draws_does_not_keep_a_part_that_draws_nothing(self):
        units, facts = build(
            {
                "a/x/p.py": 10,
                "a/x/q.py": 10,
                "a/y/r.py": 10,
                "a/y/s.py": 10,
                "a/c/k1.py": 0,
                "a/c/k2.py": 0,
                "g/h.py": 1,
            },
            links={("g/h.py", "a/c/k1.py"): 2},
        )
        facts = replace(facts, classes={})
        scope = fold_undrawn(split_scope("1", units, facts, guests=(("g",),)), units, facts)
        assert names_of(scope) == ["x/", "y/"] and scope.rules[0].guests == (("a", "c"), ("g",))

    def test_a_guest_does_not_decide_where_a_tiny_folder_with_no_link_falls(self):
        units, facts = build(
            {"a/x/p.py": 10, "a/x/q.py": 10, "a/y/r.py": 10, "a/main.py": 3, "a/t/e.py": 1, "0/h.py": 1},
            links={("0/h.py", "a/t/e.py"): 2},
        )
        scope = fold_undrawn(split_scope("1", units, facts, guests=(("0",),)), units, facts)
        assert names_of(scope) == ["x/", "y/", "files in this folder"]
        assert scope.rules[2].guests == (("a", "t"), ("0",))


class TestNamesCallsAndFans:
    def test_a_flat_fan_with_no_calls_groups_its_files_by_name(self):
        units, facts = build(
            {f"conv/{fmt}_{part}.py": 4 for fmt in ("docx", "pdf", "pptx") for part in ("reader", "writer", "util")}
        )
        scope = split_scope("1", units, facts)
        assert scope.rung == NAMES and names_of(scope) == ["docx files", "pdf files", "pptx files"]
        assert scope.rules[0].prefixes == tuple(("conv", f"docx_{p}.py") for p in ("reader", "util", "writer"))

    def test_only_a_word_every_file_carries_is_ignored_so_a_majority_family_still_forms(self):
        """Polly's CircuitBreaker folder: "circuit breaker" is on every file, "syntax" on four of seven."""
        files = {f"cb/{p}circuit_breaker_syntax.py": 4 for p in ("", "advanced_", "async_", "async_advanced_")}
        files |= {f"cb/{p}circuit_breaker_policy.py": 4 for p in ("", "i_", "async_")}
        scope = split_scope("1", *build(files))
        assert scope.rung == NAMES and names_of(scope) == ["syntax files", "policy files"]

    def test_files_that_call_each_other_are_grouped_by_their_calls(self):
        names = ["parse", "token", "lexer", "render", "layout", "paint"]
        files = {f"core/{n}.py": 6 for n in names}
        ring = lambda group: {(f"core/{a}.py", f"core/{b}.py"): 4 for a in group for b in group if a != b}  # noqa: E731
        units, facts = build(files, links=ring(names[:3]) | ring(names[3:]))
        scope = split_scope("1", units, facts)
        assert scope.rung == CALLS
        groups = [sorted(Path(key[-1]).stem for key in rule.prefixes) for rule in scope.rules]
        assert sorted(groups) == [["layout", "paint", "render"], ["lexer", "parse", "token"]]

    def test_a_name_split_whose_heaviest_family_restates_the_folder_gives_calls_no_margin(self):
        """MassTransit's Activities/: "activity files" holds most of it and tells the reader nothing
        the folder does not, so call groups that beat random draw it; elsewhere names keep their margin."""
        ring = lambda folder, group: {  # noqa: E731
            (f"{folder}/{a}.py", f"{folder}/{b}.py"): 4 for a in group for b in group if a != b
        }
        rings = [
            ["execute_activity", "publish_activity", "send_activity"],
            ["retry_activity", "compensate_activity", "fault_activity"],
            ["state_selector", "event_selector", "bus_selector"],
        ]

        def scope_in(folder: str) -> ScopeSpec:
            files = {f"{folder}/{name}.py": 6 for group in rings for name in group}
            links = {pair: w for group in rings for pair, w in ring(folder, group).items()}
            return split_scope("1", *build(files, links=links))

        assert scope_in("activities").rung == CALLS
        workflow = scope_in("workflow")
        assert workflow.rung == NAMES and names_of(workflow) == ["activity files", "selector files"]

    def test_call_groups_must_keep_calls_inside_at_least_lift_min_better_than_random(self):
        """Two call groups of 9 functions each, but more calls cross them than stay inside: their
        lift (about 0.14) is above random and below LIFT_MIN, and with no name split to beat they
        are still not drawn."""
        names = ["parse", "token", "lexer", "render", "layout", "paint"]
        rings = [names[:3], names[3:]]
        links = {(f"core/{a}.py", f"core/{b}.py"): 3 for ring in rings for a in ring for b in ring if a != b}
        links |= {(f"core/{a}.py", f"core/{b}.py"): 4 for a in rings[0] for b in rings[1]}
        scope = split_scope("1", *build({f"core/{n}.py": 3 for n in names}, links=links))
        assert scope.is_leaf and scope.leaf_reason.startswith("one part: the files split")

    def test_a_fan_nothing_else_explains_opens_one_box_per_file(self):
        units, facts = build({f"utils/{name}.py": 20 for name in ("alpha", "beta", "gamma", "delta")})
        scope = split_scope("1", units, facts)
        assert scope.rung == FILES and names_of(scope) == ["alpha.py", "beta.py", "delta.py", "gamma.py"]


def test_call_groups_do_not_depend_on_the_order_the_links_were_recorded_in():
    names = [f"f{i}" for i in range(12)]
    rng = random.Random(171)  # a seed whose split changes if the links are not sorted
    links = {
        (f"core/{a}.py", f"core/{b}.py"): rng.randint(1, 3)
        for a in names
        for b in names
        if a != b and rng.random() < 0.3
    }
    units, facts = build({f"core/{n}.py": 6 for n in names}, links=links)
    shuffled = list(links.items())
    rng.shuffle(shuffled)
    reordered = Facts(facts.functions, facts.file_of, facts.callees, dict(shuffled), facts.classes)
    assert split_scope("1", units, facts).to_dict() == split_scope("1", units, reordered).to_dict()


def test_the_same_names_split_the_same_way():
    units, facts = build(
        {f"conv/{fmt}_{part}.py": 4 for fmt in ("docx", "pdf", "pptx") for part in ("reader", "writer", "util")}
    )
    assert split_scope("1", units, facts).to_dict() == split_scope("1", list(reversed(units)), facts).to_dict()

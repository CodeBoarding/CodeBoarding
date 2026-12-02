# Grouping: the top level from the frontier, every scope below from its own evidence

**Status.** Current design. The top level is the name tree of the September stack (#543 to
#590); every scope below it is split by `split.py` since December 2026. History and the
rejected approaches are in `clustering-ledger.md`.

## 1. What it does

A repository becomes nested components. The top level is drawn once from the directory
tree and folded toward a readable number of boxes. Below it, each component takes the first
split its own evidence supports, in a fixed order with fixed thresholds, and stops when it
is small or nothing supports a split. Every decision is written down as rules (a `TreeSpec`)
and replayed on every later run, so an unchanged file never moves.

## 2. The contract

- **Input.** The call graph's nodes, each with the file it is declared in. A **unit** is a
  file (`inventory.py`): its names, its **position** (directory under the repository root)
  and its **key** (position plus file name).
- **Output.** A `TreeSpec` (`spec.py`), persisted in `analysis.json` metadata as
  `tree_spec`: per scope, ordered `ComponentRule`s, or no rules and a `leaf_reason`.
  A rule owns position prefixes, or keys in a keyed scope (`KEYED_RUNGS`), plus at the top
  level words and a fallback prefix.
- **The one function.** `replay(units, scope) -> Partition` (`replay.py`) assigns every unit
  to one rule: the longest matching prefix, then (top level only) a head-noun-weighted vote
  over the words the rules own, then the longest matching fallback prefix. What no rule
  claims is unplaced and gets a loose-files rule. Drafting, incremental runs and partial
  runs all go through it.
- **Invariants.** A unit's box depends only on its own names and the rules. The graph
  weighs splits and draws arrows; it never places a file at replay time.

## 3. The top level (`root.py`, `frontier.py`)

1. **Frontier.** Walk the directory trie: step through a single child or one holding 80% of
   the units (`NEARLY_ALL`); a node whose children are mostly role-named (`ROLE_SHARE`) is
   transposed onto features recurring under two layers, else drawn layer by layer; every
   other child is a box; one-file children are loose files.
2. **Kinship.** Candidates sharing their distinctive word merge (`Ordering.API` + `OrderProcessor`).
3. **Fold.** Small candidates are placed by their role in the calls (hub, application, helper
   of one sibling, shared by three); over `BUDGET` (9) the smallest joins the sibling holding
   half of its links, never a hub, within `CAP_SHARE`.
4. **Settle.** At least two rules must each hold `max(2, 5%)` of the units (no guard for the
   frontier); past `LIMIT` (15) children the smallest pool into "Other files"; unclaimed
   units get a loose-files rule.

If the frontier gives fewer than two boxes, the same fold runs over the files; failing that
the frontier is one box. (The layer, role and island rungs the top level once also tried are
gone: none of them drew a top level on 45 repositories.) Measured on 45 repositories: the frontier draws 44 top levels, the
files one (markitdown).

## 4. Below the top level (`split.py`)

Each scope takes the first split below that holds, and draws it only when at least two of
its children hold `PART_FUNCTIONS` (8) functions; otherwise it stays closed. There is no
size threshold on the scope itself: a scope of 15 functions or fewer can never show two such
parts, and a scope of any size that splits into one part and scraps stays whole. A scope no
split holds for stays closed too. Sizes are always functions, methods and constructors: a
file holding only types weighs nothing. In C#, Java and TypeScript a folder of interfaces,
records or DTOs therefore never opens on its own (a `models/` with three sub-folders of 20 type
files stays one box); the box still opens when such a folder sits beside code.

| # | Split | Taken when | Rule owns |
|---|---|---|---|
| 1 | Sub-folders | two or more children below the folder the files share, not counting one-file folders of ≤ 2 functions (beside a single folder they are no split, and the splits below are tried); a folder with 80% of the functions is opened in place; a one-file folder with ≤ 2 functions joins the sibling it links to most (or the loose files). Labels are the path below the shared folder, so two folders of one name stay apart | folders |
| 2 | File-name families (first non-role word, or last word; a word every file carries is ignored) | families of two or more files, three on average, holding ≥ 60% of the functions, and calls stay inside them ≥ 0.2 better than random (or, with no telling calls, do not contradict them); the rest is "Other files" | file keys |
| 3 | Groups of files that call each other (Louvain, seed 0, over the links in a fixed order) | they hold ≥ 75% of the functions and keep calls inside at least 0.2 better than random **and** 0.15 better than the best name split; a file no group takes is its own box | file keys |
| 4 | One box per file | a folder nothing above explains, with two or more files of more than 2 functions; a file of ≤ 2 functions joins the file it links to most, or "small files" | file keys |

"Better than random" is the lift: 1 − (share of edges crossing children) / (share a random
split of the same sizes would cross), over calls, inheritance and type references between
the scope's symbols, needing at least 5 edges. Symbols are keyed by language and name, so two
languages' symbols of one name never meet. The lift still counts calls inside one file, which
no split of whole files can cut, so it passes most splits; computing it over cross-file edges
and refitting the thresholds is open.

**Guests.** A folder split moves a tiny folder's file into the sibling it links to most; one
level down, and at every level below, that file is a guest. Guests never shape a split: the
split is chosen and its sizes checked over the scope's own files, then each guest folder joins the child it shares
the most links with (the first, heaviest, child without any) and the child's rule records it.
A scope finds its guests from the stored spec: at the nearest folder split above it, a unit is
at home in the rule whose own folder (its first prefix) is the longest one holding it.

**Never below a file.** A box is a file or a group of whole files. Leaf clusters, component
ownership and incremental updates all work per file, so a split inside one file (by its
classes) would hand one file to several components; it waits until units below the file are
first class.

## 5. Full, incremental, partial

**Full run.** `ClusteringService.build_full_hierarchy` drafts each scope as it materialises
it, and the scope below each component, so `expandable` is a recorded decision. The depth
cap bounds what is materialised, never what a split may do.

**Incremental run.** The stored spec is replayed over the live graph. In a split of folders
(and at the top level) a group of two or more new files leaving every prefix a rule owns
becomes a new rule with a fresh id, and a lone new file goes to the loose files. In a split
that owns files (names, calls, one box per file) a new file no key claims joins the named
child it shares the most links with, whose rule records its key, or else the loose files; the
loose files' fallback never keeps a later new file from its links. A rule that claims
nothing is retired with the scopes below it; a scope the baseline never reached is drafted
now.

**A split left with one part closes.** Whenever a scope is read (an update, an expand on
demand, or a parent checking whether a child opens, at the depth cap too), a split that now
places the files in fewer than two parts is recorded as a leaf. Incremental runs never draft
a scope again, so a closed box does not reopen and a leaf does not split as it grows; only a
full run draws the tree afresh. A baseline whose `tree_spec` is
missing or of another `SPEC_VERSION` (now 5) raises `IncrementalCacheMissingError`, so the
first run after an upgrade is a full one.

**Partial run.** Replay the stored spec for the component's scope, or draft it.

## 6. Evidence (December 2026)

Blind judges compared this split with the previous one (the top-level ladder applied at
every depth, with word votes from every name segment and `LEAF_UNITS = 7`) below a shared
top level: on 10 repositories 42 boxes to 15 (7 ties), and on 5 repositories the rules were
never tuned on 27 to 5 (5 ties), winning all five; the gain is largest at levels 2 and 3.
Separate rounds: splitting a class into method groups was judged useful 3% of the time
(1 of 37). The stop rule on the children replaced one on the scope (at most 15 functions and
7 files) and the 60-function floor for one box per file: on 103 judged boxes it matched the
judges 72% of the time against 63% on repositories it was not fitted on, and where the two
rules differ on 15 repositories judges sided with it 107 to 48. Ignoring only words every
file carries, instead of words on more than half of them, was neutral (12 to 10). Judged and
kept out: the tiny-folder threshold at 8 instead of 2 (55 to 70), trying the next split when
the first fails the test (10 to 13), and the children test instead of the 80% step-through
(4 to 6). Core reproduces the prototype's boxes exactly at the top level (130 of 130) and for
99% below it.
The top level was kept as it was; drawing it with `split.py` too was measured (more boxes,
each inside one of today's) and left for a later decision.

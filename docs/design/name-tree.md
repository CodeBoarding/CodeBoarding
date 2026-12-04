# Grouping: every component, the repository included, split by its own evidence

**Status.** Current design. Every scope is split by `split.py`: below the top level since
December 2026 (#708), and the top level too since the stack on it, which replaced the name
tree of the September stack (#543 to #590). History and the rejected approaches are in
`clustering-ledger.md`.

## 1. What it does

A repository becomes nested components, top down as in C4: the repository is the first
component, and each component, the repository included, takes the first split its own
evidence supports, in a fixed order with fixed thresholds, and stops when nothing supports a
split worth drawing. Every decision is written down as rules (a `TreeSpec`) and replayed on
every later run, so an unchanged file never moves.

## 2. The contract

- **Input.** The call graph's nodes, each with the file it is declared in. A **unit** is a
  file (`inventory.py`): its names, its **position** (directory under the repository root)
  and its **key** (position plus file name).
- **Output.** A `TreeSpec` (`spec.py`), persisted in `analysis.json` metadata as
  `tree_spec`: per scope, ordered `ComponentRule`s, or no rules and a `leaf_reason`.
  A rule owns position prefixes, or keys in a keyed scope (`KEYED_RUNGS`), the guest folders
  it holds, and, for files an update brought that nothing claims, a fallback prefix.
- **The one function.** `replay(units, scope) -> Partition` (`replay.py`) assigns every unit
  to one rule: the longest matching prefix or guest folder, then the longest matching
  fallback prefix. What no rule claims is unplaced and gets a loose-files rule. Drafting,
  incremental runs and partial runs all go through it.
- **Invariants.** A unit's box depends only on its own names and the rules. The graph
  weighs splits and draws arrows; it never places a file at replay time.

## 3. The top level

The repository is split like any component (section 4), with two differences that follow
from it having no parent: it draws whatever split it has, even one with a single part of 8
functions or more (staying closed would leave nothing to show), and with no split at all (one
file, or files with too little in them) it is one box. Its width is the number of folders
where the split lands: nothing folds folders along their links or caps the count.

## 4. The splits (`split.py`)

Each scope takes the first split below that holds. A split into sub-folders is always drawn:
the folders are the structure the repository's authors chose, and the one a reader reshapes
the diagram by, by moving code between them. Any other split is drawn only when at least two of
its children hold `PART_FUNCTIONS` (8) functions; otherwise the scope stays closed, as does a
scope no split holds for. There is no size threshold on the scope itself. Sizes are always
functions, methods and constructors: a file holding only types weighs nothing. That is why the
size check does not apply to folders: in C#, Java and TypeScript a folder of interfaces, records
or DTOs declares no functions (and C# properties and fields are not in the graph at all), yet it
is a part of the code a reader looks for.

| # | Split | Taken when | Size check | Rule owns |
|---|---|---|---|---|
| 1 | Sub-folders | two or more children below the folder the files share, not counting one-file folders of ≤ 2 functions nor parts whose files declare no function, method or class (beside a single folder they are no split, and the splits below are tried); a folder with 80% of the functions is opened in place; a one-file folder with ≤ 2 functions joins the sibling it links to most (or the loose files); among three folders or more, folders whose names start with the same word (of two or more, at least three letters, not in every folder's name) are one child, `Ordering.API` + `Ordering.Domain` + `OrderProcessor`. Labels are the path below the shared folder, so two folders of one name stay apart | none | folders |
| 2 | File-name families (first non-role word, or last word; a word every file carries is ignored) | families of two or more files, three on average, holding ≥ 60% of the functions, and calls stay inside them ≥ 0.2 better than random (or, with no telling calls, do not contradict them); the rest is "Other files" | two children of ≥ 8 functions | file keys |
| 3 | Groups of files that call each other (Louvain, seed 0, over the links in a fixed order) | they hold ≥ 75% of the functions and keep calls inside at least 0.2 better than random **and** 0.15 better than the best name split; a file no group takes is its own box | two children of ≥ 8 functions | file keys |
| 4 | One box per file | a folder nothing above explains, with two or more files of more than 2 functions; a file of ≤ 2 functions joins the file it links to most, or "small files" | two children of ≥ 8 functions | file keys |

**A part that would draw nothing.** A child whose files declare no function, method or class
(a `Program.cs` of top-level statements, a folder of constants) is not a component of its
own: when the scope is read, its files join the drawn sibling they link to most, else the
first, and go down with it. No file of a box goes missing one level below. Such a part never
makes a split on its own: a folder split needs two parts that draw something, and a split an
update leaves with fewer closes, so no box opens into a single child that repeats it.

"Better than random" is the lift: 1 − (share of edges crossing children) / (share a random
split of the same sizes would cross), over calls, inheritance and type references between
the scope's symbols, needing at least 5 edges. Symbols are keyed by language and name, so two
languages' symbols of one name never meet. The lift still counts calls inside one file, which
no split of whole files can cut, so it passes most splits; computing it over cross-file edges
and refitting the thresholds is open.

**Guests.** A folder split moves a tiny folder's file into the sibling it links to most; one
level down, and at every level below, that file is a guest. Guests never shape a split: the
split is chosen and its sizes checked over the scope's own files, then each guest folder joins the child it shares
the most links with (the first, heaviest, child without any). A folder split records guest
folders on the rule apart from the folders it owns (`ComponentRule.guests`); a scope reads its
guests from the rule of the nearest folder split above it.

**Never below a file.** A box is a file or a group of whole files. Leaf clusters, component
ownership and incremental updates all work per file, so a split inside one file (by its
classes) would hand one file to several components; it waits until units below the file are
first class.

## 5. Full, incremental, partial

**Full run.** `ClusteringService.build_full_hierarchy` drafts each scope as it materialises
it, and the scope below each component, so `expandable` is a recorded decision. The depth
cap bounds what is materialised, never what a split may do.

**Incremental run.** The stored spec is replayed over the live graph. In a split of folders
a group of two or more new files leaving every prefix a rule owns
becomes a new rule with a fresh id, and a lone new file goes to the loose files. In a split
that owns files (names, calls, one box per file) a new file no key claims joins the named
child it shares the most links with, whose rule records its key, or else the loose files; the
loose files' fallback never keeps a later new file from its links. A rule that claims
nothing is retired with the scopes below it; a scope the baseline never reached is drafted
now.

**A split left with one part closes.** Whenever a scope below the top level is read (an update, an expand on
demand, or a parent checking whether a child opens, at the depth cap too), a split that now
places the files in fewer than two parts is recorded as a leaf. The top level never closes.
Incremental runs never draft a scope again, so a closed box does not reopen and a leaf does
not split as it grows; only a full run draws the tree afresh. A baseline whose `tree_spec` is
missing or of another `SPEC_VERSION` (now 6) raises `IncrementalCacheMissingError`, so the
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
(4 to 6).

Folders without the size check (4 Dec 2026, 45 repositories). It opens 753 boxes the size check
kept closed (33 at level 1, 187 at 2, 318 at 3, 215 at 4), mostly into two or three folders;
6 get more than 15 children. Box by box, blind judges preferred the folder split to the closed
box 29 to 16 (4 ties), 19 to 4 on boxes of 10 files or more, and 15 to 0 where it shows three or
four folders; on small boxes split in two it is a coin flip (12 to 14). Whole diagrams, ranked
blind on 13 repositories against the size check, main, and folders plus one box per file as a
last resort: it ranked first in 8 (mean rank 1.38), above the size check in 12 of 13 and above
main in 11. Kept out: one box per file as a last resort (the closed box preferred 35 to 5;
"too fine" in 12 of 13 diagrams), a split by themes (words of names and declarations plus links,
Louvain): judges endorsed 32% of its openings, at best 56 to 73% behind a modularity gate, with
split quality 3.2 of 5.

**One process at the top.** On the same 15 repositories, blind judges compared the whole tree
drawn this way with the same splits under the previous top level (frontier, kinship, fold
toward 9 boxes, never more than 15): they preferred this one on 10 repositories, the previous
on 3, with 2 ties, both at the top level and overall (level 2: 10 to 2; levels 3 and 4 mostly
ties). Tried on the way and dropped: families on any shared word (junk such as every `*.API`),
folders grouped by their calls (the top level collapsed to 2 or 3 boxes), and families kept
only when they raise the lift (broke good families, kept the bad one). Core reproduces the
judged prototype's top level exactly on all 15 (178 of 178 boxes) and 99% of level 2 (668 of
674).

**Open.** The losses: Polly's four separately shipped `Polly.*` packages become one family on
their product name; serilog's 15 folders stay a flat list. The top level of hugo has 36 boxes
(previously 14), and of jackson-databind and scrapy 17.

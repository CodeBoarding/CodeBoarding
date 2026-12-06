# Grouping: the top level from the frontier, every scope below from its own evidence

**Status.** Current design. The top level is the name tree of the September stack (#543 to
#590); every scope below it is split by `split.py` since December 2026. History and the
rejected approaches are in `clustering-ledger.md`.

## 1. What it does

A repository becomes nested components. The top level is drawn once from the directory
tree and folded toward a readable number of boxes. Below it, each component takes the first
split its own evidence supports, in a fixed order with fixed thresholds, and stays closed
when nothing supports a split or the split shows fewer than two substantial parts. Every decision is written down as rules (a `TreeSpec`)
and replayed on every later run, so an unchanged file never moves.

## 2. The contract

- **Input.** The call graph's nodes, each with the file it is declared in. A **unit** is a
  file (`inventory.py`): its names, its **position** (directory under the repository root)
  and its **key** (position plus file name).
- **Output.** A `TreeSpec` (`spec.py`), persisted in `analysis.json` metadata as
  `tree_spec`: per scope, ordered `ComponentRule`s, or no rules and a `leaf_reason`.
  A rule owns folder prefixes, or file keys in a keyed scope (`KEYED_RUNGS`); its **guests**
  (folders, or keys of files in a folder that holds other parts, moved in from a part that is
  not drawn); at the top level, words; and fallback prefixes (the loose files' folder).
- **The one function.** `replay(units, scope) -> Partition` (`replay.py`) assigns every unit
  to one rule: the longest prefix or guest key matching the unit's key, then (top level only)
  a head-noun-weighted vote over the words the rules own, then the longest fallback prefix
  matching its folder. An update gives what no rule claims a loose-files rule. Drafting,
  incremental runs and partial runs all go through it, and nothing else places a file.
- **Invariants.** A unit's box depends only on its own names and the rules. The graph
  weighs splits and draws arrows; it never places a file at replay time. Whether a part
  draws something is judged once, when its scope is drafted (`fold_undrawn`): a part
  whose files declare no function, method or class is folded into the part it links to, its
  folders (or its files' keys) that part's guests. A rule claims only what it owns: a folder that holds other
  parts' folders (the loose files') is a fallback, never a prefix.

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

Each scope takes the first split below that holds. A split into sub-folders is always drawn:
the folders are the structure the repository's authors chose, and the one a reader reshapes
the diagram by, by moving code between them. Any other split is drawn only when at least two of
its children hold `PART_FUNCTIONS` (8) functions; otherwise the scope stays closed, as does a
scope no split holds for. There is no size threshold on the scope itself. The size check counts
functions, methods and constructors: a file holding only types weighs nothing in it. That is why
the size check does not apply to folders: in C#, Java and TypeScript a folder of interfaces,
records or DTOs declares no functions (and C# properties and fields are not in the graph at
all), yet it is a part of the code a reader looks for. For the same reason the two folder rules
that weigh a folder, opening one in place and treating a one-file folder as a scrap, count its
classes, interfaces, records and enums as well as its functions.

| # | Split | Taken when | Size check | Rule owns |
|---|---|---|---|---|
| 1 | Sub-folders | two or more children below the folder the files share, counting only parts drawn as their own box (below; the loose files too must be more than one file of ≤ 2 functions and ≤ 2 classes), since beside a single folder the rest is no split and the splits below are tried; a folder with 80% of the functions and classes is opened in place. Labels are the path below the shared folder, so two folders of one name stay apart | none | folders |
| 2 | File-name families (first non-role word, or last word; a word every file carries is ignored) | families of two or more files, three on average, holding ≥ 60% of the functions, and calls stay inside them ≥ 0.2 better than random (or, with no telling calls, do not contradict them); the rest is "Other files" | two children of ≥ 8 functions | file keys |
| 3 | Groups of files that call each other (Louvain, seed 0, over the links in a fixed order) | they hold ≥ 75% of the functions and keep calls inside at least 0.2 better than random **and** 0.15 better than the best name split, unless that split's heaviest family is on a word of the folder it splits ("activity files" in `Activities/` tells the reader nothing the folder does not); a file no group takes is its own box, unless it is not drawn as one (below) | two children of ≥ 8 functions | file keys |
| 4 | One box per file | a folder nothing above explains, with two or more files of more than 2 functions; a file of ≤ 2 functions joins the file it links to most, or "small files" | two children of ≥ 8 functions | file keys |

**A part that is not drawn as its own box.** A child whose files declare no function, method
or class (a `Program.cs` of top-level statements, a folder of constants), or a child of one
file with ≤ 2 functions and ≤ 2 classes, is not a component of its own, unless it is the part
for what nothing explains (the loose files, "Other files", "small files") and declares
something. When the scope is drafted (`fold_undrawn`), it joins the drawn part its files link
to most, else the part for what nothing explains (for loose files, those of the folder its
files sit in), else the first part; a sub-folder that declares something stays a box instead,
since the first part's label would mislead. Its folders (or, for files in a folder that holds
other parts, their keys) become guests of that part. Guests a part already holds count among its
files here. A split left with one part is a leaf.
The stored rules then place those files on every later run, partial runs included, so no file of a box goes missing one level below. A part that stops declaring
anything after an update keeps its rule and its files until the next full run.

**What a link is.** Wherever a file follows its links above, a link is a recorded edge
between two files' symbols: a call, an inheritance or a type reference, counted in either
direction. An import, or a read of a constant, is not one. A module of constants that other
files only import (`infra/constants.py`, read by `static_analyzer/config.py`) therefore has
no links: when its folder splits one box per file it goes to "small files", and as a part
that draws nothing it joins the loose files of its folder, else the first part.

"Better than random" is the lift: 1 − (share of edges crossing children) / (share a random
split of the same sizes would cross), over calls, inheritance and type references between
the scope's symbols, needing at least 5 edges. Symbols are keyed by language and name, so two
languages' symbols of one name never meet. The lift still counts calls inside one file, which
no split of whole files can cut, so it passes most splits; computing it over cross-file edges
and refitting the thresholds is open.

**Guests.** A drafted scope moves a part that is not drawn as its own box into a drawn
sibling, as above. The receiving rule records the folder as a
guest (or, for files in a folder that holds other parts, their keys, so no guest ever claims an
ancestor folder), and the folder's later files follow it. One level down, and at every level
below, a guest stays a guest: the split is chosen and its sizes checked over the scope's own
files, then the files of each guest entry join the child they share the most links with (without any, the
part for what nothing explains: the loose files, "Other files" or "small files", made if
absent in a split by names or files, else the first child), whose rule records the entry. Guests are read from the
scope's own rule, never inferred, so a guest from the parent folder never widens the folder its
host splits.

**Never below a file.** A box is a file or a group of whole files. Leaf clusters, component
ownership and incremental updates all work per file, so a split inside one file (by its
classes) would hand one file to several components; it waits until units below the file are
first class.

## 5. Full, incremental, partial

**Full run.** `ClusteringService.build_full_hierarchy` drafts each scope as it materialises
it, and the scope below each component, so `expandable` is a recorded decision. The depth
cap bounds what is materialised, never what a split may do.

**Incremental run.** The stored spec is replayed over the live graph. In a split of folders
(and at the top level) a group of two or more new files in a folder the baseline did not have,
at least one of which declares something, becomes a new rule with a fresh id; files in a
folder the baseline had stay where its rules or fallbacks put them, so no unchanged file
moves. In a split that owns files (names, calls, one box per file) a new file no key claims
joins the named child it shares the most links with, whose rule records its key, or else the
loose files; the loose files' fallback never keeps a later new file from its links. Whatever
no rule claims, on an update or when a box the update never reached is expanded later, gets
a loose-files rule: no file is dropped. A rule that claims nothing is retired with the scopes
below it; a scope the baseline never reached is drafted now, its guests those its rule names.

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

Folders without the size check (4 Dec 2026, 45 repositories). It opens 753 boxes (752 as implemented) the size check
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

A family that restates its folder (6 Dec 2026, 45 repositories, raised in review on MarkItDown's
`converters/`, where "converter files" holds 18 of 23 files). In 82 boxes the heaviest name
family is on a word of the folder the files share. Letting call groups draw such a box without
the 0.15 margin changes 46 boxes; blind judges, every one of them judged, preferred the call
groups 29 to 17 (6 to 0 where the box had been closed). Kept out: ignoring a word of the folder
everywhere, like a word every file carries. It changed 150 boxes and was a coin flip, 27 to 20 on
48 judged: it won where another family took over (8 to 3) and lost where only one box per file
was left (6 to 9), breaking families such as `Meetings/`' meeting, attendee and term. MarkItDown
itself is unchanged: its call groups hold 58% of the functions, under the 75% they need.

Classes in the folder rules (6 Dec 2026, 45 repositories, raised in review on Spring
Petclinic and eShop's WebAppComponents). Both folder rules weighed functions only, so a folder of
records, interfaces or DTOs counted as nothing. Opening a folder in place now takes 80% of the
functions and classes: 255 folders were opened in place, 19 of them beside siblings holding
over a fifth of the declarations (Umbraco's `Services/` beside `Models/` of 77 files and 79
classes). It changes 28 boxes; blind judges, every one judged, preferred it 20 to 8. A one-file
folder declaring more than two classes is no longer a scrap that follows its links: 53 of 2,321
were, and they kept 14 boxes from opening by folders (eShop's WebAppComponents, whose
`Catalog/CatalogItem.cs` holds four records). It changes 17 boxes, preferred 15 to 1 (1 tie).
Skipping a chain of single folders (`org/springframework/samples/petclinic`) is unchanged: it
loses nothing. Kept out: counting a class like a function everywhere (functions and classes
together ≤ 2 for a scrap), which changes 225 boxes and makes a box of every one-class file.

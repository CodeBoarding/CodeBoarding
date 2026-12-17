"""Static-analysis cache: tagged pkl persistence + in-memory CFG update helpers.

Two layers, both backing the warm-start incremental flow:

* :class:`StaticAnalysisCache` — the on-disk pickle of a prior
  ``StaticAnalysisResults``, paired with a tag file (``static_analysis.sha``)
  that records the engine and language versions it was built with and the source
  state it reflects. The warm start does not gate on the source state: it diffs
  the per-file hashes the pkl itself records.
* :func:`invalidate_files` / :func:`merge_results` — pure in-memory operations
  used by ``update_cfg_for_changed_files``: drop every node/edge/reference
  from a changed file, re-LSP just those files, and merge the fresh state
  back into the kept-from-cache state.
"""

from __future__ import annotations

import copy
import logging
import os
import pickle
import sys
import tempfile
from pathlib import Path
from typing import Any, Collection

from filelock import FileLock

from infra.constants import STATIC_ANALYSIS_PKL, STATIC_ANALYSIS_SHA
from infra.repo_utils.path_utils import to_absolute_path, to_relative_path
from infra.tool_registry import read_manifest
from infra.tool_registry.manifest import recorded_tools
from infra.utils import get_config
from static_analyzer.analysis_result import AnalysisData, InvalidatedAnalysis, InvalidatedEdge, StaticAnalysisResults
from static_analyzer.cfg import CallGraph, EdgeKind, ReferenceEdge
from static_analyzer.engine.adapters import ADAPTER_REGISTRY
from static_analyzer.lsp_client.diagnostics import FileDiagnosticsMap

logger = logging.getLogger(__name__)


# Run-artifact filenames. Stored in ``<repo>/.codeboarding/`` (sibling of
# ``analysis.json``), not under ``cache/`` — losing them costs a full LSP
# re-index, so they're not safe to wipe with the rest of the cache.
STATIC_ANALYSIS_LOCK = "static_analysis.lock"
# The shared static-analysis version: the pickle layout and the engine every language runs on. Bump it when either
# changes what the pkl holds for the same source, with a line saying what changed; a change in one language bumps
# that adapter's ``VERSION`` instead. ``test_tag_version_guard`` fails until one of them moves with the code.
# Older pickles are treated as cache misses and re-run.
# v21: the pkl records each file's content hash, and the tag each language's adapter version.
# v22: symbol spans exclude a following line when the LSP range ends at column zero.
# v23: an override is matched by name and parameter types, so one written with the subclass's type
#      arguments or a renamed parameter is found; caches written before it miss those edges.
STATIC_ANALYSIS_TAG = "v23"


# Put before the key a cache or analysis records for a language its run left out in whole or in part (a server that
# failed). Why a prefix: the result is never today's key, so every reuse decision sends the run to the analyzer, while
# the analyzer reads the key behind it and retries only the projects it lacks when that key has not moved.
FAILED = "failed:"


def static_keys(config_keys: Collection[str]) -> dict[str, str]:
    """What each language's static analysis is built with, by ``lsp_servers`` key: its adapter's ``VERSION``.

    The version moves by hand with any change that can alter what the language's analysis makes of the same tree,
    its server's pin included (``test_tag_version_guard`` fails until it is bumped or the change is confirmed to
    alter nothing), so a server bump that changes no call rebuilds nothing. kotlin-lsp is the exception: a released
    Core installs main's nightly pin at run time, so Kotlin's key is ``<VERSION>+<build>`` with the build
    ``installed.json`` records, and the bare ``VERSION`` before one is installed (``moved_languages`` then compares
    the version alone). A server CodeBoarding does not install (on PATH or under ``--binary-location``) is not
    recorded: ``fresh_analysis`` or ``--force`` covers its upgrade. JavaScript and TypeScript share a key, as they
    share a bucket. Reads no network.
    """
    versions = {cls().config_key: cls.VERSION for cls in ADAPTER_REGISTRY.values()}
    kotlin_build = recorded_tools(read_manifest()).get("kotlin", "") if "kotlin" in config_keys else ""
    return {
        key: f"{versions.get(key)}+{kotlin_build}" if key == "kotlin" and kotlin_build else str(versions.get(key))
        for key in config_keys
    }


def moved_languages(recorded: dict[str, str], languages: Collection[str]) -> set[str]:
    """Of *languages*, the ones today's build would analyse otherwise than *recorded* says: another key, one marked
    ``FAILED``, or none recorded. The one comparison every reuse decision makes."""
    now = static_keys(languages)
    return {key for key in languages if key not in recorded or not _same_key(recorded[key], now[key])}


def _same_key(recorded: str, now: str) -> bool:
    # Why the version alone without a build: a runner that keeps no servers has not installed kotlin-lsp yet.
    return recorded == now or ("+" not in now and recorded.partition("+")[0] == now)


def built_keys(results: StaticAnalysisResults) -> dict[str, str]:
    """What a cache or analysis built from *results* records: each held language's key, marked ``FAILED`` for one its
    run left out in whole or in part. A cache read as it was records what its tag does: today's key for a language
    may lack the kotlin-lsp build a runner that installed nothing cannot know."""
    if results.read_as_is is not None:
        return dict(results.read_as_is)
    built = static_keys(held_languages(results) | results.failed_languages)
    return {key: FAILED + value if key in results.failed_languages else value for key, value in built.items()}


def held_languages(results: StaticAnalysisResults) -> set[str]:
    """The ``lsp_servers`` keys of the languages *results* holds."""
    return {cls().config_key for cls in ADAPTER_REGISTRY.values() if cls().results_language in results.results}


def _tag_keys(lines: list[str]) -> dict[str, str]:
    """The ``<lsp_servers key>=<static key>`` lines between a tag's first line and its SHA."""
    return {key: value for key, _, value in (line.partition("=") for line in lines[1:-1])}


class StaticAnalysisCache:
    """Reader/writer for the persistent static-analysis run artifact.

    Owns ``static_analysis.pkl`` (the relativised ``StaticAnalysisResults``
    pickle) and ``static_analysis.sha`` (a tag file recording what the
    pickle was built with and the source SHA it reflects). The artifact dir is the same directory that
    holds ``analysis.json``; it is *not* the wipeable ``cache/`` dir.
    """

    def __init__(self, artifact_dir: Path, repo_root: Path):
        self.artifact_dir = artifact_dir
        self.repo_root = repo_root.resolve()

    def _to_relative(self, path: str) -> str:
        return to_relative_path(path, self.repo_root)

    def _to_absolute(self, path: str) -> str:
        return to_absolute_path(path, self.repo_root)

    def _relativize(self, result: StaticAnalysisResults) -> StaticAnalysisResults:
        """Return a copy of result with all file paths made repo-relative."""
        portable = copy.copy(result)
        # Drop runtime-only warm-start context before deep-copying/pickling the cache artifact.
        portable.incremental_base_results = None
        portable.rebuilt_languages = frozenset()
        portable.failed_languages = frozenset()
        portable.read_as_is = None
        portable = copy.deepcopy(portable)
        for lang_data in portable.results.values():
            lang_data.visit_paths(self._to_relative)
        portable.diagnostics = {
            lang: {self._to_relative(fp): diags for fp, diags in file_map.items()}
            for lang, file_map in portable.diagnostics.items()
        }
        return portable

    def _absolutize(self, result: StaticAnalysisResults) -> StaticAnalysisResults:
        """Expand all repo-relative file paths in result to absolute paths."""
        for lang_data in result.results.values():
            lang_data.visit_paths(self._to_absolute)
        result.diagnostics = {
            lang: {self._to_absolute(fp): diags for fp, diags in file_map.items()}
            for lang, file_map in result.diagnostics.items()
        }
        return result

    @property
    def pkl_path(self) -> Path:
        return self.artifact_dir / STATIC_ANALYSIS_PKL

    @property
    def sha_path(self) -> Path:
        return self.artifact_dir / STATIC_ANALYSIS_SHA

    @property
    def lock_path(self) -> Path:
        return self.artifact_dir / STATIC_ANALYSIS_LOCK

    def load(self) -> tuple[StaticAnalysisResults, str, dict[str, str]] | None:
        """The pkl with its source SHA and the static keys it was built with.

        ``None`` when either file is absent or unreadable, or the tag names another ``STATIC_ANALYSIS_TAG``. The tag
        is ``<STATIC_ANALYSIS_TAG>\\n``, then a ``<lsp_servers key>=<static key>\\n`` line per language (see
        ``static_keys``), then ``<sha>\\n``.
        """
        if not self.artifact_dir.exists():
            return None
        with FileLock(self.lock_path, timeout=30):
            lines = self._tag()
            if lines is None:
                return None
            try:
                with open(self.pkl_path, "rb") as f:
                    result = self._absolutize(pickle.load(f))
            except Exception as e:
                logger.warning(f"Failed to load static analysis cache: {e}")
                return None
        logger.info(f"Loaded static analysis from cache: {self.pkl_path}")
        return result, lines[-1], _tag_keys(lines)

    def source_sha(self) -> str | None:
        """The source SHA the tag records, without loading the pkl; ``None`` when there is no pkl of this tag."""
        lines = self._tag() if self.pkl_path.exists() else None
        return None if lines is None else lines[-1]

    def keys(self) -> dict[str, str] | None:
        """The static keys the pkl was built with, from its tag alone; ``None`` when there is no pkl of this tag."""
        if not self.pkl_path.exists():
            return None
        lines = self._tag()
        return None if lines is None else _tag_keys(lines)

    def _tag(self) -> list[str] | None:
        """The tag's lines; ``None`` when it is absent, unreadable or names another ``STATIC_ANALYSIS_TAG``."""
        try:
            lines = [line.strip() for line in self.sha_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        except OSError:
            return None
        if len(lines) < 2 or lines[0] != STATIC_ANALYSIS_TAG:
            logger.info(f"Static analysis tag {lines[:1]} is not {STATIC_ANALYSIS_TAG}; treating as cache miss")
            return None
        return lines

    def save(self, result: StaticAnalysisResults, source_sha: str) -> None:
        """Save the result with repo-relative paths and a sibling tag.

        ``source_sha`` is the canonical identifier of the source state this
        pickle reflects (e.g. a git tree SHA over HEAD + dirty overlay). The tag
        records it with the static keys of the languages the result holds.
        """
        if not source_sha:
            raise ValueError("source_sha must be non-empty")
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        keys = "".join(f"{key}={value}\n" for key, value in sorted(built_keys(result).items()))

        with FileLock(self.lock_path, timeout=30):
            portable = self._relativize(result)
            data = pickle.dumps(portable)
            size_mb = sys.getsizeof(data) / (1024 * 1024)
            logger.info(f"Static analysis cache size: {size_mb:.2f} MB")

            temp_fd, temp_path = tempfile.mkstemp(dir=self.artifact_dir, suffix=".pkl.tmp")
            try:
                with open(temp_fd, "wb") as f:
                    f.write(data)
                    # Ensure bytes are durable before the atomic replace.
                    f.flush()
                    os.fsync(f.fileno())
                Path(temp_path).replace(self.pkl_path)
                logger.info(f"Saved static analysis to cache: {self.pkl_path}")
            except Exception as e:
                Path(temp_path).unlink(missing_ok=True)
                logger.warning(f"Failed to save static analysis cache: {e}")
                return

            # Write the sibling tag last so a partially-written pkl never gets a
            # stamp; readers that miss the tag treat it as no-cache.
            tag_text = f"{STATIC_ANALYSIS_TAG}\n{keys}{source_sha}\n"
            tag_fd, tag_tmp = tempfile.mkstemp(dir=self.artifact_dir, suffix=".sha.tmp")
            try:
                with open(tag_fd, "w", encoding="utf-8", newline="\n") as f:
                    f.write(tag_text)
                    f.flush()
                    os.fsync(f.fileno())
                Path(tag_tmp).replace(self.sha_path)
            except Exception as e:
                Path(tag_tmp).unlink(missing_ok=True)
                # Drop any old tag rather than pair it with the new pkl.
                self.sha_path.unlink(missing_ok=True)
                logger.warning(f"Failed to write the tag, dropped the stale one to avoid a mismatch: {e}")


def invalidate_files(analysis_result: dict[str, Any], changed_files: set[Path]) -> InvalidatedAnalysis:
    """Return a copy of *analysis_result* with every entry from *changed_files* removed.

    Drops nodes whose ``file_path`` is in the change set, cascades edges that
    reference dropped nodes, remembers cross-boundary edges for later LSP
    validation, drops class hierarchies and references from the same files,
    prunes package relations to surviving files, and filters ``source_files`` /
    ``diagnostics`` accordingly. Raises ``ValueError`` if the result has
    dangling edges or references after filtering.
    """
    changed_file_strs = {str(path) for path in changed_files}

    cached = AnalysisData.from_dict(analysis_result)
    call_graph = cached.call_graph
    # Edges spanning the change boundary: exactly one endpoint moved, so the filter below
    # drops them and they need LSP re-validation before they can be restored.
    invalidated_edges: list[InvalidatedEdge] = [
        (edge.get_source(), edge.get_destination(), edge.src_node, edge.dst_node, edge.call_sites)
        for edge in call_graph.edges
        if (edge.src_node.file_path in changed_file_strs) != (edge.dst_node.file_path in changed_file_strs)
    ]
    filtered_cg = call_graph.filter(lambda node: node.file_path not in changed_file_strs)

    diagnostics = None
    if cached.diagnostics is not None:
        diagnostics = {fp: diags for fp, diags in cached.diagnostics.items() if fp not in changed_file_strs}

    class_hierarchies = {
        class_name: class_info.copy()
        for class_name, class_info in cached.class_hierarchies.items()
        if class_info.get("file_path", "") not in changed_file_strs
    }

    package_relations: dict[str, Any] = {}
    for package_name, package_info in cached.package_relations.items():
        remaining_files = [f for f in package_info.get("files", []) if f not in changed_file_strs]
        if remaining_files:
            package_relations[package_name] = {**package_info, "files": remaining_files}

    references = [ref for ref in cached.references if ref.file_path not in changed_file_strs]
    source_files = [file_path for file_path in cached.source_files if str(file_path) not in changed_file_strs]

    updated_result = AnalysisData(
        call_graph=filtered_cg,
        class_hierarchies=class_hierarchies,
        package_relations=package_relations,
        references=references,
        source_files=source_files,
        diagnostics=diagnostics,
    )

    _validate_no_dangling_references(updated_result)

    logger.info(
        f"Invalidated {len(changed_files)} files: kept {len(filtered_cg.nodes)} nodes, "
        f"{len(filtered_cg.edges)} edges, {len(updated_result.references)} references"
    )
    return InvalidatedAnalysis(updated_result, invalidated_edges, changed_file_strs)


def merge_results(
    cached_result: AnalysisData,
    new_result: dict[str, Any],
) -> AnalysisData:
    """Union ``cached_result`` (post-invalidation) with ``new_result`` (fresh re-LSP).

    For overlapping keys (same file appearing in both), the new result wins
    for class hierarchies, packages, references, and diagnostics. Call-graph
    nodes from both sides merge; edges from either side that reference
    nodes present in the merged graph are kept.
    """
    new = AnalysisData.from_dict(new_result)
    new_file_paths = {str(path) for path in new.source_files}
    cached_diagnostics = cached_result.diagnostics or {}
    new_diagnostics = new.diagnostics or {}
    merged_diagnostics: FileDiagnosticsMap = {
        fp: diags for fp, diags in cached_diagnostics.items() if fp not in new_file_paths
    }
    merged_diagnostics.update(new_diagnostics)

    merged_call_graph = cached_result.call_graph.union(new.call_graph)
    merged_class_hierarchies = _rederive_subclasses({**cached_result.class_hierarchies, **new.class_hierarchies})
    # A warm-start re-LSPs only changed files, so a changed subclass whose superclass lives in
    # an unchanged file emits no INHERITS edge during conversion (the superclass wasn't in that
    # partial graph). Re-derive INHERITS from the merged hierarchy against the merged node set so
    # the cross-file link is restored — otherwise incremental clustering loses class cohesion.
    _rederive_inherits_edges(merged_call_graph, merged_class_hierarchies)

    merged = AnalysisData(
        call_graph=merged_call_graph,
        class_hierarchies=merged_class_hierarchies,
        package_relations={**cached_result.package_relations, **new.package_relations},
        references=[ref for ref in cached_result.references if ref.file_path not in new_file_paths] + new.references,
        source_files=[path for path in cached_result.source_files if str(path) not in new_file_paths]
        + new.source_files,
        diagnostics=merged_diagnostics or None,
    )
    return merged


def _rederive_subclasses(class_hierarchies: dict[str, Any]) -> dict[str, Any]:
    """Rebuild every ``subclasses`` list from the merged ``superclasses`` lists.

    Why: each run fills ``superclasses`` only for the classes it rebuilds, so a changed class's
    fresh empty ``subclasses`` list would replace the cached one naming its unchanged children.
    """
    subclasses: dict[str, list[str]] = {class_name: [] for class_name in class_hierarchies}
    for child in sorted(class_hierarchies):
        # Each child is visited once, so deduplicating its own bases keeps every list free of repeats
        # without scanning the siblings already collected.
        for superclass in dict.fromkeys(class_hierarchies[child].get("superclasses") or []):
            if superclass in subclasses:
                subclasses[superclass].append(child)
    return {
        class_name: {**info, "subclasses": subclasses[class_name]} for class_name, info in class_hierarchies.items()
    }


def _rederive_inherits_edges(call_graph: CallGraph, class_hierarchies: dict[str, Any]) -> None:
    """Add any missing INHERITS edge from the merged hierarchy, endpoints permitting.

    ``add_reference_edge`` only records an edge when both endpoints are live nodes, so a
    cross-file superclass now present in the merged graph gets its link; existing edges are
    skipped to avoid duplicates.
    """
    existing = {(ref.src, ref.dst) for ref in call_graph.reference_edges if ref.kind is EdgeKind.INHERITS}
    for child, info in class_hierarchies.items():
        for superclass in info.get("superclasses", []):
            if (child, superclass) not in existing:
                call_graph.add_reference_edge(ReferenceEdge(child, superclass, EdgeKind.INHERITS))


def _validate_no_dangling_references(analysis_result: AnalysisData) -> None:
    """Sanity-check: every edge reaches existing nodes, every reference / class /
    package points at a file in ``source_files``. Raises on violations."""
    call_graph = analysis_result.call_graph
    existing_nodes = set(call_graph.nodes.keys())
    source_file_strs = {str(path) for path in analysis_result.source_files}
    errors: list[str] = []

    for edge in call_graph.edges:
        src_name = edge.get_source()
        dst_name = edge.get_destination()
        if src_name not in existing_nodes:
            errors.append(f"Edge source '{src_name}' references non-existent node")
        if dst_name not in existing_nodes:
            errors.append(f"Edge destination '{dst_name}' references non-existent node")

    for ref in analysis_result.references:
        if ref.file_path not in source_file_strs:
            errors.append(f"Reference '{ref.fully_qualified_name}' from '{ref.file_path}' references non-existent file")

    for class_name, class_info in analysis_result.class_hierarchies.items():
        class_file_path = class_info.get("file_path", "")
        if class_file_path and class_file_path not in source_file_strs:
            errors.append(f"Class hierarchy '{class_name}' references non-existent file '{class_file_path}'")

    for package_name, package_info in analysis_result.package_relations.items():
        for package_file in package_info.get("files", []):
            if package_file not in source_file_strs:
                errors.append(f"Package '{package_name}' references non-existent file '{package_file}'")

    if errors:
        msg = "Dangling references after file invalidation:\n" + "\n".join(f"  - {e}" for e in errors)
        logger.error(msg)
        raise ValueError(msg)

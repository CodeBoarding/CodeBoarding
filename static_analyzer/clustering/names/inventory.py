"""Units: the files the names partition.

A unit is one file: the qualified names the engine declared in it. Its *position* is the
file's directory under the repository root, the same for every language and every engine,
whatever an adapter chose to call a symbol. Its *key* is the position plus the file's stem: what a rule
owns to claim this file and not a sibling in the same directory.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from infra.repo_utils.path_utils import normalize_repo_path
from static_analyzer.cfg import CallGraph

PROJECT_MANIFESTS = (
    "package.json",
    "pyproject.toml",
    "setup.py",
    "go.mod",
    "Cargo.toml",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "composer.json",
)
"""Files that make a directory a project of its own; a ``.csproj`` or ``.fsproj`` does too."""


@dataclass(frozen=True)
class Unit:
    """One file's declarations. ``unit_id`` is the engine's path, used only as an identity."""

    unit_id: str
    language: str
    names: tuple[str, ...]
    position: tuple[str, ...]
    key: tuple[str, ...]
    """``position`` plus the file's name, so a file and a directory of the same name stay apart."""
    project: tuple[str, ...] | None = None
    """The nearest directory above the file holding a project manifest, when there is one: a unit
    a reader separated on purpose."""


def units_from_graph(graph: CallGraph, language: str, repo_dir: Path | None = None) -> list[Unit]:
    """One unit per file, positioned by its directory under ``repo_dir``.

    ``repo_dir`` is required when the graph carries absolute paths; a relative path is taken
    as already repository-relative.
    """
    by_file: dict[str, list[str]] = {}
    for qualified_name, node in graph.nodes.items():
        if node.file_path:
            by_file.setdefault(node.file_path, []).append(qualified_name)
    units: list[Unit] = []
    projects: dict[tuple[str, ...], tuple[str, ...] | None] = {}
    for file_path, names in sorted(by_file.items()):
        if Path(file_path).is_absolute() and repo_dir is None:
            raise ValueError(f"{file_path} is absolute and no repository root was given to position it")
        relative = Path(normalize_repo_path(file_path, repo_dir))
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"{file_path} lies outside the repository root {repo_dir}")
        position = relative.parent.parts
        if position == (".",):
            position = ()
        if position not in projects:
            projects[position] = _project_root(repo_dir, position) if repo_dir is not None else None
        units.append(
            Unit(file_path, language, tuple(sorted(names)), position, position + (relative.name,), projects[position])
        )
    return units


def units_from_graphs(graphs: Mapping[str, CallGraph], repo_dir: Path | None = None) -> list[Unit]:
    units: list[Unit] = []
    for language in sorted(graphs):
        units.extend(units_from_graph(graphs[language], language, repo_dir))
    return units


def common_prefix(units: Iterable[Unit]) -> tuple[str, ...]:
    """The directory every unit sits under."""
    shared: list[str] = []
    for parts in zip(*(unit.position for unit in units)):
        if len(set(parts)) != 1:
            break
        shared.append(parts[0])
    return tuple(shared)


def _project_root(repo_dir: Path, position: tuple[str, ...]) -> tuple[str, ...] | None:
    """The nearest directory at or above ``position`` that holds a manifest; the repository root does not count."""
    for depth in range(len(position), 0, -1):
        if _is_project_root(repo_dir / Path(*position[:depth])):
            return position[:depth]
    return None


def _is_project_root(directory: Path) -> bool:
    if any((directory / manifest).is_file() for manifest in PROJECT_MANIFESTS):
        return True
    try:
        return any(entry.suffix in (".csproj", ".fsproj") for entry in directory.iterdir())
    except OSError:
        return False

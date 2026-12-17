"""Every stage's version moves with the sources that decide what the stage makes of the same input.

Why: a run reuses each stage whose recorded version still holds (``update_analysis``), and a warm start re-analyses
only the files whose hash moved, so a change that ships without its bump leaves every unchanged file or component
with the old result, unnoticed. Each test holds the version and the digest of its sources it was last bumped (or
confirmed) for:

- the shared static analysis (``STATIC_ANALYSIS_TAG``): the engine every language runs on, and the helpers that
  decide which files it reads and how it names them;
- each language (its adapter's ``VERSION``): the adapter, its language's scanners, its server's command line and
  settings, and the server's pin in ``infra/tool_registry/``. A server bump whose language tests show the same calls
  updates the digest alone, and no analysis is rebuilt. Not kotlin-lsp's nightly pin: its installed build is in
  Kotlin's static key, so a nightly bump PR passes here and rebuilds Kotlin alone where the new build is installed;
- the grouping (``GROUPING_VERSION``): ``static_analyzer/clustering/``, the component ids, how the arrows between
  components are drawn from the call graph, and the packages ``uv.lock`` pins;
- the writer (``OUTPUT_VERSION``): the analysis.json model, reader and writer, ``health/`` and ``output_generators/``.

Every file git tracks under those paths counts, Python by what it runs and any other file whole.

The LLM stage (``LLM_VERSION``) is bumped by hand: prompts change too often for a digest to say which change matters.
"""

import ast
import hashlib
import importlib.metadata
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from diagram_analysis import analysis_json
from infra import constants
from infra.tool_registry import TOOL_REGISTRY, tool_fingerprint
from static_analyzer import analysis_cache, clustering
from static_analyzer.engine.adapters import ADAPTER_REGISTRY

REPOSITORY = Path(analysis_cache.__file__).parents[1]
SERVER_SETTINGS = "infra/vscode_constants.py"
ADAPTERS = "static_analyzer/engine/adapters/"
LANGUAGE_FILES = {
    "cpp": (f"{ADAPTERS}cpp_adapter.py", "static_analyzer/engine/cpp_templates.py"),
    "csharp": (
        f"{ADAPTERS}csharp_adapter.py",
        "static_analyzer/csharp_config_scanner.py",
        "static_analyzer/dotnet_sdk.py",
        "static_analyzer/dotnet_solution.py",
    ),
    "dart": (f"{ADAPTERS}dart_adapter.py",),
    "go": (f"{ADAPTERS}go_adapter.py",),
    "java": (
        f"{ADAPTERS}java_adapter.py",
        "static_analyzer/java_config_scanner.py",
        "static_analyzer/java_utils.py",
        "infra/tool_registry/java.py",
    ),
    "kotlin": (f"{ADAPTERS}kotlin_adapter.py", "infra/tool_registry/grammars.py"),
    "php": (f"{ADAPTERS}php_adapter.py",),
    "python": (f"{ADAPTERS}python_adapter.py",),
    "rust": (f"{ADAPTERS}rust_adapter.py",),
    "typescript": (
        f"{ADAPTERS}typescript_adapter.py",
        "static_analyzer/typescript_config_scanner.py",
        "static_analyzer/typescript_workspace.py",
        "static_analyzer/typescript_plugin/",
    ),
}
# Not the shared engine: the grouping has its own version; progress lines, memory readings and exception types cannot
# change a node, an edge or a diagnostic; ``servers`` holds downloaded language servers in an older install.
NOT_ENGINE = (
    "static_analyzer/clustering/",
    "static_analyzer/servers/",
    "static_analyzer/engine/progress.py",
    "static_analyzer/engine/process_memory.py",
    "static_analyzer/exceptions.py",
    "static_analyzer/engine/adapters/__init__.py",
)
# The helpers outside ``static_analyzer/`` that decide which files the engine reads and how it names their paths.
ENGINE_HELPERS = ("infra/repo_utils/ignore.py", "infra/repo_utils/path_utils.py")
# The arrows are drawn from the call graph between groups, so how they are built is the grouping's too.
GROUPING_FILES = (
    "static_analyzer/clustering/",
    "infra/clustering_ids.py",
    "diagram_analysis/cluster_relations.py",
    "diagram_analysis/reference_resolver.py",
    "uv.lock",
)
OUTPUT_FILES = (
    "diagram_analysis/analysis_json.py",
    "diagram_analysis/io_utils.py",
    "agents/agent_responses.py",
    "infra/analysis_format.py",
    "health/",
    "output_generators/",
)

# The version, and the digest of its sources it was last bumped (or confirmed) for.
SHARED = ("v22", "2d1e2da649c6b4e4257ef75931066c5590a7c7583e9cbaf08301cc752fa2571e")
LANGUAGES = {
    "cpp": (1, "fc73f91fb1fd532c65ad4946bc88d83f9b7fb286522d8ca8a7a9c4f84df69eeb"),
    "csharp": (1, "4c57a4fabea9cb44900e8383850956967bf9bd12d3f065af42d2e8c11c1a78a9"),
    "dart": (1, "0274fec3aa1400122685107da66506bc2b59b1797a0df2ee8c8820d78ee14f78"),
    "go": (1, "b52e300d02e1975983cbebd0ebe3ab317074b5a79794526f8c25082781c478b2"),
    "java": (1, "2284a1a1ca25cd2e72aaf7e23e2339d397e63f4160bccad9137046729f746557"),
    "kotlin": (1, "05290c4edb0d10bd9126a35c08e10c2c42af9aaa3ef4bd00bd6eb2cb2a5ca13e"),
    "php": (1, "a726caae2efe064cc8a0fc43cad5652903545581b8645b4e196e5da0bad7a2f5"),
    "python": (1, "315523bd03ed6072c12207301578a62c528adffb05965705fb3b7d99afa408d4"),
    "rust": (1, "efac0ef5482aa5e44693cebf2c9d77988950dc11c2e36fb144c56622c93dee5c"),
    "typescript": (1, "54f92f95dd83890edae1d833094546d30be2dd727c6bc789d6cdc99a38c8e6d4"),
}
GROUPING = (1, "b8fbb6944b35e42ca23cd9a5adc1f18499792dcdc64656c2c714a5a9ac820db0")
OUTPUT = (1, "31bb4ab53616eb162d48dba5f7f44570c78091ee7d066aca0db5e35f2a7e0b40")

BUMP = (
    "{what} changed. If the change can alter what that stage makes of the same input, bump {version} (with a line "
    "saying what changed) and put the new version and digest here; if it cannot (a log line, a rename with no "
    "effect on output), update the digest alone."
)


# uv.lock also records the project's own version, which every release moves; only the packages it pins count.
OWN_VERSION = re.compile(rb'(?m)^(name = "codeboarding"\nversion = )"[^"]*"(?=\nsource = \{ editable = "\." \})')


def _code(path: Path) -> bytes:
    """What a source file runs: a Python module without its comments, layout and docstrings; ``uv.lock`` without
    the project's own version; any other file whole."""
    if path.name == "uv.lock":
        return OWN_VERSION.sub(rb'\1""', path.read_bytes())
    if path.suffix != ".py":
        return path.read_bytes()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                node.body = node.body[1:] or [ast.Pass()]
    return ast.unparse(tree).encode()


def _files(repository: Path, sources: tuple[str, ...]) -> list[str]:
    """The files under *sources* git tracks, so a stray untracked file cannot move a digest.

    Outside a checkout (an installed package), the files the package ships.
    """
    try:
        listed = subprocess.run(
            ["git", "ls-files", "-z", "--", *sources], cwd=repository, capture_output=True, check=True, text=True
        ).stdout.split("\0")
    except (OSError, subprocess.CalledProcessError):
        listed = [path.as_posix() for path in importlib.metadata.files("codeboarding") or [] if path.suffix != ".pyc"]
    return sorted(name for name in listed if name.startswith(sources))


def _server_settings(repository: Path, key: str) -> bytes:
    """The ``lsp_servers`` entry of one language in ``VSCODE_CONFIG``: its server's command line and settings."""
    tree = ast.parse((repository / SERVER_SETTINGS).read_text(encoding="utf-8"))
    config = next(
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(getattr(target, "id", None) == "VSCODE_CONFIG" for target in node.targets)
    )
    assert isinstance(config, ast.Dict)
    servers = next(
        value
        for name, value in zip(config.keys, config.values)
        if isinstance(name, ast.Constant) and name.value == "lsp_servers"
    )
    assert isinstance(servers, ast.Dict)
    # A key spelled as a constant of infra.constants, such as DART_LANGUAGE_KEY, reads as its value.
    return next(
        ast.unparse(value)
        for name, value in zip(servers.keys, servers.values)
        if name is not None
        and (name.value if isinstance(name, ast.Constant) else getattr(constants, ast.unparse(name))) == key
    ).encode()


def _digest(repository: Path, names: list[str], extra: bytes = b"") -> str:
    digest = hashlib.sha256()
    for name in names:
        digest.update(name.encode() + b"\0" + _code(repository / name) + b"\0")
    digest.update(extra)
    return digest.hexdigest()


def _shared_digest(repository: Path) -> str:
    per_language = tuple(path for paths in LANGUAGE_FILES.values() for path in paths)
    names = _files(repository, ("static_analyzer/", *ENGINE_HELPERS))
    return _digest(repository, [name for name in names if not name.startswith(NOT_ENGINE + per_language)])


def _server_pin(key: str) -> bytes:
    """What CodeBoarding installs a language's server from; none for a server it does not install (Dart's comes with
    the SDK). Not kotlin-lsp's: its pin moves nightly on main and a released Core installs it at run time, so the
    installed build is part of Kotlin's static key instead (``static_keys``)."""
    return "".join(tool_fingerprint(dep) for dep in TOOL_REGISTRY if dep.key == key and key != "kotlin").encode()


def _language_digest(repository: Path, key: str) -> str:
    return _digest(
        repository, _files(repository, LANGUAGE_FILES[key]), _server_settings(repository, key) + _server_pin(key)
    )


def test_the_shared_engine_matches_the_static_analysis_tag() -> None:
    assert (analysis_cache.STATIC_ANALYSIS_TAG, _shared_digest(REPOSITORY)) == SHARED, BUMP.format(
        what="The shared static-analysis engine",
        version="STATIC_ANALYSIS_TAG in static_analyzer/analysis_cache.py",
    )


@pytest.mark.parametrize("key", sorted(LANGUAGE_FILES))
def test_each_language_matches_its_adapter_version(key: str) -> None:
    [version] = {cls.VERSION for cls in ADAPTER_REGISTRY.values() if cls().config_key == key}
    assert (version, _language_digest(REPOSITORY, key)) == LANGUAGES[key], BUMP.format(
        what=f"The {key} adapter, its scanners or its server settings", version="that adapter's VERSION"
    )


def test_the_grouping_matches_its_version() -> None:
    digest = _digest(REPOSITORY, _files(REPOSITORY, GROUPING_FILES))
    assert (clustering.GROUPING_VERSION, digest) == GROUPING, BUMP.format(
        what="The grouping or a package uv.lock pins", version="GROUPING_VERSION in static_analyzer/clustering/"
    )


def test_the_writer_matches_its_version() -> None:
    digest = _digest(REPOSITORY, _files(REPOSITORY, OUTPUT_FILES))
    assert (analysis_json.OUTPUT_VERSION, digest) == OUTPUT, BUMP.format(
        what="The writer", version="OUTPUT_VERSION in diagram_analysis/analysis_json.py"
    )


def test_every_language_has_its_digest() -> None:
    assert set(LANGUAGE_FILES) == {cls().config_key for cls in ADAPTER_REGISTRY.values()} == set(LANGUAGES)


def test_a_server_setting_moves_its_language_alone_and_an_untracked_file_moves_nothing(tmp_path: Path) -> None:
    per_language = tuple(path for paths in LANGUAGE_FILES.values() for path in paths)
    for name in _files(REPOSITORY, ("static_analyzer/", *ENGINE_HELPERS, *per_language)):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPOSITORY / name, tmp_path / name)
    (tmp_path / SERVER_SETTINGS).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REPOSITORY / SERVER_SETTINGS, tmp_path / SERVER_SETTINGS)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    before = {key: _language_digest(tmp_path, key) for key in LANGUAGE_FILES}
    shared = _shared_digest(tmp_path)
    assert (before, shared) == (
        {key: _language_digest(REPOSITORY, key) for key in LANGUAGE_FILES},
        _shared_digest(REPOSITORY),
    )

    (tmp_path / "static_analyzer/scratch.py").write_text("ANYTHING = 1\n", encoding="utf-8")
    assert _shared_digest(tmp_path) == shared

    settings = tmp_path / SERVER_SETTINGS
    text = settings.read_text(encoding="utf-8")
    settings.write_text(text.replace('"pyright-langserver"', '"pyright-langserver-9"', 1), encoding="utf-8")
    assert settings.read_text(encoding="utf-8") != text
    after = {key: _language_digest(tmp_path, key) for key in LANGUAGE_FILES}
    assert {key for key in LANGUAGE_FILES if after[key] != before[key]} == {"python"}
    assert _shared_digest(tmp_path) == shared

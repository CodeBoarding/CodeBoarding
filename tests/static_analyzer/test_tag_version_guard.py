"""Every stage's version moves with the sources that decide what the stage makes of the same input.

Why: a run reuses each stage whose recorded version still holds (``update_analysis``), and a warm start re-analyses
only the files whose hash moved, so a change that ships without its bump leaves every unchanged file or component
with the old result, unnoticed. Each test holds the version and the digest of its sources it was last bumped (or
confirmed) for:

- the shared static analysis (``STATIC_ANALYSIS_TAG``): the engine every language runs on, and the helpers that
  decide which files it reads and how it names them;
- each language (its adapter's ``VERSION``): the adapter, its language's scanners and its server's command line and
  settings. Its server needs no bump: the key records the pin ``infra/tool_registry/registry.py`` installs;
- the grouping (``GROUPING_VERSION``): ``static_analyzer/clustering/``, the component ids and the packages
  ``uv.lock`` pins;
- the writer (``OUTPUT_VERSION``): the analysis.json model, reader and writer, ``health/`` and ``output_generators/``.

Every file git tracks under those paths counts, Python by what it runs and any other file whole.

The LLM stage (``LLM_VERSION``) is bumped by hand: prompts change too often for a digest to say which change matters.
"""

import ast
import hashlib
import importlib.metadata
import shutil
import subprocess
from pathlib import Path

import pytest

from diagram_analysis import analysis_json
from infra import constants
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
GROUPING_FILES = ("static_analyzer/clustering/", "infra/clustering_ids.py", "uv.lock")
OUTPUT_FILES = (
    "diagram_analysis/analysis_json.py",
    "diagram_analysis/io_utils.py",
    "agents/agent_responses.py",
    "infra/analysis_format.py",
    "health/",
    "output_generators/",
)

# The version, and the digest of its sources it was last bumped (or confirmed) for.
SHARED = ("v21", "17b3cbfc63907e4795798cefc5291574d52ffa6d5e8df43e846a90018a2d2425")
LANGUAGES = {
    "cpp": (1, "99de7cea6710f7acf7ee003e22ab27497ffae18f8e96484f1b8c46f65caebb34"),
    "csharp": (1, "716d70db01420c19531f0f81842ce1dc43b81b81e769ece28e86429eca6a9edf"),
    "dart": (1, "8df41daa2273e7264523d8fe68a3edb9a12f7634fb8e1a9a853c8c0953af14ec"),
    "go": (1, "4a65010a670ed267c61472e675a355d56ec7de4ea2e1a1003b69568510e0a76d"),
    "java": (1, "cad7777f25e89a71185845d2928a5d969c10f7217dadb398a1cfd60172e6b007"),
    "kotlin": (1, "05290c4edb0d10bd9126a35c08e10c2c42af9aaa3ef4bd00bd6eb2cb2a5ca13e"),
    "php": (1, "5f3f693414b06e0582527c3d5398d76b5f8031ae021aa36d764ed351e4648ea9"),
    "python": (1, "84d1140ca0681642925216e39f6dd3c55e65425ee86705348f98633402c39b25"),
    "rust": (1, "115253c00b5b7c4c5e7bb98cac9053349347cbb31484127019b1c458bd90ca2b"),
    "typescript": (1, "9636948b763c9a09bc49a9f2d5bd5c1fb0f9d12ba1eb2f5aea89e44142738fa6"),
}
GROUPING = (1, "7e13b3f00cbc420e9036f2f12a2b6f192f189a4b3c478d7ba1c52a1e56246181")
OUTPUT = (1, "80cbe4740eb58abc37bbf94a3c29bdee6cd06977ab28bf65a20a3f73272024d3")

BUMP = (
    "{what} changed. If the change can alter what that stage makes of the same input, bump {version} (with a line "
    "saying what changed) and put the new version and digest here; if it cannot (a log line, a rename with no "
    "effect on output), update the digest alone."
)


def _code(path: Path) -> bytes:
    """What a source file runs: a Python module without its comments, layout and docstrings; any other file whole."""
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


def _language_digest(repository: Path, key: str) -> str:
    return _digest(repository, _files(repository, LANGUAGE_FILES[key]), _server_settings(repository, key))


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

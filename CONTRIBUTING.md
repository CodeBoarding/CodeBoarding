# CONTRIBUTING.md

CodeBoarding is an early-stage project, and we love contributors! :heart:

---

## 1) Before you start
- Check existing issues or open a new one to discuss your idea.
- Small, focused changes are preferred.
- Be kind and constructive in discussions (Discord welcome).

---

## 2) What to work on
- Bug fixes
- Features and enhancements
- Language support and static analysis improvements
- Docs and examples
- Performance and stability (LLM prompting mostly)

---

## 3) Code style (quick)
- **Naming:** variables use `snake_case`; classes use `PascalCase`.
- **Formatting:** We use Black formatter (line length: 120).
- Add type hints if possible.

---

## 4) Development setup (for contributors)

### Local setup

For active contributors who want to modify the code:

```bash
# Install with dev dependencies (includes Black formatter and pre-commit)
uv sync --dev

# Activate virtual environment
source .venv/bin/activate  # On Windows: .venv\Scripts\activate

# Install the language servers and pre-commit hooks
codeboarding-setup
```

The pre-commit hooks will automatically format your code with Black before each commit.

For regular users who just want to run the analysis, use `uv sync --frozen` instead (see README).

### Dev Containers / GitHub Codespaces

CodeBoarding provides a development container for VS Code and GitHub Codespaces.

- **VS Code:** with Docker and the [Dev Containers](https://marketplace.visualstudio.com/items?itemName=ms-vscode-remote.remote-containers) extension installed, open the repository and run **Dev Containers: Reopen in Container**.
- **GitHub Codespaces:** create a Codespace from the repository's **Code → Codespaces** menu.

The container automatically installs the project's development dependencies, language servers, and pre-commit hooks. To run analyses, configure your LLM provider credentials as described in the [README](README.md#configuration).

**Current limitations:** Full analysis is unavailable on ARM64; tests and development checks remain usable. Java, .NET, Go, and Rust toolchains are not bundled.

See [`.devcontainer/README.md`](.devcontainer/README.md) for the local host-mount config, Claude Code and SSH setup, port forwarding, and CI details.

---

## 5) Adding a new language

Adding language support requires changes across several files. Use [PR #276 (Rust support)](https://github.com/CodeBoarding/CodeBoarding/pull/276) as a reference.

### 5a) Code changes (all required)

| File | What to add |
|------|-------------|
| `static_analyzer/engine/adapters/<lang>_adapter.py` | **New file.** Adapter class extending `LanguageAdapter`. Handles language-specific qualified name construction, reference keys, and any special rules (e.g. `mod.rs` collapsing for Rust). |
| `static_analyzer/engine/adapters/__init__.py` | Import the adapter and add it to `ADAPTER_REGISTRY`. |
| `static_analyzer/config.py` | Add a value to the `Language` enum. Qualified names use the universal `.` delimiter defined in `ClusteringConfig.QUALIFIED_NAME_DELIMITER`. |
| `static_analyzer/__init__.py` | Add a mapping in `_lang_to_adapter_name()` from the `ProgrammingLanguage` name to the adapter registry key. |
| `infra/vscode_constants.py` | Add an LSP server config entry to `VSCODE_CONFIG["lsp_servers"]` with the server name, command, languages, file extensions, and install command. |
| `infra/tool_registry/registry.py` | Add a `ToolDependency` entry to `TOOL_REGISTRY` (see below). |
| `static_analyzer/engine/source_inspector.py` + `pyproject.toml` | Add the language's `tree-sitter-<lang>` grammar: call sites are found in its parse tree and resolved through `textDocument/definition`. Check that its call, member-access and type-declaration node shapes are recognised. A grammar with no current wheel of its own can come from `tree-sitter-language-pack`, as Kotlin's does (`infra/tool_registry/grammars.py`); setup downloads it. |

### 5b) Registering the LSP server dependency

The LSP server must be registered in `infra/tool_registry/registry.py` so it gets installed automatically. The `ToolDependency` entry depends on how the server is distributed:

**npm package** (e.g. pyright, typescript-language-server) — no pipeline update needed:
```python
ToolDependency(
    key="python",
    binary_name="pyright-langserver",
    kind=ToolKind.NODE,
    config_section=ConfigSection.LSP_SERVERS,
    npm_packages=["pyright@1.1.400"],
    js_entry_file="langserver.index.js",
    js_entry_parent="pyright",
)
```

**Upstream download** (e.g. jdtls from Eclipse) — downloaded directly, no pipeline:
```python
ToolDependency(
    key="java",
    binary_name="java",
    kind=ToolKind.ARCHIVE,
    config_section=ConfigSection.LSP_SERVERS,
    source=UpstreamToolSource(
        tag=JDTLS_VERSION,
        url_template=JDTLS_URL_TEMPLATE,
        build=JDTLS_BUILD,
    ),
    archive_subdir="jdtls",
)
```

**Release archive with a launcher** (e.g. kotlin-lsp) — a zip or tarball per platform whose launcher is run from inside it:
```python
ToolDependency(
    key="kotlin",
    binary_name="intellij-server",
    kind=ToolKind.ARCHIVE,
    config_section=ConfigSection.LSP_SERVERS,
    source=UpstreamToolSource(
        tag="<version>",
        url_template="https://example.com/{version}/{asset}",
        asset_arch_overrides={("Linux", "x86_64"): "server-<version>.tar.gz", ...},
        sha256={"server-<version>.tar.gz": "...", ...},
    ),
    archive_subdir="kotlin-lsp",
    archive_entry="bin/intellij-server",
    license_url=KOTLIN_LSP_LICENSE_URL,
)
```

kotlin-lsp itself reads its version and checksums from `infra/tool_registry/kotlin-server-1.json`, because each build stops starting about 30 days after it was made. Installed Core reads that file from `main`, so do not move it. The nightly "Kotlin server" workflow opens a pull request for each new build, and merging that pull request publishes the build with no release.

**Built from source** (e.g. gopls, tokei) — no upstream binaries, needs pipeline:
```python
ToolDependency(
    key="go",
    binary_name="gopls",
    kind=ToolKind.NATIVE,
    config_section=ConfigSection.LSP_SERVERS,
    source=GitHubToolSource(
        tag=TOOLS_TAG,
        repo=TOOLS_REPO,
        asset_template="gopls-{platform_suffix}",
        sha256={...},
    ),
)
```

### 5c) Build pipeline (only for `ToolKind.NATIVE` without upstream binaries)

If the LSP server doesn't publish pre-built binaries (like gopls or tokei), you need to update `.github/workflows/build-tools.yml` to build it from source. The workflow is manually triggered and publishes binaries to the [`CodeBoarding/tools`](https://github.com/CodeBoarding/tools) repo:

1. Add a new `build-<tool>` job to `build-tools.yml` with the appropriate toolchain (Go, Rust, etc.)
2. Add the tool version as a top-level `env:` variable
3. Add the new artifacts to the `publish-release` job
4. Run the workflow, then copy the SHA256 hashes from the output into your `ToolDependency`

### 5d) Tests

- Write unit tests for the adapter (aim for 100% coverage on new code)
- Run `uv run pytest` to verify nothing is broken
- Run `uv run mypy .` and `uv run black . --check`

### 5e) Integration tests

The integration suite — which runs real language servers over real projects and
asserts the analysis output — lives in a **private** repository. It stays closed
because its fixtures encode the exact expected output for every supported
language, and we don't want that set copied or tuned against.

What this means for you:

- **You don't need it to contribute.** `uv run pytest` covers everything in this
  repo, and CI runs the private suite against your branch.
- **On PRs from a fork it does not run automatically.** GitHub does not give
  fork PRs access to the credentials needed to reach the private repo, and the
  workarounds would let PR code read the suite. A maintainer runs it against
  your branch before merging; if it fails, they'll tell you which language and
  which metric moved.
- **Adding a language?** Say so in your PR. A maintainer adds the matching
  fixtures — a hand-written edge-case project exercising the language's
  interfaces, generics and inheritance, and a pinned real-world repo with
  expected reference/package/call-graph counts. Tell us which repo you'd pin and
  why, and we'll wire it up.

Note that the integration runners uninstall their system Node first, so the
suite exercises the Node that `codeboarding-setup` bootstraps for itself — the
same one a user without Node gets. That is why install and `tool_registry`
changes trigger it.

---

## 6) Adding a new LLM provider

Every OpenAI-compatible service already works with CodeBoarding with no code change: set `openai_api_key`, `openai_base_url` and `agent_model` in `~/.codeboarding/config.toml`, or `OPENAI_API_KEY`, `OPENAI_BASE_URL` and `AGENT_MODEL` in the environment (see [Configuration](README.md#configuration)).

A named provider is code we maintain without being able to test it, so we add one only when CodeBoarding users ask for it:

1. Open an issue that requests the provider before you open a pull request.
2. Once the issue has 20 👍 from CodeBoarding users (not counting the provider's own team) within 60 days, we review a pull request for it.

Pull requests for a named provider without such an issue are closed. Providers added before this rule stay as they are.

---

## 7) How to PR
- Fork the repo.
- Create a branch: `feat/...`, `fix/...`, or `docs/...`.
- In the PR, explain **WHAT/WHY/HOW**: what changed, why it's useful, and how you tested it.
- Optional: add a picture of a diagram from your favorite project.

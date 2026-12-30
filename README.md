# CodeBoarding

**Review the change, not the diff.**

See what a pull request does to your system before you merge it. CodeBoarding turns code into interactive architecture maps so you can explore components, follow their dependencies, and review analyzed pull requests alongside code diffs.

This repository contains the open-source analysis engine and CLI. Static analysis extracts code relationships; language models help name and describe the components. Use the resulting map in the web platform, your editor, CI, or generated documentation.

[Discord](https://discord.gg/T5zHTJYFuy) · [VS Code extension](https://marketplace.visualstudio.com/items?itemName=Codeboarding.codeboarding) <img alt="" referrerpolicy="no-referrer-when-downgrade" src="https://static.scarf.sh/a.png?x-pxid=8a3d26e0-6f6b-49c0-8482-114445de56a5" width="0" height="0" /> · [Open VSX extension](https://open-vsx.org/extension/CodeBoarding/codeboarding) <img alt="" referrerpolicy="no-referrer-when-downgrade" src="https://static.scarf.sh/a.png?x-pxid=ce87464c-2792-46b0-9ea2-87eefe853d7e" width="0" height="0" /> · [Web platform](https://app.codeboarding.org) · [Website](https://codeboarding.org) <img alt="" referrerpolicy="no-referrer-when-downgrade" src="https://static.scarf.sh/a.png?x-pxid=0855d476-b2d0-44cc-b93d-69b47504719c" width="0" height="0" /> · [Getting started](https://codeboarding.org/getting-started)

[![Website animation: a pull-request diff becomes a six-component system map, revealing a new dependency from Payments to Identity.](docs/images/codeboarding-story.gif)](https://codeboarding.org)

*The website's illustrative animation (plays once, about 18 seconds). [View the static map](docs/images/codeboarding-story-static.png) or [replay the interactive story on the website](https://codeboarding.org).*

The example starts with a large pull-request diff, then shows the six components it touches. Identity and Payments have changed: a new dependency means a Google sign-in outage can block card payments.

[![JavaScript](https://img.shields.io/badge/JavaScript-222222?style=flat-square&logo=javascript&logoColor=F7DF1E)](https://developer.mozilla.org/en-US/docs/Web/JavaScript)
[![TypeScript](https://img.shields.io/badge/TypeScript-3178C6?style=flat-square&logo=typescript&logoColor=white)](https://www.typescriptlang.org/)
[![Java](https://img.shields.io/badge/Java-E76F00?style=flat-square&logo=openjdk&logoColor=white)](https://www.java.com/)
[![Kotlin](https://img.shields.io/badge/Kotlin-7F52FF?style=flat-square&logo=kotlin&logoColor=white)](https://kotlinlang.org/)
[![Python](https://img.shields.io/badge/Python-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Go](https://img.shields.io/badge/Go-00ADD8?style=flat-square&logo=go&logoColor=white)](https://go.dev/)
[![PHP](https://img.shields.io/badge/PHP-777BB4?style=flat-square&logo=php&logoColor=white)](https://www.php.net/)
[![Rust](https://img.shields.io/badge/Rust-000000?style=flat-square&logo=rust&logoColor=white)](https://www.rust-lang.org/)
[![C#](https://custom-icon-badges.demolab.com/badge/C%23-512BD4.svg?style=flat-square&logo=cshrp&logoColor=white)](https://learn.microsoft.com/en-us/dotnet/csharp/)

## Explore the system. Review the change

- **Explore:** start with the architecture map, expand components, and navigate to the source behind them. Open prepared public repositories without signing in.
- **Review:** see changed components and dependencies, read changes grouped by component, and inspect code diffs. PR review requires an available analysis from the GitHub Action; architecture comparisons also need a baseline.
- **Bring your own analysis:** open an `analysis.json` or compare two local analysis files. Files are parsed and compared in your browser.
- **Share context:** use component descriptions and diagrams in documentation, reviews, and your coding agent's next prompt.

## What CodeBoarding generates

- An `analysis.json` containing the architecture, component descriptions, relationships, and source references.
- Nested component diagrams for exploring subsystems.
- Markdown with Mermaid diagrams, HTML, MDX, or reStructuredText documentation when you request rendering.
- Incremental updates against a previous analysis, or updates to a selected component.

## How it works

1. **Analyze the code.** The engine scans the repository and extracts symbols and relationships with static analysis.
2. **Build the map.** It groups code into components and uses your configured model provider to describe their responsibilities. Analysis can send code excerpts to that provider.
3. **Explore or review.** Load the analysis in the web platform or editor, render it as documentation, or use the GitHub Action to publish architecture changes on pull requests.

The engine's top-level architecture, generated from the [committed analysis](https://github.com/CodeBoarding/CodeBoarding/blob/58291a48b2a609f68e0d19dccd0f3a605907ed28/.codeboarding/analysis.json) dated September 21, 2026:

```mermaid
graph LR
    Static_Analysis_Engine["Static Analysis Engine"]
    Diagram_Generation_and_Health_Orchestration["Diagram Generation and Health Orchestration"]
    LLM_Planning_and_Analysis_Agents["LLM Planning and Analysis Agents"]
    CLI_Workflows_and_Output_Generators["CLI, Workflows, and Output Generators"]
    Repository_and_File_Utilities["Repository and File Utilities"]
    Application_Entry_Points_and_Runtime_Configuration["Application Entry Points and Runtime Configuration"]
    Execution_Monitoring_and_Metrics["Execution Monitoring and Metrics"]
    Tool_Registry_and_Environment_Installer["Tool Registry and Environment Installer"]
    Static_Analysis_Engine -- "tracks telemetry events" --> Diagram_Generation_and_Health_Orchestration
    Static_Analysis_Engine -- "checks repository ignores and git changes" --> Repository_and_File_Utilities
    Static_Analysis_Engine -- "locates tool binaries and runtime directories" --> Tool_Registry_and_Environment_Installer
    Static_Analysis_Engine -- "builds agent insight models" --> LLM_Planning_and_Analysis_Agents
    Static_Analysis_Engine -- "formats cluster identifiers" --> Application_Entry_Points_and_Runtime_Configuration
    Diagram_Generation_and_Health_Orchestration -- "queries static analysis graphs and specs" --> Static_Analysis_Engine
    Diagram_Generation_and_Health_Orchestration -- "configures LLMs and models file index entries" --> LLM_Planning_and_Analysis_Agents
    Diagram_Generation_and_Health_Orchestration -- "normalizes paths and checks git changes" --> Repository_and_File_Utilities
    Diagram_Generation_and_Health_Orchestration -- "resolves cluster hierarchy and ordering" --> Application_Entry_Points_and_Runtime_Configuration
    Diagram_Generation_and_Health_Orchestration -- "initializes stats writers and logs runs" --> Execution_Monitoring_and_Metrics
    Diagram_Generation_and_Health_Orchestration -- "executes plugin health checks" --> CLI_Workflows_and_Output_Generators
    LLM_Planning_and_Analysis_Agents -- "reads call graph edges and nodes" --> Static_Analysis_Engine
    LLM_Planning_and_Analysis_Agents -- "filters repository files and normalizes paths" --> Repository_and_File_Utilities
    LLM_Planning_and_Analysis_Agents -- "checks cluster hierarchy and loads user configuration" --> Application_Entry_Points_and_Runtime_Configuration
    LLM_Planning_and_Analysis_Agents -- "attaches monitoring callbacks and mixins" --> Execution_Monitoring_and_Metrics
    CLI_Workflows_and_Output_Generators -- "resolves execution context and loads analysis metadata" --> Diagram_Generation_and_Health_Orchestration
    CLI_Workflows_and_Output_Generators -- "initializes LLM credentials and computes source hashes" --> LLM_Planning_and_Analysis_Agents
    CLI_Workflows_and_Output_Generators -- "manages ignore files and repository git operations" --> Repository_and_File_Utilities
    CLI_Workflows_and_Output_Generators -- "loads user configuration and sets up logging" --> Application_Entry_Points_and_Runtime_Configuration
    CLI_Workflows_and_Output_Generators -- "wraps workflow execution in monitoring context" --> Execution_Monitoring_and_Metrics
    CLI_Workflows_and_Output_Generators -- "ensures required tool binaries are installed" --> Tool_Registry_and_Environment_Installer
    CLI_Workflows_and_Output_Generators -- "retrieves node type definitions for output rendering" --> Static_Analysis_Engine
    Repository_and_File_Utilities -- "builds tool configurations from manifest" --> Tool_Registry_and_Environment_Installer
    Repository_and_File_Utilities -- "reads fingerprint data for change detection" --> Diagram_Generation_and_Health_Orchestration
    Repository_and_File_Utilities -- "hashes repository source files for fingerprint comparison" --> LLM_Planning_and_Analysis_Agents
    Application_Entry_Points_and_Runtime_Configuration -- "loads analysis metadata and resolves run context" --> Diagram_Generation_and_Health_Orchestration
    Application_Entry_Points_and_Runtime_Configuration -- "triggers incremental analysis and renders documentation formats" --> CLI_Workflows_and_Output_Generators
    Application_Entry_Points_and_Runtime_Configuration -- "clones and checks out repositories in temporary folders" --> Repository_and_File_Utilities
    Execution_Monitoring_and_Metrics -- "resolves project root directory for monitoring storage" --> Repository_and_File_Utilities
    Tool_Registry_and_Environment_Installer -- "inspects language definitions and runtime environments" --> Static_Analysis_Engine
    Tool_Registry_and_Environment_Installer -- "locates executable runnables and initializes configuration templates" --> Application_Entry_Points_and_Runtime_Configuration
```

For the engine's own architecture, [open its interactive map](https://app.codeboarding.org/CodeBoarding/CodeBoarding).

## Quick start

To try the product without installing anything, [open a public map](https://app.codeboarding.org/CodeBoarding/CodeBoarding). To connect your own repositories, [sign in to the web platform](https://app.codeboarding.org) and choose which repositories CodeBoarding can access. See the [getting-started guide](https://codeboarding.org/getting-started) for the GitHub and editor workflows.

To run the analysis engine yourself, use either option below. Both require **Python 3.12** and a [configured model provider](#configuration).

### Run from source

```bash
git clone https://github.com/CodeBoarding/CodeBoarding.git
cd CodeBoarding
uv sync --frozen
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
python -m infra.install
python -m codeboarding_cli.main full --local /path/to/repo
```

### Use the packaged CLI

The recommended install method is [pipx](https://pipx.pypa.io), which keeps the CLI in its own isolated environment:

```bash
pipx install codeboarding --python python3.12
codeboarding-setup
codeboarding full --local /path/to/repo
```

Or, if you prefer pip, install into a virtual environment (not the global Python):

```bash
pip install codeboarding --extra-index-url https://pip.codeboarding.org/simple/
codeboarding-setup
codeboarding full --local /path/to/repo
```

Output is written to `/path/to/repo/.codeboarding/`. To explore it interactively, open the
[web platform](https://app.codeboarding.org) and load the generated `analysis.json` through
the viewer's **Switch source** → **File** picker.
Local analysis files are parsed and compared in your browser; this is separate from generating
the analysis with your configured model provider.

To also generate `overview` and one file per expanded component, pass `--render` with one of
`md`, `html`, `mdx`, or `rst`. Rendering is available after full, incremental, and partial local analyses;
previously generated files for the selected format are reconciled from a renderer-owned manifest:

```bash
codeboarding full --local /path/to/repo --render md
codeboarding incremental --local /path/to/repo --render html
codeboarding partial --local /path/to/repo --component-id "1.2" --render rst
```

You can render an existing analysis without rerunning analysis or configuring an LLM:

```bash
codeboarding-render /path/to/repo/.codeboarding/analysis.json
# Select a format or output directory:
codeboarding-render /path/to/analysis.json --format mdx --output-dir /path/to/docs

# From a source checkout in development:
python codeboarding_cli/render.py ../../demo/markitdown/.codeboarding/analysis.json --format md
```

An analysis downloads the language servers its repository's languages need into `~/.codeboarding/servers/` the first time it needs them, shared across projects; `python -m infra.install` and `codeboarding-setup` download all of them up front. Node.js (and its bundled `npm`) is required for the Python, TypeScript, JavaScript, and PHP language servers; if neither `node` nor `CODEBOARDING_NODE_PATH` is set, setup downloads a pinned Node.js runtime into `~/.codeboarding/servers/nodeenv/` automatically.

For Python projects, CodeBoarding starts Pyright with an empty virtual environment so packages installed for CodeBoarding cannot affect import resolution. Pyright still resolves project code and standard-library stubs. To include third-party types from an existing project environment, set `venvPath` and `venv` in the project's `pyrightconfig.json`. CodeBoarding does not install project dependencies.

## Configuration

On first run, CodeBoarding creates `~/.codeboarding/config.toml`. Set one provider there or use environment variables.

```toml
[provider]
# openai_api_key            = "sk-..."
# openai_base_url           = "https://api.example.com/v1"  # any OpenAI-compatible gateway
# anthropic_api_key         = "sk-ant-..."
# anthropic_base_url        = "https://resource.services.ai.azure.com/anthropic"  # Azure Foundry
# google_api_key            = "AIza..."
# vercel_api_key            = "vck_..."
# aws_bearer_token_bedrock  = "..."
# ollama_base_url           = "http://localhost:11434"
# openrouter_api_key        = "sk-..."
# orcarouter_api_key        = "sk-orca-..."   # model routing gateway (https://www.orcarouter.ai)
# requesty_api_key          = "rqsty-..."     # LLM gateway (https://www.requesty.ai)
# opper_api_key             = "..."           # EU-hosted AI gateway (https://opper.ai)
# litellm_base_url          = "http://localhost:4000"  # LiteLLM proxy server URL (required)
# litellm_api_key           = "sk-..."           # LiteLLM proxy server key (optional)

[llm]
# agent_model = "gemini-3.8-flash"
```

`openai_base_url` points CodeBoarding at any OpenAI-compatible gateway, including LM Studio. Set its model ID with `agent_model`; CodeBoarding adapts its prompts for the model families already represented by its provider defaults, including Qwen. The equivalent shell variables are `OPENAI_BASE_URL`, `OPENAI_API_KEY`, and `AGENT_MODEL`.

`anthropic_base_url` points the Anthropic client at a compatible Messages API, including Azure Foundry Claude deployments. Set the deployment key as `anthropic_api_key` and use canonical Anthropic model IDs such as `claude-sonnet-5` for `agent_model` so CodeBoarding selects the correct model capabilities and prompts.

Shell environment variables such as `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, and `OLLAMA_BASE_URL` take precedence over the config file. For private repositories, set `GITHUB_TOKEN` in your environment.

Three environment variables tune the static analysis itself:

| Variable | Effect |
| --- | --- |
| `CODEBOARDING_LSP_REQUEST_TIMEOUT` | Seconds a language-server request may block *when it uses the per-language default* (120s for C# and Kotlin, 60s elsewhere). Not a hard cap on every request: `initialize` has its own startup budget (the request default), Kotlin's build import is awaited separately (up to 1800s), and the indexing and didOpen-drain probes pass their own scaled budget (60s plus 2s per file, capped at 1800s); neither is affected. Applies to every language in the run. Unset or empty leaves the defaults alone; any other unusable value fails the run rather than falling back. |
| `CODEBOARDING_MAX_CONCURRENT_ENGINES` | How many language servers an analysis runs at once. Unset or `0`, the CLI and the GitHub Action run one at a time, each stopped when its language is done, and the editor keeps one per project running. Set, the editor's servers also start only for an analysis, so its file queries are unavailable. |
| `CODEBOARDING_LSP_MEMORY_BUDGET_MB` | Megabytes the language servers running at once share; tsserver's heap is its share less 512. Unset, it is three quarters of the machine's memory (or of a cgroup v2 container's limit, when lower), at most 12 GB. |

## Common commands

```bash
# Analyze a local repository
python -m codeboarding_cli.main full --local ./my-project

# Raise the depth ceiling to auto-expand deeper (rarely needed — a component that
# outgrows the leaf ceiling is flagged expandable at whatever depth the run stops
# and can be expanded on demand; --depth-cap is a safety-valve cap, default 3)
python -m codeboarding_cli.main full --local ./my-project --depth-cap 5

# Re-analyze only changed parts when possible
python -m codeboarding_cli.main incremental --local ./my-project

# Update a single component by ID
python -m codeboarding_cli.main partial --local ./my-project --component-id "1.2"

# Analyze a remote GitHub repository
python -m codeboarding_cli.main full https://github.com/pytorch/pytorch
```

`--depth-cap` configures `metadata.depth_cap`; `metadata.depth_level` records the
depth actually reached. The cap is a maximum, not a target depth. `--depth-level`
is rejected; there is no compatibility alias.

Python callers must use `run_full(..., depth_cap=...)`,
`build_generator(..., depth_cap=...)`, and `DiagramGenerator(..., depth_cap=...)`.
The generator attribute is `depth_cap` and the exported default is
`diagram_analysis.DEFAULT_DEPTH_CAP` (3). Telemetry reports configured `depth_cap`, not
`depth_level`. Readers of analysis results must keep reading `metadata.depth_level`
for the actual depth. Existing baseline loading behavior is unchanged: prefer
`metadata.depth_cap`, fall back to legacy `metadata.depth_level`, then use
`DEFAULT_DEPTH_CAP` if neither exists. This metadata fallback is not a CLI alias.

> **Incremental needs a baseline.** `incremental` diffs the working tree against the previous
> analysis in `.codeboarding/` (`analysis.json` + `fingerprint.json`). That baseline can live
> purely locally — a prior `full`/`incremental` run in the same output dir is enough. Commit
> `.codeboarding/` only if you want the baseline to travel with the branch (so a teammate or a
> fresh checkout can run incremental too). With no baseline at all — or one that predates content
> versioning — `incremental` fails fast with "run a full analysis first" rather than silently
> doing a full run, and so does a baseline that another version of CodeBoarding or another model
> built. With no file changed, `incremental` returns the existing analysis without starting a
> language server or calling the LLM.

> **Letting Core decide.** `incremental --depth-cap N` brings the analysis to depth `N` and reuses
> every stage whose version still holds, as recorded in `metadata.built_with`: nothing moved returns
> it as it is; a new writer, or a shallower depth, saves it again; changed files or a deeper depth
> update it from `static_analysis.pkl`, describing only what is new (a component that lost a deleted
> or moved file is described again, keeping its name while most of its code stays); a language whose
> adapter moved is analysed again alone, and only the components whose calls changed are described
> again (none when it finds the same calls); a new static-analysis or grouping version, or a missing
> pkl or `fingerprint.json`, regroups it keeping component names; a new LLM version or model regroups
> it keeping component ids; with no analysis it runs in full. The stdout JSON says which in `reuse`
> (`unchanged`, `resaved`, `incremental`, `depth`, `regrouped`, `full`). A language moves when its
> adapter's `VERSION` is bumped; a language-server upgrade that changes no call bumps nothing, so it
> rebuilds nothing. Kotlin also moves with the kotlin-lsp build it installs, since a released Core
> installs JetBrains' current build. A project whose server failed in the stored run is analysed
> again, on its own, by every run until it succeeds. A project that was analysed before and whose
> server fails stops the run, rather than describe this change from a stale or missing graph. A regroup or full run counts against your LLM provider like any other full run;
> over a tree the pkl was built from, it reads the pkl as it is and starts no language server.

> **Two kinds of full run.** `full` reuses `.codeboarding/static_analysis.pkl`, re-analysing only
> the files whose content changed since, and in full any language whose adapter's `VERSION` moved
> (`STATIC_ANALYSIS_TAG` in
> `static_analyzer/analysis_cache.py` moves every language). The LLM stage always runs. `full --force`
> ignores every cache, carries no component names, and analyses everything from scratch. The pkl is
> saved as soon as static analysis finishes, so a run that fails later (quota, network) lets the
> next run skip that work.

## Where to use it

- **CLI:** [CodeBoarding CLI](#quick-start) — this repository — for local analysis, automation, and documentation generation.
- **Browser:** [web platform](https://app.codeboarding.org) for Explore and Review, public maps, and local analysis files.
- **Editor:** [VS Code Marketplace](https://marketplace.visualstudio.com/items?itemName=Codeboarding.codeboarding) or [Open VSX](https://open-vsx.org/extension/CodeBoarding/codeboarding) for in-editor architecture exploration.
- **CI:** [GitHub Action](https://github.com/marketplace/actions/codeboarding-action) to keep analysis updated and post architecture change maps on pull requests.

## Supported stack

- Languages: Python, TypeScript, JavaScript, Java, Kotlin, Go, PHP, Rust, C#, Dart (including Flutter apps), C++ and CUDA (preview).
  - Java needs a JDK (21 recommended).
  - Kotlin is analysed with JetBrains' [kotlin-lsp](https://github.com/Kotlin/kotlin-lsp) (about 360 MB with its own Java runtime, under the [JetBrains Free Plugin License](https://github.com/Kotlin/kotlin-lsp/blob/main/kotlin-vscode/LICENSE.txt)) and needs glibc 2.34 or newer on Linux. JetBrains' builds expire after about 30 days, so a run that needs Kotlin reads the current build number and checksums from this repository, and keeps the build it has when it cannot. Kotlin calls into Java are not drawn yet.
  - C++ and CUDA are analysed with [clangd](https://clangd.llvm.org/), bundled on Linux x86-64, macOS and Windows x64; other platforms need clangd 20 or newer on `PATH`. Provide `compile_commands.json`, `compile_flags.txt` or `.clangd` for full coverage, since CodeBoarding does not build the project. Incremental updates, and so PR reviews, can still miss or keep stale relations for out-of-line class members and header templates.
  - Dart and Flutter use a managed Flutter 3.27.4 SDK (Dart 3.6.2) on Linux x86-64, macOS x86-64/arm64 and Windows x64. Because it is 0.7 to 1.4 GB, it is downloaded only when an analysed repository has Dart, or by `codeboarding-setup --language dart`; no preinstalled SDK, emulator or native build is required. Analysis runs `pub get` in each package, which writes `.dart_tool/` and, when the repository commits none, `pubspec.lock` into the checkout; a package whose dependencies fail to resolve is analysed without them, with a warning. Flutter-specific widget and navigation graphs are not included.
- LLM providers: OpenAI, Anthropic, Google, Vercel AI Gateway, AWS Bedrock, Ollama, OpenRouter, OrcaRouter, Requesty, Opper, LiteLLM proxy, and more.

## Examples

- [Explore CodeBoarding's architecture](https://app.codeboarding.org/CodeBoarding/CodeBoarding) — the engine, drawn from its own code.
- [Review CodeBoarding pull request #586](https://app.codeboarding.org/CodeBoarding/CodeBoarding/pull/586) — component changes and code diffs together.
- [Browse example diagrams](https://codeboarding.org/diagrams).
- [Awesome Architecture MDs](https://github.com/CodeBoarding/awesome-architecture-mds) — generated architecture documentation for open-source repositories (formerly GeneratedOnBoardings).

Public maps need a committed `.codeboarding/analysis.json` at the selected branch or commit.
Open one at `https://app.codeboarding.org/<owner>/<repo>` without signing in; opening a URL does not generate a new analysis.

## Telemetry

CodeBoarding collects usage telemetry (which command ran, success/failure,
duration, token cost, repository size and languages, and the account the
repository belongs to) to help us improve the tool. It is on by default and
never collects source code, file names, repository names, paths, prompts, model
outputs, or API keys. Opt out anytime:

```bash
export CODEBOARDING_TELEMETRY=false   # or: export DO_NOT_TRACK=1
```

See [TELEMETRY.md](TELEMETRY.md) for the full list of events and properties.

## Contributing

If you want to improve CodeBoarding, open an [issue](https://github.com/CodeBoarding/CodeBoarding/issues) or send a pull request. We welcome improvements to analysis quality, output generators, integrations, and developer experience.

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup and testing guidance.

## License

The analysis engine and CLI in this repository are released under the [MIT License](LICENSE).

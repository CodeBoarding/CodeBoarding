## System-Wide Recommendations for Agent Execution

### 1. Environment and Virtual Environment Setup
- **Activate the venv in the repository to run python**: Always execute `source .venv/bin/activate` (or `.venv\Scripts\activate` on Windows) before running any Python commands. This ensures all dependencies are resolved correctly and the project is isolated.
- **Use `uv run` for direct execution**: When running scripts without pre-activating the venv, use `uv run python <script>` or `uv run pytest` to leverage the virtual environment automatically.
- **Verify Python version**: Ensure the Python version is 3.12 or higher (as specified in `.python_version`). Check with `python --version` after activating the venv.
- **Static type checking** - we use mypy for static type checking of the CodeBoarding repo, we avoid the typing library where possible and use the default library types: dict, set, list etc. Avoid nullable types when a caller can pass an empty collection or concrete value instead. If a nullable type is truly necessary, use the `| None` notation.

### 2. Dependency and Repository Navigation
- **Always use relative paths from repository root**: Reference files using paths like `src/components/file.ts` or `agents/tools/module.py` relative to `/Users/svilen/Documents/Projects/CodeBoarding/`. This ensures consistency across agent execution and makes file references portable.
- **Reference code locations with line numbers**: When citing specific functions or code blocks, use the format `file_path:line_number` (e.g., `main.py:45`). For multiple tool calls that depend on file paths, complete sequential read/glob operations first before referencing results.

### 3. Code Quality and Testing Standards
- **Run tests with coverage requirements**: Execute `uv run pytest --cov=. --cov-report=term --cov-fail-under=80` to validate changes. The project enforces an 80% minimum code coverage threshold. The integration suite is not in this repo — it lives in the private `CodeBoarding-tests` repo and runs in CI (see `CONTRIBUTING.md` §5e).
- **Format and lint before commits**: Run `uv run black .` (line length: 120) and `uv run mypy .` to ensure code quality. These are enforced in pre-commit hooks and GitHub CI/CD workflows.
- **Respect project structure**: Code is organized by functional domain (e.g., `agents/`, `static_analyzer/`, `output_generators/`, `infra/`). Place new code in the appropriate directory and follow existing module patterns.
- **Public methods first, private below**: within a class or module, order all public methods above the `_`-prefixed ones so the API reads first when scrolling. Don't interleave them.
- **Add imports at the top of the file**: avoid function or class level imports. Do not use `if TYPE_CHECKING` import blocks; keep runtime imports explicit and resolve cycles by moving shared types or decoupling modules instead.
- **Avoid trivial pass-through methods**: don't add one-line functions or methods that only call another helper with fixed arguments. Inline the call, or give the helper a real domain responsibility that hides meaningful complexity.
- **Keep comments and docstrings terse**: write a one-line summary. Add a short `Why:` line only when the rationale is non-obvious. Do NOT narrate diff history (`"Previously X did Y"`), name internal bug tickets (`"V4 reproducer"`, `"Bug C"`), reference line numbers in third-party files (they rot), or re-state what type hints already say. If the prose is longer than the code it documents, delete the prose. See `REVIEW.md` §10 "Comment & Docstring Bloat" for the full checklist.
- **Don't re-paste module docstrings across submodules**: a package-layout explanation belongs once in `__init__.py`, not copied into every sibling file.
- **Test docstrings should add information**: if a test is named `test_rejects_none`, the docstring `"""Test that None is rejected."""` is pure noise — delete it. Only add a docstring when there's a non-obvious *reason* the test exists.
- **Don't make a field nullable just to satisfy a test or a fixture**: for new code, prefer a non-nullable type with a real default (a resolved value, empty string, empty list, or `False`). If a test constructs the object without the value, fix the test to pass a real one rather than widening the production type to `| None`. Reserve `| None` for values genuinely absent at a real runtime boundary, and note why.

### 4. Execution Flow and Tool Patterns
- **Understand the analysis pipeline**: CodeBoarding processes repositories in stages: ProjectScanner → StaticAnalyzer (via LSP clients) → DiagramGenerator (LLM agents) → Output generators. When investigating issues, trace through this pipeline in order.
- **Multiple LLM providers supported**: The system supports OpenAI, Anthropic Claude, Google Gemini, AWS Bedrock, Ollama, and others. Configuration is provider-agnostic via environment variables.
- **Language Server Protocol (LSP) integration**: Static analysis runs via LSP servers. Supported languages include Python, TypeScript, Go, PHP, and Java.

### 5. Fail Fast — Never Silently Degrade on Unexpected State
- **Raise, don't silently fall back**: when an operation cannot do what the caller asked — and doing something *else* would have large, surprising impact — raise a specific exception instead of quietly substituting different behavior. The caller decides how to recover.
- **Incremental never silently becomes full**: if incremental analysis cannot proceed (no baseline, a baseline that predates content versioning, an unindexable/unparseable file, an empty or untrustworthy change set), raise (`BaselineUnavailableError` / `IncrementalCacheMissingError`) so the surface layer can prompt "run a full analysis first". Do NOT run a full analysis, return an empty-but-successful update, or mark every method deleted. A silent full run discards the existing depth/component IDs and misleads the user into thinking the incremental succeeded. The one surface that decides for itself is `codeboarding incremental --depth-cap N` (the GitHub Action): CI has nobody to answer a prompt, so `update_analysis` reuses every stage whose recorded version still holds and regroups or runs in full when one moved, reporting what it did in `reuse`. Without `--depth-cap` (the IDE) the same cases raise `BaselineUnavailableError` or `IncrementalCacheMissingError`.
- **Prefer a loud, specific error over a plausible-but-wrong result**: a missed change that the user never learns about is worse than a clear failure they can act on. Reserve graceful degradation for genuinely non-critical, clearly-logged paths.
- **Never lose the trace**: to propagate an error, re-raise it with a bare `raise` (it keeps the original traceback) or wrap it with `raise NewError(...) from error`. Never `raise NewError(str(error))` without `from`, and never log `str(error)` and carry on: a handled error is logged with `logger.exception` so its traceback is recorded.

### 6. Git Workflow and Branch Management
- **Main branch is `main`**: When creating PRs, the base branch is `main`. The current working branch for agent operations should respect this structure.
- **Commit messages should be descriptive**: Reference related issues and describe the "why" rather than just the "what". Follow existing commit patterns in the repo history.
- **Run pre-commit hooks locally**: Execute `git commit` with the pre-commit hooks enabled to catch formatting and type errors before pushing. This mirrors the CI/CD validation.

### 7. Output and Logging
- **Logging is centralized**: Review `infra/logging_config.py` for logging configuration. Structured logging is used throughout the project; integrate logs into this system rather than using ad-hoc print statements.
- **Multiple output formats supported**: The project generates Markdown, HTML, MDX, and Sphinx documentation. When adding features, consider all output generators if they are affected.
- **Monitor execution stats**: The `infra/monitoring/` package provides `StreamingStatsWriter` for tracking LLM usage and performance metrics. Use this for tracking long-running operations.

import argparse
import io
import logging
import os
import platform
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Callable, Collection
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import requests
from infra.tool_registry import (
    ALL_LANGUAGE_KEYS,
    BASE_TOOL_KEYS,
    DEFAULT_LANGUAGE_KEYS,
    PINNED_NODE_VERSION,
    TOOL_REGISTRY,
    ProgressCallback,
    ToolDependency,
    ToolKind,
    acquire_lock,
    archive_launcher_path,
    download_kotlin_grammar,
    exe_suffix,
    get_servers_dir,
    install_archive_tool,
    install_embedded_node,
    install_native_tools,
    install_node_tools,
    install_package_manager_tools,
    needs_install,
    npm_subprocess_env,
    package_manager_tool_path,
    platform_bin_dir,
    preferred_node_path,
    preferred_npm_command,
    read_manifest,
    required_tools,
    tool_fingerprint,
    write_manifest,
)
from infra.tool_registry.java import find_java_21_or_later
from infra.tool_registry.manifest import _recorded_tools
from infra.tool_registry.registry import ConfigSection, PackageManagerToolSource
from infra.logging_config import setup_logging
from infra.vscode_constants import VSCODE_CONFIG
from infra.user_config import ensure_config_template

logger = logging.getLogger(__name__)


class ToolInstallError(RuntimeError):
    """A tool every analysis needs could not be installed."""


@dataclass(frozen=True, slots=True)
class LanguageSupportCheck:
    language: str
    paths: list[Path]
    requires_npm: bool = False
    fallback_available: bool = False
    reason_if_requirement_missing: str = ""
    reason_if_binary_missing: str = ""
    health_check: Callable[[], tuple[bool, str | None]] | None = None

    def evaluate(self, npm_available: bool) -> tuple[bool, str | None]:
        requirement_ok = (not self.requires_npm) or npm_available
        path_exists = any(path.exists() for path in self.paths)
        is_available = (path_exists and requirement_ok) or self.fallback_available
        if is_available and self.health_check is not None:
            return self.health_check()
        if is_available:
            return True, None

        reason = self.reason_if_requirement_missing if not requirement_ok else self.reason_if_binary_missing
        return False, reason


def check_rust_toolchain() -> tuple[bool, str | None]:
    """Check whether Cargo can run, which rust-analyzer requires for references."""
    cargo_path = shutil.which("cargo")
    if cargo_path is None:
        return False, "cargo not found; Rust call-graph analysis requires a working Cargo toolchain"
    try:
        subprocess.run([cargo_path, "--version"], capture_output=True, text=True, check=True, timeout=30)
    except (subprocess.SubprocessError, OSError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        detail = " ".join(str(detail).split())
        if detail:
            return False, f"cargo failed to run; Rust call-graph analysis unavailable ({detail})"
        return False, "cargo failed to run; Rust call-graph analysis unavailable"
    return True, None


def check_npm(target_dir: Path | None = None) -> bool:
    """Check if npm is available via the configured Node.js runtime or PATH."""
    logger.info("Step: npm check started")

    target = (target_dir or get_servers_dir()).resolve()
    npm_command = preferred_npm_command(target)

    if npm_command:
        try:
            env = npm_subprocess_env(target)
            result = subprocess.run([*npm_command, "--version"], capture_output=True, text=True, check=True, env=env)
            logger.info("Step: npm check finished: success (version %s)", result.stdout.strip())
            return True
        except Exception as e:
            logger.warning(
                "Step: npm check finished: failure - npm command failed (%s). Skipping Language Servers installation.",
                e,
                exc_info=True,
            )
            return False

    logger.warning("Step: npm check finished: failure - npm not found")
    return False


def bootstrapped_npm_cli_path(target_dir: Path) -> Path:
    """Return the npm CLI entrypoint inside the target directory."""
    return target_dir / "npm" / "package" / "bin" / "npm-cli.js"


def extract_tarball_safely(fileobj: io.BytesIO, destination: Path) -> None:
    """Extract a tarball while rejecting path traversal entries."""
    destination = destination.resolve()
    with tarfile.open(fileobj=fileobj, mode="r:gz") as tar:
        for member in tar.getmembers():
            member_path = (destination / member.name).resolve()
            if not member_path.is_relative_to(destination):
                raise ValueError(f"Unsafe tar entry: {member.name}")
        tar.extractall(destination)


def bootstrap_npm(target_dir: Path | None = None) -> bool:
    """Download npm from the registry and invoke it through the configured Node.js runtime."""
    target = (target_dir or get_servers_dir()).resolve()
    target.mkdir(parents=True, exist_ok=True)
    node_path = preferred_node_path(target)

    logger.info("Step: npm remediation started")
    logger.info("   target: %s", target)
    logger.info("   impact: installs npm into the CodeBoarding tools directory and invokes it via Node.js")

    if not node_path:
        logger.warning("Step: npm remediation finished: failure - no Node.js runtime available")
        logger.warning("   Set CODEBOARDING_NODE_PATH or install Node.js from: https://nodejs.org/en/download")
        return False

    os.environ.setdefault("CODEBOARDING_NODE_PATH", node_path)
    logger.info("   node: %s", os.environ["CODEBOARDING_NODE_PATH"])

    npm_cli = bootstrapped_npm_cli_path(target)
    if not npm_cli.exists():
        npm_root = npm_cli.parent.parent.parent
        metadata_url = "https://registry.npmjs.org/npm/latest"
        try:
            metadata_response = requests.get(metadata_url, timeout=30)
            metadata_response.raise_for_status()
            metadata = metadata_response.json()
            tarball_url = metadata["dist"]["tarball"]
            logger.info("   source: %s", tarball_url)

            tarball_response = requests.get(tarball_url, timeout=60)
            tarball_response.raise_for_status()

            shutil.rmtree(npm_root, ignore_errors=True)
            npm_root.mkdir(parents=True, exist_ok=True)
            extract_tarball_safely(io.BytesIO(tarball_response.content), npm_root)
        except (requests.RequestException, KeyError, OSError, ValueError, tarfile.TarError) as e:
            logger.warning("Step: npm remediation finished: failure - %s", e, exc_info=True)
            logger.warning("   Install Node.js manually from: https://nodejs.org/en/download")
            logger.warning("   Then verify with: npm --version")
            return False

    npm_available = check_npm(target)
    if not npm_available:
        logger.warning("Step: npm remediation finished: failure - npm still not found after bootstrap")
        logger.warning("   You can install Node.js manually from: https://nodejs.org/en/download")
        logger.warning("   Then verify with: npm --version")
        return False

    logger.info("Step: npm remediation finished: success")
    return True


def is_non_interactive_mode() -> bool:
    """Detect environments where interactive prompts are unsafe.

    Covers CI runners, piped stdin, and PyInstaller-bundled executables
    (where stdin reports as a TTY but is not actually connected to a user).
    """
    return bool(os.getenv("CI")) or not sys.stdin.isatty() or getattr(sys, "frozen", False)


def ensure_node_runtime(
    target_dir: Path | None = None,
    auto_install_npm: bool = False,
) -> bool:
    """Ensure a Node.js runtime exists; download a pinned prebuilt if not.

    Idempotent (cheap when Node already resolves via ``preferred_node_path``),
    so safe to call above the ``needs_install()`` short-circuit — otherwise a
    deleted ``~/.codeboarding/servers/nodeenv/`` would never be repaired.

    In non-interactive mode (CI, frozen binary, piped stdin) or when
    ``auto_install_npm`` is set, the y/N prompt is skipped and the bootstrap
    runs automatically. The interactive prompt only gates the download when
    a human is actually attached.
    """
    target = (target_dir or get_servers_dir()).resolve()

    if preferred_node_path(target):
        return True

    logger.info("Step: Node.js runtime required for TypeScript/JavaScript/PHP/Python language servers")

    if not auto_install_npm and not is_non_interactive_mode():
        try:
            choice = (
                input(
                    f"Node.js is missing. Download a pinned runtime (v{PINNED_NODE_VERSION}) "
                    "into ~/.codeboarding/servers/nodeenv/ now? [y/N]: "
                )
                .strip()
                .lower()
            )
        except EOFError:
            choice = "y"

        if choice not in {"y", "yes"}:
            logger.warning(
                "Skipping Node.js bootstrap. Node-based language servers "
                "(TypeScript, JavaScript, PHP, Pyright) will be unavailable."
            )
            return False

    logger.info("Step: Node.js bootstrap started (pinned version %s)", PINNED_NODE_VERSION)
    target.mkdir(parents=True, exist_ok=True)
    installed = install_embedded_node(target)

    if not installed:
        logger.warning("Node.js bootstrap failed. Node-based language servers will be unavailable.")
        logger.warning("   Install Node.js manually from https://nodejs.org/en/download and retry,")
        logger.warning("   or set CODEBOARDING_NODE_PATH to an existing Node.js binary.")
        return False

    logger.info("Step: Node.js bootstrap finished: success")
    return True


def resolve_missing_npm(auto_install_npm: bool = False, target_dir: Path | None = None) -> bool:
    """Try to bootstrap npm; fall back gracefully if it cannot be obtained.

    Returns True when npm becomes available, False otherwise.
    In non-interactive mode (VS Code extension / CI) the function never raises —
    a missing npm just means Node-based language servers will be unavailable.
    """
    logger.info("Step: npm required for TypeScript/JavaScript/PHP/Python language servers")

    if not auto_install_npm and not is_non_interactive_mode():
        try:
            choice = (
                input("npm is missing. Install it now using the configured Node.js runtime? [y/N]: ").strip().lower()
            )
        except EOFError:
            choice = "y"

        if choice not in {"y", "yes"}:
            logger.error("npm is required. Install Node.js from https://nodejs.org/en/download and retry.")
            raise SystemExit(1)

    installed = bootstrap_npm(target_dir=target_dir)
    if not installed:
        logger.warning("npm bootstrap failed. Node-based language servers will be unavailable.")
        logger.warning("   Install Node.js from https://nodejs.org/en/download to enable them.")
    return installed


def resolve_npm_availability(auto_install_npm: bool = False, target_dir: Path | None = None) -> bool:
    """Determine npm availability and run remediation when needed."""
    npm_available = check_npm(target_dir)

    if not npm_available:
        npm_available = resolve_missing_npm(auto_install_npm=auto_install_npm, target_dir=target_dir)

    return npm_available


def parse_args() -> argparse.Namespace:
    """Parse install script arguments."""
    parser = argparse.ArgumentParser(description="CodeBoarding installation script")
    parser.add_argument(
        "--auto-install-npm",
        action="store_true",
        help="Automatically bootstrap npm when missing (downloads from registry, runs via Node.js)",
    )
    parser.add_argument(
        "--auto-install-vcpp",
        action="store_true",
        help="Automatically install Visual C++ Redistributable when binaries need it (Windows only)",
    )
    parser.add_argument(
        "--language",
        action="append",
        default=[],
        choices=sorted(ALL_LANGUAGE_KEYS - DEFAULT_LANGUAGE_KEYS),
        help="Also install a language that is otherwise installed only when an analysed repository uses it",
    )
    return parser.parse_args()


def get_platform_bin_dir(servers_dir: Path) -> Path:
    """Return static_analyzer/servers/bin/<os> directory."""
    return platform_bin_dir(servers_dir)


def install_node_servers(
    target_dir: Path, on_progress: ProgressCallback | None = None, deps: Collection[ToolDependency] = TOOL_REGISTRY
) -> dict[str, Exception]:
    """Install the selected Node.js servers using npm; returns the error each failed tool failed with, by key."""
    logger.info("Step: Node.js servers installation started")
    target_dir.mkdir(parents=True, exist_ok=True)

    node_deps = [d for d in deps if d.kind is ToolKind.NODE]
    failed = install_node_tools(target_dir, node_deps, on_progress=on_progress)

    # Verify the installation
    names = {
        "typescript": "TypeScript Language Server",
        "python": "Pyright Language Server",
        "php": "Intelephense",
    }

    for dep in node_deps:
        name, path = names.get(dep.key, dep.binary_name), target_dir / "node_modules" / ".bin" / dep.binary_name
        if path.exists():
            logger.info("Step: %s installation finished: success", name)
        else:
            logger.warning("Step: %s installation finished: warning - Binary not found", name)

    return failed


VCREDIST_URL = "https://aka.ms/vs/17/release/vc_redist.x64.exe"
STATUS_DLL_NOT_FOUND = 0xC0000135  # 3221225781 unsigned


class BinaryStatus(StrEnum):
    """Result of a binary verification check."""

    OK = "ok"
    MISSING_VCPP = "missing_vcpp"
    LOAD_ERROR = "load_error"


def verify_binary(binary_path: Path) -> BinaryStatus:
    """Run a quick smoke test to verify the binary actually executes.

    Returns a BinaryStatus constant indicating the result.
    """
    try:
        result = subprocess.run(
            [str(binary_path), "--version"],
            capture_output=True,
            timeout=10,
        )
        # Any exit code is fine as long as the process actually loaded.
        # 0xC0000135 (unsigned 3221225781) means a required DLL is missing.
        if result.returncode < 0:
            code = result.returncode & 0xFFFFFFFF
        else:
            code = result.returncode
        if code == STATUS_DLL_NOT_FOUND:
            return BinaryStatus.MISSING_VCPP
        return BinaryStatus.OK
    except OSError:
        # Binary couldn't be started at all (corrupted, blocked, wrong format)
        return BinaryStatus.LOAD_ERROR
    except subprocess.TimeoutExpired:
        # If it ran long enough to time out, it loaded fine
        return BinaryStatus.OK


def install_vcpp_redistributable() -> bool:
    """Download and install the Visual C++ Redistributable on Windows.

    Required when pre-built binaries are dynamically linked against the MSVC runtime
    (vcruntime140.dll) which is not present on the system.
    """
    if platform.system() != "Windows":
        return False

    logger.info("Step: Visual C++ Redistributable installation started")
    logger.info("  The downloaded binary requires the Visual C++ runtime (vcruntime140.dll).")

    installer_path = Path("static_analyzer/servers/bin/vc_redist.x64.exe")
    installer_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        logger.info("  Downloading VC++ Redistributable...")
        response = requests.get(VCREDIST_URL, stream=True, timeout=120, allow_redirects=True)
        response.raise_for_status()
        with open(installer_path, "wb") as f:
            for chunk in response.iter_content(chunk_size=32768):
                if chunk:
                    f.write(chunk)

        logger.info("  Running installer (this will request administrator privileges)...")
        # Use PowerShell Start-Process with -Verb RunAs to trigger UAC elevation,
        # then /install /passive for a non-interactive install with progress bar.
        ps_command = (
            f'Start-Process -FilePath "{installer_path.resolve()}" '
            f'-ArgumentList "/install","/passive","/norestart" '
            f"-Verb RunAs -Wait"
        )
        result = subprocess.run(
            ["powershell", "-Command", ps_command],
            check=False,
            timeout=300,
        )

        try:
            installer_path.unlink(missing_ok=True)
        except PermissionError:
            pass  # Installer may still be releasing; not critical

        if result.returncode == 0:
            logger.info("Step: Visual C++ Redistributable installation finished: success")
            return True
        elif result.returncode == 1638:
            # 1638 = newer version already installed
            logger.info(
                "Step: Visual C++ Redistributable installation finished: success (newer version already present)"
            )
            return True
        elif result.returncode == 3010:
            # 3010 = success, reboot required
            logger.info("Step: Visual C++ Redistributable installation finished: success (reboot may be needed)")
            return True
        else:
            logger.warning(
                "Step: Visual C++ Redistributable installation finished: failure (exit code %s)", result.returncode
            )
            logger.warning("  You may need to run the installer manually with administrator privileges.")
            logger.warning("  Download from: %s", VCREDIST_URL)
            return False

    except Exception:
        try:
            installer_path.unlink(missing_ok=True)
        except PermissionError:
            pass
        logger.exception("Step: Visual C++ Redistributable installation finished: failure")
        logger.warning("  Download and install manually from: %s", VCREDIST_URL)
        return False


def resolve_missing_vcpp(auto_install_vcpp: bool = False) -> bool:
    """Offer actionable paths when the Visual C++ Redistributable is missing."""
    logger.info("Step: Visual C++ Redistributable required for downloaded binaries (vcruntime140.dll)")

    if auto_install_vcpp or is_non_interactive_mode():
        return install_vcpp_redistributable()

    try:
        choice = (
            input("Visual C++ Redistributable is missing. Install it now? (requires admin privileges) [y/N]: ")
            .strip()
            .lower()
        )
    except EOFError:
        choice = "y"

    if choice in {"y", "yes"}:
        return install_vcpp_redistributable()

    logger.warning("Step: VC++ Redistributable installation skipped by user")
    logger.warning("   Download and install manually from: %s", VCREDIST_URL)
    return False


def download_binaries(
    target_dir: Path,
    auto_install_vcpp: bool = False,
    on_progress: ProgressCallback | None = None,
    deps: Collection[ToolDependency] = TOOL_REGISTRY,
) -> dict[str, Exception]:
    """Download the selected native binaries; returns the error each failed tool failed with, by key."""
    logger.info("Step: Binary download started")
    native_deps = [d for d in deps if d.kind is ToolKind.NATIVE]
    failed = install_native_tools(target_dir, native_deps, on_progress=on_progress)

    # Verify downloaded binaries actually work (catch missing DLL issues on Windows)
    if platform.system() == "Windows":
        bin_dir = get_platform_bin_dir(target_dir)
        vcpp_failures: list[ToolDependency] = []
        for dep in native_deps:
            binary_path = bin_dir / f"{dep.binary_name}.exe"
            if not binary_path.exists():
                continue
            status = verify_binary(binary_path)
            if status == BinaryStatus.OK:
                logger.info("  %s: verification passed", dep.binary_name)
            elif status == BinaryStatus.MISSING_VCPP:
                logger.warning("  %s: verification failed - missing Visual C++ runtime", dep.binary_name)
                vcpp_failures.append(dep)
            else:
                logger.warning("  %s: verification failed - binary could not be loaded", dep.binary_name)
                logger.warning("    The binary may be corrupted or blocked by antivirus software.")
                logger.warning("    It will be downloaded again on the next run.")
                failed[dep.key] = RuntimeError(f"{binary_path} could not be loaded (corrupted or blocked by antivirus)")

        vcpp_installed = bool(vcpp_failures) and resolve_missing_vcpp(auto_install_vcpp=auto_install_vcpp)
        for dep in vcpp_failures:
            if vcpp_installed and verify_binary(bin_dir / f"{dep.binary_name}.exe") == BinaryStatus.OK:
                logger.info("  %s: verification passed after VC++ install", dep.binary_name)
            else:
                failed[dep.key] = RuntimeError(
                    f"{dep.binary_name} needs the Visual C++ runtime (vcruntime140.dll); install it from {VCREDIST_URL}"
                )

    logger.info("Step: Binary download finished")
    return failed


def download_jdtls(
    target_dir: Path, on_progress: ProgressCallback | None = None, deps: Collection[ToolDependency] = TOOL_REGISTRY
) -> dict[str, Exception]:
    """Download the selected archive tools; returns the error each failed tool failed with, by key."""
    logger.info("Step: JDTLS download started")
    failed: dict[str, Exception] = {}
    for dep in deps:
        if dep.kind is ToolKind.ARCHIVE:
            failed |= install_archive_tool(target_dir, dep, on_progress=on_progress)

    logger.info("Step: JDTLS download finished")
    return failed


def install_package_manager_lsp_servers(
    target_dir: Path, on_progress: ProgressCallback | None = None, deps: Collection[ToolDependency] = TOOL_REGISTRY
) -> dict[str, Exception]:
    """Install the selected package-manager servers; returns the error each failed tool failed with, by key.

    Skips cleanly when the package manager itself is absent — the adapter raises a meaningful error
    at analysis time.
    """
    pm_deps = [d for d in deps if d.kind is ToolKind.PACKAGE_MANAGER]
    if not pm_deps:
        return {}
    logger.info("Step: Package-manager tool installation started")
    failed = install_package_manager_tools(target_dir, pm_deps, on_progress=on_progress)
    for dep in pm_deps:
        binary_path = package_manager_tool_path(target_dir, dep)
        if binary_path is None:
            logger.info("  %s: not installed (unsupported platform)", dep.binary_name)
            continue
        if binary_path.exists():
            logger.info("  %s: installed", dep.binary_name)
        else:
            manager = (
                dep.source.manager_binary if isinstance(dep.source, PackageManagerToolSource) else "package manager"
            )
            logger.warning("  %s: not installed (%s unavailable or install failed)", dep.binary_name, manager)
    logger.info("Step: Package-manager tool installation finished")
    return failed


def download_grammars(target_dir: Path) -> None:
    """Fetch the tree-sitter grammars no wheel ships, so analyses never download them.

    Not fatal: an analysis downloads a missing grammar on first use and fails there if it cannot.
    """
    logger.info("Step: Kotlin grammar download started")
    try:
        download_kotlin_grammar(target_dir)
    except RuntimeError as error:
        logger.warning(
            "  Kotlin grammar: not downloaded (%s); it will be fetched on first use",
            error.__cause__ or error,
            exc_info=True,
        )
    else:
        logger.info("  Kotlin grammar: installed")
    logger.info("Step: Kotlin grammar download finished")


def install_pre_commit_hooks():
    """Install pre-commit hooks for code formatting and linting (optional for contributors)."""
    pre_commit_config = Path(".pre-commit-config.yaml")
    if not pre_commit_config.exists():
        return

    try:
        # Check if pre-commit is installed (only available with dev dependencies)
        result = subprocess.run(
            [sys.executable, "-m", "pre_commit", "--version"],
            capture_output=True,
            text=True,
            check=False,
        )

        if result.returncode != 0:
            # Pre-commit not installed - this is fine for regular users
            return

        logger.info("Step: pre-commit hooks installation started")

        # Install pre-commit hooks
        subprocess.run(
            [sys.executable, "-m", "pre_commit", "install"],
            check=True,
            capture_output=True,
            text=True,
        )
        logger.info("Step: pre-commit hooks installation finished: success")

    except subprocess.CalledProcessError:
        # Silently skip if installation fails
        pass
    except Exception:
        # Silently skip if any other error occurs
        pass


def print_language_support_summary(npm_available: bool, target_dir: Path):
    """Log which language analyses are currently available based on installed tools."""
    logger.info("Step: Language support summary")
    for check in _language_checks_from_registry(target_dir):
        is_available, reason = check.evaluate(npm_available)
        # An unavailable language is a degraded setup, so it stays visible when logging is filtered to WARNING.
        level = logging.INFO if is_available else logging.WARNING
        logger.log(level, "  - %s: %s", check.language, "yes" if is_available else "no")
        if reason:
            logger.log(level, "    reason: %s", reason)


def ensure_tools(
    auto_install_npm: bool = False,
    auto_install_vcpp: bool = False,
    on_progress: ProgressCallback | None = None,
    languages: Collection[str] = DEFAULT_LANGUAGE_KEYS,
) -> None:
    """Install tools to ~/.codeboarding/servers/ if needed. No-op if already current.

    *languages* are ``lsp_servers`` keys. Defaults to all but on-demand languages; an empty collection installs only
    base tools.

    Uses a file lock so that concurrent instances (multiple VSCode windows)
    don't corrupt binaries by downloading simultaneously. Raises ``ToolInstallError`` when a base tool fails to install.

    Args:
        on_progress: Optional callback invoked as (tool_name, step, total) during downloads.
    """
    servers_dir = get_servers_dir()
    servers_dir.mkdir(parents=True, exist_ok=True)
    lock_path = servers_dir / ".download.lock"
    deps = required_tools(languages)

    with open(lock_path, "w") as lock_fd:
        acquire_lock(lock_fd)
        if any(dep.kind is ToolKind.NODE for dep in deps):
            # Run above needs_install() so a deleted nodeenv/ is always repaired
            # (fingerprints alone wouldn't detect it).
            ensure_node_runtime(target_dir=servers_dir, auto_install_npm=auto_install_npm)
        if not needs_install(languages):
            return
        run_install(
            target_dir=servers_dir,
            auto_install_npm=auto_install_npm,
            auto_install_vcpp=auto_install_vcpp,
            on_progress=on_progress,
            deps=deps,
        )


_on_demand_install: dict[str, bool] = {}


def enable_on_demand_install(auto_install_npm: bool = False, auto_install_vcpp: bool = False) -> None:
    """Let each analysis install the language servers its repository needs once it has found its languages.

    Why: a run with ``--binary-location`` brings its own servers, so installing stays off unless the
    entry point turns it on.
    """
    _on_demand_install.update(auto_install_npm=auto_install_npm, auto_install_vcpp=auto_install_vcpp)


def ensure_language_servers(languages: Collection[str]) -> None:
    """Install the servers of *languages* (``lsp_servers`` keys) when on-demand installs are enabled."""
    if not _on_demand_install:
        return
    logger.info("Language servers needed: %s", ", ".join(sorted(languages)) or "none")
    ensure_tools(
        auto_install_npm=_on_demand_install["auto_install_npm"],
        auto_install_vcpp=_on_demand_install["auto_install_vcpp"],
        languages=languages,
    )


def run_install(
    target_dir: Path | None = None,
    auto_install_npm: bool = False,
    auto_install_vcpp: bool = False,
    on_progress: ProgressCallback | None = None,
    deps: Collection[ToolDependency] = TOOL_REGISTRY,
) -> dict[str, Exception]:
    """Core installation logic — callable programmatically or via CLI.

    Downloads the selected tools (every registered tool by default) to
    target_dir (defaults to ~/.codeboarding/servers/). Safe to call multiple times;
    already-installed tools are skipped.

    Records only the tools that installed in the manifest, so the next run retries the rest. Raises
    ``ToolInstallError`` when a base tool failed; any other failed tool is logged and returned with its error.
    Why: a missing language server must not block a repository that does not use that language.

    The ``on_progress`` callback receives ``(tool_name, step, total)`` where
    step/total count across *all* tool categories (native, node, archive).
    """
    target = (target_dir or get_servers_dir()).resolve()
    target.mkdir(parents=True, exist_ok=True)
    selected = list(deps)

    ensure_config_template()

    node_deps = [d for d in selected if d.kind is ToolKind.NODE]
    if node_deps:
        # Covers the codeboarding-setup -> run_install path, which bypasses ensure_tools().
        ensure_node_runtime(target_dir=target, auto_install_npm=auto_install_npm)

    # Compute a unified total so the caller sees a single progress stream.
    native_count = sum(1 for d in selected if d.kind is ToolKind.NATIVE and d.source)
    archive_count = sum(1 for d in selected if d.kind is ToolKind.ARCHIVE)
    pm_count = sum(1 for d in selected if d.kind is ToolKind.PACKAGE_MANAGER)
    npm_available = bool(node_deps) and resolve_npm_availability(auto_install_npm=auto_install_npm, target_dir=target)
    total_steps = native_count + (1 if npm_available else 0) + archive_count + pm_count

    step = 0

    def unified_progress(name: str, _i: int, _t: int) -> None:
        nonlocal step
        step += 1
        if on_progress:
            on_progress(name, step, total_steps)

    tracker = unified_progress if on_progress else None

    failed: dict[str, Exception] = {}
    if npm_available:
        failed |= install_node_servers(target, on_progress=tracker, deps=selected)
    else:
        failed |= {
            dep.key: RuntimeError("npm is unavailable, so Node.js servers cannot be installed") for dep in node_deps
        }

    if native_count:
        try:
            bin_dir = platform_bin_dir(target)
        except RuntimeError:
            pass  # The native installer logs unsupported platforms and skips them.
        else:
            recorded = _recorded_tools(read_manifest())
            for dep in selected:
                if dep.kind is ToolKind.NATIVE and dep.is_available_on_host():
                    if recorded.get(dep.key) != tool_fingerprint(dep):
                        # Native installers otherwise keep any existing binary, including an outdated one.
                        (bin_dir / f"{dep.binary_name}{exe_suffix()}").unlink(missing_ok=True)
        failed |= download_binaries(target, auto_install_vcpp=auto_install_vcpp, on_progress=tracker, deps=selected)
    if archive_count:
        failed |= download_jdtls(target, on_progress=tracker, deps=selected)
    failed |= install_package_manager_lsp_servers(target, on_progress=tracker, deps=selected)
    if any(d.key == "kotlin" for d in selected):
        download_grammars(target)
    install_pre_commit_hooks()
    if {dep.key for dep in TOOL_REGISTRY if not dep.on_demand} <= {dep.key for dep in selected}:
        print_language_support_summary(npm_available, target)

    # The manifest describes the servers directory, not a directory a caller installs into instead.
    if target == get_servers_dir().resolve():
        write_manifest([dep for dep in selected if dep.key not in failed])
    names = {dep.key: dep.binary_name for dep in selected}
    mandatory = {key: error for key, error in failed.items() if key in BASE_TOOL_KEYS}
    if mandatory:
        raise ToolInstallError(
            "; ".join(f"{names[key]} failed to install: {error}" for key, error in mandatory.items())
            + ". Every analysis needs it; check the network and run again to retry."
        ) from next(iter(mandatory.values()))
    if failed:
        lsp_servers = VSCODE_CONFIG.get("lsp_servers", {})
        logger.warning(
            "These tools failed to install and will be retried on the next run; analysis of their languages is "
            "unavailable until then:\n%s",
            "\n".join(
                f"  - {names[key]} ({', '.join(lsp_servers.get(key, {}).get('languages') or [key])}): {error}"
                for key, error in failed.items()
            ),
        )
    return failed


def main() -> None:
    """Entry point for the `codeboarding-setup` CLI command."""
    # Windows consoles default to cp1252 which can't encode emojis; force UTF-8.
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

    args = parse_args()
    setup_logging()

    logger.info("CodeBoarding Setup")

    # Lock at the entry point, not inside run_install() — ensure_tools()
    # calls run_install() while already holding this lock, and same-process
    # reentrant acquisition isn't portable across fcntl / msvcrt.
    servers_dir = get_servers_dir()
    servers_dir.mkdir(parents=True, exist_ok=True)
    lock_path = servers_dir / ".download.lock"
    with open(lock_path, "w") as lock_fd:
        acquire_lock(lock_fd)
        deps = required_tools(DEFAULT_LANGUAGE_KEYS | set(args.language))
        try:
            failed = run_install(
                auto_install_npm=args.auto_install_npm, auto_install_vcpp=args.auto_install_vcpp, deps=deps
            )
        except ToolInstallError as error:
            raise SystemExit(f"Setup failed: {error}") from error

    if failed:
        logger.warning("Setup complete, except for %s (see the warning above).", ", ".join(sorted(failed)))
    else:
        logger.info("Setup complete!")
    logger.info("Configure your LLM provider key in ~/.codeboarding/config.toml, then run:")
    logger.info("  codeboarding full --local /path/to/repo")


def _language_checks_from_registry(target_dir: Path) -> list[LanguageSupportCheck]:
    """Build one LanguageSupportCheck per LSP language listed in VSCODE_CONFIG.

    Data-driven so adding a language to TOOL_REGISTRY + VSCODE_CONFIG
    automatically flows to the setup summary — no second list to keep in sync.
    Each tool dep can surface multiple display languages (e.g. the
    ``typescript`` entry covers both TypeScript and JavaScript).
    """
    target_dir = target_dir.resolve()
    # native/package-manager installers already warn-and-skip on unsupported
    # hosts; the summary should mirror that instead of crashing when the host has
    # no ``platform_bin_dir`` layout.
    try:
        platform_bin_dir: Path | None = get_platform_bin_dir(target_dir)
    except RuntimeError:
        platform_bin_dir = None
    is_win = platform.system() == "Windows"
    node_ext = ".cmd" if is_win else ""
    native_ext = ".exe" if is_win else ""
    npm_missing = "npm not available"

    checks: list[LanguageSupportCheck] = []
    lsp_servers = VSCODE_CONFIG.get("lsp_servers", {})

    for dep in TOOL_REGISTRY:
        if dep.config_section != ConfigSection.LSP_SERVERS or dep.on_demand:
            continue
        config_entry = lsp_servers.get(dep.key)
        if config_entry is None:
            continue
        languages: list[str] = list(config_entry.get("languages", []) or [dep.key])

        paths: list[Path] = []
        fallback_available = False
        requires_npm = False
        reason_requirement = f"{dep.binary_name} not installed"
        reason_binary = f"{dep.binary_name} binary not found"

        if dep.kind is ToolKind.NATIVE:
            if platform_bin_dir is not None:
                paths.append(platform_bin_dir / f"{dep.binary_name}{native_ext}")
            else:
                reason_requirement = f"{dep.binary_name} unavailable on this platform"
                reason_binary = reason_requirement
        elif dep.kind is ToolKind.NODE:
            requires_npm = True
            reason_requirement = npm_missing
            paths.append(target_dir / "node_modules" / ".bin" / f"{dep.binary_name}{node_ext}")
            # Python pyright also resolves from the active environment.
            if dep.key == "python":
                env_path = shutil.which("pyright-langserver") or shutil.which("pyright-python-langserver")
                fallback_available = bool(env_path)
                reason_requirement = "pyright-langserver not found in node_modules or active environment"
                reason_binary = reason_requirement
        elif dep.kind is ToolKind.ARCHIVE:
            # An archive is validated by its launcher, or for JDTLS by directory
            # presence (+ plugins/ subdir), mirroring has_required_tools.
            subdir = dep.archive_subdir or dep.key
            paths.append(archive_launcher_path(target_dir, dep) or target_dir / "bin" / subdir)
            reason_requirement = f"{subdir} installation not found"
            reason_binary = reason_requirement
            # Java analysis can still proceed when a system Java 21+ is available
            # (jdtls's bundled JRE is the default, but not strictly required).
            if dep.key == "java":
                fallback_available = bool(find_java_21_or_later())
                reason_binary = "jdtls or Java 21+ not found"
        elif dep.kind is ToolKind.PACKAGE_MANAGER:
            pm_path = package_manager_tool_path(target_dir, dep)
            if pm_path is not None:
                paths.append(pm_path)
            manager = (
                dep.source.manager_binary if isinstance(dep.source, PackageManagerToolSource) else "package manager"
            )
            if pm_path is None:
                reason_requirement = f"{dep.binary_name} unavailable on this platform"
            else:
                reason_requirement = f"{dep.binary_name} not installed ({manager} unavailable or install failed)"
            reason_binary = reason_requirement

        health_check = check_rust_toolchain if dep.key == "rust" else None
        for lang in languages:
            checks.append(
                LanguageSupportCheck(
                    language=lang,
                    paths=list(paths),
                    requires_npm=requires_npm,
                    fallback_available=fallback_available,
                    reason_if_requirement_missing=reason_requirement,
                    reason_if_binary_missing=reason_binary,
                    health_check=health_check,
                )
            )
    return checks


if __name__ == "__main__":
    main()

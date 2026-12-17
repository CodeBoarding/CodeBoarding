"""Declarative registry of external tool dependencies.

Layered: registry (data) -> paths -> manifest / installers -> __init__ (re-exports).
"""

from .registry import (  # noqa: F401
    ALL_LANGUAGE_KEYS,
    DEFAULT_LANGUAGE_KEYS,
    KOTLIN_LSP_ASSETS,
    KOTLIN_LSP_PIN_FILE,
    KOTLIN_LSP_URL_TEMPLATE,
    PINNED_NODE_VERSION,
    TOOL_REGISTRY,
    TOOLS_REPO,
    TOOLS_TAG,
    GitHubToolSource,
    PackageManagerToolSource,
    ProgressCallback,
    ToolDependency,
    ToolKind,
    UpstreamToolSource,
    kotlin_lsp_build,
    kotlin_lsp_source,
)
from .paths import (  # noqa: F401
    MINIMUM_NODE_MAJOR_VERSION,
    embedded_node_path,
    ensure_node_on_path,
    exe_suffix,
    get_servers_dir,
    node_is_acceptable,
    node_version_tuple,
    npm_subprocess_env,
    platform_bin_dir,
    preferred_node_path,
    preferred_npm_command,
    user_data_dir,
)
from .manifest import (  # noqa: F401
    acquire_lock,
    build_config,
    has_required_tools,
    needs_install,
    read_manifest,
    resolve_config,
    resolve_config_from_path,
    required_tools,
    tool_fingerprint,
    write_manifest,
)
from .installers import (  # noqa: F401
    NODEENV_VERSION_STAMP,
    archive_launcher_path,
    archive_tool_is_installed,
    asset_url,
    download_asset,
    embedded_node_is_healthy,
    initialize_nodeenv_globals,
    install_archive_tool,
    install_embedded_node,
    install_native_tools,
    install_node_tools,
    install_package_manager_tools,
    package_manager_tool_is_current,
)
from .manifest import package_manager_tool_path  # noqa: F401
from .grammars import download_kotlin_grammar, kotlin_language  # noqa: F401

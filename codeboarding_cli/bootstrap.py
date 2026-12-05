import argparse
import logging
from pathlib import Path

from agents.llm_config import configure_models, validate_api_key_provided
from agents.llm_errors import LLMQuotaError, raise_if_codeboarding_quota_spent
from health.plugins import get_registries, load_plugins
from diagram_analysis.run_context import RunPaths
from infra.install import enable_on_demand_install, ensure_tools
from infra.logging_config import setup_logging
from infra.monitoring.telemetry.events import capture_error
from infra.user_config import ensure_config_template, load_user_config
from infra.utils import CODEBOARDING_DIR_NAME
from infra.vscode_constants import update_config

logger = logging.getLogger(__name__)


def resolve_local_run_paths(args: argparse.Namespace) -> RunPaths:
    """Derive the paths + project name shared by all local-mode commands.

    Pure: no I/O, no mkdir. Callers decide when to create the output directory,
    since ``bootstrap_environment`` vs ``mkdir`` ordering differs by command.
    """
    repo_path = args.local.resolve()
    output_dir = args.output_dir.resolve() if args.output_dir else repo_path / CODEBOARDING_DIR_NAME
    project_name = args.project_name or repo_path.name
    return RunPaths(repo_path=repo_path, output_dir=output_dir, project_name=project_name)


def bootstrap_environment(output_dir: Path, binary_location: Path | None, *, full_run: bool = False) -> None:
    """Logging, configuration, models and tools for one CLI run.

    ``full_run`` also checks the hosted quota before tool installs and static analysis: a full run spends
    minutes there before its first LLM call. Incremental runs are short and may need no LLM call at all,
    so a spent quota stops them only if they reach one.
    """
    setup_logging(log_dir=output_dir)
    ensure_config_template()
    user_cfg = load_user_config()
    user_cfg.apply_to_env()
    configure_models(agent_model=user_cfg.llm.agent_model)
    validate_api_key_provided()
    if full_run:
        try:
            raise_if_codeboarding_quota_spent()
        except LLMQuotaError as error:
            # Mid-run quota errors reach PostHog through track_analysis; this one stops the run before it.
            capture_error("quota_check", error)
            raise
    load_plugins(get_registries())
    if binary_location is not None:
        update_config(binary_location)
    else:
        # Why: ensure_tools() already short-circuits via needs_install() and also
        # repairs a deleted ~/.codeboarding/servers/nodeenv/ independently of the
        # fingerprint check. Pre-gating with needs_install() here would skip that
        # repair when binaries look current but the runtime directory was deleted.
        # Only the base tools here: the analysis installs its languages' servers once it has found them.
        ensure_tools(auto_install_npm=True, auto_install_vcpp=True, languages=())
        enable_on_demand_install(auto_install_npm=True, auto_install_vcpp=True)

"""Model-adapted prompts for deterministic scope analysis."""

from agents.prompts.profiles import PromptProfile, resolve_prompt_profile
from agents.prompts.shared import (
    SCOPE_ANALYSIS_MESSAGE,
    SCOPE_ANALYSIS_SYSTEM_MESSAGE,
    STE_WRITING_RULES,
    STRICT_SCOPE_ANALYSIS_MESSAGE_SUFFIX,
    STRICT_SCOPE_ANALYSIS_SYSTEM_SUFFIX,
)


def get_scope_analysis_prompts(profile: PromptProfile) -> tuple[str, str]:
    """Return scope-analysis system and task prompts for a model profile."""
    system = SCOPE_ANALYSIS_SYSTEM_MESSAGE
    task = SCOPE_ANALYSIS_MESSAGE
    if profile is PromptProfile.STRICT:
        system += STRICT_SCOPE_ANALYSIS_SYSTEM_SUFFIX
        task += STRICT_SCOPE_ANALYSIS_MESSAGE_SUFFIX
    return system + STE_WRITING_RULES, task


__all__ = [
    "PromptProfile",
    "get_scope_analysis_prompts",
    "resolve_prompt_profile",
]

"""Model-adapted prompts for deterministic scope analysis."""

from agents.prompts.profiles import PromptProfile, resolve_prompt_profile
from agents.prompts.shared import (
    SCOPE_ANALYSIS_MESSAGE,
    SCOPE_ANALYSIS_SYSTEM_MESSAGE,
    STRICT_SCOPE_ANALYSIS_MESSAGE_SUFFIX,
    STRICT_SCOPE_ANALYSIS_SYSTEM_SUFFIX,
)


def get_scope_analysis_prompts(profile: PromptProfile) -> tuple[str, str]:
    """Return scope-analysis system and task prompts for a model profile."""
    if profile is PromptProfile.STRICT:
        return (
            SCOPE_ANALYSIS_SYSTEM_MESSAGE + STRICT_SCOPE_ANALYSIS_SYSTEM_SUFFIX,
            SCOPE_ANALYSIS_MESSAGE + STRICT_SCOPE_ANALYSIS_MESSAGE_SUFFIX,
        )
    return SCOPE_ANALYSIS_SYSTEM_MESSAGE, SCOPE_ANALYSIS_MESSAGE


__all__ = [
    "PromptProfile",
    "get_scope_analysis_prompts",
    "resolve_prompt_profile",
]

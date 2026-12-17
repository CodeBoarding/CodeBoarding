import pytest

from agents.prompts import (
    PromptProfile,
    get_scope_analysis_prompts,
    resolve_prompt_profile,
)
from agents.prompts.shared import (
    SCOPE_ANALYSIS_MESSAGE,
    SCOPE_ANALYSIS_SYSTEM_MESSAGE,
    STE_WRITING_RULES,
    STRICT_SCOPE_ANALYSIS_MESSAGE_SUFFIX,
    STRICT_SCOPE_ANALYSIS_SYSTEM_SUFFIX,
)


def test_standard_prompts_cover_the_scope_analysis_task() -> None:
    scope_system, scope_task = get_scope_analysis_prompts(PromptProfile.STANDARD)

    assert "deterministic component groups" in scope_system
    assert "{scope_context}" in scope_task


@pytest.mark.parametrize(
    "profile, system_suffix, task_suffix",
    [
        (PromptProfile.STANDARD, "", ""),
        (PromptProfile.STRICT, STRICT_SCOPE_ANALYSIS_SYSTEM_SUFFIX, STRICT_SCOPE_ANALYSIS_MESSAGE_SUFFIX),
    ],
)
def test_writing_rules_only_extend_the_system_prompt(
    profile: PromptProfile, system_suffix: str, task_suffix: str
) -> None:
    system, task = get_scope_analysis_prompts(profile)

    assert system == SCOPE_ANALYSIS_SYSTEM_MESSAGE + system_suffix + STE_WRITING_RULES
    assert task == SCOPE_ANALYSIS_MESSAGE + task_suffix
    assert system.count("only to user-facing natural-language output") == 1
    assert "Simplified Technical English" not in task


def test_strict_prompts_add_output_checklists() -> None:
    scope_system, scope_task = get_scope_analysis_prompts(PromptProfile.STRICT)

    assert "Mandatory execution order" in scope_system
    assert "Final checklist" in scope_task


def test_local_model_families_resolve_to_strict_profile() -> None:
    for model in ("qwen3:30b", "deepseek-v4-flash", "zai/glm-4.7", "moonshot/kimi-k2"):
        assert resolve_prompt_profile(model) is PromptProfile.STRICT


def test_existing_strong_model_families_use_standard_profile() -> None:
    for model in ("gpt-4o", "google/gemini-3.8-flash", "anthropic/claude-sonnet-5"):
        assert resolve_prompt_profile(model) is PromptProfile.STANDARD

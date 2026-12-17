import pytest

from agents.prompts import (
    PromptProfile,
    get_scope_analysis_prompts,
    resolve_prompt_profile,
)


def test_standard_prompts_cover_the_scope_analysis_task() -> None:
    scope_system, scope_task = get_scope_analysis_prompts(PromptProfile.STANDARD)

    assert "deterministic component groups" in scope_system
    assert "{scope_context}" in scope_task


@pytest.mark.parametrize("profile", PromptProfile)
def test_architecture_prose_stays_grounded(profile: PromptProfile) -> None:
    system, task = get_scope_analysis_prompts(profile)

    assert "short active sentences" in system
    assert "concrete verbs" in system
    assert "one term per concept" in system
    assert "inputs and outputs only when the evidence supports them" in system
    assert "identifiers, evidence, uncertainty and technical detail" in system
    assert "scope's purpose and main flow" in task
    assert "what this component does" in task
    assert "verb phrase from source to target" in task
    assert "how the source symbol uses the target" in task
    assert "match both the current code and the writing rules" in task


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

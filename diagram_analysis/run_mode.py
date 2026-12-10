"""Mode tag for analyze runs (wire payloads, TypedDicts, CLI emits)."""

from __future__ import annotations

from enum import StrEnum


class RunMode(StrEnum):
    FULL = "full"
    INCREMENTAL = "incremental"


class Reuse(StrEnum):
    """What an incremental run made of the analysis it found: the CLI's ``reuse`` field."""

    UNCHANGED = "unchanged"  # nothing moved: returned as it is
    RESAVED = "resaved"  # only the writer moved: saved again, no LLM call
    INCREMENTAL = "incremental"  # files changed: updated in place
    DEPTH = "depth"  # the depth moved: the stored specification replayed to it
    REGROUPED = "regrouped"  # a static, grouping or LLM version moved: regrouped, keeping ids
    FULL = "full"  # no analysis to start from

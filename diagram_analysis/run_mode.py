"""Mode tag for analyze runs (wire payloads, TypedDicts, CLI emits)."""

from __future__ import annotations

from enum import StrEnum


class RunMode(StrEnum):
    FULL = "full"
    INCREMENTAL = "incremental"


class Reuse(StrEnum):
    """What an incremental run made of the analysis it found: the CLI's ``reuse`` field."""

    UNCHANGED = "unchanged"  # nothing moved: returned as it is
    RESAVED = "resaved"  # nothing a component holds changed (the writer moved, a rebuilt language found the same calls)
    INCREMENTAL = "incremental"  # files, or the calls a rebuilt language finds, changed: updated in place
    DEPTH = "depth"  # the depth moved: the stored specification replayed to it
    REGROUPED = "regrouped"  # a static, grouping or LLM version moved: regrouped, keeping ids
    FULL = "full"  # no analysis to start from

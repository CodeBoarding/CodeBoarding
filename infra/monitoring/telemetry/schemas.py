"""Pydantic models for telemetry payloads.

Event models are dumped with ``model_dump(exclude_none=True)`` at the call site
so optional fields are simply absent rather than arriving as ``null``.
"""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel


class Carry(StrEnum):
    """What a full run takes from the analysis it replaces. ``None`` where one is expected: nothing."""

    NAMES = "names"
    """Its ids, with its names and descriptions shown to the model."""
    IDS = "ids"
    """Its ids only."""


class LanguageStat(BaseModel):
    language: str
    loc: int
    percentage: float


class RepoScanned(BaseModel):
    version: str
    repo: str
    total_loc: int
    language_count: int
    languages: list[LanguageStat]
    stack: str
    run_id: str | None = None


class LspAnalysisResult(BaseModel):
    version: str
    repo: str
    language: str
    loc: int
    status: str
    duration_ms: int
    source_file_count: int = 0
    node_count: int = 0
    edge_count: int = 0
    reference_count: int = 0
    diagnostic_file_count: int = 0
    diagnostic_count: int = 0
    parsed_file_count: int = 0
    parse_error_file_count: int = 0
    parse_error_node_count: int = 0
    parse_error_samples: list[dict] = []
    quality_status: str = "ok"
    zero_nodes_with_loc: bool = False
    zero_edges_with_loc: bool = False
    run_id: str | None = None


class MemberHashSample(BaseModel):
    node_kind: str
    lines_past_eof: int | None = None
    trailing_newline: bool | None = None


class MemberHashResult(BaseModel):
    version: str
    language: str
    unhashed_member_count: int
    unhashed_member_samples: list[MemberHashSample] = []
    quality_status: Literal["ok", "warning"]
    run_id: str | None = None


class AnalysisStarted(BaseModel):
    command: str
    version: str
    run_id: str | None = None
    depth_cap: int | None = None


class AnalysisCompleted(BaseModel):
    command: str
    version: str
    status: str
    duration_ms: int
    model_name: str | None = None
    total_tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    run_id: str | None = None
    depth_cap: int | None = None
    # Set by a full run only.
    carry: Carry | None = None
    components_carried: int | None = None
    names_reused: int | None = None


class TokenSnapshot(BaseModel):
    model_name: str | None = None
    total_tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

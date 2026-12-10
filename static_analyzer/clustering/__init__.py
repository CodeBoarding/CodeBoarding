"""Clustering of call graphs: the names partition, the service that applies it, and the result types.

``service`` is the entry point; ``names`` drafts and replays the tree specification;
``models`` holds the result types the agents consume.
"""

from static_analyzer.clustering.models import (
    ClusterConnectionEdge,
    ClusterGroup,
    ClusterResult,
    ClusterScopeResult,
    GroupConnection,
)

GROUPING_VERSION = 1
"""What the grouping makes of the same static analysis: this package and the third-party packages ``uv.lock`` pins.
Bump it with a change that can alter a tree; an analysis built with another is regrouped, keeping names that hold.
``test_tag_version_guard`` fails until it moves with the code."""

__all__ = [
    "ClusterConnectionEdge",
    "ClusterGroup",
    "ClusterResult",
    "ClusterScopeResult",
    "GroupConnection",
    "GROUPING_VERSION",
]

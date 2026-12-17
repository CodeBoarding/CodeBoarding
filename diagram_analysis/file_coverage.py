"""File coverage utility for tracking analyzed vs excluded files."""

from collections import Counter
from collections.abc import Collection
from pathlib import Path
from typing import TYPE_CHECKING

from infra.repo_utils import normalize_paths

if TYPE_CHECKING:
    from infra.repo_utils.ignore import RepoIgnoreManager


class FileCoverage:
    """Manages file coverage data for repository analysis.

    Uses Path objects and set operations for efficiency.
    """

    def __init__(self, repo_path: Path, ignore_manager: "RepoIgnoreManager"):
        """Initialize FileCoverage with repository path and ignore manager.

        Args:
            repo_path: Root path of the repository
            ignore_manager: Manager for determining file exclusion reasons
        """
        self.repo_path = Path(repo_path)
        self.ignore_manager = ignore_manager

    def build(self, all_text_files: Collection[Path], analyzed_files: Collection[Path]) -> dict:
        """Build file coverage data from scratch.

        Args:
            all_text_files: Set of all text file paths in the repository
            analyzed_files: Set of file paths that were analyzed

        Returns:
            Dictionary with analyzed_files, not_analyzed_files, and summary
        """
        # Normalize all paths to relative
        normalized_all = normalize_paths(all_text_files, self.repo_path)
        normalized_analyzed = normalize_paths(analyzed_files, self.repo_path)

        # Files not analyzed
        not_analyzed = normalized_all - normalized_analyzed

        # Build list of not analyzed files with reasons
        not_analyzed_files = []
        for file_path in sorted(not_analyzed):
            reason = self.ignore_manager.categorize_file(file_path)
            not_analyzed_files.append({"path": str(file_path), "reason": reason})

        # Count reasons using Counter
        reason_counts = Counter(f["reason"] for f in not_analyzed_files)

        return {
            "analyzed_files": sorted(str(f) for f in normalized_analyzed),
            "not_analyzed_files": not_analyzed_files,
            "summary": {
                "total_files": len(normalized_all),
                "analyzed": len(normalized_analyzed),
                "not_analyzed": len(not_analyzed),
                "not_analyzed_by_reason": dict(reason_counts),
            },
        }

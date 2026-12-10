"""Domain model for the incremental change set.

Pure data + methods, no I/O. Produced by the content-hash fingerprint diff
(:func:`codeboarding_workflows.fingerprint_diff.detect_changes_from_fingerprint`),
consumed by the incremental analysis pipeline:

- file-level accessors: ``added_files``, ``modified_files``, ``deleted_files``,
  ``renames``, ``file_status(path)``
- per-file drill-down: ``get_file(path)`` -> :class:`FileChange`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from agents.change_status import ChangeStatus


class ChangeDetectionError(RuntimeError):
    """Raised when git-based change detection cannot produce a trustworthy diff."""


class ChangeType(Enum):
    """Git diff status codes."""

    ADDED = "A"
    COPIED = "C"
    DELETED = "D"
    MODIFIED = "M"
    RENAMED = "R"
    TYPE_CHANGED = "T"
    UNMERGED = "U"
    UNKNOWN = "X"

    @classmethod
    def from_status_code(cls, code: str) -> ChangeType:
        try:
            return cls(code.upper())
        except ValueError:
            return cls.UNKNOWN


@dataclass
class FileChange:
    """One file's worth of change data from a git diff."""

    status_code: str
    file_path: str
    old_path: str | None = None
    similarity: int | None = None

    @property
    def change_type(self) -> ChangeType:
        return ChangeType.from_status_code(self.status_code)

    def is_rename(self) -> bool:
        return self.change_type == ChangeType.RENAMED

    def is_content_change(self) -> bool:
        """True if file content was modified (not just metadata/rename)."""
        return self.change_type in (ChangeType.MODIFIED, ChangeType.ADDED)

    def is_structural(self) -> bool:
        """True if this affects file existence (add/delete)."""
        return self.change_type in (ChangeType.ADDED, ChangeType.DELETED)


@dataclass
class ChangeSet:
    """A set of file (and per-file method) changes between two source states.

    Produced from a content-hash fingerprint diff (:meth:`from_changed_files`).
    Empty ``files`` + non-None ``error`` means detection failed — callers check
    ``error`` first.
    """

    files: list[FileChange] = field(default_factory=list)
    error: str | None = None

    def get_file(self, file_path: str) -> FileChange | None:
        for file_diff in self.files:
            if file_diff.file_path == file_path:
                return file_diff
        return None

    def is_empty(self) -> bool:
        return not self.files

    @property
    def added_files(self) -> list[str]:
        return [f.file_path for f in self.files if f.change_type == ChangeType.ADDED]

    @property
    def modified_files(self) -> list[str]:
        return [f.file_path for f in self.files if f.change_type == ChangeType.MODIFIED]

    @property
    def deleted_files(self) -> list[str]:
        return [f.file_path for f in self.files if f.change_type == ChangeType.DELETED]

    @property
    def renames(self) -> dict[str, str]:
        """old_path -> new_path for rename entries."""
        return {f.old_path: f.file_path for f in self.files if f.is_rename() and f.old_path}

    def has_renames_or_copies(self) -> bool:
        return any(f.change_type in (ChangeType.RENAMED, ChangeType.COPIED) for f in self.files)

    def file_status(self, file_path: str) -> ChangeStatus:
        """Return the ``ChangeStatus`` for *file_path*, or UNCHANGED if unknown.

        Why the ``__members__`` lookup: ``ChangeType`` and ``ChangeStatus`` share
        member names (``ADDED``, ``MODIFIED``, ``DELETED``, ``RENAMED``) but have
        disjoint string values (``"A"`` vs ``"added"``). Looking up by ``.name``
        stays correct if either enum grows a new shared member.
        """
        fc = self.get_file(file_path)
        if fc is None:
            return ChangeStatus.UNCHANGED
        return ChangeStatus.__members__.get(fc.change_type.name, ChangeStatus.UNCHANGED)

    def to_dict(self) -> dict[str, object]:
        return {
            "changes": [
                {
                    "change_type": f.status_code,
                    "file_path": f.file_path,
                    "old_path": f.old_path,
                    "similarity": f.similarity,
                }
                for f in self.files
            ],
        }

    @classmethod
    def from_changed_files(cls, added: list[str], modified: list[str], deleted: list[str]) -> ChangeSet:
        """Build a ChangeSet from explicit changed-file lists.

        The content-hash path diffs two per-file fingerprint maps and hands us
        the result.
        """
        files = (
            [FileChange(status_code="A", file_path=p) for p in added]
            + [FileChange(status_code="M", file_path=p) for p in modified]
            + [FileChange(status_code="D", file_path=p) for p in deleted]
        )
        return cls(files=files)

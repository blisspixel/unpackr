"""Structured tool evidence for Unpackr's positive-damage invariant (I11).

Only a tool verdict backed by positive damage evidence may justify removing a
download or listing it for re-download. Machine failures, timeouts, stalls,
unreadable permissions, and user cancellations are held for retry instead.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

type EvidenceClass = Literal["positive_damage", "repairable", "not_judged", "machine_failure", "cancelled"]
type EndReason = Literal["exit", "stall", "cap", "cancel", "error"]

# Removal reason codes that represent download damage (as opposed to routine junk,
# samples, unfinished markers, or security bait). Removing a file with any of these
# reason codes requires a ToolEvidence instance classified as ``positive_damage``.
DAMAGE_REASON_CODES: frozenset[str] = frozenset(
    {
        "archive_corrupt",
        "archive_unlistable",
        "archive_incomplete",
        "archive_volume_missing",
        "archive_password",
        "par2_damaged",
        "video_corrupt",
        "video_truncated",
        "video_duration_missing",
        "video_read_failed",
        "video_empty_file",
    }
)


@dataclass(frozen=True)
class ToolEvidence:
    """Recorded evidence explaining why an external tool or preflight judged an item."""

    tool: str
    exit_code: int | None
    end_reason: EndReason
    classification: EvidenceClass
    matched_line: str = ""
    duration_s: float = 0.0
    tool_version: str = ""

    @property
    def is_positive_damage(self) -> bool:
        """True only when a tool or deterministic check positively observed content damage."""
        return self.classification == "positive_damage"

    def summary(self) -> str:
        """Return a concise single-line explanation suitable for JSON items and logs."""
        line = " ".join(self.matched_line.split())
        if len(line) > 160:
            line = f"{line[:157]}..."
        if line:
            return f"{self.tool}: {line}"
        if self.exit_code is not None:
            return f"{self.tool}: exit {self.exit_code} ({self.end_reason})"
        return f"{self.tool}: {self.end_reason}"


def infer_end_reason(
    process_tracker: Any = None,
    *,
    code: int | None,
    success: bool,
    meta_end_reason: EndReason | None = None,
) -> EndReason:
    """Determine how a subprocess call ended, honoring tracker cancellation and supervisor metadata."""
    if getattr(process_tracker, "cancellation_requested", False):
        return "cancel"
    if meta_end_reason is not None:
        return meta_end_reason
    if not success and code == -1:
        return "cap"
    if code is not None and code >= 0 and (code == 255 or (code & 0xFF) == 255):
        return "cancel"
    return "exit"

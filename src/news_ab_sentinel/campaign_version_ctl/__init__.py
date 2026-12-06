"""M3: SQLite WAL optimistic-locked edition control and config-digest cache invalidation."""

from .contracts import (
    CacheInvalidationEvent,
    ChannelEditionRecord,
    EditionCommitReceipt,
    EditionDiffSummary,
    StaleEditionConflictError,
)
from .service import CampaignVersionControlService

__all__ = [
    "CacheInvalidationEvent",
    "CampaignVersionControlService",
    "ChannelEditionRecord",
    "EditionCommitReceipt",
    "EditionDiffSummary",
    "StaleEditionConflictError",
]

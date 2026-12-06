"""M2: Zero-overlap mutually exclusive traffic slot allocator and active window conflict guard."""

from .contracts import (
    CampaignSlotProposal,
    ChannelMutexSnapshot,
    MutexConflictError,
    MutexSlotBand,
    SlotOverlapConflict,
    StaleRoutingCacheError,
)
from .service import MutexSlotAllocatorService

__all__ = [
    "CampaignSlotProposal",
    "ChannelMutexSnapshot",
    "MutexConflictError",
    "MutexSlotAllocatorService",
    "MutexSlotBand",
    "SlotOverlapConflict",
    "StaleRoutingCacheError",
]

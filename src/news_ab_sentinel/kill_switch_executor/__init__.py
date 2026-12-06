"""M6: Automated negative-complaint kill-switch executor and default strategy rollback."""

from .contracts import (
    KillSwitchDecision,
    KillSwitchPolicy,
    KillSwitchTicket,
    RollbackOutcome,
)
from .service import KillSwitchExecutorService

__all__ = [
    "KillSwitchDecision",
    "KillSwitchExecutorService",
    "KillSwitchPolicy",
    "KillSwitchTicket",
    "RollbackOutcome",
]

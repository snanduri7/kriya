"""MR-2 step E/F: the outcome of an apply run whose own report was lost (interrupted after the MR journal said APPLYING).

Settled by the commit's own canonical authority, ``commit_service.interrupted_commit_outcome`` (the commit evidence journal, trusted as
COMMITTED only where the owning run's settled record agrees), for the run id the apply run itself recorded in the journal when it was
authorized. Never guessed. A separate module so the enforce loop's import graph does not gain the commit service through mr_prepare.
"""
from __future__ import annotations

from kriya.config.mr_approval import APPLIED, FAILED, RECOVERY_REQUIRED
from kriya.workflow.commit_service import interrupted_commit_outcome


def commit_outcome_of_run(workspace_path: str, run_id: str) -> str:
    """APPLIED (the candidate is in the workspace and the commit is settled), FAILED (nothing of this run's commit is durable, or it was
    proven rolled back: the workspace is unchanged), RECOVERY_REQUIRED (started and not proven finished, or unreadable)."""
    outcome = interrupted_commit_outcome(workspace_path, run_id, {})
    if outcome == "COMMITTED":
        return APPLIED
    if outcome is None:
        return FAILED
    return RECOVERY_REQUIRED

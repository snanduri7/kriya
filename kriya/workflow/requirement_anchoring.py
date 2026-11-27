"""The model-free requirement anchoring the final gate and the Developer loop's early acceptance check share (moved verbatim from
kriya/workflow/terminal_gate_service.py so kriya/workflow/development_loop.py can use it outside the kernel's import cycle).

``_candidate_evidence``: the candidate's file contents, baselines and evidence fingerprint. ``_anchor_requirements_without_verifier``:
every requirement anchored UNVERIFIED to that fingerprint, so a sealed authority's verdict binds to exactly this candidate."""

from __future__ import annotations

import logging
import os
from typing import Dict, List, Optional, Tuple

from kriya.workflow.edit_safety import content_revision
from kriya.workflow.obligations import ObligationLedger
from kriya.workflow.requirements import RequirementSet

logger = logging.getLogger(__name__)


def _candidate_evidence(goal: str, candidate_root: str, paths: List[str],
                        baseline_root: Optional[str] = None) -> Tuple[Dict[str, str], Dict[str, Optional[str]], str]:
    """(contents, baselines, fingerprint) of the final candidate's files: the fingerprint is the evidence id every requirement record
    and closure of this candidate binds to - deterministic, model-free (whether or not the verifier then runs)."""
    contents: Dict[str, str] = {}
    baselines: Dict[str, Optional[str]] = {}
    for path in paths:
        full = os.path.join(candidate_root, path)
        if os.path.isfile(full):
            with open(full, "r", encoding="utf-8", errors="replace") as handle:
                contents[path] = handle.read()
            before = os.path.join(baseline_root, path) if baseline_root else None
            if before and os.path.isfile(before):
                with open(before, "r", encoding="utf-8", errors="replace") as handle:
                    baselines[path] = handle.read()
            else:
                baselines[path] = None
    files = sorted(contents)
    return contents, baselines, content_revision(goal + "\x00" + "\x00".join(f"{path}\x01{contents[path]}" for path in files))


def _anchor_requirements_without_verifier(requirements: RequirementSet, goal: str, candidate_root: str, paths: List[str],
                                          ledger: ObligationLedger) -> None:
    """MR-2 run 4: with the model-backed verifier off, every requirement is anchored to the final candidate exactly as the verifier path
    anchors it - UNVERIFIED with the candidate's evidence id (a verifier's own verdict is recorded UNVERIFIED too, never proof) - but with
    no model claim (MODEL_VERIFIER_DISABLED). Only deterministic evidence for this candidate then closes it; with none it stays UNVERIFIED
    and the requirement policy refuses it. Dispositioned and non-claim statements are untouched.

    MR-2 run 7 (final-authority repair): a requirement already anchored to an EARLIER candidate (closed, violated or unverified there) is
    anchored again to this one, as the verifier path re-records every requirement on every pass - evidence about candidate 1 never
    closes, and never blocks, candidate 2. A requirement already anchored to this exact candidate keeps its record."""
    from kriya.workflow.requirements import (
        MODEL_VERIFIER_DISABLED,
        RequirementOutcome,
        record_requirement_verdicts,
        requirement_obligation_id,
        requirement_outcomes,
    )

    _contents, _baselines, fingerprint = _candidate_evidence(goal, candidate_root, paths)

    def anchored_here(rid: str) -> bool:
        record = ledger.current(requirement_obligation_id(rid))
        return record is not None and (record.evidence or {}).get("evidence_id") == fingerprint

    pending = [rid for rid, outcome in requirement_outcomes(ledger, requirements).items()
               if outcome not in (RequirementOutcome.NOT_A_CLAIM, RequirementOutcome.DISPOSITIONED) and not anchored_here(rid)]
    if not pending:
        return
    record_requirement_verdicts(
        ledger, requirements,
        {rid: (RequirementOutcome.UNVERIFIED, "no model verifier ran (spec compliance disabled)", MODEL_VERIFIER_DISABLED) for rid in pending},
        revision="terminal", evidence_fingerprint=fingerprint, source="workflow_controller.terminal_requirements",
        gate_evidence=["enforce terminal gates: every subtask verified"], only=pending,
    )

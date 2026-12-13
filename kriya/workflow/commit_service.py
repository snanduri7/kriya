"""The enforce run's terminal commit (PRD-030).

``commit_verified_candidate`` is the only way the enforce controller moves a
verified candidate into the real workspace. It accepts only a
commit-eligible :class:`~kriya.workflow.terminal_gate_service.TerminalGateReport`,
so a candidate that has not passed every terminal gate can never be
committed. It stages the plan's final action for each approved path as one
revision-grounded batch, and commits it through
kriya/workflow/terminal_commit.py (PRD-004/005/007/029). The generation
workflow's own terminal apply uses the same module, so there is a single
commit implementation.

Controlled commit outcomes come back as a typed result, never raised. An
unexpected exception from the commit propagates, as it did before this
module existed.
"""

from __future__ import annotations

import dataclasses
import os
import re
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from kriya.config.authority import is_human_in_the_loop
from kriya.policy.approval import (
    APPROVAL_REQUIRED_NOT_GRANTED,
    TRIGGER_DIFF_SIZE,
    TRIGGER_HUMAN_IN_THE_LOOP,
    TRIGGER_PROCESS_PROFILE,
    TRIGGER_REQUIREMENT_ACCEPTANCE,
    MutationApproval,
    MutationApprovalLedger,
    change_approval_triggers,
    mutation_approval_id,
    requirement_acceptance_section,
    resolve_approval,
    sensitive_path_reason,
)
from kriya.repository.commit import CommitState, list_commit_evidence
from kriya.static_analysis.service import StaticAnalysisCommitGuard
from kriya.workflow.edit_safety import StagedFileWrite
from kriya.workflow.obligations import ObligationLedger
from kriya.workflow.plan_schema import EngineeringPlan, FileAction
from kriya.workflow.subtask_checkpoint import topological_subtask_order
from kriya.workflow.terminal_commit import (
    CandidateFile,
    CandidateMaterializationError,
    batch_diffs,
    bind_candidate,
    commit_terminal_candidate,
    materialize_candidate,
)
from kriya.workflow.terminal_gate_service import TerminalGateReport

# (terminal writes, transaction id) -> the PRD-029 ContractRegistry
# transition builder commit_terminal_candidate calls with the candidate hash.
ContractTransitionFor = Callable[[List[StagedFileWrite], str], Callable[..., Any]]


class TerminalCommitNotEligibleError(RuntimeError):
    """A commit was requested for a candidate that did not pass every terminal gate."""


@dataclass(frozen=True)
class TerminalCommitRequest:
    plan: EngineeringPlan
    # The verified candidate; the same path as ``workspace_path`` when the
    # run generated in place (nothing to transfer).
    candidate_root: str
    workspace_path: str
    # Each approved path's revision in the real workspace when the plan
    # started: the base every staged write is grounded on.
    original_plan_revisions: Mapping[str, str]
    approved_plan_hash: str
    obligation_ledger: ObligationLedger
    run_id: str
    contract_transition_for: ContractTransitionFor
    # PRD-031A: built by kriya/static_analysis/service.py::commit_guard from
    # the current configuration and the gate's result.
    static_analysis: StaticAnalysisCommitGuard
    # S7 (C-03): the approval decision for exactly the cumulative batch (``approve_terminal_mutation``); the commit seam refuses without it.
    approval: Optional[MutationApproval] = None


async def approve_terminal_mutation(
    *, plan: EngineeringPlan, candidate_root: str, workspace_path: str, original_plan_revisions: Mapping[str, str], run_id: str,
    autonomy: Any, process_profile_requires_review: bool, ledger: Optional[MutationApprovalLedger], callback: Any,
    requirements_to_accept: Any = (),
) -> Tuple[Optional[MutationApproval], Optional[Dict[str, str]]]:
    """S7: the approval decision for the enforce run's ONE real-workspace mutation, the cumulative plan candidate.

    -> (approval, None) when the commit may be attempted under it, or (None, stop) when nothing may be applied: ``stop`` carries the
    existing ``human_rejected`` (a person declined) or ``approval_required`` (required, and no decision could be obtained) category.

    The triggers are evaluated on the cumulative batch (so a plan cut into small units cannot lower the size measure). When policy requires an
    approval, a granted apply-capable approval of this run whose mutation is EXACTLY the cumulative one (a single unit whose approved change is
    the whole change) is reused and nobody is asked twice; any other final subject - several units, a later repair, any changed byte - is put
    to the person once, as the complete change. A candidate that cannot be materialized has no subject: (None, None), and the commit refuses it.

    TERMINAL-REQUIREMENT-ACCEPTANCE-001: ``requirements_to_accept`` ({"id", "text"} each) are listed in the review; with any, a person is
    ALWAYS asked (trigger ``requirement_acceptance``; no covering approval is reused), and an approval is required=True.
    """
    try:
        writes = plan_terminal_writes(plan, candidate_root, workspace_path, original_plan_revisions)
    except CandidateMaterializationError:
        return None, None
    binding = bind_candidate(writes, workspace_path)
    root = os.path.realpath(workspace_path)
    diffs = batch_diffs(writes, workspace_path)
    triggers: List[str] = []
    sensitive_reason = ""
    if writes and autonomy is not None:
        sensitive_reason = sensitive_path_reason([diff["filepath"] for diff in diffs], autonomy.sensitive_paths)
        triggers = change_approval_triggers(
            human_in_the_loop=is_human_in_the_loop(autonomy.mode), sensitive_match=bool(sensitive_reason),
            diff_lines=sum(len(diff["content"].splitlines()) for diff in diffs), risk_threshold_lines=autonomy.risk_threshold_lines,
            process_profile_requires_review=process_profile_requires_review)
    if writes and requirements_to_accept:
        triggers = [*triggers, TRIGGER_REQUIREMENT_ACCEPTANCE]
    if not triggers:
        return MutationApproval(subject_digest=binding.digest, root=root, run_id=run_id, required=False), None
    covering = (ledger.covering(binding.digest, root=os.path.realpath(candidate_root))
                if ledger is not None and TRIGGER_REQUIREMENT_ACCEPTANCE not in triggers else None)
    if covering is not None:
        # The same decision (its id, outcome and scope), now bound to the terminal batch it covers exactly.
        return dataclasses.replace(covering, root=root, run_id=run_id, triggers=tuple(triggers)), None
    reason = sensitive_reason or (
        "Human-in-the-loop review policy" if TRIGGER_HUMAN_IN_THE_LOOP in triggers
        else "Risk threshold exceeded for the complete change" if TRIGGER_DIFF_SIZE in triggers
        else "Engineering process profile requires review" if TRIGGER_PROCESS_PROFILE in triggers
        else "Requirements need your acceptance")
    reason += (f"\nThis is the complete change this run will apply to your project ({len(diffs)} file(s)). "
               + ("Every check except the requirements listed below has passed on exactly these bytes"
                  if TRIGGER_REQUIREMENT_ACCEPTANCE in triggers else "Every gate has passed on exactly these bytes")
               + "; nothing has been applied yet.")
    if TRIGGER_REQUIREMENT_ACCEPTANCE in triggers:
        reason += requirement_acceptance_section(requirements_to_accept)
    if callback is None:
        return None, {"failure_category": "approval_required", "reason_code": APPROVAL_REQUIRED_NOT_GRANTED,
                      "reason": f"Not applied: human approval of the complete change was required ({reason.splitlines()[0]}) but no approval callback was provided."}
    outcome = await resolve_approval(callback, diffs, reason)
    if outcome.declined:
        return None, {"failure_category": "human_rejected", "reason_code": outcome.reason_code,
                      "reason": "Rejected by user during the approval of the complete change. Nothing was applied."}
    if outcome.unavailable:
        return None, {"failure_category": "approval_required", "reason_code": outcome.reason_code,
                      "reason": f"Not applied: human approval of the complete change was required ({reason.splitlines()[0]}) but no approval decision "
                                f"could be obtained ({outcome.reason_code}); nothing was approved and nobody declined."}
    return MutationApproval(subject_digest=binding.digest, root=root, run_id=run_id, required=True, triggers=tuple(triggers), outcome=outcome,
                            approval_id=mutation_approval_id(binding.digest)), None


@dataclass(frozen=True)
class TerminalCommitResult:
    """``completed`` is True once the real workspace holds the candidate.
    Otherwise ``failure`` says why, and whether the workspace is UNCHANGED
    or UNCERTAIN."""

    completed: bool
    failure: Optional[Dict[str, Any]] = None
    evidence: Optional[Dict[str, Any]] = None
    # PRD-029: the ContractRegistry transition committed with the source.
    contract_registry: Optional[Dict[str, Any]] = None
    # RunRecord persistence failures after the workspace outcome was decided.
    record_errors: Tuple[Dict[str, str], ...] = ()


def plan_terminal_writes(
    plan: EngineeringPlan, candidate_root: str, workspace_path: str, original_plan_revisions: Mapping[str, str],
) -> List[StagedFileWrite]:
    """The verified candidate as one revision-grounded batch, in the final
    action each approved path has after every subtask. The static-analysis
    gate scans this batch; the commit materializes it again and the guard
    proves the two are byte-identical (PRD-031A)."""
    subtasks_by_id = {subtask.id: subtask for subtask in plan.subtasks}
    final_action_by_path: Dict[str, FileAction] = {}
    for sid in topological_subtask_order(plan):
        if sid in subtasks_by_id:
            for planned_file in subtasks_by_id[sid].planned_files:
                final_action_by_path[planned_file.path] = planned_file.action
    return materialize_candidate(candidate_root, workspace_path, [
        CandidateFile(
            relpath=path, expected_base_revision=original_plan_revisions[path],
            expected_base_exists=(action != FileAction.CREATE),
            delete=(action == FileAction.DELETE),
        )
        for path, action in final_action_by_path.items()
    ])


def terminal_writes(request: TerminalCommitRequest) -> List[StagedFileWrite]:
    return plan_terminal_writes(
        request.plan, request.candidate_root, request.workspace_path, request.original_plan_revisions,
    )


def _java_main_classes_of(sources: Dict[str, str]) -> Dict[str, str]:
    # JAVA-ENTRYPOINT-IDENTITY-001: the canonical detector for the final commit's identity check (terminal_commit
    # .entrypoint_identity_refusal). A function-local import: kriya.workflow.attempt is in the kernel's all-import cycle.
    from kriya.workflow.attempt import java_main_classes_of
    return java_main_classes_of(sources)


def _transaction_prefix(run_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", run_id).lstrip("-_")[:100] or "run"


def run_commit_states(workspace_path: str, run_id: str) -> Optional[Dict[str, CommitState]]:
    """The durable state of every commit transaction ``run_id`` has started in ``workspace_path``, from the commit evidence journal
    (the transaction's own authority, written before and settled after the bytes move). ``None`` when the journal cannot be read
    (an unreadable entry of this run, or the directory itself): what happened is then unknown, and the caller must not guess."""
    prefix = _transaction_prefix(run_id) + "-"
    states: Dict[str, CommitState] = {}
    try:
        entries = list_commit_evidence(workspace_path)
    except OSError:
        return None
    for path, evidence, _error in entries:
        if not os.path.basename(path).startswith(prefix):
            continue
        if evidence is None:
            return None
        states[evidence.transaction_id] = evidence.state
    return states


def interrupted_commit_outcome(
    workspace_path: str, run_id: str, before: Optional[Dict[str, CommitState]],
) -> Optional[str]:
    """What the durable records say about a terminal commit that RAISED (an interrupt included) before the service handed a result
    back, against ``before`` (``run_commit_states`` taken just before the commit): ``"COMMITTED"`` (the workspace holds the
    candidate and the commit is SETTLED as such), ``"UNCERTAIN"`` (started and not proven finished or rolled back, the journal
    cannot be read, or the bytes moved but the transaction was not settled COMMITTED: the workspace may hold part of it, or the
    verification that follows the move did not finish), or ``None`` (nothing of this commit is durable, or it was proven rolled back).

    The batch journal says COMMITTED as soon as the bytes move, but the terminal commit only counts as committed after its digest
    re-read and the contract-registry promotion, and it settles the RunRecord cycle last. So a journal COMMITTED is trusted only
    where the commit's own settled record (the owning run's cycle) agrees; without an owning run the journal is all there is."""
    from kriya.control.run_coordinator import owning_run_commits
    from kriya.control.run_record import COMMIT_COMMITTED

    after = run_commit_states(workspace_path, run_id)
    if after is None or before is None:
        return "UNCERTAIN"
    started = {transaction: state for transaction, state in after.items() if transaction not in before}
    cycles = owning_run_commits(workspace_path)
    settled = None if cycles is None else {
        cycle.get("transaction_id"): cycle.get("result") for cycle in cycles[1]}
    committed = [transaction for transaction, state in started.items() if state is CommitState.COMMITTED]
    if committed and (settled is None or any(settled.get(transaction) == COMMIT_COMMITTED for transaction in committed)):
        return "COMMITTED"
    if committed or any(state in (CommitState.IN_PROGRESS, CommitState.UNCERTAIN) for state in started.values()):
        return "UNCERTAIN"
    return None


def commit_verified_candidate(report: TerminalGateReport, request: TerminalCommitRequest) -> TerminalCommitResult:
    """PRD-004: the one real-workspace transaction of an enforce run.

    The commit itself, its durable RunRecord intent and its settled result
    are kriya/workflow/terminal_commit.py's (PRD-007).
    """
    if not report.commit_eligible:
        raise TerminalCommitNotEligibleError(
            "the terminal gates did not pass; the candidate is not eligible for commit")
    if request.candidate_root == request.workspace_path:
        return TerminalCommitResult(completed=True)
    try:
        writes = terminal_writes(request)
    except CandidateMaterializationError as error:
        return TerminalCommitResult(completed=False, failure={
            "reason_code": "CANDIDATE_MATERIALIZATION_FAILED",
            "workspace_state": "UNCHANGED", "error": str(error),
        })
    ledger_revision, ledger_hash = request.obligation_ledger.fingerprint()
    # Unique per cycle: run_id is shared by nested executes (the outer run's
    # id) and reused by resume/trace overrides, and one commit-evidence file
    # must only ever describe one transaction.
    transaction_id = f"{_transaction_prefix(request.run_id)}-{uuid.uuid4().hex[:12]}"
    outcome = commit_terminal_candidate(
        writes, workspace_path=request.workspace_path, transaction_id=transaction_id,
        evidence={
            "approved_plan_hash": request.approved_plan_hash,
            "obligation_ledger_revision": ledger_revision,
            "obligation_ledger_hash": ledger_hash,
            "verification_evidence_ids": [f"commit:{transaction_id}"],
        },
        contract_transition=request.contract_transition_for(writes, transaction_id),
        static_analysis=request.static_analysis,
        verified_candidate=report.verified_candidate,
        approval=request.approval, run_id=request.run_id,
        java_main_classes=_java_main_classes_of,
    )
    if not outcome.committed:
        return TerminalCommitResult(completed=False, failure=outcome.failure_payload())
    # The workspace now holds the verified candidate. Everything after this
    # is persistence/observability and cannot undo that.
    return TerminalCommitResult(
        completed=True,
        evidence=outcome.evidence.to_dict() if outcome.evidence is not None else None,
        contract_registry=outcome.contract_registry,
        record_errors=tuple(outcome.record_errors),
    )

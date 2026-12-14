"""Recovery after a failed Developer + Quality Gates attempt (PRD-031).

:class:`RecoveryCoordinator` sequences one failed attempt's recovery in
three steps:

1. **classify.** :func:`classify_attempt_exception` turns whatever the
   attempt raised into one typed :class:`Failure`, with the facts the
   recording step needs. It reads only the exception, the attempt mode and
   the scope-denial grounding.
2. **record.** The failure is recorded into the run's state: the failure
   ledger, the retry evidence, live lookup, LSP grounding and the budget
   charge. This is the existing machinery in kriya/workflow/retry_strategy.py,
   injected as ``record_failure``.
3. **decide.** :func:`conclude_attempt_failure` reads only the recorded
   state. It stops at a plan-scope conflict or when no progress is being
   made. Otherwise it defers to the pure retry policy
   (kriya/workflow/retry_policy.py) and finalizes a run whose budgets are
   exhausted.

The coordinator decides nothing itself: every stop/continue decision is the
retry policy's, or one of the two state flags the recording step sets. It
never imports attempt.py or retry_strategy.py; retry_strategy imports it.
``retry_strategy.handle_attempt_failure`` stays the compatibility entry
point the retry loop calls.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from kriya.core.attempt_evidence import scope as attempt_evidence_scope
from kriya.policy.errors import PolicyDeniedError
from kriya.tools.containment import ContainmentSetupError
from kriya.workflow.failure import Failure
from kriya.workflow.model_transition import fallback_routing_for_context
from kriya.workflow.repair_contract import RepairContractStatus
from kriya.workflow.retry_policy import RetryAction, RetryDecision, decide_for_state
from kriya.workflow.run_events import EventAuthority, RunEvent
from kriya.workflow.state import GenerationState
from kriya.workflow.verifier_semantic import VERIFIER_SEMANTIC_AUTHORITY_REQUIRED
from kriya.workflow.worktree import remove_git_worktree

logger = logging.getLogger(__name__)

# Exception types only Kriya's own control-plane code raises by accident
# (never a deliberate "the model/input was bad" signal). ValueError is
# deliberately excluded: DeveloperAgent uses it for a malformed response,
# an ordinary retryable model failure. See docs/design.md §11.3.
#
# AttributeError and NameError (Q5, 2026-10-21) are the same accidental coding error, and a Developer retry cannot repair them. They are
# internal only because an UNTRUSTED input is translated into a typed failure before it can raise one here: a provider's reply is shape-checked
# at the decode boundary (inference_runtime.malformed_provider_reply - a ValueError, REQUEST, retryable; every field's null/type is checked, addendum #4) and a malformed skill-gap entry is
# discarded at its own boundary. The first version of this comment claimed that for every provider reply; E.1 of the consolidated addendum
# #3 MEASURED it false (the adapters raised a raw AttributeError for a null message, and the widened set turned a transient malformed reply
# into a hard stop) and the adapters were corrected. Not every model-output shape is translated yet: a file entry whose filepath is not a
# string still raises a raw TypeError (an internal stop at both SHAs, pre-existing). UnboundLocalError (a NameError subclass) stays listed.
INTERNAL_FRAMEWORK_ERROR_TYPES = (UnboundLocalError, TypeError, KeyError, AssertionError, AttributeError, NameError)

# (exception, attempt context) -> the plan_scope_conflict Failure a validated
# scope denial grounds into, or a falsy value when it cannot be grounded.
ScopeDenialGrounding = Callable[[Exception, Any], Any]


@dataclass(frozen=True)
class ClassifiedAttemptFailure:
    """One failed attempt, classified. ``failure`` is what the recording step
    records; the flags are the classification facts it acts on."""

    failure: Failure
    raw_error_context: str
    # The retry mode as logged: "full-set", "targeted", "missing_files", ...
    attempt_mode: str
    # B4: a PolicyDeniedError that could not be grounded into a plan-scope
    # conflict - a policy refusal of this authority decision, terminal whatever
    # its reason code (FILE_OUTSIDE_VALIDATED_SUBTASK_SCOPE, PLAT-039's
    # TRUSTED_CONTROL_PATH_DENIED, SENSITIVE_PATH_DENIED, ...); its reason code
    # is ``unrecoverable_denial_reason``. (The name predates B4.)
    unrecoverable_scope_denial: bool
    internal_framework_bug: bool
    containment_setup_failure: bool
    unrecoverable_denial_reason: Optional[str] = None
    # MODEL-CANDIDATE-UNAVAILABLE-001: the attempt ended on a refusal made BEFORE any provider request, about the
    # model candidate itself and not about the candidate change - production admission (MODEL_BINDING_NOT_QUALIFIED) or
    # a request that cannot fit the candidate's window (CONTEXT_/OUTPUT_BUDGET_UNSATISFIABLE). The reason code, and the
    # refused model when the refusal names it (None: the model the attempt's Developer call was built for).
    candidate_refusal_reason: Optional[str] = None
    candidate_refusal_model: Optional[str] = None


@dataclass(frozen=True)
class RecoveryDecision:
    """``stop_loop`` = the retry loop must break now. ``action`` is the
    retry policy's decision, or None when the attempt stopped at a
    plan-scope conflict or for lack of progress (before the policy)."""

    stop_loop: bool
    action: Optional[RetryAction]
    budgets_exhausted: bool
    # LR-R1-M1: the retry policy's full decision, for the evidence record
    # only (None when the attempt stopped before the policy). Not compared:
    # the decision is the three fields above.
    retry_decision: Optional[RetryDecision] = field(default=None, compare=False)


def classify_attempt_exception(
    exc: Exception, ctx: Any, *, last_attempt_mode: Optional[str], ground_scope_denial: ScopeDenialGrounding,
) -> ClassifiedAttemptFailure:
    """Every failure source raises with a real Failure attached
    (QualityGateFailure.failure, IncompleteGenerationError.failure). Only an
    exception without one is classified here: a grounded scope denial, a
    PRD-016 budget refusal, a containment refusal, an internal framework
    error, or else a general error."""
    raw_error_context = str(exc)
    # "full_set" -> "full-set", the log wording; the other modes are hyphen-free.
    attempt_mode = "full-set" if last_attempt_mode in (None, "full_set") else last_attempt_mode
    attached_failure = getattr(exc, "failure", None)
    scope_denial_failure = attached_failure is None and ground_scope_denial(exc, ctx)
    unclassified = attached_failure is None and not scope_denial_failure
    # PRV-17 / B4: a denial that could not be grounded into a plan_scope_conflict
    # (no real existing owner to hand recovery to) is unrecoverable, and so is
    # every other policy refusal: a policy denial is terminal for the authority
    # decision that produced it, so no model retry repeats the denied action. A
    # later attempt needs fresh authority/state, i.e. a new run.
    unrecoverable_scope_denial = unclassified and isinstance(exc, PolicyDeniedError)
    internal_framework_bug = unclassified and isinstance(exc, INTERNAL_FRAMEWORK_ERROR_TYPES)
    # SEC-001: containment refused to run a command uncontained; retrying
    # cannot make a backend available.
    containment_setup_failure = unclassified and isinstance(exc, ContainmentSetupError)
    # PRD-016: a request refused before inference because the prompt plus the
    # minimum output cannot fit the served window. Typed, with its reason
    # code; a fallback model with its own window may still succeed.
    from kriya.core.token_budget import OUTPUT_BUDGET_UNSATISFIABLE, ContextBudgetUnsatisfiableError

    budget_failure = (
        Failure(
            type=(
                "output_budget_unsatisfiable"
                if getattr(exc, "reason_code", None) == OUTPUT_BUDGET_UNSATISFIABLE
                else "context_budget_unsatisfiable"
            ),
            message=str(exc), raw_output=str(exc), source="orchestrator",
            diagnostics={"reason_code": exc.reason_code, "budget": exc.decision.to_dict()},
        )
        if unclassified and isinstance(exc, ContextBudgetUnsatisfiableError)
        else None
    )
    # C-09 / MODEL-CANDIDATE-UNAVAILABLE-001: production admission refused the identity this attempt would have
    # dispatched. Typed with the refusal's own details (it used to be a general_error, retried like a model failure).
    from kriya.core.model_admission import ModelAdmissionError

    admission_failure = (
        Failure(
            type="model_binding_not_qualified", message=str(exc), raw_output=str(exc), source="orchestrator",
            diagnostics={"reason_code": exc.reason_code, **exc.details},
        )
        if unclassified and isinstance(exc, ModelAdmissionError)
        else None
    )
    candidate_refusal = budget_failure or admission_failure
    # PROVIDER-CONTRACT-001: the provider does not apply what Kriya relies
    # on (an unapplied or unknown setting, a served window below the
    # requested one, a silently truncated prompt). Resending the same
    # request cannot change the provider, so it is a typed stop.
    from kriya.core.provider_contract import ProviderContractError

    contract_failure = (
        Failure(
            type="provider_contract", message=str(exc), raw_output=str(exc), source="orchestrator",
            diagnostics={"reason_code": exc.reason_code, **exc.details},
        )
        if unclassified and isinstance(exc, ProviderContractError)
        else None
    )
    # PROVIDER-CONTRACT-001A: the run's generation deadline stopped a model
    # call. No retry or fallback can make time, so it is the same
    # deterministic stop as the pre-generation budget check.
    from kriya.core.llm import InferenceDeadlineError

    deadline_failure = (
        Failure(
            type="time_budget_exhausted",
            message=f"GENERATION TIME BUDGET EXHAUSTED: {exc}", raw_output=str(exc), source="orchestrator",
            diagnostics={"reason_code": exc.reason_code, **exc.details},
        )
        if unclassified and isinstance(exc, InferenceDeadlineError)
        else None
    )
    failure: Failure = (
        attached_failure
        or scope_denial_failure
        or budget_failure
        or admission_failure
        or contract_failure
        or deadline_failure
        or Failure(
            type=(
                "containment_setup_failed" if containment_setup_failure
                else "internal_framework_error" if internal_framework_bug
                else "general_error"
            ),
            message=(
                f"CONTAINMENT_SETUP_FAILED: {raw_error_context}" if containment_setup_failure
                else f"INTERNAL KRIYA ERROR (not a generated-application defect): {type(exc).__name__}: {raw_error_context}"
                if internal_framework_bug else raw_error_context
            ),
            raw_output=raw_error_context, source="orchestrator",
            # PRD-011: a typed containment refusal (e.g.
            # TOOLCHAIN_REQUIREMENT_CONFLICT) keeps its reason code. An internal error keeps the class of the exception
            # (its message alone - "'NoneType' object has no attribute 'x'" - does not name it).
            diagnostics=(
                {"reason_code": exc.reason_code}
                if containment_setup_failure and getattr(exc, "reason_code", None)
                else {"exception_type": type(exc).__name__} if internal_framework_bug else None
            ),
        )
    )
    return ClassifiedAttemptFailure(
        failure=failure, raw_error_context=raw_error_context, attempt_mode=attempt_mode,
        unrecoverable_scope_denial=bool(unrecoverable_scope_denial),
        internal_framework_bug=bool(internal_framework_bug),
        containment_setup_failure=bool(containment_setup_failure),
        unrecoverable_denial_reason=exc.result.reason_code if unrecoverable_scope_denial else None,
        candidate_refusal_reason=(candidate_refusal.diagnostics or {}).get("reason_code") if candidate_refusal else None,
        candidate_refusal_model=(
            (exc.details.get("model") if admission_failure else getattr(exc, "model", None)) if candidate_refusal else None),
    )


def _abandon_active_repair_contract_if_any(state: GenerationState, *, reason: str) -> None:
    """MA9 (2026-08-29 v2 design review): marks an ACTIVE RepairContract
    ABANDONED at the two unambiguous "this subtask's retry loop is stopping
    now, and it isn't because the obligation got SATISFIED" points in
    handle_attempt_failure() below. Deliberately conservative/narrow - there
    may be other paths where a subtask's retry loop ends with an obligation
    still VIOLATED that this doesn't cover (e.g. an exception propagating
    from somewhere this function never sees); an orphaned ACTIVE contract at
    run end in one of those uncovered paths is a disclosed limitation, not a
    correctness bug (the run itself still fails closed correctly regardless
    of this status label - see RepairContractStatus.ABANDONED's own
    docstring). A no-op whenever no contract is active, matching every other
    MA9 hook in this codebase."""
    if state.repair_contract is None or state.repair_contract.status != RepairContractStatus.ACTIVE:
        return
    state.repair_contract.status = RepairContractStatus.ABANDONED
    state.record_event(RunEvent(
        kind="repair_contract_abandoned", attempt=state.attempt_number, source="retry_strategy.handle_attempt_failure",
        authority=EventAuthority.ADVISORY,
        message=f"RepairContract '{state.repair_contract.id}' abandoned - retry loop stopping ({reason}).",
        details={"repair_contract_id": state.repair_contract.id, "reason": reason},
    ))


def _capture_final_contents_and_remove_sandbox(state: GenerationState, ctx: Any, *, cleanup: str) -> None:
    """The run stops: keep the failing candidate's final contents for the
    result, then remove its sandbox (never the real workspace)."""
    if ctx.worktree_path == ctx.workspace_path:
        return
    for filepath in state.all_files_written:
        worktree_file = os.path.join(ctx.worktree_path, filepath)
        try:
            with open(worktree_file, "r", encoding="utf-8", errors="replace") as fh:
                state.final_attempt_contents[filepath] = fh.read()
        except Exception as exc:
            logger.debug("Failed to capture final content of %r before %s: %s", worktree_file, cleanup, exc)
    if getattr(ctx, "capture_refused_candidate", False):
        # ENFORCE-OWNER-RECOVERY-DEPENDENT-VERIFIER-REGENERATED-001: the exact staged candidate, kept in memory only, for the enforce
        # loop's verifier replay (kriya/workflow/verifier_replay.py). None unless every written file is captured exactly.
        from kriya.workflow.verifier_replay import capture_refused_candidate

        # OWNER-REPAIR-REGRESSION-001: with the per-test outcomes of this attempt's run-authored verifiers, from the one policy owner that
        # derives them (verifier_semantic.UnitSemantics); none when this invocation has no such owner.
        executed_outcomes = getattr(getattr(ctx, "verifier_semantic", None), "executed_outcomes", None)
        state.refused_candidate = capture_refused_candidate(
            state, ctx.worktree_path,
            executed_outcomes(sorted(state.all_files_written)) if executed_outcomes is not None else None)
    remove_git_worktree(ctx.workspace_path, ctx.worktree_path)


def conclude_attempt_failure(state: GenerationState, ctx: Any) -> RecoveryDecision:
    """The recorded failure's stop/continue decision."""
    if state.plan_scope_conflict is not None or state.no_progress_terminated:
        _abandon_active_repair_contract_if_any(state, reason="plan_scope_conflict_or_no_progress")
        if state.plan_scope_conflict is not None:
            # WARNING: this unit's attempt stops here and the RUN decides what follows (the convergence loop or an authoritative plan revision
            # takes it over); a run that ends on it says so in its own stop line and its sealed FAILURE record. Live 86235690 repaired it.
            logger.warning(
                "Quality Gates stopped early - grounded repair requires file(s) outside the "
                "validated write scope; authoritative plan revision is required (%s).",
                state.plan_scope_conflict["required_files"],
            )
        _capture_final_contents_and_remove_sandbox(state, ctx, cleanup="scope-conflict cleanup")
        return RecoveryDecision(stop_loop=True, action=None, budgets_exhausted=False)

    routing = fallback_routing_for_context(state, ctx)
    retry_decision = decide_for_state(
        state, max_retries=ctx.max_retries,
        targeted_max_retries=ctx.targeted_max_retries,
        has_fallback_model=routing.available,
    )
    if routing.patch_excluded:
        retry_decision = _route_around_patch_incompatible_fallbacks(state, ctx, routing, retry_decision)
    budgets_exhausted = not retry_decision.should_continue
    if budgets_exhausted:
        _abandon_active_repair_contract_if_any(state, reason=retry_decision.action.value)
        if retry_decision.action is RetryAction.STOP_ENVIRONMENT:
            logger.error(f"Quality Gates stopped early - {state.environment_failure}")
        else:
            # WARNING (as above): the unit's attempts end here; the convergence loop may still repair it (rehearsal of SPRING-XML-CLASS-
            # RESOLUTION-001: s6 refused, repaired on its own file, run succeeded). An environment stop above stays ERROR.
            logger.warning("Quality Gates stopped - %s. Continuing to review with errors.", retry_decision.reason)
        _capture_final_contents_and_remove_sandbox(state, ctx, cleanup="worktree cleanup")
    # An environment/toolchain failure needs an explicit break: unlike genuine
    # budget exhaustion (which coincides with the retry loop's own condition
    # going False on its next check), it can fire on the very first attempt,
    # and the loop would otherwise continue into another pointless retry.
    return RecoveryDecision(
        stop_loop=budgets_exhausted and retry_decision.action is RetryAction.STOP_ENVIRONMENT,
        action=retry_decision.action, budgets_exhausted=budgets_exhausted, retry_decision=retry_decision,
    )


def _route_around_patch_incompatible_fallbacks(state: GenerationState, ctx: Any, routing: Any,
                                               decision: RetryDecision) -> RetryDecision:
    """LR-R1-P1 Option (b): some remaining fallback is proven unable to
    serve the patch-only next attempt, so routing treated it as unavailable
    and ``decision`` is the route that remains. When that route stops only
    because the fallback's route is gone - with the configured chain the run
    would have continued on a fallback (fallback-targeted, or the reserved
    fallback allowance) - the terminal is the typed
    FALLBACK_MODEL_INCOMPATIBLE, decided here with no further model
    invocation. The decision and every candidate's evidence are recorded
    (run event ``model.fallback_routing``, attempt evidence
    ``fallback.decision`` phase ``routing``)."""
    from kriya.workflow.model_transition import FALLBACK_MODEL_INCOMPATIBLE

    terminal = False
    if not decision.should_continue and decision.action is RetryAction.STOP_EXHAUSTED:
        configured = decide_for_state(state, max_retries=ctx.max_retries,
                                      targeted_max_retries=ctx.targeted_max_retries,
                                      has_fallback_model=bool(ctx.chain))
        terminal = configured.should_continue and (
            configured.action is RetryAction.FALLBACK_TARGETED or configured.reserved_fallback)
    details = {
        **routing.to_dict(), "decision_point": "recovery.conclude_attempt_failure",
        "other_route_remained": decision.should_continue,
        "resulting_strategy": FALLBACK_MODEL_INCOMPATIBLE if terminal else decision.action.value,
        "reason_code": FALLBACK_MODEL_INCOMPATIBLE,
    }
    state.record_event(RunEvent(
        kind="model.fallback_routing", attempt=state.attempt_number, source="recovery_coordinator",
        authority=EventAuthority.ADVISORY,
        message=(f"Fallback(s) {', '.join(routing.patch_excluded)} cannot serve the patch-only next attempt "
                 f"({', '.join(sorted({f for c in routing.candidates for f in c.patch_only_files}))}): "
                 + ("no recovery route remains" if terminal else f"route {details['resulting_strategy']}")),
        details=details,
    ))
    attempt_evidence_scope.record_fallback_decision({"phase": "routing", **details})
    if not terminal:
        return decision
    reasons = [reason for c in routing.candidates for reason in c.reasons]
    message = (f"{FALLBACK_MODEL_INCOMPATIBLE}: no remaining configured fallback can serve the patch-only next "
               "attempt and no other recovery route remains - "
               + "; ".join(f"{c.model}: {'; '.join(c.reasons)}" for c in routing.candidates))
    state.environment_failure = message
    state.record_event(RunEvent(
        kind="model.fallback_incompatible", attempt=state.attempt_number, source="recovery_coordinator",
        authority=EventAuthority.ADVISORY, message=message,
        details={"reason_code": FALLBACK_MODEL_INCOMPATIBLE, "reasons": reasons, "phase": "routing",
                 "rejected": [c.to_dict() for c in routing.candidates]},
    ))
    logger.error(message)
    return RetryDecision(RetryAction.STOP_ENVIRONMENT, message)


RecordFailure = Callable[[GenerationState, Any, Exception, ClassifiedAttemptFailure], Awaitable[None]]


class RecoveryCoordinator:
    """classify -> record (injected) -> decide, for one failed attempt."""

    def __init__(self, *, ground_scope_denial: ScopeDenialGrounding, record_failure: RecordFailure) -> None:
        self._ground_scope_denial = ground_scope_denial
        self._record_failure = record_failure

    async def handle(self, state: GenerationState, ctx: Any, exc: Exception) -> RecoveryDecision:
        classified = classify_attempt_exception(
            exc, ctx, last_attempt_mode=state.last_attempt_mode, ground_scope_denial=self._ground_scope_denial,
        )
        await self._record_failure(state, ctx, exc, classified)
        decision = conclude_attempt_failure(state, ctx)
        _record_recovery_decision(state, classified, decision)
        return decision


def _typed_stop_reason(state: GenerationState) -> Optional[str]:
    """The D7 code typing the CURRENT stop message, else None (a code set
    for an earlier, since replaced message is not reported). Evidence only."""
    typed = state.stop_reason_evidence
    if typed is None or state.environment_failure is None or typed.message != state.environment_failure:
        return None
    return typed.code


def _record_recovery_decision(state: GenerationState, classified: ClassifiedAttemptFailure,
                              decision: RecoveryDecision) -> None:
    """LR-R1-M1 ``recovery.decision``: the classification, the decision and
    the retry policy's reason, after the decision was made (observational)."""
    if attempt_evidence_scope.capture_mode() is None:
        return
    try:
        retry = decision.retry_decision
        conflict = state.plan_scope_conflict
        stop_code = _typed_stop_reason(state)
        # DESKTOP-VERIFIER-RATIONALE-001 (live-6 recorded environment_failure/budgets_exhausted true for it): a stop that waits for a person's semantic
        # decision is neither an environment failure nor an exhausted budget. Evidence only; the decision itself is unchanged.
        semantic_stop = stop_code == VERIFIER_SEMANTIC_AUTHORITY_REQUIRED
        payload = {
            "attempt": state.attempt_number, "failure_type": classified.failure.type,
            "attempt_mode": classified.attempt_mode,
            "unrecoverable_scope_denial": classified.unrecoverable_scope_denial,
            "unrecoverable_denial_reason": classified.unrecoverable_denial_reason,
            "internal_framework_bug": classified.internal_framework_bug,
            "containment_setup_failure": classified.containment_setup_failure,
            **({"candidate_refusal": {"reason_code": classified.candidate_refusal_reason,
                                      "model": classified.candidate_refusal_model,
                                      "unavailable_candidates": dict(state.unavailable_candidates)}}
               if classified.candidate_refusal_reason else {}),
            "stop_loop": decision.stop_loop, "action": decision.action.value if decision.action else None,
            "budgets_exhausted": decision.budgets_exhausted and not semantic_stop,
            "retry_decision": None if retry is None else {
                "action": retry.action.value, "reason": retry.reason,
                "reserved_fallback": retry.reserved_fallback, "should_continue": retry.should_continue},
            "retry": bool(not decision.stop_loop and retry is not None and retry.should_continue),
            "consecutive_no_progress_attempts": state.consecutive_no_progress_attempts,
            "no_progress_terminated": state.no_progress_terminated,
            # The runtime's own, already-computed progress facts (never
            # recomputed here): this attempt's classification, and the
            # terminal no-progress reason once the run stops on it.
            "progress_classification": state.last_progress_classification,
            "no_progress_reason": state.no_progress_reason,
            "plan_scope_conflict": None if conflict is None else {
                "required_files": list(conflict.get("required_files") or []),
                "reason_code": conflict.get("reason_code")},
            "environment_failure": state.environment_failure is not None and not semantic_stop,
            "stop_reason_code": stop_code,
        }
    except Exception as error:  # observational: never alters the decision
        logger.warning("Attempt evidence: recovery.decision not built (%s: %s)", type(error).__name__, error)
        return
    attempt_evidence_scope.emit("recovery.decision", payload,
                                content={"environment_failure": state.environment_failure})


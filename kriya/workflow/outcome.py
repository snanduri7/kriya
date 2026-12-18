"""Run outcome construction of one ``run_generation_workflow`` invocation (full modularization W4, E2).

Moved out of ``kriya/workflow/workflow.py`` (bodies verbatim; ``tests/test_outcome.py`` pins every terminal path
against the E1 goldens and, before the move, against the inline code):

- ``terminal_failure_category``: WHY a run that did not pass ended (the typed ``environment_failure`` prefixes,
  the final-review refusal, the plan-scope conflict, the PRD-026 no-progress terminal, exhausted gates);
- ``failure_report_dicts``: WHAT kind of thing kept failing across the attempts (MA7.6);
- ``final_review_refusal_payload``: the PROMPT-BUDGET-FIT-001C refusal with what had already happened;
- ``completed_result``: the result dict of a run that reached its terminal stage (the controller wraps it as
  ``WorkflowResult.legacy_result``).

The early-exit result dicts (verification-contract refusals, knowledge gap, planner/architect rejections, baseline
and sandbox stops, approval rejection) stay with their stages for E3/E4. This module never imports the engine
facade, the controller or the CLI; the engine's collaborators arrive in ``StageDeps``.
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from kriya.control.run_coordinator import WORK_LEDGER_STOP_PREFIXES
from kriya.workflow.contract_lifecycle import CONTRACT_REGISTRY_STOP_REASON_CODES
from kriya.workflow.failure_reporting import build_failure_report_entry
from kriya.workflow.file_integrity import DETERMINISTIC_FILE_INTEGRITY_STOPS, VERIFICATION_TREE_STOP_CODES
from kriya.workflow.requirements import (
    REQUIREMENTS_UNRESOLVED,
    open_requirement_authorities,
    requirement_evidence,
    requirement_outcomes,
    requirement_truth,
    requirement_verdict_details,
)
from kriya.workflow.run_recipe import derive_verified_run_recipe
from kriya.workflow.runtime_observation import observed_run_output
from kriya.workflow.stage_context import RunState, StageDeps
from kriya.workflow.verification_contract import RUNTIME_FAILURE_IDENTITY_KEY


def terminal_diagnostics(state: Any) -> Optional[Dict[str, Any]]:
    """REPAIR-DELIVERY-FEEDBACK-001 (live-7: the terminal named only FALLBACK_MODEL_INCOMPATIBLE and told the operator to fix llm_chain,
    while the application finding ignite_unclosed_resource was still open and two repairs of it had been refused). What a run that did not
    pass still had outstanding, in reporting order: the unresolved validator findings about the candidate, the refused repairs (answers
    refused before they touched the candidate, never applied), then the typed stop (``environment_failure``, unchanged, which still
    decides ``failure_category``). Reporting only: no stop decision reads it. None when there are no findings and no refused repairs."""
    findings = [finding.render() for finding in (getattr(state, "open_findings", None) or ())]
    refused = list(getattr(state, "refused_repairs", None) or ())
    if not findings and not refused:
        return None
    return {"open_findings": findings, "refused_repairs": refused, "stop": getattr(state, "environment_failure", None)}


def render_terminal_diagnostics(diagnostics: Optional[Mapping[str, Any]], *, max_chars: int = 3000) -> str:
    """The ordered text of ``terminal_diagnostics`` (empty when there is none): open findings, refused repairs, then the stop."""
    if not diagnostics:
        return ""
    lines: List[str] = []
    findings = list(diagnostics.get("open_findings") or ())
    if findings:
        lines.append("Still unresolved when the run stopped (application findings about the candidate):")
        lines.extend(f"  - {str(text)[:800]}" for text in findings)
    refused = list(diagnostics.get("refused_repairs") or ())
    if refused:
        lines.append("Repairs refused before they touched the candidate (NOT applied):")
        lines.extend(f"  - attempt {item.get('attempt')}: [{item.get('type')}] {', '.join(item.get('files') or ())} - "
                     f"{str(item.get('reason') or '')[:300]}" for item in refused[-5:])
        if len(refused) > 5:
            lines.append(f"  ({len(refused) - 5} earlier refused repair(s) omitted)")
    if diagnostics.get("stop"):
        lines.append(f"Then the run stopped: {str(diagnostics['stop'])[:600]}")
    return "\n".join(lines)[:max_chars]


def last_failure_export(failure: Any) -> Optional[Dict[str, Any]]:
    """A unit result's ``last_failure``: the failure's type, its message and the gate's output (both bounded), plus - additive, only
    when the gate attached one to ``Failure.diagnostics`` - the canonical runtime failure identity. None when there is no failure."""
    if failure is None:
        return None
    exported = {"type": failure.type, "message": str(failure.message or "")[-2000:], "raw_output": str(failure.raw_output or "")[-4000:]}
    identity = (getattr(failure, "diagnostics", None) or {}).get(RUNTIME_FAILURE_IDENTITY_KEY)
    if identity:
        exported[RUNTIME_FAILURE_IDENTITY_KEY] = identity
    # ATTRIBUTED-OWNER-CORROBORATION-001: the unit's own final attribution (attribution.attribute_failure's tier and files), only when it
    # narrowed the failure - names for the enforce loop's owner-reopen order to corroborate, never an owner or a scope by themselves.
    tier = getattr(failure, "attribution_tier", None)
    files = [path for path in (getattr(failure, "likely_files", None) or []) if isinstance(path, str)]
    if tier and tier != "full_set" and files:
        exported["attribution_tier"], exported["likely_files"] = str(tier), files
    return exported

# PRD-032: the environment_failure prefix of a terminal commit that did not
# commit (failure_category ``workspace_commit_failed``).
WORKSPACE_COMMIT_NOT_COMPLETED = "WORKSPACE_COMMIT_NOT_COMPLETED"


def terminal_failure_category(state: RunState) -> str:
    """A stable, short string identifying WHY this run failed, so a caller
    (human or script) can always ask "why did this fail" the same way
    rather than having to know which of several differently-shaped
    fields to check. Called only for a run whose terminal quality did not
    pass (a passing run's failure_category is None). The other two terminal
    states Kriya can end a run in - knowledge-gap and human-rejected-approval -
    are separate early-return dicts that log their own failure_category
    directly at their own return site."""
    # PRV-17 preflight correction (2026-09-03), extended for recovery
    # admission (2026-09-03): checked BEFORE the generic
    # "environment_failure" branch below, even though both cases also
    # set state.environment_failure to reuse its STOP_ENVIRONMENT
    # mechanism (see retry_strategy.py's own comments on that reuse) -
    # an unauthorized/unrecoverable generation target, or a grounded
    # failure with no authorized repair target, is a plan/scope
    # defect, never a real machine/toolchain problem, and must not be
    # reported or traced as one (kriya/cli.py prints the generic
    # branch below as "[ENVIRONMENT/TOOLCHAIN ISSUE]" with
    # toolchain-fix advice). Checked by message prefix, not a single
    # counter, since two distinct retry_strategy.py call sites now
    # produce this same category (state.unrecoverable_scope_
    # denial_count's write-time PolicyDeniedError case, and the
    # pre-call "NO_AUTHORIZED_REPAIR_TARGET" recovery-admission case)
    # - both are scope defects, never environment ones.
    is_scope_defect_stop = bool(state.environment_failure) and state.environment_failure.startswith((
        "UNAUTHORIZED_GENERATION_TARGET:", "NO_AUTHORIZED_REPAIR_TARGET:",
    ))
    # PRV-17 (2026-09-08, P7 efficiency finding): same message-prefix
    # convention as is_scope_defect_stop above - a candidate-
    # independent deterministic validator/build-configuration defect
    # (kriya/workflow/deterministic_failure_diagnostic.py) is neither
    # a machine/toolchain environment problem nor a plan/scope
    # defect, and must not be reported or traced as either.
    is_candidate_independent_deterministic_failure = (
        bool(state.environment_failure)
        and state.environment_failure.startswith("CANDIDATE_INDEPENDENT_DETERMINISTIC_FAILURE:")
    )
    # Demo-01 Finding 4 (2026-09-11): GENERATION TIME BUDGET EXHAUSTED
    # (kriya/workflow/attempt.py::_ensure_generation_time_budget)
    # reuses state.environment_failure/STOP_ENVIRONMENT purely as its
    # stop mechanism, same as the two categories above - but it is a
    # TERMINAL STOP CONDITION (the retry loop itself ran out of
    # configured time), never an ENVIRONMENT/TOOLCHAIN failure, and
    # must not be reported or traced as one (kriya/cli.py's generic
    # branch prints "[ENVIRONMENT/TOOLCHAIN ISSUE]" with `kriya
    # doctor` advice, which cannot help a budget problem). Checked by
    # the exact message prefix _ensure_generation_time_budget's own
    # Failure.message always starts with, same convention as the two
    # categories above - no new state field, no retry/budget
    # behavior change.
    is_generation_budget_exhausted_stop = (
        bool(state.environment_failure)
        and state.environment_failure.startswith("GENERATION TIME BUDGET EXHAUSTED:")
    )
    # SEC-001 (2026-09-11): same message-prefix convention as the
    # three categories above - kriya/tools/containment.py's
    # ContainmentSetupError means ProcessController refused to run
    # a command uncontained, which is neither an environment/
    # toolchain problem (kriya doctor cannot fix a missing/
    # misconfigured containment backend the same way it diagnoses
    # Java/Maven) nor an ordinary retryable code defect.
    is_containment_setup_failed_stop = (
        bool(state.environment_failure)
        and state.environment_failure.startswith("CONTAINMENT_SETUP_FAILED:")
    )
    # VAL-001 G1-DEVINV2 (2026-09-20): same message-prefix convention
    # as the four categories above - a full-regression block with no
    # candidate-attributable evidence (kriya/workflow/workflow.py's
    # own _full_regression_unattributed branch) is neither an
    # environment/toolchain problem nor an ordinary retryable code
    # defect; `kriya doctor` cannot fix an aggregate-level test-suite
    # delta with no attributable test.
    is_regression_unattributed_stop = (
        bool(state.environment_failure)
        and state.environment_failure.startswith("REGRESSION_UNATTRIBUTED:")
    )
    # PRD-017: same message-prefix convention - a fallback model that
    # cannot serve the attempt (kriya/workflow/model_transition.py).
    is_fallback_incompatible_stop = (
        bool(state.environment_failure)
        and state.environment_failure.startswith("FALLBACK_MODEL_INCOMPATIBLE:")
    )
    # CONTEXT-EDIT-PROTOCOL-001: same convention - no feasible mutation
    # operation under the authoritative context (edit_capability.py).
    is_edit_protocol_stop = (
        bool(state.environment_failure)
        and state.environment_failure.startswith("CONTEXT_EDIT_PROTOCOL_UNSATISFIABLE:")
    )
    # PROVIDER-CONTRACT-001: same convention - a provider contract
    # violation (kriya/core/provider_contract.py reason codes).
    from kriya.core.provider_contract import PROVIDER_CONTRACT_REASON_CODES

    is_provider_contract_stop = bool(state.environment_failure) and any(
        state.environment_failure.startswith(f"{code}:") for code in PROVIDER_CONTRACT_REASON_CODES)
    # MODEL-EVIDENCE-HARDENING-001: same convention - a production
    # retry identity that is not qualified (attempt.py).
    is_retry_identity_stop = (
        bool(state.environment_failure)
        and state.environment_failure.startswith("RETRY_INFERENCE_IDENTITY_NOT_QUALIFIED:")
    )
    # PRD-020: same convention - an original requirement without
    # accepted evidence under a blocking policy (requirements.py).
    is_requirements_unresolved_stop = (
        bool(state.environment_failure)
        and state.environment_failure.startswith(f"{REQUIREMENTS_UNRESOLVED}:")
    )
    # PRD-029: same convention - a ContractRegistry transition that
    # could not be made exactly (contract_lifecycle.py).
    is_contract_registry_stop = bool(state.environment_failure) and any(
        state.environment_failure.startswith(f"{code}:") or state.environment_failure == code
        for code in CONTRACT_REGISTRY_STOP_REASON_CODES
    )
    # PRD-032: same convention - the verified candidate's terminal
    # commit did not commit (_raise_terminal_commit_stop).
    is_workspace_commit_stop = bool(state.environment_failure) and (
        state.environment_failure.startswith(f"{WORKSPACE_COMMIT_NOT_COMPLETED}:")
    )
    # FILE-INTEGRITY-CONTRACT-001: same convention - a target the edit
    # engine cannot mutate byte-exactly (file_integrity.py reason codes).
    is_file_integrity_stop = bool(state.environment_failure) and any(
        state.environment_failure.startswith(f"{code}:") for code in DETERMINISTIC_FILE_INTEGRITY_STOPS)
    is_verification_tree_stop = bool(state.environment_failure) and any(
        state.environment_failure.startswith(f"{code}:") for code in VERIFICATION_TREE_STOP_CODES)
    # PRD-031A: a static-analysis gate stop (StaticAnalysisGateResult.gap).
    static_analysis_stop = next(
        (
            f"static_analysis_{outcome.lower()}" for outcome in ("BLOCKED", "UNKNOWN", "UNAVAILABLE")
            if (state.environment_failure or "").startswith(f"STATIC_ANALYSIS_{outcome}:")
        ),
        None,
    )
    # VERIFIER-SEMANTIC-AUTHORITY-001: same convention - a generated verifier whose semantics have no authority (kriya/workflow/
    # verifier_semantic.py: review required or unavailable, unknown provenance of an executed case, no safe regeneration, no production owner).
    is_verifier_semantic_stop = bool(state.environment_failure) and state.environment_failure.startswith("VERIFIER_SEMANTIC_AUTHORITY_REQUIRED:")
    return (
        # ENFORCE-TERMINAL-CAUSE-NESTED-RECOVERY-STOP-001 (run 9): the refused final review names the unit's category only when it is the reason the
        # unit is not a success - its candidate was applied (quality_gates_succeeded). MEASURED: a unit whose replayed verifier had already failed
        # its gates was then closed "final_review_refused" because the advisory review of the refused candidate met the exhausted deadline.
        "final_review_refused" if state.final_review_refusal is not None and state.quality_gates_succeeded
        else "plan_scope_revision_required" if state.plan_scope_conflict
        else "unauthorized_generation_target" if is_scope_defect_stop
        else "candidate_independent_deterministic_failure" if is_candidate_independent_deterministic_failure
        else "generation_budget_exhausted" if is_generation_budget_exhausted_stop
        # S8 (C-08): the work ledger refused the next grant (the unit's invocation ceiling, or a grant that could not be durably recorded).
        else "work_ceiling_exhausted" if state.environment_failure and state.environment_failure.startswith(WORK_LEDGER_STOP_PREFIXES)
        else "containment_setup_failed" if is_containment_setup_failed_stop
        else "regression_unattributed" if is_regression_unattributed_stop
        else "fallback_model_incompatible" if is_fallback_incompatible_stop
        # MODEL-CANDIDATE-UNAVAILABLE-001: every model candidate of the unit was refused before any provider request.
        else "model_candidate_unavailable" if (state.environment_failure or "").startswith("MODEL_CANDIDATE_UNAVAILABLE:")
        else "context_edit_protocol_unsatisfiable" if is_edit_protocol_stop
        else "provider_contract_violation" if is_provider_contract_stop
        else "retry_identity_not_qualified" if is_retry_identity_stop
        else "requirements_unresolved" if is_requirements_unresolved_stop
        else "contract_registry_blocked" if is_contract_registry_stop
        else static_analysis_stop if static_analysis_stop is not None
        else "workspace_commit_failed" if is_workspace_commit_stop
        else "file_integrity_unsupported" if is_file_integrity_stop
        else "verification_tree_mutated" if is_verification_tree_stop
        else "verifier_semantic_authority_required" if is_verifier_semantic_stop
        else "environment_failure" if state.environment_failure
        # PRD-026: the retry-progress invariant ended the run.
        else "no_progress" if state.no_progress_terminated
        # PROMPT-BUDGET-FIT-001C, restored (regressed by c6916bc, which let this state fall to the catch-all): a unit whose gates are exhausted with
        # NO typed cause of its own, and whose final review could not be performed, ends typed on that refusal. Every typed cause above still
        # outranks the refusal of a candidate that was not applied (run 9: no_progress stays no_progress).
        else "final_review_refused" if state.final_review_refusal is not None
        else "quality_gates_exhausted"
    )

def workspace_commit_failure_message(payload: Dict[str, Any]) -> str:
    """PRD-032 / W3-6: the ONE text of "the verified candidate's terminal commit did not commit", from the commit failure payload (``reason_code``, ``workspace_state``,
    ``error``) that both terminals report (commit_service.commit_verified_candidate). The direct path stores it as ``environment_failure`` (the prefix
    ``terminal_failure_category`` keys on); the enforce result carries it under the same name."""
    reason = payload.get("reason_code") or "WORKSPACE_COMMIT_FAILED"
    return f"{WORKSPACE_COMMIT_NOT_COMPLETED}: {reason} (workspace {payload.get('workspace_state')}): {payload.get('error')}"


def workspace_commit_failure_fields(payload: Dict[str, Any]) -> Dict[str, Any]:
    """W3-6 (KERNEL-RESULT-NO-CATEGORY-MORE-PATHS-001): the category and message an enforce result carries for a terminal commit that did not commit - the EXISTING
    ``workspace_commit_failed`` category and ``environment_failure`` text the direct path reports for the same terminal state, so a consumer reads one contract."""
    return {"failure_category": "workspace_commit_failed", "environment_failure": workspace_commit_failure_message(payload)}


def deadline_stop_result(error: Any, *, goal: str, workspace_path: str, run_id: Optional[str]) -> Dict[str, Any]:
    """W3-5 (STAGE-DEADLINE-RAW-ESCAPE-PLANNER-ARCHITECT-001): the ONE result of a run whose generation deadline (``InferenceDeadlineError``) stopped a model call
    before any candidate existed - the design stages of ``run_generation_workflow`` and the enforce controller's own Planner call both build it here. It is the EXISTING
    failed contract: the deadline's own typed ``reason_code`` and the ``generation_budget_exhausted`` category (the ``GENERATION TIME BUDGET EXHAUSTED:`` prefix is the
    same one ``terminal_failure_category`` and the Developer loop key on), no candidate blame, no retry and no new status. ``environment_failure`` is set because the
    CLI's existing budget branch reads it."""
    message = f"GENERATION TIME BUDGET EXHAUSTED: {error}"
    return {"status": "failure", "quality_gates_passed": False, "files": [], "failure_category": "generation_budget_exhausted",
            "reason_codes": [error.reason_code], "error": message, "environment_failure": message,
            "goal": goal, "workspace_path": workspace_path, "run_id": run_id}


def budget_refusal_result(error: Any, *, goal: str, workspace_path: str, run_id: Optional[str]) -> Dict[str, Any]:
    """TOKENIZER-OVERHEAD-001 (owner GO 0.0.34): the ONE result of a run whose model request was refused BEFORE dispatch because it cannot
    fit the model's context window (CONTEXT_BUDGET_UNSATISFIABLE) or output budget (OUTPUT_BUDGET_UNSATISFIABLE) - measured: a Planner refusal
    escaped the enforce controller as a raw exception, so the run ended with no failure category and the desktop could only say "could not
    complete the requested change". The existing failed contract with the category the recovery coordinator already uses for the same
    refusal; nothing was sent to the model, no candidate exists, no retry."""
    from kriya.core.provider_contract import OUTPUT_BUDGET_UNSATISFIABLE

    code = getattr(error, "reason_code", None) or "CONTEXT_BUDGET_UNSATISFIABLE"
    category = "output_budget_unsatisfiable" if code == OUTPUT_BUDGET_UNSATISFIABLE else "context_budget_unsatisfiable"
    message = str(error)
    return {"status": "failure", "quality_gates_passed": False, "files": [], "failure_category": category,
            "reason_codes": [code], "error": message, "environment_failure": message,
            "goal": goal, "workspace_path": workspace_path, "run_id": run_id}


def failure_report_dicts(state: RunState) -> List[Dict[str, Any]]:
    """MA7.6 (kriya/workflow/failure_reporting.py) - additive, NOT a
    replacement for failure_category: that field answers "why did the retry
    loop stop"; this answers "what KIND of thing kept failing across the
    attempts" - every real gate_outcome (one per failed attempt,
    kriya/workflow/failure.py's own Failure.to_gate_outcome()) through
    categorize_failure()/build_failure_report_entry(). Empty list on a clean
    success (state.gate_outcomes only ever holds failures) or a run that never
    got past a single passing attempt."""
    failure_report = [
        build_failure_report_entry(outcome.get("type", ""), outcome.get("attribution_tier"))
        for outcome in state.gate_outcomes
    ]
    return [
        {"failure_type": e.failure_type, "category": e.category.value, "attribution_tier": e.attribution_tier}
        for e in failure_report
    ]


def final_review_refusal_payload(state: RunState, workspace_path: str, *, logger: Any) -> Dict[str, Any]:
    """PROMPT-BUDGET-FIT-001C: the refusal with what had already
    happened. ``candidate_applied`` is whether this run's candidate reached
    ``workspace_path``; ``committed_work_units`` comes from the owning
    RunRecord's commit cycles (None when unavailable). Nothing is rolled
    back."""
    from kriya.control.run_coordinator import owning_run_committed_work_units

    try:
        committed = owning_run_committed_work_units(workspace_path)
    except Exception as error:  # the refusal is still reported
        logger.warning(f"Committed work units unavailable: {error}")
        committed = None
    return {
        **state.final_review_refusal,
        "candidate_applied": bool(state.quality_gates_succeeded),
        "committed_work_units": committed,
        "rolled_back": False,
    }


def completed_result(
    deps: StageDeps, state: RunState, *, quality_passed: bool, failure_category: Optional[str],
    failure_report_dicts: List[Dict[str, Any]], plan: Any, design: Any, review: Any, workspace_path: str,
    run_id: str, required_verification: Optional[List[Dict[str, Any]]], unresolved_skill_gap_names: List[str],
    skill_staleness_warnings: List[str], active_skill_manifest: Any, requirement_set: Any,
    resolved_obligation_ledger: Any, verification_contract: Any = None, repair_requirement: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """The result dict of a run that reached its terminal stage, every field in the order the run has always
    built it (``generation_metrics`` is sampled here, after the terminal trace row sampled its own).
    ``repair_requirement`` (INT-05): the requirement section and truth of a repair run, which compiles no goal contract
    (``requirements.repair_requirement_truth``); never given together with a requirement set."""
    truth = (requirement_truth(requirement_outcomes(resolved_obligation_ledger, requirement_set, contract=verification_contract),
                               requirement_set) if requirement_set is not None else None)
    authorities = open_requirement_authorities(truth, verification_contract) if truth is not None else {}
    return {
        "plan": plan,
        "design": design,
        "files": list(state.all_files_written),
        # ENFORCE-IDENTICAL-WRITE-COMPLETION-001: planned files the candidate returned byte-identical to the
        # baseline - not a mutation (never applied), but examined, verified-unchanged source a later unit may
        # treat as established (the milestone driver's established file context).
        "unchanged_files": sorted(state.identical_rewrites) if quality_passed else [],
        # EO15 bounded exception (owner ruling 2026-12-05): the final attempt's explicit no-change answers and the files that same attempt
        # changed. Absent when there are none (no result-contract change for any other run).
        **({"answered_no_change": {"files": sorted(state.answered_no_change), "beside": sorted(state.answered_no_change_beside)}}
           if quality_passed and state.answered_no_change else {}),
        "quality_gates_passed": quality_passed,
        "candidate_gates_passed": state.candidate_gates_succeeded,
        "terminal_regression_passed": state.terminal_regression_succeeded,
        "overall_attempt_passed": state.overall_attempt_succeeded,
        "verification_results": deps.required_verification_evidence(
            required_verification, quality_passed, gate_outcomes=state.gate_outcomes,
        ),
        "deterministic_gate_evidence": deps.deterministic_gate_evidence(
            state.gate_outcomes, state.attempt_number,
        ),
        # ENFORCE-VERIFIED-NO-CHANGE-001: "VERIFIED_NO_CHANGE" when the
        # unit completed without a mutation on deterministic evidence.
        "completion_kind": state.completion_kind if quality_passed else None,
        "environment_failure": state.environment_failure if not quality_passed else None,
        "failure_category": failure_category,
        **({"terminal_diagnostics": diagnostics}
           if not quality_passed and (diagnostics := terminal_diagnostics(state)) is not None else {}),
        # PRD-026 / LR-R1-P4: which no-progress terminal ended the run (None otherwise) - the enforce
        # controller keys its one bounded upstream-owner reopen on VERIFICATION_RETRY_NO_CHANGE_POSSIBLE.
        "no_progress_reason": state.no_progress_reason if not quality_passed else None,
        # The unit's own last failure (type, message, the gate's output, bounded) - the evidence a reopened upstream owner
        # receives. ``raw_output`` is the gate's captured output; for a runtime-verification failure it ALSO carries the grader's
        # reasoning line, which is model text when the grade was the model's (RUNTIME-FAILURE-IDENTITY-001: it is evidence to show,
        # not an identity). The canonical deterministic identity, when the gate supplied one, travels beside it.
        "last_failure": last_failure_export(state.last_failure) if not quality_passed else None,
        # Verifier replay: the stopping unit's exact staged candidate, only when the caller asked for it and only as an in-memory
        # object (the enforce loop removes this key from the result before anything can serialize it).
        **({"refused_candidate": state.refused_candidate}
           if state.refused_candidate is not None and not quality_passed else {}),
        # CONVERGENCE-LOOP-001: the run-verification judgment this invocation decided and the basis it was decided under, in memory only (the
        # enforce loop removes this key before anything can serialize it): the convergence loop's replays reuse it, so the runtime command
        # is decided once and every repair is judged by the same command while the invocation basis (the build file) is unchanged.
        **({"run_verification_judgment": (state.cached_run_verification_judgment, state.cached_run_verification_basis_hash)}
           if state.cached_run_verification_judgment is not None and not quality_passed else {}),
        "retry_progress": state.retry_progress_summary(),
        # PRD-029: the ContractRegistry transition committed with this
        # run's source (None when no contract changed).
        "contract_registry": state.contract_registry_transition,
        # PRD-032: why the verified candidate was not committed (None
        # unless its terminal commit did not commit).
        "workspace_commit_failure": state.terminal_commit_failure,
        **({"post_commit_persistence_errors": list(state.post_commit_persistence_errors)} if state.post_commit_persistence_errors else {}),
        # The run recipe: only for a run that passed, only from the application runtime check Kriya really executed (kriya/workflow/run_recipe.py); absent otherwise.
        **({"verified_run_recipe": recipe} if quality_passed and (recipe := derive_verified_run_recipe(state.gate_outcomes, state.attempt_number, workspace_path)) else {}),
        # What the passed application run printed (display evidence, redacted and capped; kriya/workflow/runtime_observation.py).
        **({"runtime_observation": observation} if quality_passed and (observation := observed_run_output(state.gate_outcomes, state.attempt_number)) else {}),
        "failure_report": failure_report_dicts,
        "plan_scope_conflict": state.plan_scope_conflict,
        "toolchain_warning": state.toolchain_warning,
        "lsp_warning": state.lsp_warning,
        "unresolved_skill_gaps": sorted(set(unresolved_skill_gap_names)) or None,
        "skill_staleness_warnings": sorted(set(skill_staleness_warnings)) or None,
        "active_skill_manifest": active_skill_manifest,
        "generation_metrics": state.generation_metrics(
                total_wall_seconds=deps.monotonic() - state.generation_started_monotonic,
            ),
        "review": review,
        "review_included_in_approval": state.pre_approval_review is not None,
        # PRD-031A: the static-analysis outcome (ACCEPTED_RISK is never PASS).
        **deps.static_analysis_fields(state.static_analysis_result),
        **({"artifact_registry_candidate_digest": state.candidate_artifact_registry_digest}
           if state.candidate_artifact_registry_digest else {}),
        **({"final_review_refusal": final_review_refusal_payload(state, workspace_path, logger=deps.logger)}
           if state.final_review_refusal is not None else {}),
        "run_id": run_id,
        # PRD-021: grounded ownership findings (advisory evidence).
        **({"ownership_findings": [f.to_dict() for f in state.ownership_findings]}
           if state.ownership_findings else {}),
        # PRD-020: the original requirements and each one's authoritative
        # outcome (the verifier's; PENDING when no verdict was recorded).
        **({"requirements": {
            **requirement_set.to_dict(),
            "outcomes": {rid: outcome.value for rid, outcome in
                         requirement_outcomes(resolved_obligation_ledger, requirement_set,
                                              contract=verification_contract).items()},
            "evidence": requirement_evidence(resolved_obligation_ledger, requirement_set),
            # MODEL-EVIDENCE-HARDENING-001: each verdict with its reason
            # code, evidence, verifier identity and judged candidate.
            "verdicts": requirement_verdict_details(resolved_obligation_ledger, requirement_set),
        }, "requirement_truth": truth,
            # S6 (C-02): what the sealed contract accepts to close each open requirement (diagnostics for a non-success).
            **({"open_requirement_authorities": authorities} if authorities else {}),
        } if requirement_set is not None else (repair_requirement or {})),
    }


__all__ = ["WORKSPACE_COMMIT_NOT_COMPLETED", "completed_result", "workspace_commit_failure_fields", "workspace_commit_failure_message", "failure_report_dicts", "final_review_refusal_payload",
           "terminal_failure_category"]

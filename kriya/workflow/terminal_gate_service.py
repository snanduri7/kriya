"""The enforce run's terminal global gates (PRD-030).

Once every subtask of the current plan has completed, the verified candidate
must pass every blocking terminal gate before anything reaches the real
workspace (PRD-004). The gates run in a fixed order, and each emits one
``terminal_gate_outcome`` event:

1. migration: the goal's migration obligation, judged on the final state;
2. stack_contract: the goal's stack contract against every planned artifact;
3. preserved_references: every preserved reference still byte-identical;
4. static_analysis (PRD-031A): the provider-neutral static-analysis gate
   (kriya/static_analysis/service.py) on the exact batch the commit will
   write. Deterministic, like 1-3, and before the model-backed requirement
   gate. Its status is the outcome's (passed, passed_with_warnings,
   accepted_risk, failed, unknown, unavailable, disabled - never "passed"
   for disabled);
5. semantic_safety (BACKEND-READINESS-V2): the exception-masking rule
   (kriya/workflow/exception_masking.py) on the exact batch the commit will
   write, against the real workspace's current files. The staging guard in
   attempt.py sees only what the Developer response stages; this gate judges
   the final state, so a masking result is refused whichever route (Developer
   write, anchored edit, repair, tool or shell write) left it in the
   candidate. Deterministic, before the model-backed requirement gate;
6. terminal_obligations: the MA8 terminal aggregation over the ledger;
7. original_requirements: the user's own requirements (PRD-020), judged by
   the verifier and closed by deterministic evidence where it exists;
8. artifact_registry: the candidate's artifact facts, derived for recording
   after the commit.

A gate that raises is a failed gate with an INDETERMINATE message, never a
pass. :class:`TerminalGateService` only reads the real workspace (the
artifact registry and the run's committed history). It writes obligation
records to the ledger it is given, and nothing to the workspace. The commit
belongs to kriya/workflow/commit_service.py, which accepts only a
commit-eligible report from here.

The validators are injected (:class:`TerminalGateValidators`). The
controller builds them from its own module names on every run, which keeps
it the single place they are bound, and lets this service be exercised
without a WorkflowEngine.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from kriya.control.artifacts import ArtifactRegistry
from kriya.control.persistence import load_artifact_registry
from kriya.core.attempt_evidence import scope as attempt_evidence_scope
from kriya.repository.bound_tree import BoundTreeError
from kriya.static_analysis.service import StaticAnalysisCandidate, StaticAnalysisGateResult, banner
from kriya.workflow.edit_safety import (
    CandidateMaterializationError,
    StagedFileWrite,
    content_revision,
    read_file_revision,
)
from kriya.workflow.exception_masking import find_masking_against_workspace
from kriya.workflow.migration import MigrationResolution, MigrationResolutionStatus, MigrationValidationScope
from kriya.workflow.obligations import (
    ObligationAuthority,
    ObligationKind,
    ObligationLedger,
    ObligationRecord,
    ObligationStatus,
)
from kriya.workflow.plan_schema import EngineeringPlan, FileAction
from kriya.workflow.requirements import (
    REQUIREMENTS_UNRESOLVED,
    RequirementOutcome,
    RequirementSet,
    record_requirement_verdicts,
    requirement_outcomes,
    verifier_result_verdicts,
)
from kriya.workflow.static_checks import derive_stack_contract, log_stack_contract_boundary
from kriya.workflow.verification_binding import CandidateVerificationBinding, bind_candidate

logger = logging.getLogger(__name__)

GateOutcomeEmitter = Callable[[str, str, Optional[str]], Awaitable[None]]


def _terminal_candidate_paths(plan: EngineeringPlan) -> List[str]:
    """Every path the plan leaves in the candidate (its final action is
    not a delete), in plan order."""
    final_action: Dict[str, FileAction] = {}
    for subtask in plan.subtasks:
        for planned in subtask.planned_files:
            final_action[planned.path] = planned.action
    return [path for path, action in final_action.items() if action != FileAction.DELETE]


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


async def _verify_original_requirements(
    spec_compliance: Any, requirements: RequirementSet, goal: str, candidate_root: str,
    paths: List[str], ledger: ObligationLedger, baseline_root: Optional[str] = None,
) -> List[str]:
    """PRD-020: one verifier pass over the whole candidate, recording each
    original requirement's outcome (UNKNOWN when the verifier gave none)
    with the candidate's content fingerprint as its evidence id. Returns
    the verifier findings (an unavailable verdict, e.g. a call PRD-016
    refused for size, invented ids) for the gate's message."""
    contents, baselines, fingerprint = _candidate_evidence(goal, candidate_root, paths, baseline_root)
    files = sorted(contents)
    result = await spec_compliance.check(
        goal=goal, files_written=files, file_contents=contents, requirements=requirements,
        **({"baseline_contents": baselines} if baseline_root else {}),
    )
    # MODEL-EVIDENCE-HARDENING-001: every verdict with its reason code and
    # the verifier's identity; an id without one says why there is none.
    verdicts, findings, missing_reason, missing_detail = verifier_result_verdicts(result, requirements)
    if findings:
        logger.warning("Original requirement verification findings: %s", findings)
    record_requirement_verdicts(
        ledger, requirements, verdicts, revision="terminal", evidence_fingerprint=fingerprint,
        source="workflow_controller.terminal_requirements",
        gate_evidence=["enforce terminal gates: every subtask verified"],
        missing_reason=missing_reason, missing_detail=missing_detail,
        verifier=(result or {}).get("verifier"),
    )
    return findings


def enforce_preserved_reference_terminal_integrity(
    obligation_ledger: ObligationLedger, workspace_path: str,
) -> None:
    """PRV-11 preservation extension (2026-09-06/07, Production Validation
    P2): the terminal half of ObligationKind.PRESERVED_REFERENCE - see that
    kind's own docstring (kriya/workflow/obligations.py) for why this
    re-hash, not a heuristic, is the enforcement mechanism.

    Re-checks only currently-SATISFIED records: a record already VIOLATED
    or PENDING for some other reason needs no further evidence to already
    disqualify the run via unresolved_terminal_obligations(); this
    function's only job is catching the case that check alone cannot -
    a preservation that was genuinely honored at plan-acceptance time but
    silently violated somewhere during generation."""
    for rec in obligation_ledger.current_by_kind(ObligationKind.PRESERVED_REFERENCE):
        if rec.status != ObligationStatus.SATISFIED:
            continue
        target = rec.evidence.get("target")
        baseline_hash = rec.evidence.get("baseline_hash")
        if not target or baseline_hash is None:
            continue
        current_hash = read_file_revision(os.path.join(workspace_path, target))
        if current_hash != baseline_hash:
            obligation_ledger.record(ObligationRecord(
                id=rec.id, kind=ObligationKind.PRESERVED_REFERENCE,
                status=ObligationStatus.VIOLATED,
                authority=ObligationAuthority.DETERMINISTIC,
                description=rec.description,
                source="workflow_controller.enforce_preserved_reference_terminal_integrity",
                revision="terminal",
                evidence={**rec.evidence, "current_hash": current_hash},
                owner_subtask_id=rec.owner_subtask_id,
                terminal_required=True,
            ))


@dataclass(frozen=True)
class TerminalGateValidators:
    """The deterministic and verifier checks the gates delegate to."""

    find_migration_incomplete: Callable[..., Optional[Dict[str, Any]]]
    validate_stack_contract_artifacts: Callable[..., Optional[str]]
    enforce_preserved_reference_terminal_integrity: Callable[[ObligationLedger, str], None]
    blocking_requirements: Callable[..., List[Any]]
    verify_original_requirements: Callable[..., Awaitable[List[str]]]
    # PRD-031A: StaticAnalysisService(cfg).evaluate_candidate. None only in
    # callers that construct the service without it; the commit guard then
    # refuses a commit whenever static analysis is enabled (no evidence).
    evaluate_static_analysis: Optional[Callable[[StaticAnalysisCandidate], StaticAnalysisGateResult]] = None


@dataclass(frozen=True)
class TerminalGateRequest:
    """One run's terminal gate inputs. ``candidate_root`` is the isolated
    candidate every gate judges; ``workspace_path`` is the real workspace,
    only read (artifact registry, committed run history, test toolchain)."""

    plan: EngineeringPlan
    goal: str
    candidate_root: str
    workspace_path: str
    migration_resolution: MigrationResolution
    obligation_ledger: ObligationLedger
    requirement_set: RequirementSet
    # AutonomyConfig, or None when the engine carries no config.
    autonomy: Any
    spec_compliance: Any
    milestone_id: str
    # CANDIDATE-VERIFIED-DIGEST-BINDING-001: materializes the exact batch the
    # commit will write; bound before the first gate, whatever static
    # analysis is configured to do.
    commit_batch: Callable[[], List[StagedFileWrite]]
    # PRD-031A: the batch the commit will write, materialized only when
    # static analysis is enabled.
    static_analysis_candidate: Optional[StaticAnalysisCandidate] = None
    # FS-1C2 B2-a: the operator's acceptance file bound before generation
    # (kriya/workflow/acceptance_oracle.py AcceptanceArtifact), None when none.
    acceptance: Any = None
    # FS-1C2 B3: the operator's approval of that suite (acceptance_approval.py).
    acceptance_approval: Any = None
    # VERIFICATION-CONTRACT-003: the sealed verification contract of the run
    # (claims per requirement, bound closers); None for a run without one. The
    # engine carries the artifacts the contract compilation bound (the goal's
    # compiled examples), read through their typed accessors only.
    verification_contract: Any = None
    engine: Any = None


@dataclass(frozen=True)
class TerminalGateReport:
    """Each gate's failure message (None = passed), plus what the requirement
    and artifact gates produced. ``ran`` is False when the gates never ran
    (a subtask did not complete): such a report is never commit-eligible."""

    ran: bool
    migration_gap: Optional[str] = None
    stack_contract_gap: Optional[str] = None
    preserved_reference_gap: Optional[str] = None
    terminal_obligation_gap: Optional[str] = None
    requirement_gap: Optional[str] = None
    # Every original requirement was positively verified (not merely "no unmet requirement recorded"): under the default record policies an UNVERIFIED/UNKNOWN requirement does not block, so
    # a passed ``original_requirements`` gate alone does not say the requested behavior was verified. False when nothing was evaluated.
    requirements_verified: bool = False
    artifact_error: Optional[str] = None
    requirement_closure_attempts: Tuple[Dict[str, Any], ...] = ()
    candidate_derived_artifacts: Tuple[Any, ...] = ()
    # PRD-031A: the gate's result (None when it was not evaluated) and its
    # blocking message (None when the result permits the commit).
    static_analysis: Optional[StaticAnalysisGateResult] = None
    static_analysis_gap: Optional[str] = None
    # BACKEND-READINESS-V2: the final-state exception-masking verdict (None = no finding).
    semantic_safety_gap: Optional[str] = None
    # The binding of the batch these gates verified (None when it could not
    # be materialized: the commit then refuses, VERIFIED_CANDIDATE_EVIDENCE_MISSING).
    verified_candidate: Optional[CandidateVerificationBinding] = None

    # SO-A (kriya/workflow/final_regression.py): the final candidate's full suite regressed against the untouched workspace (a multi-unit MR run
    # whose units deferred their suites); the other final gates are not run on a candidate that is about to be repaired or refused.
    regression_gap: Optional[str] = None

    @property
    def commit_eligible(self) -> bool:
        return self.ran and not any((
            self.migration_gap, self.stack_contract_gap, self.preserved_reference_gap,
            self.static_analysis_gap, self.semantic_safety_gap, self.terminal_obligation_gap, self.requirement_gap,
            self.artifact_error, self.regression_gap,
        ))

    def global_gaps(self) -> Tuple[Tuple[str, Optional[str]], ...]:
        """The result keys the enforce result reports each gap under."""
        return (
            ("global_migration_gap", self.migration_gap),
            ("global_stack_contract_gap", self.stack_contract_gap),
            ("global_preserved_reference_gap", self.preserved_reference_gap),
            ("global_static_analysis_gap", self.static_analysis_gap),
            ("global_semantic_safety_gap", self.semantic_safety_gap),
            ("global_terminal_obligation_gap", self.terminal_obligation_gap),
            ("global_requirement_gap", self.requirement_gap),
            ("global_regression_gap", self.regression_gap),
        )


TERMINAL_GATES_NOT_RUN = TerminalGateReport(ran=False)


def _record_terminal_report(report: TerminalGateReport) -> None:
    """LR-R1-M1 ``gate.result`` for each terminal gate, from the report the
    commit decision itself reads (observational)."""
    if attempt_evidence_scope.capture_mode() is None:
        return
    gates = (("migration", report.migration_gap), ("stack_contract", report.stack_contract_gap),
             ("preserved_references", report.preserved_reference_gap),
             ("static_analysis", report.static_analysis_gap),
             ("semantic_safety", report.semantic_safety_gap),
             ("terminal_obligations", report.terminal_obligation_gap),
             ("original_requirements", report.requirement_gap), ("artifact_registry", report.artifact_error))
    for gate, gap in gates:
        payload = {"stage": "terminal", "gate": gate, "success": gap is None, "commit_eligible": report.commit_eligible}
        if gate == "original_requirements":
            payload["requirements_verified"] = report.requirements_verified
        attempt_evidence_scope.emit("gate.result", payload, content={"output": gap})


_VERIFIED_OUTCOMES = frozenset({RequirementOutcome.SATISFIED, RequirementOutcome.CLOSED_BY_EVIDENCE, RequirementOutcome.HUMAN_ACCEPTED})


def requirements_fully_verified(outcomes: Any, gap: Optional[str]) -> bool:
    """True only when there is no gap and every requirement that states a proposition was positively verified (at least one exists). A requirement that is UNVERIFIED, UNKNOWN, PENDING or
    DISPOSITIONED may be allowed through by the record policies, but it is not "verified"; a statement that is not a claim neither counts nor blocks."""
    values = list(outcomes)
    if gap is not None or not values:
        return False
    return all(v in _VERIFIED_OUTCOMES or v is RequirementOutcome.NOT_A_CLAIM for v in values) and any(v in _VERIFIED_OUTCOMES for v in values)


class TerminalGateService:
    """Runs the terminal gates in order against one candidate."""

    def __init__(self, validators: TerminalGateValidators) -> None:
        self._validators = validators

    async def run(self, request: TerminalGateRequest, emit_gate_outcome: GateOutcomeEmitter) -> TerminalGateReport:
        verified_candidate = self._bind_candidate(request)
        migration_gap = self._migration_gap(request)
        await emit_gate_outcome("migration", "failed" if migration_gap else "passed", migration_gap)

        stack_contract_gap = self._stack_contract_gap(request)
        await emit_gate_outcome("stack_contract", "failed" if stack_contract_gap else "passed", stack_contract_gap)

        preserved_reference_gap = self._preserved_reference_gap(request)
        await emit_gate_outcome(
            "preserved_references", "failed" if preserved_reference_gap else "passed", preserved_reference_gap,
        )

        static_analysis, static_analysis_gap = self._static_analysis(request)
        await emit_gate_outcome(
            "static_analysis",
            static_analysis.gate_status if static_analysis is not None
            else "failed" if static_analysis_gap else "not_evaluated",
            static_analysis_gap or (banner(static_analysis) if static_analysis is not None else None),
        )

        semantic_safety_gap = self._semantic_safety_gap(request)
        await emit_gate_outcome(
            "semantic_safety", "failed" if semantic_safety_gap else "passed", semantic_safety_gap,
        )

        terminal_obligation_gap = self._terminal_obligation_gap(request)
        await emit_gate_outcome(
            "terminal_obligations", "failed" if terminal_obligation_gap else "passed", terminal_obligation_gap,
        )

        requirement_gap, closure_attempts = await self._requirement_gap(request, migration_gap)
        requirements_verified = False
        if requirement_gap is None and request.requirement_set is not None and request.obligation_ledger is not None and request.autonomy is not None and request.autonomy.spec_compliance_enabled:
            requirements_verified = requirements_fully_verified(
                requirement_outcomes(request.obligation_ledger, request.requirement_set, contract=request.verification_contract).values(), requirement_gap)
        await emit_gate_outcome(
            "original_requirements", "failed" if requirement_gap else "passed", requirement_gap,
        )

        artifact_error: Optional[str] = None
        derived: Tuple[Any, ...] = ()
        try:
            derived = tuple(ArtifactRegistry.derive_from_workspace(
                load_artifact_registry(request.workspace_path), request.candidate_root, request.milestone_id,
            ))
        except Exception as error:
            artifact_error = str(error)
        await emit_gate_outcome("artifact_registry", "failed" if artifact_error else "passed", artifact_error)

        report = TerminalGateReport(
            ran=True, migration_gap=migration_gap, stack_contract_gap=stack_contract_gap,
            preserved_reference_gap=preserved_reference_gap, terminal_obligation_gap=terminal_obligation_gap,
            static_analysis=static_analysis, static_analysis_gap=static_analysis_gap,
            semantic_safety_gap=semantic_safety_gap, requirement_gap=requirement_gap, requirements_verified=requirements_verified, artifact_error=artifact_error,
            requirement_closure_attempts=tuple(closure_attempts), candidate_derived_artifacts=derived,
            verified_candidate=verified_candidate,
        )
        _record_terminal_report(report)
        return report

    @staticmethod
    def _bind_candidate(request: TerminalGateRequest) -> Optional[CandidateVerificationBinding]:
        """The binding of the batch the gates below verify. A batch that
        cannot be materialized has none; the commit refuses it."""
        try:
            return bind_candidate(request.commit_batch(), request.workspace_path)
        except CandidateMaterializationError:
            return None

    def _static_analysis(
        self, request: TerminalGateRequest,
    ) -> Tuple[Optional[StaticAnalysisGateResult], Optional[str]]:
        """(result, gap). The service fails closed internally (an error is
        UNKNOWN); a validator that raises anyway is a failed gate, never a
        pass. (None, None) only when the gate is not wired - the commit
        guard then refuses whenever static analysis is enabled."""
        evaluate = self._validators.evaluate_static_analysis
        if evaluate is None or request.static_analysis_candidate is None:
            return None, None
        try:
            result = evaluate(request.static_analysis_candidate)
        except Exception as error:
            return None, (
                "STATIC ANALYSIS INDETERMINATE (global final-state check): the static-analysis "
                f"gate itself raised ({type(error).__name__}: {error}) - refusing to report success."
            )
        return result, result.gap

    def _migration_gap(self, request: TerminalGateRequest) -> Optional[str]:
        resolution = request.migration_resolution
        ledger = request.obligation_ledger
        try:
            if resolution.status == MigrationResolutionStatus.RESOLVED:
                obligation = resolution.obligation
                gap = self._validators.find_migration_incomplete(
                    obligation, request.candidate_root,
                    validation_scope=MigrationValidationScope.TERMINAL,
                    obligation_ledger=ledger,
                    revision="terminal", source="migration.terminal_gate",
                ) if obligation else None
                if gap:
                    return (
                        "MIGRATION INCOMPLETE (global final-state check): the goal "
                        f"explicitly requires replacing {gap['source_identity']} with "
                        f"{gap['target_identity']}, but {', '.join(gap['reason_codes'])}."
                    )
            elif resolution.status == MigrationResolutionStatus.INDETERMINATE:
                if ledger is not None:
                    ledger.record(ObligationRecord(
                        id="migration.identity_resolution",
                        kind=ObligationKind.MIGRATION_COMPLETION,
                        status=ObligationStatus.INDETERMINATE,
                        authority=ObligationAuthority.DETERMINISTIC,
                        description="migration source/target dependency identity could not be "
                                    "resolved confidently from the immutable pre-mutation baseline",
                        source="migration.terminal_gate", revision="terminal",
                        evidence={"reason": resolution.reason},
                        terminal_required=True,
                    ))
                return (
                    "MIGRATION OBLIGATION INDETERMINATE (global final-state check): the goal "
                    "explicitly expresses replacement intent, but source/target dependency "
                    f"identity could not be resolved confidently ({resolution.reason}). "
                    "Refusing to report success on an unconfirmed migration obligation."
                )
        except BoundTreeError:
            raise  # W3-3 C1: the membership authority is unavailable - a typed stop of the run, not a prose gap
        except Exception as error:
            return (
                "MIGRATION FINAL-STATE CHECK INDETERMINATE: the deterministic terminal "
                f"migration validator itself raised ({type(error).__name__}: {error}) - refusing to "
                "report success on an unverifiable terminal obligation rather than silently "
                "trusting the per-subtask gates."
            )
        return None

    def _stack_contract_gap(self, request: TerminalGateRequest) -> Optional[str]:
        try:
            contract = derive_stack_contract(request.goal)
            gap = self._validators.validate_stack_contract_artifacts(
                contract, (pf.path for st in request.plan.subtasks for pf in st.planned_files),
            )
            log_stack_contract_boundary("terminal", contract, gap)
            return gap
        except Exception as error:
            return f"STACK CONTRACT FINAL-STATE CHECK INDETERMINATE: {type(error).__name__}: {error}"

    @staticmethod
    def _terminal_batch(request: TerminalGateRequest) -> Optional[List[StagedFileWrite]]:
        """The batch the commit will write, as evidence for a closer; None when it cannot be materialized (no evidence: the closer
        closes nothing, and the commit refuses the candidate)."""
        try:
            return request.commit_batch()
        except CandidateMaterializationError:
            return None

    @staticmethod
    def _semantic_safety_gap(request: TerminalGateRequest) -> Optional[str]:
        """The exception-masking rule on the FINAL state: every Java file of the batch the commit will write, against
        the real workspace file it replaces (a new file has no baseline). Route-independent by construction: it reads
        what will be written, not how it got there."""
        try:
            writes = request.commit_batch()
        except CandidateMaterializationError:
            return None  # no bound candidate: the commit refuses it (VERIFIED_CANDIDATE_EVIDENCE_MISSING)
        except Exception as error:
            return f"SEMANTIC SAFETY FINAL-STATE CHECK INDETERMINATE: {type(error).__name__}: {error}"

        in_place = os.path.realpath(request.candidate_root) == os.path.realpath(request.workspace_path)

        in_place = os.path.realpath(request.candidate_root) == os.path.realpath(request.workspace_path)
        try:
            findings = [
                f"{os.path.relpath(target, request.workspace_path)}: {found}"
                for target, found in find_masking_against_workspace(writes, in_place=in_place)
            ]
        except Exception as error:
            return f"SEMANTIC SAFETY FINAL-STATE CHECK INDETERMINATE: {type(error).__name__}: {error}"
        if findings:
            return "SEMANTIC SAFETY VIOLATED (final candidate): " + "; ".join(findings)
        return None

    def _preserved_reference_gap(self, request: TerminalGateRequest) -> Optional[str]:
        ledger = request.obligation_ledger
        try:
            self._validators.enforce_preserved_reference_terminal_integrity(ledger, request.candidate_root)
            violated = [
                record for record in ledger.current_by_kind(ObligationKind.PRESERVED_REFERENCE)
                if record.terminal_required and record.status != ObligationStatus.SATISFIED
            ]
            if violated:
                return "PRESERVED REFERENCES UNSATISFIED: " + "; ".join(
                    f"{record.id} ({record.status.value})" for record in violated
                )
        except Exception as error:
            return f"PRESERVED REFERENCE FINAL-STATE CHECK INDETERMINATE: {type(error).__name__}: {error}"
        return None

    @staticmethod
    def _terminal_obligation_gap(request: TerminalGateRequest) -> Optional[str]:
        try:
            unresolved = request.obligation_ledger.unresolved_terminal_obligations()
            if unresolved:
                return "TERMINAL OBLIGATIONS UNSATISFIED (MA8 global aggregation check): " + "; ".join(
                    f"{rec.id} ({rec.status.value}, authority={rec.authority.value})" for rec in unresolved
                )
        except Exception as error:
            return f"TERMINAL OBLIGATION AGGREGATION INDETERMINATE: {type(error).__name__}: {error}"
        return None

    async def _requirement_gap(
        self, request: TerminalGateRequest, migration_gap: Optional[str],
    ) -> Tuple[Optional[str], List[Dict[str, Any]]]:
        """PRD-020: the user's original requirements, judged against the
        whole verified candidate by the verifier (never by the plan's own
        acceptance text), then the requirement policy decides.

        Only a requirement verdict makes a requirements gap: the verifier returns its deliberate failures as findings and
        the closers return their attempts. An unexpected exception (a coding error, an I/O failure, a typed S19 refusal)
        is not caught here - it reaches the enforce controller's error authority with its own class, so it can never be
        reported as an unresolved requirement."""
        closure_attempts: List[Dict[str, Any]] = []
        ledger, requirement_set, autonomy = request.obligation_ledger, request.requirement_set, request.autonomy
        verifier_findings: List[str] = []
        if autonomy is not None and autonomy.spec_compliance_enabled:
            verifier_findings = await self._validators.verify_original_requirements(
                request.spec_compliance, requirement_set, request.goal,
                request.candidate_root, _terminal_candidate_paths(request.plan), ledger,
                baseline_root=request.workspace_path,
            )
        else:
            _anchor_requirements_without_verifier(requirement_set, request.goal, request.candidate_root,
                                                  _terminal_candidate_paths(request.plan), ledger)
        # MR-2 run 4 (RUN4-TERMINAL-AUTHORITY-SKIPPED-001): the deterministic closers - the sealed external authority among them -
        # judge every final candidate. Only the model-backed verifier above depends on spec compliance; nested under it, the
        # closers never ran when it was off (mandatory in MR mode) and every contract-bound requirement stayed PENDING. Same as
        # the unit-level sequence (development_loop._close_and_check_requirements), which has no such condition.
        # "Do not modify any other file": decided from what this
        # final candidate (and the run's committed history)
        # actually changed, against the files the goal names.
        from kriya.policy.filesystem import WriteScopeMode
        from kriya.workflow.toolchain import toolchain_declaration_mutable
        from kriya.workflow.workflow import (
            SUITE_BASELINE_LAZY_CAPTURE,
            close_requirements_by_api_preservation,
            close_requirements_by_documentation,
            close_requirements_by_file_immutability,
            close_requirements_by_mutation_scope,
            close_requirements_by_suite_preservation,
            close_requirements_by_test_addition,
            close_requirements_by_test_immutability,
            close_requirements_with_acceptance_tests,
            close_requirements_with_authority_bundle_evidence,
            close_requirements_with_derived_examples,
            close_requirements_with_named_tests,
            created_paths_from_terminal_batch,
        )
        contract = request.verification_contract

        # Gate F: the closer SEQUENCE, its order and the concatenation are requirement_closers.run_requirement_closers's
        # (shared with the direct/enforce-unit gate in development_loop). This site supplies the terminal scope's
        # arguments - each thunk is read right before its closer runs - and the facade names imported above.
        from kriya.workflow.file_integrity import VerificationTreeBinding
        from kriya.workflow.requirement_closers import (
            CONTRACT_CLOSERS,
            close_requirements_by_file_creation,
            close_requirements_by_runtime_stdout,
            closer_call,
            no_closures,
            run_requirement_closers,
            terminal_runtime_stdout_outcomes,
        )
        from kriya.workflow.worktree import repository_content_paths

        bound_tree: List[Any] = []

        def tree_binding() -> Any:
            # FILE-INTEGRITY-CONTRACT-001: the named tests run repository code on the candidate; a tracked-content
            # change fails this gate. Built when the first closer that needs it is about to run (as before: after
            # the mutation-scope closer, before the acceptance closer), then shared by the later ones.
            if not bound_tree:
                bound_tree.append(VerificationTreeBinding(
                    request.candidate_root, repository_content_paths(request.workspace_path),
                    _terminal_candidate_paths(request.plan),
                ))
            return bound_tree[0]

        def contract_group(thunk: Callable[[], Any]) -> Callable[[], Any]:
            # VERIFICATION-CONTRACT-003: the contract's other closers run on this final candidate - only for a run
            # that carries a sealed contract; otherwise no closer is called at all.
            return thunk if contract is not None else (lambda: closer_call(no_closures))

        closed: Dict[str, List[Dict[str, Any]]] = {}
        evidence_logs = {
            "mutation_scope": "Original requirement mutation-scope evidence: %s",
            "acceptance": "Original requirement acceptance evidence: %s",
            "named_tests": "Original requirement closure by named tests: %s",
            "test_immutability": "Original requirement test-immutability evidence: %s",
            "file_immutability": "Original requirement file-immutability evidence: %s",
            "suite_preservation": "Original requirement suite-preservation evidence: %s",
        }

        def log_closed(name: str, closures: List[Dict[str, Any]]) -> None:
            closed[name] = closures
            if name in evidence_logs and closures:
                logger.info(evidence_logs[name], closures)
            if name == CONTRACT_CLOSERS[-1] and contract is not None:
                contract_closures = [attempt for member in CONTRACT_CLOSERS for attempt in closed[member]]
                if contract_closures:
                    logger.info("Original requirement contract closures: %s", contract_closures)

        closure_run = await run_requirement_closers({
            "mutation_scope": lambda: closer_call(
                close_requirements_by_mutation_scope, ledger, requirement_set,
                request.candidate_root, request.workspace_path,
                candidate_paths=[planned.path for subtask in request.plan.subtasks
                                 for planned in subtask.planned_files],
                revision="terminal",
            ),
            # FS-1C2 B2-a: the operator's acceptance file judges the behaviour claims it covers on this final candidate.
            "acceptance": lambda: closer_call(
                close_requirements_with_acceptance_tests, autonomy, ledger,
                requirement_set, request.candidate_root, request.workspace_path,
                acceptance=request.acceptance, approval=request.acceptance_approval,
                modified=_terminal_candidate_paths(request.plan), revision="terminal",
                toolchain_declaration_mutable=toolchain_declaration_mutable(WriteScopeMode.DENY_ALL, (), request.plan),
                tree_binding=tree_binding(), contract=contract,
            ),
            "authority_bundle": contract_group(lambda: closer_call(
                close_requirements_with_authority_bundle_evidence, autonomy, ledger, requirement_set, contract,
                request.candidate_root, request.workspace_path, engine=request.engine, revision="terminal",
                toolchain_declaration_mutable=toolchain_declaration_mutable(WriteScopeMode.DENY_ALL, (), request.plan), tree_binding=tree_binding(),
            )),
            "derived_examples": contract_group(lambda: closer_call(
                close_requirements_with_derived_examples, autonomy, ledger, requirement_set,
                request.candidate_root, request.workspace_path, engine=request.engine,
                modified=_terminal_candidate_paths(request.plan), revision="terminal",
                toolchain_declaration_mutable=toolchain_declaration_mutable(WriteScopeMode.DENY_ALL, (), request.plan), tree_binding=tree_binding(), contract=contract,
            )),
            "api_preservation": contract_group(lambda: closer_call(
                close_requirements_by_api_preservation, ledger, requirement_set, contract,
                request.candidate_root, request.workspace_path,
                candidate_paths=_terminal_candidate_paths(request.plan), revision="terminal",
            )),
            "test_addition": contract_group(lambda: closer_call(
                close_requirements_by_test_addition, ledger, requirement_set, contract,
                request.candidate_root, request.workspace_path, revision="terminal",
            )),
            # REQUIREMENT-BEHAVIOR-CLAIM-NO-DETERMINISTIC-CLOSER-001 / S6 (owner ruling 2026-11-17): the SAME two closers the
            # direct executor runs, on the same sealed requirement, with the terminal's own authoritative evidence for the
            # final candidate - the creation facts of the batch the commit will write (base tree, start-of-run revision,
            # declared create), and one run of the sealed statement's script on the isolated final candidate through the
            # existing runtime-verification seam. No evidence (None) still closes nothing.
            "file_creation": contract_group(lambda: closer_call(
                close_requirements_by_file_creation, ledger, requirement_set, contract,
                request.candidate_root, revision="terminal",
                created_paths=created_paths_from_terminal_batch(
                    contract, request.candidate_root, request.workspace_path, writes=self._terminal_batch(request),
                    candidate_paths=_terminal_candidate_paths(request.plan)),
            )),
            "runtime_stdout": contract_group(lambda: closer_call(
                close_requirements_by_runtime_stdout, ledger, requirement_set, contract,
                request.candidate_root, attempt="terminal", written_files=_terminal_candidate_paths(request.plan),
                revision="terminal",
                gate_outcomes=terminal_runtime_stdout_outcomes(
                    autonomy, contract, request.candidate_root, request.workspace_path,
                    written_files=_terminal_candidate_paths(request.plan),
                    toolchain_declaration_mutable=toolchain_declaration_mutable(WriteScopeMode.DENY_ALL, (), request.plan),
                    tree_binding=tree_binding()),
            )),
            "documentation": contract_group(lambda: closer_call(
                close_requirements_by_documentation, ledger, requirement_set, contract,
                request.candidate_root, revision="terminal",
            )),
            # D8: the terminal writes nothing; the toolchain authority is the approved plan's (the same derivation
            # its units used).
            "named_tests": lambda: closer_call(
                close_requirements_with_named_tests, autonomy, ledger,
                requirement_set, request.candidate_root, request.workspace_path,
                modified=_terminal_candidate_paths(request.plan), revision="terminal",
                toolchain_declaration_mutable=toolchain_declaration_mutable(WriteScopeMode.DENY_ALL, (), request.plan),
                tree_binding=tree_binding(), contract=contract,
            ),
            # REQUIREMENT-CLOSURE-PLAIN-GOAL-001: the final candidate's mutation record and its own complete, green
            # full suite. OD-3: the files the goal froze by name, from the final candidate's mutation record.
            "test_immutability": lambda: closer_call(
                close_requirements_by_test_immutability, ledger, requirement_set,
                request.candidate_root, request.workspace_path,
                candidate_paths=_terminal_candidate_paths(request.plan), revision="terminal", contract=contract,
            ),
            "file_immutability": lambda: closer_call(
                close_requirements_by_file_immutability, ledger, requirement_set,
                request.candidate_root, request.workspace_path,
                candidate_paths=_terminal_candidate_paths(request.plan), revision="terminal", contract=contract,
            ),
            "suite_preservation": lambda: closer_call(
                close_requirements_by_suite_preservation, autonomy, ledger,
                requirement_set, request.candidate_root, request.workspace_path,
                revision="terminal", candidate_paths=_terminal_candidate_paths(request.plan),
                toolchain_declaration_mutable=toolchain_declaration_mutable(WriteScopeMode.DENY_ALL, (), request.plan),
                tree_binding=tree_binding(), contract=contract,
                baseline_source=SUITE_BASELINE_LAZY_CAPTURE,  # the enforce gate owns the lazy capture (13.2)
            ),
        }, on_closed=log_closed)
        closure_attempts = closure_run.attempts
        # The terminal migration gate just judged this same final
        # candidate; a requirement stating the migration itself
        # is closed by it (attempt._close_requirements_by_migration_gate).
        if not migration_gap and requirement_set.requirements:
            self._close_by_migration_gate(ledger, requirement_set)
        blocking = self._validators.blocking_requirements(
            ledger, requirement_set,
            unknown_policy=getattr(autonomy, "requirement_unknown_policy", "record"),
            unverified_policy=getattr(autonomy, "requirement_unverified_policy", "record"),
            contract=request.verification_contract,   # S5: the sealed contract holds what no run-written record may close
        )
        if blocking:
            gap = f"{REQUIREMENTS_UNRESOLVED}: " + "; ".join(
                f"{req.id} ({outcome.value}): {req.text}" for req, outcome in blocking)
            if verifier_findings:
                gap += " [verifier: " + "; ".join(verifier_findings) + "]"
            return gap, closure_attempts
        return None, closure_attempts

    @staticmethod
    def _close_by_migration_gate(ledger: ObligationLedger, requirement_set: RequirementSet) -> None:
        from types import SimpleNamespace

        from kriya.workflow.attempt import _close_requirements_by_migration_gate
        from kriya.workflow.requirements import requirement_obligation_id

        verdict = ledger.current(requirement_obligation_id(requirement_set.requirements[0].id))
        terminal_fingerprint = (verdict.evidence or {}).get("evidence_id") if verdict else None
        if terminal_fingerprint:
            _close_requirements_by_migration_gate(
                SimpleNamespace(attempt_number="terminal"),
                SimpleNamespace(requirement_set=requirement_set, obligation_ledger=ledger),
                terminal_fingerprint,
            )

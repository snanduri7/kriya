"""Unified failure-grounding shape for the Developer + Quality Gates retry
loop in kriya/workflow/workflow.py.

Before this module existed, each failure source (compile error, test
failure, Runtime Verification grade, anchored-edit anchor-match failure) had
its own hand-built retry-scoping path with asymmetric capabilities. Every
source funneled through one shared `except Exception as e:` block, but only
after being collapsed to `str(e)` - so structure that existed at the moment
of failure (RunVerifierAgent.grade()'s already-validated `likely_files`, an
anchored-edit's known filepath, a compiler's real file:line coordinates) was
either re-derived afterward by regex, or - for the anchored-edit case -
never captured at all. `IncompleteGenerationError` was the one exception
that already did this right (a real `missing_files` attribute, no string
round-trip); `Failure`/`QualityGateFailure` generalize that pattern to every
other source instead of inventing a new one.

Kept as its own module (not folded into workflow.py, already long/stateful
by design) since this is a pure data shape, trivial to unit-test in
isolation from the retry loop itself.
"""
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


class FailureAttributionKind(str, Enum):
    """WHO owns the repair for a failure - source code, the plan, the
    verification contract, a test, or the control plane. Deliberately a
    different axis from attribution.py's AttributionTier, which answers
    HOW confidently a failure was localized (self_diagnosis/locator/
    architectural_owner/.../full_set) - not what a
    kriya/workflow/failure_reporting.py-style second parallel taxonomy of
    Failure.type itself. failure_reporting.py's module docstring documents
    the deliberate choice not to re-taxonomize Failure.type for REPORTING;
    this enum instead drives retry_strategy.py's actual repair-owner
    routing (see classify_failure_attribution below) and both this kind
    AND an AttributionTier are set on the SAME AttributionResult - they
    are not competing classifications of the same question, and neither
    should be extended without checking whether the other needs a
    matching update."""

    SOURCE_DEFECT = "SOURCE_DEFECT"
    PLAN_SCOPE_DEFECT = "PLAN_SCOPE_DEFECT"
    VERIFICATION_CONTRACT_DEFECT = "VERIFICATION_CONTRACT_DEFECT"
    TEST_DEFECT = "TEST_DEFECT"
    INFRASTRUCTURE_DEFECT = "INFRASTRUCTURE_DEFECT"
    # TIME-BUDGET-EXHAUSTED-MODEL-ATTRIBUTION-001: the run was stopped by a resource/policy limit (its generation budget). Nobody's defect:
    # not a source file's, not the infrastructure's. Deterministic, no file, no attribution model request.
    RESOURCE_LIMIT = "RESOURCE_LIMIT"
    # ENFORCE-VERIFIER-REPLAY-TEST-DEFECT-NEVER-REPAIRED-001: Kriya's own refusal of an operator-authorized verifier repair (the repaired verifier
    # accepts the pre-repair owner, a second Developer answer, a stale authorization, ...). A policy decision about the repair transaction: no
    # source file owns it. Deterministic, no file, no attribution model request.
    VERIFIER_REPAIR_REFUSAL = "VERIFIER_REPAIR_REFUSAL"


# ENV-FAILURE-TRIAGE-MODEL-CALL-001 (Scenario-A run 8): the typed stop no source file can own. MEASURED: after CONTAINMENT_SETUP_FAILED (docker did
# not start the registry proxy) the default below called the failure a SOURCE_DEFECT, so the retry strategy went on to source attribution and sent the
# docker error with the unit's source excerpts to a model ("which file is responsible"). Containment is owned by the control plane: the existing
# INFRASTRUCTURE_DEFECT routing records a deterministic attribution with no file and makes no model call.
# Only the measured type is here. internal_framework_error and time_budget_exhausted take the same default and are NOT changed: their attribution
# fields are pinned by kernel goldens and no model call was measured for them (INFRA-STOP-ATTRIBUTION-SOURCE-DEFECT-LABEL-001, open).
INFRASTRUCTURE_STOP_FAILURE_TYPES = frozenset({"containment_setup_failed"})

# TIME-BUDGET-EXHAUSTED-MODEL-ATTRIBUTION-001 (Scenario-A run 9): the typed stops that are a resource/policy termination. MEASURED: with 0.0 s
# of generation budget left the default below called the stop a SOURCE_DEFECT, the retry strategy built a source-attribution model request
# (refused at dispatch by the same exhausted deadline) and the diagnosis named a source owner nobody had observed. Owner ruling 2026-11-13: a
# budget stop is NOT infrastructure and NOT a source defect. internal_framework_error stays out of both tables until characterized on its own.
RESOURCE_LIMIT_FAILURE_TYPES = frozenset({"time_budget_exhausted", "work_ceiling_exhausted"})   # S8: the work ledger's refusal is the same class of stop
# R-13 (VERIFICATION-ENVIRONMENT-VERDICT): failures that say the verification ENVIRONMENT could not produce a verdict (a tool that never started, an unavailable
# containment backend). Nothing about the candidate was observed, so such a failure never opens or replaces the open finding, never opens a failure family and charges no
# retry budget (kriya/workflow/open_findings.py, retry_policy.charge_failed_attempt). Closed set; a type added here must be one whose producers observed nothing.
ENVIRONMENT_VERDICT_FAILURE_TYPES = frozenset({
    "verification_infrastructure_failure", "test_verification_infrastructure_failure", "containment_setup_failed",
})
# kriya/workflow/verifier_repair.py VERIFIER_REPAIR_REFUSED_TYPE (not imported: this module is a leaf).
VERIFIER_REPAIR_REFUSAL_FAILURE_TYPES = frozenset({"verifier_repair_refused"})


def classify_failure_attribution(type_: str, message: str = "") -> FailureAttributionKind:
    """Classify the repair owner before attempting file localization."""
    if type_ == "verification_infrastructure_failure":
        if (
            "RUNTIME_VERIFICATION_MISSING" in (message or "")
            or "SPEC COMPLIANCE INFRASTRUCTURE" in (message or "")
            # The judge inferred only a build sequence for a goal that
            # requires observable runtime behavior - same "the declared
            # verification contract doesn't actually verify what it
            # claims to" shape as RUNTIME_VERIFICATION_MISSING above, so
            # it needs the same plan-revision path, not the
            # verification/control-plane no-op INFRASTRUCTURE_DEFECT
            # takes (see attempt.py's BEHAVIORAL_GOAL_WITH_BUILD_ONLY_
            # VERIFICATION raise site).
            or "BEHAVIORAL_GOAL_WITH_BUILD_ONLY_VERIFICATION" in (message or "")
        ):
            return FailureAttributionKind.VERIFICATION_CONTRACT_DEFECT
        return FailureAttributionKind.INFRASTRUCTURE_DEFECT
    if type_ in INFRASTRUCTURE_STOP_FAILURE_TYPES:
        return FailureAttributionKind.INFRASTRUCTURE_DEFECT
    if type_ in RESOURCE_LIMIT_FAILURE_TYPES:
        return FailureAttributionKind.RESOURCE_LIMIT
    if type_ in VERIFIER_REPAIR_REFUSAL_FAILURE_TYPES:
        return FailureAttributionKind.VERIFIER_REPAIR_REFUSAL
    if type_ in ("plan_scope_conflict", "ambiguous_planned_file_ownership"):
        return FailureAttributionKind.PLAN_SCOPE_DEFECT
    if type_ in (
        "test", "targeted_test", "regression_test", "test_acceptance",
        # The test artifact chose an execution boundary incompatible with
        # the behavior it verifies (for example invoking a System.exit()-
        # calling CLI main inside Surefire). Repair the verifier/test only;
        # production behavior is not implicated by this classification.
        "verification_strategy_incompatible",
        "process_terminating_behavior_tested_in_process",
        "test_verification_infrastructure_failure",
        # PRV-06 (2026-08-28): a process/fork-termination failure still needs
        # the SAME repair-owner routing as an ordinary test failure (the
        # existing scope-widening/PLAN_SCOPE_DEFECT path already reaches a
        # causal producer file correctly, confirmed live) - only the label
        # and the guidance shown to the model change, not who owns repair.
        "test_process_terminated",
    ):
        return FailureAttributionKind.TEST_DEFECT
    return FailureAttributionKind.SOURCE_DEFECT


@dataclass
class FileLocation:
    filepath: str
    line: Optional[int] = None
    col: Optional[int] = None


@dataclass
class Failure:
    """One shape every failure source in the retry loop populates. `type` is
    a single canonical vocabulary (replaces the two inconsistent taxonomies
    found in gate_outcomes' try-block dict literals and the except block's
    separate fail_type derivation): "compile", "test", "run_verification",
    "run_verification_hung" (a self-terminating entrypoint whose captured
    output shows the goal WAS achieved, but the process never exited on its
    own and had to be killed after timing out - a resource-lifecycle defect,
    not a wrong-behavior one; see the non-binary grading in
    kriya/workflow/workflow.py's run-verification timeout branch),
    "regression_test", "incomplete_generation", "anchored_edit",
    "attribution_rejected" (a targeted/fallback-targeted response explicitly
    reported NO CHANGE NEEDED for every scoped file; its likely_files contains
    any different known file named by the same response's FIX ANALYSIS, or is
    empty to force a full-set widening without rerunning an unchanged target),
    "test_obligation_not_preserved" (2026-09-20: a planned-but-nonexistent test
    artifact was redirected onto an already-existing owner file - see
    kriya/workflow/file_resolution.py::identify_redirected_test_obligations() -
    and the Developer reported bare NO CHANGE NEEDED for that owner on an
    attempt where it was never previously written; a file/semantic-similarity
    redirect must never by itself discharge the acceptance obligation the
    goal's own test-coverage intent created. Fires on every attempt mode, not
    only targeted/fallback_targeted; see kriya/workflow/attempt.py's own
    run_attempt() for the exact check),
    "unaddressed_error_location" (an edit applied cleanly - no anchor-match
    failure - but its own search block spanned the exact line a prior
    compile error reported, then left that line byte-identical in its
    replace text; see find_edits_ignoring_reported_line() in
    kriya/workflow/workflow.py), "structural_corruption" (the edit/content
    applied cleanly but the resulting file is obviously, mechanically broken -
    unbalanced Java braces or malformed XML; see find_structural_corruption()
    in kriya/workflow/workflow.py), "static_rule_violation" (the generated
    code matches a known-bad pattern already documented in an active skill's
    rules - e.g. mixing Apache Ignite's two startup mechanisms - caught by a
    deterministic, no-LLM scan before the compile gate rather than after a
    live failure; see run_static_checks() in kriya/workflow/static_checks.py),
    "diagnosis_mismatch" (an edit/content applied cleanly and (for an edit)
    didn't leave the compiler's reported line unchanged either - unlike
    unaddressed_error_location above, this is about a DIFFERENT, legitimate
    line: the model's own FIX ANALYSIS text quoted specific code it said the
    fix required, but none of that quoted content is actually new anywhere in
    the resulting file - see find_edits_ignoring_own_diagnosis() in
    kriya/workflow/edit_safety.py), "misdirected_edit" (an anchored edit's
    search block matched 0 times against the file it was scoped to, but that
    exact text was found instead inside a DIFFERENT already-written file -
    strong evidence the edit's fix was correct but aimed at the wrong target,
    e.g. a targeted retry scoped by a locator that could only ever name the
    file where a runtime check threw, not the different file whose method
    silently computed the wrong value; see find_misdirected_edit_target() in
    kriya/workflow/edit_safety.py), "pom_semantic_validation" (pom.xml is
    well-formed XML - structural_corruption's own check already passed - but
    `mvn validate` still rejects it as an invalid POM, e.g. the wrong root
    element; caught immediately after pom.xml is written, before any other
    file in the batch is generated, since nothing else can compile without a
    usable POM anyway; see PolymorphicValidator.run_pom_validate() in
    kriya/tools/validate.py), "goal_spec_compliance" (compile/tests/run-
    verification all passed, but the goal names a CONCRETE, literal requirement
    - an exact field/method/class name, an exact type, an exact constant - that
    the generated code doesn't actually satisfy; a gap none of the other gates
    can structurally catch, since the code is otherwise valid; see
    SpecComplianceAgent in kriya/agents/agent.py), "cross_package_symbol_mismatch"
    (a Java compile failure - `cannot find symbol: class X, location: class Y` -
    caused by a genuine cross-package incompatibility, not a missing/typo'd
    class: X already exists elsewhere in the tracked files, just under a
    different package than Y expects. A Java language-level fact, not a
    missing import - no amount of retrying the SAME package layout can ever
    resolve it; see find_cross_package_symbol_mismatch() in
    kriya/workflow/failure_grounding.py), "test_process_terminated" (the test
    runner's own PROCESS was killed mid-run - e.g. Maven Surefire's
    "SurefireBooterForkException"/"forked VM terminated"/"VM crash or
    System.exit called?" - not an ordinary assertion failure. A structural
    process-boundary/testability conflict: already-written production code
    terminates the process on a path a test invokes in-process; found live,
    PRV-06, 2026-08-28 - see detect_process_termination_signature() in
    kriya/workflow/failure_grounding.py and ObligationKind.
    PROCESS_BOUNDARY_COMPATIBILITY in kriya/workflow/obligations.py), or
    "general_error" (fallback for a bare, non-QualityGateFailure Exception).
    """
    type: str
    message: str
    # Which subsystem produced the failure. Kept separate from `type` so retry
    # policy never has to infer authority from an SDK exception string.
    source: str = "quality_gate"
    # Authoritative failures may drive retry/terminal state. Advisory and
    # auxiliary failures are trace evidence only and can never replace the
    # current validator failure (enforced by GenerationState.record_failure).
    authority: str = "authoritative"
    raw_output: str = ""
    file_locations: List[FileLocation] = field(default_factory=list)
    likely_files: List[str] = field(default_factory=list)
    diagnostics: Optional[dict] = None
    # Full content of every implicated file, captured from the worktree at
    # the moment of failure (still on disk - the next attempt hasn't
    # overwritten it yet). Closes a real forensics gap found live
    # (2026-08-04 eval harness batch): a failed attempt's actual generated
    # content was otherwise never persisted anywhere, only the tool's error
    # text - impossible to root-cause after the fact. Now persisted into
    # gate_outcomes/traces.db by to_gate_outcome() below (2026-08-07) - a
    # real anchor-match failure (kriya-protocol-parser-app) turned out to
    # be undiagnosable after the fact precisely because this was captured
    # in memory but silently dropped before persistence, the exact gap
    # this field's own docstring used to flag as a deferred follow-up.
    failed_content: Dict[str, str] = field(default_factory=dict)
    # The exact search/replace text an anchored edit attempted, captured at
    # the anchored_edit raise site alongside failed_content (the original
    # content the search block was supposed to match against) - together
    # they're exactly what's needed to see WHY a "matched 0 times" anchor
    # failure happened (whitespace drift, a gutter/fence artifact that
    # slipped past sanitize_generated_content, a stale search target)
    # without needing to reproduce the failure with debug logging enabled.
    # Empty for every failure type other than anchored_edit and its sibling
    # misdirected_edit (same underlying anchor-match failure, redirected to a
    # different file once find_misdirected_edit_target() finds where the
    # search block actually belongs).
    attempted_edits: List[Dict[str, str]] = field(default_factory=list)
    # REPAIR-DELIVERY-FEEDBACK-001: the content a refused answer WOULD have produced (path -> text), set only where Kriya computed it
    # and refused it before staging (a structurally corrupt edit result or whole file, a diagnosis-mismatch whole file). Never applied,
    # never committed. Kept apart from failed_content, which at an edit refusal is the pre-edit text the edits were applied to - the
    # attempt evidence once recorded that base as the "proposed" content (live-7 s6 records 382/410).
    proposed_content: Dict[str, str] = field(default_factory=dict)
    attempt: int = 0
    mode: Optional[str] = None
    # Set only on a "compile" failure where autonomy.self_correction_loop_enabled
    # was on and the loop actually ran but did NOT resolve it within its turn
    # budget (kriya/workflow/self_correction.py) - {"turns_used", "transcript",
    # "final_compile_output"}. None whenever the loop never ran at all (flag off,
    # or a non-compile failure type). Closes the same forensics gap
    # attempted_edits closed for anchored edits above: without this, a live run
    # (2026-08-12 eval harness batch) showed the loop making its full 4 turns of
    # genuine diagnostic tool calls, then silently discarding all of it the
    # moment it fell through to the ordinary QualityGateFailure path - exactly
    # the "captured in memory but never persisted" gap this file's own history
    # already names as a repeat mistake worth avoiding.
    self_correction_attempt: Optional[Dict[str, Any]] = None
    # Set by kriya/workflow/retry_strategy.py right after attribute_failure()
    # (kriya/workflow/attribution.py) runs, before this Failure's
    # to_gate_outcome() is called - which of that module's tiers
    # ("locator"/"judge"/"triage"/"full_set") actually produced likely_files
    # for this failure, and how confident it was. None only for a Failure
    # that never went through attribute_failure() at all (shouldn't happen
    # in the normal retry path as of 2026-08-13, kept Optional defensively
    # like self_correction_attempt above). Persisted into gate_outcomes/
    # traces.db for the same reason graded_by was: so a live run can be
    # audited for which attribution tier actually fired, not just trusted.
    attribution_tier: Optional[str] = None
    attribution_confidence: Optional[str] = None
    attribution_reasoning: Optional[str] = None
    attribution_kind: Optional[str] = None
    # MA6.6 - set only by a caller executing failure grounding within MA6's
    # structured subtask execution (kriya/workflow/subtask_executor.py);
    # None for every failure raised by the legacy, non-subtask-scoped
    # Quality Gates loop (the overwhelming majority of failures as of this
    # writing - run_generation_workflow() is not yet wired to populate
    # these, see MA6.9/6.10). subtask_id/plan_id/milestone_id are plain
    # ids, not object references, so Failure (deliberately a pure data
    # shape, see this module's own docstring) never needs to import
    # plan_schema.py/EngineeringPlan - kriya/workflow/attribution.py's
    # subtask_attribution_context_from_plan() is what actually resolves
    # subtask_id back into real planned-file evidence, given the caller's
    # own EngineeringPlan. planned_files mirrors the executing subtask's
    # own Subtask.planned_files paths at the moment of failure (so this
    # Failure record stays self-describing even without a plan object on
    # hand later, e.g. when only reading it back out of traces.db).
    # verification_target names which VerificationMethod (plan_schema.py)
    # this failure came from, e.g. "tool:pytest" or "judgment:<criterion
    # id>" - free-form, mirroring `mode`'s own plain-string convention
    # above, not a new enum this module would need to import.
    subtask_id: Optional[str] = None
    plan_id: Optional[str] = None
    milestone_id: Optional[str] = None
    planned_files: List[str] = field(default_factory=list)
    verification_target: Optional[str] = None
    # PRV-05 run 7 (2026-08-28): a small, explicit set of failure types carry
    # DETERMINISTIC evidence of which file(s) an unmet condition concerns -
    # not a text-scan guess, a real structural fact (e.g. migration.py's
    # find_migration_incomplete() parsing pom.xml itself to learn the old
    # dependency is still declared). That evidence must outrank the model's
    # own self-diagnosis in attribute_failure() (kriya/workflow/
    # attribution.py) - found live, PRV-05 run 7: a stale self-diagnosis
    # ("the fix is really in JsonService.java, not pom.xml") kept winning
    # over the manifest's own authoritative pom.xml evidence across attempts
    # 5-8, none of which could ever satisfy SOURCE_DEPENDENCY_REMAINS since
    # the file that actually needed changing was never retried again. Empty
    # for every failure type that has no such structural evidence (the
    # overwhelming majority) - those keep today's locator/self-diagnosis/
    # judge precedence exactly as before.
    authoritative_files: List[str] = field(default_factory=list)

    def to_gate_outcome(self) -> dict:
        """The shape kriya/workflow/workflow.py's gate_outcomes list expects -
        one shared constructor instead of 5 independently hand-typed dict
        literals (compile/targeted_test/test/run_verification/regression_test),
        each of which previously used a different type vocabulary than the
        except block's own fail_type derivation."""
        attribution_kind = self.attribution_kind or classify_failure_attribution(
            self.type, self.message,
        ).value
        return {
            "attempt": self.attempt,
            "type": self.type,
            "success": False,
            "output": self.raw_output or self.message,
            "mode": self.mode,
            "likely_files": list(self.likely_files),
            "file_locations": [
                {"filepath": loc.filepath, "line": loc.line, "col": loc.col}
                for loc in self.file_locations
            ],
            "failed_content": dict(self.failed_content),
            "attempted_edits": list(self.attempted_edits),
            "self_correction_attempt": self.self_correction_attempt,
            "attribution_tier": self.attribution_tier,
            "attribution_confidence": self.attribution_confidence,
            "attribution_reasoning": self.attribution_reasoning,
            "attribution_kind": attribution_kind,
            "subtask_id": self.subtask_id,
            "plan_id": self.plan_id,
            "milestone_id": self.milestone_id,
            "planned_files": list(self.planned_files),
            "verification_target": self.verification_target,
            "authoritative_files": list(self.authoritative_files),
        }


class QualityGateFailure(Exception):
    """Raised by every Quality Gate check instead of a bare ValueError, so
    the retry loop's except block can consume a real Failure object
    directly instead of re-deriving one from str(e)."""

    def __init__(self, failure: Failure) -> None:
        self.failure = failure
        super().__init__(failure.message)

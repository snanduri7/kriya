"""Failure-vocabulary reporting categories - MA7.6 of the MA7 hardening
plan. The original MA7 proposal's own explicit instruction (item 10):
reuse Kriya's EXISTING failure vocabulary - Failure.type
(kriya/workflow/failure.py) and AttributionTier (kriya/workflow/
attribution.py) - rather than invent a second, parallel taxonomy. This
module is a pure, additive REPORTING view over both: it groups every real
Failure.type string into one of a handful of human-facing categories, and
pairs that with AttributionTier as-is (that vocabulary already answers
"how confidently was this failure localized" and needs no translation of
its own).

Not to be confused with kriya/workflow/failure.py's FailureAttributionKind
(SOURCE_DEFECT/PLAN_SCOPE_DEFECT/VERIFICATION_CONTRACT_DEFECT/TEST_DEFECT/
INFRASTRUCTURE_DEFECT) - that answers a different question (WHO owns the
repair, consumed authoritatively by retry_strategy.py) than this module's
FailureCategory (a REPORTING-only "what kind of thing went wrong" bucket).
Neither is a substitute for the other; see FailureAttributionKind's own
docstring for the full distinction.

Never consulted by retry logic, policy, or anything authoritative -
Failure.type/AttributionTier themselves remain the sole source of truth
for retry scoping (kriya/workflow/retry_strategy.py's own
_REPAIR_FEEDBACK_FAILURE_TYPES set, for example, is untouched by this
module and must stay that way). This exists purely so a human/dashboard
looking at gate_outcomes or traces.db can ask "what KIND of thing keeps
failing" without re-deriving the grouping from scratch each time.

The real Failure.type vocabulary (verified 2026-08-24 by grepping every
real Failure(type=...)/_build_quality_gate_failure(type_=...) construction
site, not just failure.py's own docstring - that docstring predates
several of these and is missing operation_contract, no_op_edit,
duplicate_type_across_files, time_budget_exhausted, test_acceptance, and
targeted_test; worth reconciling separately, not done here) has 23 real
values, mapped below into 6 categories."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Dict, Optional


class FailureCategory(str, Enum):
    """One coarse "what kind of thing went wrong" bucket. A REPORTING
    grouping only - retry scoping continues to key off the specific
    Failure.type string, never this coarser category."""

    BUILD = "build"
    """Never compiled/parsed - the code itself is malformed at the
    language/build-tool level."""

    VERIFICATION = "verification"
    """Compiled fine, but didn't behave or prove correctly - a test,
    run-time check, regression suite, or explicit goal requirement wasn't
    satisfied."""

    GENERATION_COMPLETENESS = "generation_completeness"
    """The model's response itself was malformed, incomplete, or matched a
    known-bad pattern - a problem with WHAT was generated, independent of
    where it was aimed or whether it compiles."""

    EDIT_TARGETING = "edit_targeting"
    """The response's edit/content was aimed at, or applied to, the wrong
    place - or claimed to change something and didn't."""

    RESOURCE = "resource"
    """An operational/resource constraint, not a code-correctness issue -
    today, only the generation time budget running out before a pass could
    even start."""

    INTERNAL = "internal"
    """Kriya's OWN implementation broke (an unexpected exception in the
    orchestration/retry code itself, not the generated application) - PRV-06
    completion (2026-08-29). Never a code-correctness signal about the
    application under generation; see retry_strategy.py::handle_attempt_
    failure's own docstring for why this must never be conflated with an
    ordinary GENERATION_COMPLETENESS/EDIT_TARGETING model defect."""

    UNCLASSIFIED = "unclassified"
    """A bare, non-QualityGateFailure exception with no specific
    Failure.type of its own, or any future Failure.type this mapping
    doesn't know about yet - reports here rather than raising, so a new
    failure.py addition degrades gracefully instead of breaking whatever
    calls categorize_failure()."""


# Every real Failure.type value found in the codebase (2026-08-24), see
# this module's own docstring for how it was verified. Deliberately a
# flat dict, not derived from failure.py's own docstring text - that
# docstring is documentation, not a machine-readable source of truth, and
# was already found to be missing 6 real values.
_FAILURE_TYPE_TO_CATEGORY: Dict[str, FailureCategory] = {
    # BUILD - never compiled/parsed
    "compile": FailureCategory.BUILD,
    "pom_semantic_validation": FailureCategory.BUILD,
    "cross_package_symbol_mismatch": FailureCategory.BUILD,

    # VERIFICATION - compiled, but didn't prove correct
    "test": FailureCategory.VERIFICATION,
    "targeted_test": FailureCategory.VERIFICATION,
    "run_verification": FailureCategory.VERIFICATION,
    "run_verification_hung": FailureCategory.VERIFICATION,
    "regression_test": FailureCategory.VERIFICATION,
    "requirement_acceptance": FailureCategory.VERIFICATION,   # EARLY-REQUIREMENT-ACCEPTANCE-001: the sealed authority refused the candidate
    "goal_spec_compliance": FailureCategory.VERIFICATION,
    # PRD-020: an original requirement without accepted evidence.
    "requirements_unresolved": FailureCategory.VERIFICATION,
    # VERIFIER-SEMANTIC-AUTHORITY-001: a generated verifier whose semantics have no authority (typed stop), and a passing one a person
    # declared invalid (retriable: its one regeneration).
    "verifier_semantic_authority_required": FailureCategory.VERIFICATION,
    "verifier_semantic_expectation_invalid": FailureCategory.VERIFICATION,
    # BACKEND-READINESS-V2 slot 3: a candidate that contradicts one of the user's own executable goal examples (retriable).
    "deterministic_contract_violation": FailureCategory.VERIFICATION,
    # REQUIREMENT-CLOSURE-PLAIN-GOAL-001: refused before any model call - a
    # requirement with no deterministic closer could never be verified.
    "goal_insufficient_for_verification": FailureCategory.VERIFICATION,
    # VERIFICATION-CONTRACT-003: refused before any model call - the goal is clear
    # but a mandatory claim has no bound deterministic authority.
    "verification_authority_required": FailureCategory.VERIFICATION,
    # VERIFICATION-CONTRACT-003 (D2): a bound oracle cannot execute under containment here.
    "verification_authority_unavailable": FailureCategory.VERIFICATION,
    "contract_registry": FailureCategory.VERIFICATION,
    # PRD-031A: the static-analysis gate did not permit the commit.
    "static_analysis_blocked": FailureCategory.VERIFICATION,
    "static_analysis_unknown": FailureCategory.VERIFICATION,
    "static_analysis_unavailable": FailureCategory.VERIFICATION,
    "test_acceptance": FailureCategory.VERIFICATION,

    # GENERATION_COMPLETENESS - the response itself was wrong-shaped
    "incomplete_generation": FailureCategory.GENERATION_COMPLETENESS,
    "static_rule_violation": FailureCategory.GENERATION_COMPLETENESS,
    "structural_corruption": FailureCategory.GENERATION_COMPLETENESS,
    "duplicate_type_across_files": FailureCategory.GENERATION_COMPLETENESS,
    "operation_contract": FailureCategory.GENERATION_COMPLETENESS,
    # ENFORCE-VERIFIED-NO-CHANGE-001 / ENFORCE-IDENTICAL-WRITE-COMPLETION-001: the unit produced no change it could
    # verify (a NO CHANGE answer or an identical rewrite without deterministic coverage).
    "verified_no_change_refused": FailureCategory.GENERATION_COMPLETENESS,
    "unverified_no_change": FailureCategory.GENERATION_COMPLETENESS,

    # EDIT_TARGETING - aimed at, or applied to, the wrong place
    "anchored_edit": FailureCategory.EDIT_TARGETING,
    "attribution_rejected": FailureCategory.EDIT_TARGETING,
    "unaddressed_error_location": FailureCategory.EDIT_TARGETING,
    "diagnosis_mismatch": FailureCategory.EDIT_TARGETING,
    "misdirected_edit": FailureCategory.EDIT_TARGETING,
    "no_op_edit": FailureCategory.EDIT_TARGETING,
    # OWNER-RECOVERY-PERMITTED-SCOPE-001: the request would have repeated an earlier attempt's byte for byte - not sent
    "repair_request_unchanged": FailureCategory.EDIT_TARGETING,

    # RESOURCE - operational constraint, not a code defect
    "time_budget_exhausted": FailureCategory.RESOURCE,
    # S8 (C-08): the work ledger refused the next unit invocation or Developer attempt (ceiling reached, or the grant could not be durably recorded).
    "work_ceiling_exhausted": FailureCategory.RESOURCE,
    # PRD-032: the verified candidate's terminal commit did not commit
    # (a concurrent edit, an I/O failure, an uncertain state, refused evidence).
    "workspace_commit": FailureCategory.RESOURCE,
    # PRD-016: the prompt plus the minimum output cannot fit the served window.
    "context_budget_unsatisfiable": FailureCategory.RESOURCE,
    "output_budget_unsatisfiable": FailureCategory.RESOURCE,
    # C-09 / MODEL-CANDIDATE-UNAVAILABLE-001: production admission refused the identity the attempt would dispatch.
    "model_binding_not_qualified": FailureCategory.RESOURCE,
    # PRD-017: a fallback model that cannot serve the attempt it was chosen for.
    "fallback_incompatible": FailureCategory.RESOURCE,
    "adaptive_developer_refused": FailureCategory.RESOURCE,
    "adaptive_developer_unresolved": FailureCategory.GENERATION_COMPLETENESS,
    # CONTEXT-EDIT-PROTOCOL-001: no feasible mutation operation, before inference.
    "context_edit_protocol_unsatisfiable": FailureCategory.RESOURCE,
    # PROVIDER-CONTRACT-001: provider/runtime contract violation.
    "provider_contract": FailureCategory.RESOURCE,
    # MODEL-EVIDENCE-HARDENING-001: an unqualified production retry identity.
    "retry_identity_not_qualified": FailureCategory.RESOURCE,

    # INTERNAL - Kriya's own implementation broke, not the application
    "internal_framework_error": FailureCategory.INTERNAL,

    # UNCLASSIFIED - explicit fallback
    "general_error": FailureCategory.UNCLASSIFIED,
}


def categorize_failure(failure_type: str) -> FailureCategory:
    """Never raises on an unrecognized failure_type - reports UNCLASSIFIED
    instead, so a future addition to failure.py's own vocabulary that
    hasn't been added here yet degrades gracefully rather than crashing
    whatever reporting/telemetry consumer calls this."""
    return _FAILURE_TYPE_TO_CATEGORY.get(failure_type, FailureCategory.UNCLASSIFIED)


@dataclass(frozen=True)
class FailureReportEntry:
    """One reporting-ready row: the real Failure.type verbatim (never
    discarded - the category is a grouping ON TOP of it, not a
    replacement), the coarse category, and - when available -
    AttributionTier's own localization-confidence label. `attribution_tier`
    is deliberately typed as a plain Optional[str], not re-imported as
    AttributionResult.tier's own type, to avoid this reporting-only module
    depending on kriya.workflow.attribution's real, larger surface for a
    single field."""

    failure_type: str
    category: FailureCategory
    attribution_tier: Optional[str] = None


def build_failure_report_entry(failure_type: str, attribution_tier: Optional[str] = None) -> FailureReportEntry:
    return FailureReportEntry(
        failure_type=failure_type,
        category=categorize_failure(failure_type),
        attribution_tier=attribution_tier,
    )


def dominant_category(entries: "list[dict]") -> Optional[str]:
    """The single most-common category across a run's failure_report
    entries (kriya/core/trace.py's persisted JSON shape - plain dicts with
    a `category` key, not FailureReportEntry objects, since this is meant
    to run on data read back OUT of traces.db, not on live objects). None
    for an empty list (a run that succeeded on its first attempt, or
    predates this field). Ties break on first-seen order - acceptable for
    a compact display hint, not a statistical claim."""
    if not entries:
        return None
    counts: Dict[str, int] = {}
    for entry in entries:
        cat = entry.get("category")
        if cat:
            counts[cat] = counts.get(cat, 0) + 1
    if not counts:
        return None
    return max(counts, key=lambda k: counts[k])

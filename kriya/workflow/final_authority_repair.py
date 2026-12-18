"""MR-2 run 7 (FINAL-AUTHORITY-REPAIR-001): a prepare run whose complete candidate the operator's sealed authority refused for its code.

MEASURED (MR-2 run 7, commons-text 20261126T105638-93e10d8c): every unit passed its own gates; the final gate ran the sealed authority on the
complete candidate and it answered FAIL - ``Validate.isTrue(x != null, ...) remains in [src/main/java/org/apache/commons/text/
StringSubstitutor.java]`` (9 of 11 sites migrated). That deterministic output was new information for exactly the unit that owns the file,
yet the run ended there: only a verification-only UNIT's failure reopened an owner (BACKEND-FINAL-CLOSURE-005).

This module holds the pure decisions of the transition the enforce loop runs (kriya/workflow/enforce_loop.py): whether a failed final
gate may be answered by a source repair at all, which planned units own the refused code, and the Developer-facing recovery text. The
invocation, the acceptance of the owner's candidate, the fold and the final gate re-run are the loop's existing machinery.

Eligibility (never a blind retry): the ONLY open gap of the final gate is the requirement gap, every requirement still unresolved is one the
sealed authority refused for this candidate's code, and no authority attempt failed for any other reason (not bound, unavailable, timeout,
mismatch, indeterminate - ``authority_bundle.actionable_authority_failures``). Attribution: the planned units whose own planned file the
authority's output names (exact path, the plan's mutating units only - a path the output names that no unit plans authorizes nothing);
else the ONE mutating unit that claims the refused requirement; else, when no unit claims it, the plan's ONE mutating unit; else none (unknown attribution, typed stop).
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from kriya.platform.filesystem_semantics import PathRelation, path_relation
from kriya.workflow.plan_schema import EngineeringPlan, ExecutionMethod, FileAction, Subtask

FINAL_AUTHORITY_REPAIR_INELIGIBLE = "FINAL_AUTHORITY_REPAIR_INELIGIBLE"        # the gate failed for something a code repair cannot answer
FINAL_AUTHORITY_OWNER_UNKNOWN = "FINAL_AUTHORITY_OWNER_UNKNOWN"                # no planned unit is the attributable owner of the refused code
FINAL_AUTHORITY_OWNERS_EXHAUSTED = "FINAL_AUTHORITY_OWNERS_EXHAUSTED"          # every attributed owner was already reopened once in this run
FINAL_AUTHORITY_REPAIR_NO_PROGRESS = "FINAL_AUTHORITY_REPAIR_NO_PROGRESS"      # no reopened owner produced an accepted change
FINAL_AUTHORITY_REPAIR_ACCEPTED = "FINAL_AUTHORITY_REPAIR_ACCEPTED"            # an owner's repair was accepted; the final gate runs again

FINAL_AUTHORITY_REPAIR_REASON_CODES = (
    FINAL_AUTHORITY_REPAIR_INELIGIBLE, FINAL_AUTHORITY_OWNER_UNKNOWN, FINAL_AUTHORITY_OWNERS_EXHAUSTED,
    FINAL_AUTHORITY_REPAIR_NO_PROGRESS, FINAL_AUTHORITY_REPAIR_ACCEPTED,
)

FINAL_AUTHORITY_RECOVERY_ROLE = "final_authority_recovery"

# ATTRIBUTED-OWNER-CORROBORATION-001 (Scenario C rehearsal 20261203T073103Z negative, owner ruling 2026-12-03): the one decision that may
# turn files an attribution named (attribution.attribute_failure's result - a model triage among them, advisory) into ONE repair owner.
# The attribution names files; the plan names owners; this decides whether the two agree on exactly one currently eligible owner.
ATTRIBUTION_BASIS_CORROBORATED = "attributed_file_corroborated"   # the basis recorded when an attributed file selected the owner
ATTRIBUTED_OWNER_CORROBORATED = "ATTRIBUTED_OWNER_CORROBORATED"     # every named file is an exact candidate file of one eligible owner
ATTRIBUTED_OWNER_NO_FILES = "ATTRIBUTED_OWNER_NO_FILES"             # the attribution named nothing (silent, unparsable, unavailable)
ATTRIBUTED_OWNER_FILE_NOT_CANONICAL = "ATTRIBUTED_OWNER_FILE_NOT_CANONICAL"   # not an exact relative path of a file in the candidate
ATTRIBUTED_OWNER_FILE_UNPLANNED = "ATTRIBUTED_OWNER_FILE_UNPLANNED"           # no unit of the plan plans that file
ATTRIBUTED_OWNER_AMBIGUOUS = "ATTRIBUTED_OWNER_AMBIGUOUS"           # a named file is planned by several units, or the files by several
ATTRIBUTED_OWNER_INELIGIBLE = "ATTRIBUTED_OWNER_INELIGIBLE"         # the one owner is not among the owners the caller may reopen now

ATTRIBUTED_OWNER_REASON_CODES = (
    ATTRIBUTED_OWNER_CORROBORATED, ATTRIBUTED_OWNER_NO_FILES, ATTRIBUTED_OWNER_FILE_NOT_CANONICAL, ATTRIBUTED_OWNER_FILE_UNPLANNED,
    ATTRIBUTED_OWNER_AMBIGUOUS, ATTRIBUTED_OWNER_INELIGIBLE,
)

# The final gate's gaps a source repair of the refused code can never answer (TerminalGateReport fields; the requirement gap is the one
# this transition answers).
_OTHER_GAPS = ("migration_gap", "stack_contract_gap", "preserved_reference_gap", "static_analysis_gap", "semantic_safety_gap",
               "terminal_obligation_gap", "artifact_error", "regression_gap")   # SO-A: a final regression has its own repair (final_regression.py)


def _mutating_units(plan: EngineeringPlan) -> List[Subtask]:
    return [st for st in plan.subtasks
            if st.execution_method != ExecutionMethod.TOOL and any(pf.action != FileAction.DELETE for pf in st.planned_files)]


def ineligibility(report: Any, actionable: Mapping[str, str], blocking: Sequence[Mapping[str, Any]],
                  unresolved: Iterable[str]) -> Optional[str]:
    """None when the failed final gate may be answered by a source repair; otherwise why not (the detail of a typed stop)."""
    if not getattr(report, "ran", False):
        return "the final gates did not run"
    other = [name for name in _OTHER_GAPS if getattr(report, name, None)]
    if other:
        return f"the final gate failed beyond the requirements: {other}"
    if not getattr(report, "requirement_gap", None):
        return "the final gate has no requirement gap"
    if blocking:
        return ("the sealed authority did not judge the candidate's code: "
                + ", ".join(f"{a.get('requirement')}={a.get('reason_code')}" for a in blocking))
    if not actionable:
        return "no requirement was refused by the sealed authority"
    rest = sorted(set(unresolved) - set(actionable))
    if rest:
        return f"requirements unresolved for another reason than the authority's refusal: {rest}"
    return None


def attribute_owners(plan: EngineeringPlan, actionable: Mapping[str, str]) -> Tuple[List[str], str]:
    """(owner unit ids in plan order, basis). Basis "planned_file" when the authority's output names a planned file of a mutating unit
    (exact repository-relative path); "requirement" when exactly one mutating unit claims the refused requirement(s); "sole_mutating_unit"
    when no unit claims them and the plan has exactly one mutating unit; "" otherwise."""
    units = _mutating_units(plan)
    text = "\n".join(actionable.values())
    by_file = [st.id for st in units if any(pf.action != FileAction.DELETE and pf.path in text for pf in st.planned_files)]
    if by_file:
        return by_file, "planned_file"
    claimants = [st.id for st in units if set(st.requirement_ids) & set(actionable)]
    if len(claimants) == 1:
        return claimants, "requirement"
    if not claimants and len(units) == 1:
        # PLAIN-GENERATE-FINAL-REPAIR-001: a plan with ONE mutating unit and no requirement claims (a plain run's Planner need not state
        # requirement_ids; MEASURED B1 run 9 / release rehearsal): the only code the candidate changed is that unit's - the same rule the
        # SO-A final-regression attribution uses ("else the plan's one mutating unit"). Several unclaimed units stay unknown (typed stop).
        return [units[0].id], "sole_mutating_unit"
    return [], ""


def mutating_unit_files(plan: EngineeringPlan) -> List[str]:
    """Every file the plan's mutating units plan to keep (create/modify), sorted: the attribution's candidate file set."""
    return sorted({pf.path for st in _mutating_units(plan) for pf in st.planned_files if pf.action != FileAction.DELETE})


def mutating_unit_ids(plan: EngineeringPlan) -> List[str]:
    return [st.id for st in _mutating_units(plan)]


def _canonical_candidate_file(path: Any, candidate_root: str) -> bool:
    """An exact repository-relative path (no absolute path, no '..', no '.' segment, no backslash) of a regular file inside the candidate
    tree, not reached through a link that leaves it."""
    if not isinstance(path, str) or not path or "\\" in path or os.path.isabs(path) or os.path.normpath(path) != path:
        return False
    if any(part in ("", ".", "..") for part in path.split("/")):
        return False
    root = os.path.realpath(candidate_root)
    target = os.path.realpath(os.path.join(root, path))
    return path_relation(root, target) is PathRelation.WITHIN and os.path.isfile(target)   # a regular file is never the root itself


def corroborated_owner(plan: EngineeringPlan, files: Sequence[Any], eligible_ids: Iterable[str],
                       candidate_root: str) -> Tuple[Optional[str], str]:
    """ATTRIBUTED-OWNER-CORROBORATION-001: (the one owner, reason code) for the files an attribution named, or (None, why not).

    The attribution (attribution.attribute_failure, whose triage tier is a model's advisory answer) only NAMES files. The owner is the plan's:
    every named file must be an exact file of the current candidate, planned (not deleted) by exactly one unit of the plan, all named files
    by the SAME unit, and that unit must be one the caller may reopen now (``eligible_ids``: the caller's own eligibility - completed,
    within its reopen budget, the right side of the dependency graph). Anything else is refused whole: one unknown, unplanned or shared file
    is not evidence about the others. Never widens anything: the result is a member of ``eligible_ids`` or None."""
    named = list(dict.fromkeys(files or ()))
    if not named:
        return None, ATTRIBUTED_OWNER_NO_FILES
    if not all(_canonical_candidate_file(path, candidate_root) for path in named):
        return None, ATTRIBUTED_OWNER_FILE_NOT_CANONICAL
    owners: set = set()
    for path in named:
        planners = {st.id for st in plan.subtasks if any(pf.path == path and pf.action != FileAction.DELETE for pf in st.planned_files)}
        if not planners:
            return None, ATTRIBUTED_OWNER_FILE_UNPLANNED
        owners |= planners
    if len(owners) != 1:
        return None, ATTRIBUTED_OWNER_AMBIGUOUS
    (owner,) = owners
    if owner not in set(eligible_ids):
        return None, ATTRIBUTED_OWNER_INELIGIBLE
    return owner, ATTRIBUTED_OWNER_CORROBORATED


def model_visible_refusal(diagnostics: Mapping[str, str], candidate_files: Iterable[str]) -> str:
    """AUTHORITY-OUTPUT-CONFIDENTIALITY-001: the ONLY form in which a hidden authority's refusal reaches a model request.

    The bundle's visibility is ``hidden`` (the only value ``load_authority_bundle`` accepts: never in a prompt), and nothing the sealed
    oracle writes - its stdout, its stderr, its verdict.json - has a canonical authority to disclose it: it can echo hidden assets
    (MEASURED 2026-12-04, B2: javac's echo of the hidden test source; 2026-12-18 kit: the oracle's own lines in the repair request). So
    the raw ``diagnostics`` (``authority_bundle.actionable_authority_failures``'s values) stay operator evidence and the deterministic attribution's input;
    a model sees only what Kriya derives from them about files the model already holds: which of ``candidate_files`` the output names
    by exact repository-relative path (the rule ``attribute_owners`` uses). Never a byte of the output itself."""
    text = "\n".join(str(value) for value in diagnostics.values())
    named = sorted({path for path in candidate_files if isinstance(path, str) and path and path in text})
    return ("The check's own output is confidential (the operator's hidden acceptance check) and is not shown. "
            + (f"It names these files of the candidate: {json.dumps(named)}." if named
               else "It names none of the candidate files listed here by path."))


def recovery_context(*, owner_id: str, owner_files: Sequence[str], requirements: Mapping[str, str],
                     diagnostics: Mapping[str, str]) -> str:
    """The Developer-facing text of one reopened owner. ``requirements`` maps each refused id to its statement (the operator's own
    words, already part of the task); ``diagnostics`` holds the authority's raw output, which never enters this text
    (AUTHORITY-OUTPUT-CONFIDENTIALITY-001: only ``model_visible_refusal``'s file facts do)."""
    refused = "".join(f"- {rid}: {text}\n" for rid, text in sorted(requirements.items()))
    return (
        "--- FINAL ACCEPTANCE FAILURE RECOVERY ---\n"
        f"Reopened owner: {owner_id}\n"
        "Every unit of this run passed its own checks, then the operator's sealed acceptance check judged the COMPLETE candidate and "
        "refused these requirement(s) for the code:\n"
        f"{refused}"
        f"Repair files (your own planned files only): {json.dumps(list(owner_files))}\n"
        f"{model_visible_refusal(diagnostics, owner_files)}\n"
        "Your files already hold this run's accepted work: keep it and fix only what is still wrong, everywhere it occurs in your "
        "files. A candidate identical to the current content is not a repair."
    )


def triage_text(*, requirements: Mapping[str, str], diagnostics: Mapping[str, str], candidate_files: Sequence[str]) -> str:
    """The final gate's attribution-triage request (ATTRIBUTED-OWNER-CORROBORATION-001) for a refusal the deterministic rule could not
    attribute: the refused requirements' statements and Kriya's file facts - never the hidden authority's output
    (AUTHORITY-OUTPUT-CONFIDENTIALITY-001)."""
    refused = "".join(f"- {rid}: {text}\n" for rid, text in sorted(requirements.items()))
    return ("The operator's sealed acceptance check refused the complete candidate for these requirement(s):\n"
            f"{refused}{model_visible_refusal(diagnostics, candidate_files)}")


def unresolved_requirements(outcomes: Mapping[str, Any], closed_values: Iterable[str]) -> List[str]:
    closed = set(closed_values)
    return sorted(rid for rid, outcome in outcomes.items() if getattr(outcome, "value", outcome) not in closed)


def repair_event(*, stop: str, owners: Sequence[str], basis: str, accepted: Sequence[str], detail: str,
                 refused: Sequence[str], candidate_digests: Mapping[str, Any]) -> Dict[str, Any]:
    """The plan_recovery_events entry of one final-authority repair episode."""
    return {
        "failed_subtask": None, "classification": "FINAL_AUTHORITY_RECOVERY", "reason_codes": [stop],
        "owners_invoked": list(owners), "attribution_basis": basis, "accepted_owners": list(accepted),
        "refused_requirements": list(refused), "candidate_digests": dict(candidate_digests), "detail": detail,
        "owner_recovery_passed": bool(accepted),
    }


# ----------------------------------------------------------------------------------------------------------------------------------
# EARLY-REQUIREMENT-ACCEPTANCE-001 (owner GO 2026-11-27, live run 20261127T152011-6e966c75).
#
# MEASURED: attempt 11's candidate compiled and passed every existing test, so the unit returned; only the final gate ran the sealed
# authority (FAIL: the filter was inert), and the run had one repair left. The same authority, run on that candidate inside the unit,
# would have refused it while the unit's ordinary retry budget remained.
#
# The early check reuses the final gate's owner (requirement_closers.close_requirements_with_authority_bundle_evidence) on the unit's
# candidate after its gates and terminal regression passed, and only for the plan's LAST remaining mutating unit: the enforce loop runs
# units on the plan workspace, where every completed unit's change is already applied, so that unit's candidate IS the integrated change
# the application-level check judges. Its verdicts go to an isolated copy of the run's ledger: an early PASS closes nothing, the final
# gate runs its own fresh check, and the independent post-apply evaluation stays separate. Only an ACTIONABLE refusal (the authority ran
# to FAIL on this identified candidate - authority_bundle.actionable_authority_failures) becomes a retry of this unit; an authority that
# could not judge the code (unavailable, timeout, mismatch, indeterminate) leaves the decision to the final gate. The diagnostics are the
# Ownership is the final repair's own rule (``attribute_owners``): the refusal is this unit's retry only when that rule names THIS unit (the
# authority's output names its planned file, it alone claims the refused requirement, or it is the plan's sole mutating unit); a refusal
# that belongs to an earlier unit is left to the final gate, which reopens that owner. The Developer is told WHICH requirements the
# sealed check refused (their statements) and which of its own files the check's output names - never the output itself
# (AUTHORITY-OUTPUT-CONFIDENTIALITY-001, final_authority_repair.model_visible_refusal; this superseded the earlier "development feedback"
# exposure of the stdout/stderr tail): the sealed oracle stays a hidden holdout whose verdict alone steers the retry.

EARLY_ACCEPTANCE_FAILURE_TYPE = "requirement_acceptance"


class EarlyAcceptance:
    """What the enforce controller hands an eligible unit: the run's requirement set, sealed contract and ledger (copied for each check,
    never written), the bound authority's digest, and the verdicts already obtained per (candidate digest, authority digest) so the same
    candidate is never judged twice."""

    def __init__(self, *, requirement_set: Any, contract: Any, ledger: Any, authority_digest: str, goal: str = "",
                 actionable: Any = None) -> None:
        self.goal = goal
        self.actionable = actionable          # authority_bundle.actionable_authority_failures, handed in by the controller
        self.requirement_set = requirement_set
        self.contract = contract
        self.ledger = ledger
        self.authority_digest = authority_digest
        self.judged: Dict[Tuple[str, str], Optional[Dict[str, Any]]] = {}

    def isolated_ledger(self) -> Any:
        return type(self.ledger).from_snapshot(self.ledger.to_snapshot())


def early_acceptance_eligible(plan: EngineeringPlan, target_id: str, completed_ids: Iterable[str], execution_role: str) -> bool:
    """The unit's candidate is the integrated change: it is a mutating unit and every OTHER mutating unit of the plan has completed. A
    model-free replay of an accepted candidate is never judged early (it generates nothing; the final gate judges it)."""
    if execution_role == "accepted_candidate_replay":
        return False
    units = _mutating_units(plan)
    done = set(completed_ids)
    return any(st.id == target_id for st in units) and all(st.id in done for st in units if st.id != target_id)


def early_acceptance_text(*, requirements: Mapping[str, str], owner_files: Sequence[str], diagnostics: Mapping[str, str]) -> str:
    """The Developer-facing evidence of an early refusal (the shape of ``recovery_context``, for a candidate still in its unit)."""
    refused = "".join(f"- {rid}: {text}\n" for rid, text in sorted(requirements.items()))
    return (
        "REQUIREMENT ACCEPTANCE FAILURE: the candidate compiled and passed the project's existing tests, but the operator's sealed "
        "acceptance check judged the complete change and refused these requirement(s) for the code:\n"
        f"{refused}"
        f"Files to repair (your own planned files): {json.dumps(list(owner_files))}\n"
        f"{model_visible_refusal(diagnostics, owner_files)}\n"
        "Passing the existing tests is not enough: change the code so the refused behaviour is actually implemented."
    )

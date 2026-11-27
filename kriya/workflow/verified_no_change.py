"""ENFORCE-VERIFIED-NO-CHANGE-001: a planned enforce work unit may complete
without a mutation only when Kriya deterministically verifies it is already
satisfied.

This EXTENDS the existing completion semantics: a milestone that committed
nothing completes as VERIFIED_NO_CHANGE only when every acceptance criterion
is covered by deterministic evidence (kriya/workflow/milestone_completion.py
``no_change_verification``). An enforce unit is judged by the SAME rule -
``criterion_coverage`` + ``coverage_refusal`` - never a second definition.

A Developer NO CHANGE answer is never success: it is a request for Kriya to
verify the current candidate. The unit's evidence is the final attempt's own
deterministic gates, run on the current candidate (every dependency unit
already applied) after the normal candidate gates and the terminal
regression. A criterion is covered only by a ``method: tool`` criterion whose
tool maps to a gate family that executed and passed in that attempt; a test
gate counts only with a parsed, non-zero executed-test count. A judgment
criterion, a compile gate standing in for behaviour, a Developer / Planner /
Reviewer opinion, or an unparseable test count is never evidence.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple

from kriya.tools.validate import gate_output_unconfirmed
from kriya.workflow import milestone_completion as mc
from kriya.workflow.plan_schema import EngineeringPlan, ExecutionRole, RequirementOwnershipRelation

VERIFIED_NO_CHANGE = mc.VERIFIED_NO_CHANGE
VERIFIED_NO_CHANGE_REFUSED = "VERIFIED_NO_CHANGE_REFUSED"
# ENFORCE-IDENTICAL-WRITE-COMPLETION-001 (review F1): a direct goal whose every
# file came back byte-identical, with no decider for "already satisfied".
NO_CHANGE_UNVERIFIED = "NO_CHANGE_UNVERIFIED"
# NO-CHANGE-RUNTIME-PROOF-OWNER-001 (Stage C runs 1 and 6): the unit changed
# nothing and PROVED nothing; the plan's own later runtime-verification unit
# is the one that must prove the criterion. Never VERIFIED_NO_CHANGE.
NO_CHANGE_DEFERRED = "NO_CHANGE_DEFERRED_TO_RUNTIME_VERIFIER"
# ENFORCE-NO-CHANGE-ESTABLISHED-UPSTREAM-001 (B1 run 8): every proposed file was established in this run by a unit in the
# proposing unit's dependency closure and still holds exactly those bytes; the unit's own gates and the terminal regression passed.
# Proves no criterion (they are recorded as they are) - never VERIFIED_NO_CHANGE.
NO_CHANGE_ESTABLISHED_UPSTREAM = "NO_CHANGE_ESTABLISHED_UPSTREAM"
# The completion kinds a unit that changed nothing may finish with (the enforce loop reports them as the unit's reason code).
NO_CHANGE_COMPLETION_KINDS = (VERIFIED_NO_CHANGE, NO_CHANGE_DEFERRED, NO_CHANGE_ESTABLISHED_UPSTREAM)

# A criterion's tool -> the coverage kind milestone_completion's rule knows.
_TOOL_COVERAGE_KIND = {
    "compile": "compile",
    "test": "test",
    "tests": "test",
    "regression": "regression_test",
    "run_verification": "run_verification",
    "application_runtime": "run_verification",
}
_GATE_TYPES_FOR_KIND = {
    "compile": ("compile",),
    "test": ("regression_test", "test", "targeted_test"),
    "regression_test": ("regression_test",),
    "run_verification": ("run_verification",),
}


def executed_test_count(output: str) -> Optional[int]:
    """Tests that ran and passed, parsed from pytest or Surefire output; None
    when the output is neither (never a guess)."""
    from kriya.workflow.validation_baseline import (
        parse_pytest_structured_outcomes,
        parse_surefire_structured_outcomes,
    )

    for parser in (parse_surefire_structured_outcomes, parse_pytest_structured_outcomes):
        parsed = parser(output or "")
        if parsed is not None and parsed[1]:
            return parsed[1].get("passed", 0)
    return None


def _latest(outcomes: Sequence[Dict[str, Any]], gate_types: Sequence[str], attempt: int) -> Optional[Dict[str, Any]]:
    """The attempt's latest outcome of one of ``gate_types``. A regression
    outcome recorded as a FUTURE_OWNER deferral (PRV-11: the failing tests
    are owned by a later unit, so the gate "passed" for this one) proves
    nothing about the current candidate and is never evidence here
    (independent review F3, BACKEND-FINAL-CLOSURE-005)."""
    for gate_type in gate_types:
        found = next((o for o in reversed(outcomes) if o.get("type") == gate_type and o.get("attempt") == attempt),
                     None)
        if found is not None:
            return None if found.get("deferred_to_future_owner") else found
    return None


def unit_coverage_items(
    plan: EngineeringPlan, subtask_id: str, gate_outcomes: Sequence[Dict[str, Any]], attempt: int,
) -> List[Dict[str, Any]]:
    """milestone_completion's coverage-map items for the unit's tool
    criteria, from the attempt's own gate outcomes. A criterion with no
    deterministic tool, or whose gate did not run, gets no item (UNCOVERED)."""
    subtask = plan.subtask_by_id(subtask_id)
    criteria = {criterion.id: criterion for criterion in plan.acceptance_criteria}
    items: List[Dict[str, Any]] = []
    for criterion_id in subtask.acceptance_criteria_ids if subtask is not None else []:
        criterion = criteria.get(criterion_id)
        if criterion is None:
            continue
        # A judgment criterion has no tool_name (plan schema), so no kind.
        kind = _TOOL_COVERAGE_KIND.get(criterion.tool_name or "")
        outcome = _latest(gate_outcomes, _GATE_TYPES_FOR_KIND.get(kind, ()), attempt) if kind else None
        if outcome is None:
            continue
        if outcome.get("success") is True and gate_output_unconfirmed(outcome.get("output")):
            continue   # COMPILE-CHECK-EMPTY-LIST-SUCCESS-001: a gate that passed without verifying anything covers nothing (UNCOVERED)
        passed = outcome.get("success") is True
        item = {"criterion_id": criterion_id, "kind": outcome["type"], "selector": criterion.tool_name,
                "attempt": attempt}
        if outcome["type"] in mc._TEST_EVIDENCE_KINDS:
            # The shared rule turns a missing / zero count into NO_TESTS_EXECUTED.
            item["tests_executed"] = executed_test_count(str(outcome.get("output", "")))
            item["status"] = mc.PASS_WITH_TESTS if passed else mc.FAILED
        else:
            item["status"] = mc.PASSED if passed else mc.FAILED
        items.append(item)
    return items


def runtime_proof_owner(plan: EngineeringPlan, subtask_id: str, criterion_id: str) -> Optional[str]:
    """The later unit that must prove ``criterion_id`` by executing the
    application, or None. Only for a criterion no tool can prove (a tool
    criterion is this unit's own gates' to decide), that the plan's own
    ownership rule (``classify_requirement_ownership``, the rule the stage
    projection of the compliance gate already uses) places with a later
    claimant, and only when such a claimant is a verification unit that
    depends on this one and declares application-runtime verification - the
    one verification the unit loop refuses to skip
    (``runtime_verification_required``). No second ownership rule."""
    criterion = next((item for item in plan.acceptance_criteria if item.id == criterion_id), None)
    if criterion is None or criterion.tool_name:
        return None
    claimants = [st.id for st in plan.subtasks if criterion_id in st.acceptance_criteria_ids]
    if plan.classify_requirement_ownership(subtask_id, claimants) != RequirementOwnershipRelation.FUTURE_ORDERED:
        return None
    for claimant in plan.subtasks:
        if (claimant.id != subtask_id and criterion_id in claimant.acceptance_criteria_ids
                and claimant.execution_role == ExecutionRole.VERIFICATION
                and any(method.requires_application_runtime for method in claimant.verification)
                and plan.classify_requirement_ownership(subtask_id, [claimant.id])
                == RequirementOwnershipRelation.FUTURE_ORDERED):
            return claimant.id
    return None


def dependency_closure(plan: EngineeringPlan, subtask_id: str) -> FrozenSet[str]:
    """Every unit ``subtask_id`` builds on through the plan's ``depends_on``, directly or through a chain (the plan is the authority;
    the unit itself is not in it)."""
    upstream: set = set()
    frontier = [subtask_id]
    while frontier:
        current = plan.subtask_by_id(frontier.pop())
        for dependency in (current.depends_on if current is not None else ()):
            if dependency not in upstream and dependency != subtask_id:
                upstream.add(dependency)
                frontier.append(dependency)
    return frozenset(upstream)


def upstream_established_paths(
    plan: EngineeringPlan, subtask_id: str, paths: Iterable[str], established: Optional[Mapping[str, Any]],
    current_digest: Callable[[str], Optional[str]],
) -> Optional[Dict[str, str]]:
    """ENFORCE-NO-CHANGE-ESTABLISHED-UPSTREAM-001: {path: writer} when EVERY one of ``paths`` (at least one) was established in this
    run by a unit in ``subtask_id``'s dependency closure (``established``: path -> ``project_view.EstablishedSource``, the enforce
    loop's ``EstablishedProvenance`` record as the unit was given it) with a recorded raw digest that ``current_digest(path)`` - the
    bytes the unit's own gates ran on - still equals; else None. No writer, a writer outside the closure (an unrelated sibling, a
    later unit, the unit itself), no recorded digest or changed bytes: None, and the proposal is decided by the criteria alone."""
    wanted = sorted(set(paths))
    if not wanted or not established:
        return None
    closure = dependency_closure(plan, subtask_id)
    writers: Dict[str, str] = {}
    for path in wanted:
        source = established.get(path)
        writer = getattr(source, "writer", None)
        recorded = getattr(source, "digest", None)
        if writer is None or writer not in closure or not recorded or current_digest(path) != recorded:
            return None
        writers[path] = writer
    return writers


def no_change_refusal_certain(plan: EngineeringPlan, subtask_id: str) -> bool:
    """RUN5-NO-CHANGE-ORDERING-001: True when ``verify_no_change_unit`` refuses this unit's NO CHANGE whatever evidence the gates
    still to run produce - decided from the plan alone, by that function's own rule: the unit has no acceptance criterion, or one
    of its criteria has no tool this module maps to a gate (a judgment criterion: ``unit_coverage_items`` never gives it an item,
    so it stays UNCOVERED) and no later runtime-proof owner to defer it to (``runtime_proof_owner``). B1 run 5: s2's only
    criterion was method=judgment, and the refusal came after two full terminal regressions that could not change it."""
    subtask = plan.subtask_by_id(subtask_id)
    criteria = list(subtask.acceptance_criteria_ids) if subtask is not None else []
    if not criteria:
        return True
    by_id = {criterion.id: criterion for criterion in plan.acceptance_criteria}
    return any(
        _TOOL_COVERAGE_KIND.get((by_id[criterion_id].tool_name if criterion_id in by_id else None) or "") is None
        and not runtime_proof_owner(plan, subtask_id, criterion_id)
        for criterion_id in criteria
    )


def verify_no_change_unit(
    plan: EngineeringPlan, subtask_id: str, result: Dict[str, Any],
    *, established_upstream: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """(binding, None) when every acceptance criterion of the unit is covered
    by deterministic evidence in ``result`` (``deterministic_gate_evidence`` +
    ``acceptance_coverage`` of the final attempt, the milestone result shape),
    else (None, typed refusal). Every criterion of the unit counts - a
    criterion a later unit also claims is still this unit's to prove when it
    changes nothing, with ONE exception (NO-CHANGE-RUNTIME-PROOF-OWNER-001):
    a criterion that only executing the application can prove and that the
    plan gives to a later runtime-verification unit depending on this one
    (``runtime_proof_owner``). When every criterion this unit did not prove
    is of that kind, the binding is NO_CHANGE_DEFERRED: nothing is marked
    proven, the named units must still run. A failed, unavailable or
    test-less criterion, a criterion with no such owner and a unit with no
    criteria are refused as before.

    ``established_upstream`` ({path: writer} from ``upstream_established_paths``, covering every proposed path; ENFORCE-NO-CHANGE-
    ESTABLISHED-UPSTREAM-001): when the criteria alone would refuse, the proposal completes as NO_CHANGE_ESTABLISHED_UPSTREAM - the
    change this unit planned is already in the bytes a unit it depends on established and its gates accepted, and this unit's own
    gates passed on them. A unit is never asked for stronger evidence to change nothing than to change the file (B1 run 8: s1 passed
    on its gates with the same judgment criterion s2's NO CHANGE was refused for). Nothing is marked proven; the run's terminal
    requirement closers still judge the original goal on the final candidate."""
    subtask = plan.subtask_by_id(subtask_id)
    criteria = list(subtask.acceptance_criteria_ids) if subtask is not None else []
    covered, statuses = mc.criterion_coverage(criteria, result)
    refusal = mc.coverage_refusal(statuses, unit="work unit")
    if refusal is not None:
        owners = {criterion: runtime_proof_owner(plan, subtask_id, criterion)
                  for criterion, status in statuses.items() if status == mc.UNCOVERED}
        unproven = [criterion for criterion, status in statuses.items()
                    if status not in (mc.PASS_WITH_TESTS, mc.PASSED) and not owners.get(criterion)]
        if (not statuses or unproven) and established_upstream:
            # Only where the rules above would refuse: a deferral keeps its own binding (the later verifier must still prove it).
            return {"kind": NO_CHANGE_ESTABLISHED_UPSTREAM, "acceptance_coverage": covered, "criteria": dict(statuses),
                    "established_by": dict(sorted(established_upstream.items()))}, None
        if not statuses or unproven:
            return None, refusal
        return {"kind": NO_CHANGE_DEFERRED, "acceptance_coverage": covered, "criteria": dict(statuses),
                "deferred_to": {criterion: owner for criterion, owner in owners.items() if owner}}, None
    return {"kind": VERIFIED_NO_CHANGE, "acceptance_coverage": covered, "criteria": dict(statuses)}, None

"""NO SOURCE MUTATION -> NO SOURCE-CHANGE APPROVAL (owner run 20261015T075602-2b5a0ad7, unit s4).

MEASURED in that run (handover/DEMO-V2/GREENFIELD-OWNER-UX-FINDINGS.md): s4 was a verification-only unit (execution_role=verification, no planned files, DENY_ALL write scope).
It wrote nothing, yet the pre-apply source-change gate fired on ``autonomy.mode == "human-in-the-loop"`` alone and called the approval callback with an EMPTY change set; the desktop
declined it (``other_approval``), the workflow recorded ``approval.decision: rejected`` / ``human_rejected`` and the run ended FAILURE / NOT_COMMITTED.

Through the real WorkflowController enforce loop and the real workflow; only the model transport and the toolchain gates are stubbed (the P4 reproducer harness). Generic: no
package, goal or language special case.
"""
import _enforce_unit_harness as harness
import pytest

from kriya.workflow.plan_schema import EngineeringPlan

SERVICE = "shop/service.py"
OTHER = "shop/other.py"
BASE_SOURCE = "def page_size():\n    return 5\n"
PRODUCED_SOURCE = "PAGE_SIZE = 5\n\n\ndef page_size():\n    return PAGE_SIZE\n"
OTHER_SOURCE = "OTHER = 1\n"
UNITS = {"s1": (SERVICE, PRODUCED_SOURCE), "s2": (OTHER, OTHER_SOURCE)}


def _subtask(sid, path, *, depends=(), provides=()):
    return {"id": sid, "description": f"edit {path}", "execution_method": "model", "planned_files": [{"path": path, "action": "create" if path == OTHER else "modify"}],
            "depends_on": list(depends), "provides": list(provides), "relevant_global_invariant_ids": ["gi1"],
            "verification": [{"type": "tool", "tool_name": "compile", "description": "compile"}]}


def _plan(editors, verification_only):
    subtasks = [_subtask(sid, path, depends=deps, provides=[f"p_{sid}"]) for sid, path, deps in editors]
    if verification_only:
        subtasks.append({"id": "sv", "description": "verify the application", "execution_method": "model", "execution_role": "verification", "planned_files": [],
                         "depends_on": [sid for sid, _p, _d in editors], "requires": [f"p_{sid}" for sid, _p, _d in editors], "relevant_global_invariant_ids": ["gi1"],
                         "verification": [{"type": "tool", "tool_name": "compile", "description": "build"}]})
    return EngineeringPlan.model_validate({"plan_id": "p", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "x"}], "acceptance_criteria": [], "subtasks": subtasks})


def run_enforce(tmp_path, *, editors, verification_only, answer=True):
    """-> (workspace, events, result, approvals); approvals are (unit, [file paths], reason) for EVERY approval-callback call."""
    run = harness.run_enforce(tmp_path, plan=_plan(editors, verification_only), units=UNITS, answer=answer, base_files={SERVICE: BASE_SOURCE, "shop/__init__.py": ""})
    return run.workspace, run.events, run.result, run.approvals


ONE = [("s1", SERVICE, ())]
TWO = [("s1", SERVICE, ()), ("s2", OTHER, ("s1",))]


_decisions = harness.decisions


# APPROVAL-CONSOLIDATION-001 (87980c7, owner GO 2026-12-11): a contained desktop run is reviewed ONCE, as the complete change after every gate
# passed (kriya/workflow/commit_service.py::approve_terminal_mutation). The measured defect's invariant moves with it: nobody is ever asked to
# approve nothing - an empty cumulative change has no approval trigger (TRACED: ``triggers`` stays empty when ``writes`` is empty). The one
# terminal decision is recorded on the commit (MutationApproval.record()), not as a per-unit ``approval.decision`` event.


def _shown(approvals):
    return [files for _unit, files, _reason in approvals]


@pytest.mark.usefixtures("requirements_closed")   # S6 (C-02): this test is about the approval, not the requirement outcome
def test_a_verification_only_unit_with_no_files_never_asks_for_a_source_change_approval(tmp_path):
    """THE MEASURED DEFECT: before the fix the callback is called a second time, for unit 'sv', with files == []. Now: one review, of the real change."""
    workspace, events, result, approvals = run_enforce(tmp_path, editors=ONE, verification_only=True)

    assert _shown(approvals) == [[SERVICE]], approvals                                             # the real change only, once; never an empty one
    assert _decisions(events) == []                                                                # no per-unit decision, no 'rejected' for nothing
    status = {r.subtask_id: r.status.value for r in result.subtask_results}
    assert status == {"s1": "completed", "sv": "completed"}
    assert result.legacy_result["status"] == "success" and "PAGE_SIZE" in (workspace / SERVICE).read_text()


def test_the_empty_gate_is_not_declined_into_a_rejected_run(tmp_path):
    """The owner's symptom: an automatic decline of an empty approval ended the run human_rejected. Only the REAL change is put to the person; their
    no still refuses it (existing semantics) and nothing is applied."""
    workspace, _events, result, approvals = run_enforce(tmp_path, editors=ONE, verification_only=True, answer=False)

    assert _shown(approvals) == [[SERVICE]]
    assert result.legacy_result["status"] == "failed" and result.legacy_result["failure_category"] == "human_rejected"
    assert (workspace / SERVICE).read_text() == BASE_SOURCE


def test_a_plan_that_changes_nothing_asks_nobody(tmp_path):
    """The invariant at the terminal seam: an empty complete change has no approval subject; nobody is asked and nothing is declined."""
    workspace, _events, result, approvals = run_enforce(tmp_path, editors=[], verification_only=True, answer=False)

    assert approvals == []
    assert result.legacy_result.get("failure_category") != "human_rejected"
    assert (workspace / SERVICE).read_text() == BASE_SOURCE


@pytest.mark.usefixtures("requirements_closed")   # S6 (C-02): this test is about the approval, not the requirement outcome
def test_one_changed_file_asks_exactly_once_with_the_complete_subject(tmp_path):
    workspace, events, result, approvals = run_enforce(tmp_path, editors=ONE, verification_only=False)

    assert _shown(approvals) == [[SERVICE]]
    assert "PAGE_SIZE" in (workspace / SERVICE).read_text()   # approved -> applied
    assert _decisions(events) == [] and result.legacy_result["status"] == "success"


def test_two_units_are_reviewed_once_as_the_complete_change(tmp_path):
    workspace, _events, _result, approvals = run_enforce(tmp_path, editors=TWO, verification_only=True)

    assert _shown(approvals) == [[OTHER, SERVICE]]                 # one review of the cumulative change, never one per unit
    assert (workspace / OTHER).read_text() == OTHER_SOURCE and "PAGE_SIZE" in (workspace / SERVICE).read_text()


def test_a_rejected_real_change_still_records_the_rejection_and_applies_nothing(tmp_path):
    workspace, _events, result, approvals = run_enforce(tmp_path, editors=TWO, verification_only=True, answer=False)

    assert _shown(approvals) == [[OTHER, SERVICE]]
    assert result.legacy_result["status"] == "failed" and result.legacy_result["failure_category"] == "human_rejected"
    assert (workspace / SERVICE).read_text() == BASE_SOURCE and not (workspace / OTHER).exists()


def test_a_planned_delete_unit_deletes_nothing_unapproved_and_nobody_is_asked_about_a_change_that_cannot_be_applied(tmp_path):
    """TRACED: no unit-level path stages the deletion of a pre-existing user file, so the terminal candidate cannot be materialized
    (CANDIDATE_MATERIALIZATION_FAILED, the same terminal outcome as before the consolidation, MEASURED at ed76236). The file is never removed;
    before the consolidation the person was additionally asked to approve that unit, a question whose answer could not apply anything."""
    plan = EngineeringPlan.model_validate({
        "plan_id": "p", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "x"}], "acceptance_criteria": [],
        "subtasks": [{"id": "s1", "description": "remove the module", "execution_method": "model", "planned_files": [{"path": SERVICE, "action": "delete"}],
                      "relevant_global_invariant_ids": ["gi1"], "verification": [{"type": "tool", "tool_name": "compile", "description": "compile"}]}]})
    run = harness.run_enforce(tmp_path, plan=plan, units={"s1": (SERVICE, PRODUCED_SOURCE)}, base_files={SERVICE: BASE_SOURCE, "shop/__init__.py": ""})

    assert run.approvals == []
    failure = run.result.legacy_result.get("workspace_commit_failure") or {}
    assert (failure.get("reason_code"), failure.get("workspace_state")) == ("CANDIDATE_MATERIALIZATION_FAILED", "UNCHANGED"), failure
    assert (run.workspace / SERVICE).read_text() == BASE_SOURCE

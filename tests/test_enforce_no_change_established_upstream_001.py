"""ENFORCE-NO-CHANGE-ESTABLISHED-UPSTREAM-001 (B1 run 8, 2026-11-24): a planned unit's NO CHANGE for a file its own dependency already
established is not a dead end.

MEASURED, B1 run 8 (plan 20261124T141534-6f5bb8e9): the Planner put ConfigUtils.java in s1 (modify, with the new class) AND in s2 (modify,
depends_on s1); every unit carried the one judgment criterion ac1. s1 made the whole change and passed its gates. s2's Developer answered,
correctly, NO CHANGE for ConfigUtils.java; ``verified_no_change.no_change_refusal_certain`` refused it from the plan alone (a judgment criterion
has no deterministic coverage) on every attempt - nine ``VERIFIED_NO_CHANGE_REFUSED`` in the run's log - until the generation budget ran out.
The same judgment criterion had let s1 pass on its gates: a unit was asked for stronger evidence for changing nothing than for changing the file.

The correction lives at the canonical owner (``verified_no_change.verify_no_change_unit``): a NO CHANGE proposal completes as
``NO_CHANGE_ESTABLISHED_UPSTREAM`` only when EVERY proposed path was established in this run by a unit in the proposing unit's transitive
``depends_on`` closure (``EstablishedProvenance``), the path's current raw bytes are still the established ones, and the unit's own gates and
terminal regression passed. Nothing is marked proven: the criteria statuses are recorded as they are, and the run's terminal requirement
closers still judge the original goal on the final candidate. Every other NO CHANGE is decided exactly as before.

The run-shaped cases go through the REAL WorkflowController and workflow (tests/_enforce_unit_harness.run_enforce: model transport and
toolchain gates stubbed). The rule's negative controls that a scripted run cannot reach (changed bytes, a writer outside the closure, no
recorded digest) are exercised on the owner function itself.
"""
import hashlib

import pytest
from _enforce_unit_harness import run_enforce

from kriya.repository.project_view import EstablishedSource
from kriya.workflow import verified_no_change as vnc
from kriya.workflow.plan_schema import EngineeringPlan, FileAction

UTIL, NAMES = "util.py", "names.py"
UTIL_BASE = "def parse(text):\n    return text.split(',')\n"
NAMES_NEW = "def parse_names(text):\n    return [part.strip() for part in text.split(',') if part.strip()]\n"
UTIL_DELEGATING = "from names import parse_names\n\n\ndef parse(text):\n    return parse_names(text)\n"
GOAL = "Move the parsing in util.py into a new module names.py and keep util.parse delegating to it."


def _unit(sid, files, depends_on=()):
    return {"id": sid, "description": f"unit {sid}", "execution_method": "model",
            "planned_files": [{"path": path, "action": action.value} for path, action in files], "depends_on": list(depends_on),
            "provides": [f"p_{sid}"], "relevant_global_invariant_ids": ["gi1"], "acceptance_criteria_ids": ["ac1"],
            "verification": [{"type": "tool", "tool_name": "compile", "description": "compiles"}]}


def _plan(plan_id, *subtasks):
    """A plan the real validator admits; one judgment criterion on every unit (Run 8's ac1)."""
    return EngineeringPlan.model_validate({
        "plan_id": plan_id, "kind": "task", "global_invariants": [{"id": "gi1", "statement": "keep util.parse's behaviour"}],
        "acceptance_criteria": [{"id": "ac1", "description": "util.parse delegates to names.parse_names", "method": "judgment"}],
        "subtasks": list(subtasks)})


def _run8_plan(s1_files):
    """Run 8's shape: s1 owns the change, s2 (depends on s1) plans the same file again."""
    return _plan("run8-shape", _unit("s1", s1_files), _unit("s2", [(UTIL, FileAction.MODIFY)], ["s1"]))


def _units(result):
    return {unit["subtask_id"]: unit for unit in result.legacy_result.get("subtask_results") or []}


def _report(run):
    legacy = run.result.legacy_result
    return {"status": legacy.get("status"), "failure_category": legacy.get("failure_category"),
            "units": {k: (v.get("status"), v.get("reason_codes")) for k, v in _units(run.result).items()},
            "developer_calls": run.developer_calls}


@pytest.mark.usefixtures("requirements_closed", "complete_change_approved")
def test_run8_shape_a_no_change_for_a_file_the_dependency_established_completes_and_the_run_succeeds(tmp_path):
    plan = _run8_plan([(UTIL, FileAction.MODIFY), (NAMES, FileAction.CREATE)])
    run = run_enforce(tmp_path, plan=plan, goal=GOAL, mode="guardrails", base_files={UTIL: UTIL_BASE},
                      units={"s1": {UTIL: UTIL_DELEGATING, NAMES: NAMES_NEW}, "s2": (UTIL, None)})
    report = _report(run)
    assert report["status"] == "success", report
    assert run.developer_calls.count("s2") == 1, report                       # decided on its first answer, no regeneration loop
    status, codes = report["units"]["s2"]
    assert status == "completed" and vnc.NO_CHANGE_ESTABLISHED_UPSTREAM in codes, report
    assert vnc.VERIFIED_NO_CHANGE not in codes, report                          # nothing is called proven
    established = [e for e in run.events if e.kind == "unit.no_change_established_upstream"]
    assert len(established) == 1 and established[0].details["established_by"] == {UTIL: "s1"}, report
    assert not [e for e in run.events if e.kind == "unit.verified_no_change_refused"], report
    # the terminal commit applied exactly the upstream unit's bytes
    assert (run.workspace / UTIL).read_text() == UTIL_DELEGATING and (run.workspace / NAMES).read_text() == NAMES_NEW


@pytest.mark.usefixtures("requirements_closed", "complete_change_approved")
def test_negative_control_a_no_change_for_a_file_no_dependency_established_is_still_refused(tmp_path):
    """s1 creates names.py only; util.py was never changed by anyone, so s2's NO CHANGE is the model skipping its work - refused as before."""
    plan = _run8_plan([(NAMES, FileAction.CREATE)])
    run = run_enforce(tmp_path, plan=plan, goal=GOAL, mode="guardrails", base_files={UTIL: UTIL_BASE},
                      units={"s1": (NAMES, NAMES_NEW), "s2": (UTIL, None)})
    report = _report(run)
    assert report["status"] != "success", report
    refused = [e for e in run.events if e.kind == "unit.verified_no_change_refused"]
    assert refused and all(e.details["paths"] == [UTIL] for e in refused), report
    assert not [e for e in run.events if e.kind == "unit.no_change_established_upstream"], report
    assert (run.workspace / UTIL).read_text() == UTIL_BASE                     # nothing applied


# --- the owner rule, on the cases a scripted run cannot reach --------------------------------------------------------------------

def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _owner_plan():
    return _plan("owner", _unit("s0", [("other.py", FileAction.CREATE)]), _unit("s1", [(UTIL, FileAction.MODIFY)]),
                 _unit("s2", [(UTIL, FileAction.MODIFY)], ["s1"]), _unit("s3", [(UTIL, FileAction.MODIFY)], ["s2"]))


def _decide(unit, established, current=UTIL_DELEGATING, paths=(UTIL,)):
    return vnc.upstream_established_paths(_owner_plan(), unit, paths, established, lambda _path: _digest(current))


def test_owner_rule_accepts_a_direct_and_a_transitive_dependency_writer_with_unchanged_bytes():
    source = {UTIL: EstablishedSource("s1", UTIL_DELEGATING, _digest(UTIL_DELEGATING))}
    assert _decide("s2", source) == {UTIL: "s1"}
    assert _decide("s3", source) == {UTIL: "s1"}                                # s3 -> s2 -> s1


@pytest.mark.parametrize("case, unit, source, current", [
    ("bytes changed since the writer established them", "s2", EstablishedSource("s1", UTIL_DELEGATING, _digest(UTIL_DELEGATING)), UTIL_BASE),
    ("writer is not in the unit's dependency closure", "s2", EstablishedSource("s0", UTIL_DELEGATING, _digest(UTIL_DELEGATING)), UTIL_DELEGATING),
    ("writer is the unit itself", "s2", EstablishedSource("s2", UTIL_DELEGATING, _digest(UTIL_DELEGATING)), UTIL_DELEGATING),
    ("no writer recorded", "s2", EstablishedSource(None, UTIL_DELEGATING, _digest(UTIL_DELEGATING)), UTIL_DELEGATING),
    ("no established digest recorded", "s2", EstablishedSource("s1", UTIL_DELEGATING), UTIL_DELEGATING),
    ("a later unit cannot establish for an earlier one", "s1", EstablishedSource("s2", UTIL_DELEGATING, _digest(UTIL_DELEGATING)), UTIL_DELEGATING),
])
def test_owner_rule_refuses(case, unit, source, current):
    assert _decide(unit, {UTIL: source}, current=current) is None, case


def test_owner_rule_needs_every_proposed_path():
    source = {UTIL: EstablishedSource("s1", UTIL_DELEGATING, _digest(UTIL_DELEGATING))}
    assert _decide("s2", source, paths=(UTIL, "never_established.py")) is None
    assert _decide("s2", source, paths=()) is None


def test_verify_no_change_unit_keeps_the_stronger_verdict_and_records_the_upstream_one_without_marking_anything_proven():
    plan = _owner_plan()
    binding, refusal = vnc.verify_no_change_unit(plan, "s2", {"deterministic_gate_evidence": [], "acceptance_coverage": []},
                                                 established_upstream={UTIL: "s1"})
    assert refusal is None and binding["kind"] == vnc.NO_CHANGE_ESTABLISHED_UPSTREAM
    assert binding["established_by"] == {UTIL: "s1"} and binding["criteria"] == {"ac1": "UNCOVERED"}
    # without the upstream facts the same evidence is refused exactly as before
    binding, refusal = vnc.verify_no_change_unit(plan, "s2", {"deterministic_gate_evidence": [], "acceptance_coverage": []})
    assert binding is None and refusal["code"] == "ACCEPTANCE_COVERAGE_INCOMPLETE"


def test_the_enforce_loop_records_every_no_change_completion_kind_the_owner_defines():
    from kriya.workflow import enforce_loop

    assert enforce_loop._NO_CHANGE_COMPLETION_KINDS == vnc.NO_CHANGE_COMPLETION_KINDS


# EXECUTION-UNIT-SELECTION-001 (P3): every case here is about what happens BETWEEN planned units, scripted per unit; the units stay apart.
pytestmark = pytest.mark.usefixtures("keep_planned_units")

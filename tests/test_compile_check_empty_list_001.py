"""COMPILE-CHECK-EMPTY-LIST-SUCCESS-001: a compile check that compiled nothing is never compile evidence.

MEASURED (2026-11-27 benchmark evaluator review): PolymorphicValidator.run_compile_check([]) answered {"success": True, "output": "No files
to compile check."} without running a compiler; an ad-hoc recheck read it as a passing compile. TRACED: the compile gate can reach it on a
run that wrote nothing (compile_known_files = files written + established files), and verified_no_change.unit_coverage_items turned any
compile "success" into PASSED coverage for a compile criterion.
"""

import types

from kriya.tools.validate import NO_FILES_TO_COMPILE, PolymorphicValidator, gate_output_unconfirmed
from kriya.workflow.verified_no_change import unit_coverage_items
from kriya.workflow.workflow import _gate_outcome_proven, deterministic_gate_evidence

REAL_COMPILE = "[INFO] --- compiler:3.15.0:compile (default-compile) @ app ---\n[INFO] BUILD SUCCESS"


def _plan(tool_name="compile"):
    criterion = types.SimpleNamespace(id="ac1", tool_name=tool_name)
    subtask = types.SimpleNamespace(acceptance_criteria_ids=["ac1"])
    return types.SimpleNamespace(acceptance_criteria=[criterion], subtask_by_id=lambda sid: subtask if sid == "s1" else None)


def test_the_empty_list_reproducer_still_passes_the_gate_but_is_never_proven_compile_evidence(tmp_path):
    result = PolymorphicValidator(str(tmp_path)).run_compile_check([])
    assert result == {"success": True, "output": NO_FILES_TO_COMPILE}          # a run that wrote nothing is not failed
    assert gate_output_unconfirmed(result["output"])
    outcome = {"attempt": 1, "type": "compile", **result}
    assert _gate_outcome_proven(outcome) is None                                 # unconfirmed, never True
    [evidence] = deterministic_gate_evidence([outcome], 1)
    assert evidence["passed"] is not True and evidence["status"] == "UNAVAILABLE"   # unconfirmed (None), never positive evidence


def test_a_real_compile_pass_is_still_proven_evidence():
    outcome = {"attempt": 1, "type": "compile", "success": True, "output": REAL_COMPILE}
    assert not gate_output_unconfirmed(REAL_COMPILE) and _gate_outcome_proven(outcome) is True
    [evidence] = deterministic_gate_evidence([outcome], 1)
    assert evidence["passed"] is True and evidence["status"] == "PASSED"


def test_a_no_change_units_compile_criterion_is_covered_only_by_a_compile_that_ran():
    vacuous = [{"attempt": 1, "type": "compile", "success": True, "output": NO_FILES_TO_COMPILE}]
    real = [{"attempt": 1, "type": "compile", "success": True, "output": REAL_COMPILE}]
    failed = [{"attempt": 1, "type": "compile", "success": False, "output": "x.java:[3,1] error"}]
    assert unit_coverage_items(_plan(), "s1", vacuous, 1) == []                  # UNCOVERED, not PASSED
    assert [i["status"] for i in unit_coverage_items(_plan(), "s1", real, 1)] == ["PASSED"]
    assert [i["status"] for i in unit_coverage_items(_plan(), "s1", failed, 1)] == ["FAILED"]

"""VERIFIER-SEMANTIC-AUTHORITY-001 (WS3-C slice 2, owner rulings 2026-11-14): the loop seams that obey ``kriya/workflow/verifier_semantic.py``.

The REAL controller and the REAL unit (tests/_enforce_unit_harness.py: only the model transport and the toolchain gates are scripted). One unit ``s1``
writes production ``shop.py`` and a test ``tests/test_shop.py``; the tests gate answers from the bytes of the tree it is given and returns the structured
report dict in the shape ``kriya/tools/test_execution.py`` produces. Generic synthetic names only.
"""
from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
from _enforce_unit_harness import Unoffered, run_enforce

from kriya.policy.approval import TypedApprovalCallback, VerifierSemanticDecision, VerifierSemanticSubject
from kriya.workflow import verifier_semantic as vs
from kriya.workflow.plan_schema import EngineeringPlan
from kriya.workflow.workflow import WorkflowEngine

LIB, TEST = "shop.py", "tests/test_shop.py"
GOAL = "page_size() is the number of items on one page: 20."
LIB_20, LIB_10 = "def page_size():\n    return 20\n", "def page_size():\n    return 10\n"
# VERIFIER-REGENERATION-BLIND-001: an expectation_invalid decision says what is invalid and why (the scripted person's default line)
RATIONALE = "the expected page size is not the one the contract states"


def _decide(word: str, fingerprint: str) -> VerifierSemanticDecision:
    return VerifierSemanticDecision.decided_as(word, fingerprint, RATIONALE if word == "expectation_invalid" else None)


def _test(expected: int, marker: str = "V0") -> str:
    return f"from shop import page_size\n\n\ndef test_size():  # {marker}\n    assert page_size() == {expected}\n"


def _plan(extra_units: Optional[List[Dict[str, Any]]] = None) -> EngineeringPlan:
    return EngineeringPlan.model_validate({
        "plan_id": "p", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "x"}], "acceptance_criteria": [],
        "subtasks": [{"id": "s1", "description": f"write {LIB} and {TEST}", "execution_method": "model",
                      "planned_files": [{"path": LIB, "action": "create"}, {"path": TEST, "action": "create"}],
                      "relevant_global_invariant_ids": ["gi1"], "verification": [{"type": "tool", "tool_name": "test", "description": "test"}]},
                     *(extra_units or [])]})


def _report(status: str, identity: str = "tests.test_shop.test_size") -> Dict[str, Any]:
    return {"completeness": "COMPLETE", "runner": "pytest",
            "test_cases": [{"identity": identity, "classname": identity.rsplit(".", 1)[0], "name": identity.rsplit(".", 1)[1], "status": status}]}


def _gate_result(tree: Path) -> Dict[str, Any]:
    """What the scripted tests gate answers for a tree: the test passes exactly when its expectation equals what the production file returns."""
    if not (tree / TEST).exists():
        return {"success": True, "output": "no tests ran"}
    if not (tree / LIB).exists():
        return {"success": False, "output": f"ImportError while importing test module '{TEST}'.\nE   ModuleNotFoundError: No module named 'shop'\n"}
    expected = (tree / TEST).read_text().split("== ")[1].strip()
    actual = (tree / LIB).read_text().split("return ")[1].strip()
    if expected == actual:
        return {"success": True, "output": f"{TEST} .\n1 passed in 0.01s", "test_execution": _report("passed")}
    return {"success": False, "test_execution": _report("failed"),
            "output": f"{TEST} F\n    def test_size():\n>       assert page_size() == {expected}\nE       assert {actual} == {expected}\n\n{TEST}:5: AssertionError\n1 failed in 0.01s"}


# ------------------------------------------------------------------ A. why V1 is regenerated INSIDE the unit (the pre-fix reproducer)

def test_reinvoking_an_unfinished_unit_over_only_its_verifier_path_loses_the_production_candidate(tmp_path):
    """The disproved shape (owner ruling 2026-11-14, RULING 1): a unit whose own verifier failed has applied NOTHING, so a second invocation of the unit
    with the owner-recovery scope (generation targets and write scope = the verifier path alone) runs its gates on a tree without the production file
    the verifier tested. Owner recovery can use that scope only because its owner already completed and its other files are in the base tree."""
    seen: List[Dict[str, Any]] = []
    invocation = {"n": 0}
    real_unit = WorkflowEngine.run_generation_workflow

    async def unit_then_one_path_reinvocation(self, *args, **kwargs):
        invocation["n"] = 1
        first = await real_unit(self, *args, **kwargs)
        assert first.get("quality_gates_passed") is not True
        assert not (Path(kwargs["workspace_path"]) / LIB).exists(), "an unfinished unit applied nothing to the base tree"
        invocation["n"] = 2
        await real_unit(self, *args, **{**kwargs, "predetermined_architect_files": [TEST], "allowed_write_relpaths": [TEST]})
        return first

    def tests_gate(validator: Any) -> Dict[str, Any]:
        tree = Path(validator.workspace_path)
        seen.append({"invocation": invocation["n"], "production_present": (tree / LIB).exists(), "verifier_present": (tree / TEST).exists()})
        return _gate_result(tree)

    with patch.object(WorkflowEngine, "run_generation_workflow", new=unit_then_one_path_reinvocation):
        run_enforce(tmp_path, plan=_plan(), goal=GOAL, units={"s1": {LIB: LIB_20, TEST: _test(10)}}, on_tests=tests_gate, mode="guardrails")
    first = [gate for gate in seen if gate["invocation"] == 1 and gate["verifier_present"]]
    second = [gate for gate in seen if gate["invocation"] == 2 and gate["verifier_present"]]
    assert first and all(gate["production_present"] for gate in first), "the unit's own gates ran its verifier beside its production candidate"
    assert second and not any(gate["production_present"] for gate in second), "the one-path re-invocation ran the verifier with no production code"


# ------------------------------------------------------------------ the scripted scene

class Scene:
    """One scripted enforce run of ``s1``. ``lib`` / ``test``: the Developer's successive answers for each file (the last one repeats; a
    ``(path, text)`` pair answers for another file). ``semantic``: the person's successive answers to the semantic review (``None`` = no decision;
    the last one repeats). ``gate``: ``(tree, call_number) -> result`` (default: ``_gate_result``)."""

    def __init__(self, *, lib: List[Any], test: List[Any], semantic: Optional[List[Optional[str]]] = None, gate: Any = None, typed: bool = True,
                 plan: Optional[EngineeringPlan] = None, base_files: Optional[Dict[str, str]] = None, units: Optional[Dict[str, Any]] = None,
                 configure: Any = None, protocol_faithful: bool = True) -> None:
        self.lib, self.test, self.semantic, self.gate, self.typed = list(lib), list(test), list(semantic or []), gate, typed
        self.plan, self.base_files, self.units, self.configure = plan, base_files, units, configure
        self.protocol_faithful = protocol_faithful   # a scripted answer must be in an outcome the request offers, unless wrapped in Unoffered
        self.names = (LIB, TEST)
        self.subjects: List[VerifierSemanticSubject] = []
        self.gate_trees: List[Dict[str, Optional[str]]] = []
        self.unit_results: List[Dict[str, Any]] = []
        self.scopes: List[Dict[str, Any]] = []

    def _next(self, answers: List[Any]) -> Any:
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def _semantic(self, subject: VerifierSemanticSubject) -> Any:
        self.subjects.append(subject)
        word = self.semantic.pop(0) if len(self.semantic) > 1 else (self.semantic[0] if self.semantic else None)
        if isinstance(word, VerifierSemanticDecision) or callable(word):      # a scripted decision of its own (e.g. one with no rationale)
            return word(subject) if callable(word) else word
        return _decide(word, subject.fingerprint) if word else VerifierSemanticDecision.none("declined")

    def _tests(self, validator: Any) -> Dict[str, Any]:
        tree = Path(validator.workspace_path)
        self.gate_trees.append({name: ((tree / name).read_text() if (tree / name).exists() else None) for name in self.names})
        return self.gate(tree, len(self.gate_trees)) if self.gate is not None else _gate_result(tree)

    def run(self, tmp_path: Path, mode: str = "human-in-the-loop") -> Any:
        real_unit = WorkflowEngine.run_generation_workflow
        real_scope = vs.UnitSemantics.attempt_scope
        scene = self

        async def unit(engine, *args, **kwargs):
            result = await real_unit(engine, *args, **kwargs)
            scene.unit_results.append(result)
            return result

        def scope(unit_semantics, ctx, allowlist_mode):
            real = real_scope(unit_semantics, ctx, allowlist_mode)
            record: Dict[str, Any] = {"ctx": ctx, "before": (list(ctx.allowed_write_relpaths), ctx.write_scope_mode)}
            scene.scopes.append(record)
            enter, leave = real.__enter__, real.__exit__

            class Recorded:
                def __enter__(self):
                    enter()
                    record["during"] = (list(ctx.allowed_write_relpaths), ctx.write_scope_mode)
                    return self

                def __exit__(self, *exc):
                    leave(*exc)
                    record["after"] = (list(ctx.allowed_write_relpaths), ctx.write_scope_mode)

            return Recorded()

        def change(files, reason):
            return True

        callback = TypedApprovalCallback(change, lambda subject: None, None, self._semantic) if self.typed else change
        units = self.units or {"s1": {LIB: lambda: self._next(self.lib), TEST: lambda: self._next(self.test)}}
        with patch.object(WorkflowEngine, "run_generation_workflow", new=unit), patch.object(vs.UnitSemantics, "attempt_scope", new=scope):
            self.result = run_enforce(tmp_path, plan=self.plan or _plan(), goal=GOAL, units=units, on_tests=self._tests, mode=mode,
                                      callback=callback, base_files=self.base_files, configure=self.configure,
                                      protocol_faithful=self.protocol_faithful)
        assert self.result.unfaithful_answers == [], self.result.unfaithful_answers
        return self.result

    # -- what happened
    def rulings(self) -> List[Dict[str, Any]]:
        return [event.details for event in self.result.events if event.kind == "verifier_semantic.ruling"]

    def requested(self) -> List[str]:
        """The file of every Developer request, in order."""
        return [path for _unit, path, _first in self.result.developer_requests]

    def applied(self) -> Dict[str, Optional[str]]:
        workspace = Path(self.result.workspace)
        return {name: ((workspace / name).read_text() if (workspace / name).exists() else None) for name in self.names}

    def stop(self) -> Dict[str, Any]:
        return self.unit_results[-1]


# ------------------------------------------------------------------ C. the ordinary retry is intercepted

def test_unattended_an_uncorrected_failing_generated_test_is_retried_and_never_applied(tmp_path):
    """VERIFIER-AS-DEVELOPMENT-ARTIFACT-001 (was: a typed stop before any retry). The failure reaches the ordinary Developer retry; a Developer that
    never corrects the wrong test exhausts the retry budget honestly and nothing is applied - a failing test never becomes a success."""
    scene = Scene(lib=[LIB_20], test=[_test(10)])
    scene.run(tmp_path, mode="guardrails")
    assert scene.subjects == [] and scene.rulings() == []
    assert len(scene.requested()) > 2, "the ordinary retry loop ran"
    result = scene.stop()
    assert result.get("failure_category") != "verifier_semantic_authority_required" and result.get("quality_gates_passed") is not True
    assert scene.applied() == {LIB: None, TEST: None}


def test_a_failure_with_no_run_authored_executed_verifier_keeps_the_historical_retry(tmp_path):
    """Zero subjects: the same failing gate with no structured report (nothing proves what executed) is retried exactly as before WS3-C, and the
    policy owner rules on nothing."""
    def gate(tree: Path, _call: int) -> Dict[str, Any]:
        result = dict(_gate_result(tree))
        result.pop("test_execution", None)
        return result

    scene = Scene(lib=[LIB_20], test=[_test(10)], gate=gate)
    scene.run(tmp_path, mode="guardrails")
    assert scene.rulings() == [] and scene.subjects == []
    assert len(scene.requested()) > 2, "the ordinary retry loop ran"
    assert scene.stop().get("failure_category") != "verifier_semantic_authority_required"


# ------------------------------------------------------------------ D. expectation_invalid: exactly one in-unit regeneration of exactly V

def test_a_corrected_generated_test_runs_beside_the_kept_production_candidate(tmp_path):
    """(was: expectation_invalid -> one regeneration of exactly V.) Nobody is asked; the ordinary targeted retry rewrites only the test, the
    production candidate the unit already had is kept and runs beside the correction, and every attempt's write scope is restored."""
    scene = Scene(lib=[LIB_20], test=[_test(10), _test(20, "V1")])
    scene.run(tmp_path)
    assert scene.requested().count(LIB) == 1 and scene.requested().count(TEST) == 2, scene.requested()
    v1_gates = [tree for tree in scene.gate_trees if tree[TEST] == _test(20, "V1")]
    assert v1_gates and all(tree[LIB] == LIB_20 for tree in v1_gates), "V1 ran beside the production candidate the unit already had"
    assert scene.subjects == [] and scene.rulings() == []
    assert scene.applied() == {LIB: LIB_20, TEST: _test(20, "V1")}
    assert all(record["after"] == record["before"] and record["during"] == record["before"] for record in scene.scopes), scene.scopes


def test_a_passing_generated_test_needs_no_semantic_decision_and_is_applied(tmp_path):
    """(was: a semantic card before terminal regression.) Human-in-the-loop: the only prompt is the change review; no semantic subject exists."""
    scene = Scene(lib=[LIB_20], test=[_test(20)], semantic=["expectation_valid"])
    scene.run(tmp_path)
    assert scene.subjects == [] and scene.rulings() == []
    assert len(scene.gate_trees) >= 2, "the candidate gate and the terminal regression both ran the test"
    assert scene.applied() == {LIB: LIB_20, TEST: _test(20)}


def test_unattended_a_passing_generated_test_is_applied(tmp_path):
    """(was: unattended, a passing generated verifier stopped the run.)"""
    scene = Scene(lib=[LIB_20], test=[_test(20)])
    scene.run(tmp_path, mode="guardrails")
    assert scene.subjects == [] and scene.rulings() == [] and scene.applied() == {LIB: LIB_20, TEST: _test(20)}


@pytest.mark.parametrize("answer_for", [LIB, "tests/test_other.py", "tests/test_shop_renamed.py"])
def test_a_correction_answer_for_a_path_the_retry_did_not_offer_changes_nothing(tmp_path, answer_for):
    """Source integrity (was: the regeneration answer could not write another path). The correction of the failing test is offered only the
    test; an answer for production, a sibling or a renamed file is refused by the response protocol and the write gate, never applied: no gate
    ever sees a changed production file or a different test, and the run does not succeed."""
    scene = Scene(lib=[LIB_20], test=[_test(10), Unoffered((answer_for, LIB_10 if answer_for == LIB else _test(20, "ELSEWHERE")))])
    scene.run(tmp_path)
    result = scene.stop()
    assert result.get("quality_gates_passed") is not True and scene.applied() == {LIB: None, TEST: None}
    assert all(tree[LIB] == LIB_20 and tree[TEST] == _test(10) for tree in scene.gate_trees), "no gate ever saw a changed production file or test"
    assert scene.subjects == [] and scene.rulings() == []


def test_corrections_are_bounded_by_the_ordinary_retry_budget_not_by_a_one_shot_regeneration(tmp_path):
    """(was: no second regeneration -> stop.) A second wrong correction is one more ordinary retry; the third version is right and lands."""
    scene = Scene(lib=[LIB_20], test=[_test(10), _test(11, "V1"), _test(20, "V2")])
    scene.run(tmp_path)
    assert scene.requested().count(TEST) == 3 and scene.subjects == [] and scene.rulings() == []
    assert scene.applied() == {LIB: LIB_20, TEST: _test(20, "V2")}


def test_a_correction_whose_model_call_throws_leaves_the_write_scope_as_it_was(tmp_path):
    scene = Scene(lib=[LIB_20], test=[_test(10), RuntimeError("the model transport failed")])
    scene.run(tmp_path)
    assert scene.stop().get("quality_gates_passed") is not True and scene.applied() == {LIB: None, TEST: None}
    assert all(record["after"] == record["before"] and sorted(record["before"][0]) == [LIB, TEST] for record in scene.scopes), scene.scopes
    assert scene.subjects == [] and scene.rulings() == []


def test_the_attempt_scope_is_restored_on_an_exception_and_the_next_attempt_sees_the_original_scope():
    unit = vs.UnitSemantics(ledger=vs.VerifierSemanticLedger(), run_id="r", plan_hash="p", unit_id="s1", goal=GOAL, regenerable=True)
    ctx = SimpleNamespace(allowed_write_relpaths=[LIB, TEST], write_scope_mode="ALLOWLIST")
    original = ctx.allowed_write_relpaths
    unit.pending = (TEST, "0" * 64)
    with pytest.raises(TimeoutError):
        with unit.attempt_scope(ctx, "ALLOWLIST"):
            assert ctx.allowed_write_relpaths == [TEST] and unit.regenerating == (TEST, "0" * 64) and unit.pending is None
            raise TimeoutError("deadline")
    assert ctx.allowed_write_relpaths is original and ctx.write_scope_mode == "ALLOWLIST"
    with unit.attempt_scope(ctx, "ALLOWLIST"):
        assert ctx.allowed_write_relpaths == [LIB, TEST], "an unrelated next attempt is not narrowed"
    unrestricted = SimpleNamespace(allowed_write_relpaths=[], write_scope_mode="UNRESTRICTED")
    unit.pending = (TEST, "0" * 64)
    with unit.attempt_scope(unrestricted, "ALLOWLIST"):
        assert (unrestricted.allowed_write_relpaths, unrestricted.write_scope_mode) == ([TEST], "ALLOWLIST")
    assert (unrestricted.allowed_write_relpaths, unrestricted.write_scope_mode) == ([], "UNRESTRICTED")
    unit.denied.add(TEST)                                    # an accepted or spent verifier: write-denied for every later attempt, per attempt
    with unit.attempt_scope(ctx, "ALLOWLIST"):
        assert ctx.allowed_write_relpaths == [LIB]
    assert ctx.allowed_write_relpaths is original


@pytest.mark.parametrize("budgets, implicated, admitted", [
    ({}, [TEST], True),
    ({"targeted_retry_count": 3}, [TEST], False),            # the targeted allowance is spent: never reset to make room
    ({}, [LIB, TEST], False),                                # the next attempt would not be for exactly the verifier
    ({}, None, False),
])
def test_a_regeneration_the_retry_policy_does_not_admit_as_a_targeted_attempt_is_needs_review_and_resets_no_budget(budgets, implicated, admitted):
    from kriya.workflow import retry_strategy
    from kriya.workflow.state import GenerationState

    state = GenerationState()
    state.attempt_number = 1
    state.last_implicated_files = implicated
    for name, value in budgets.items():
        setattr(state.budgets, name, value)
    before = dataclasses.asdict(state.budgets)
    unit = vs.UnitSemantics(ledger=vs.VerifierSemanticLedger(), run_id="r", plan_hash="p", unit_id="s1", goal=GOAL, regenerable=True)
    unit.pending = (TEST, "0" * 64)
    ctx = SimpleNamespace(verifier_semantic=unit, max_retries=4, targeted_max_retries=3)
    with patch.object(retry_strategy, "fallback_routing_for_context", return_value=SimpleNamespace(available=False)):
        retry_strategy._close_unadmitted_verifier_regeneration(state, ctx)
    assert dataclasses.asdict(state.budgets) == before, "no counter was reset or replenished"
    if admitted:
        assert state.environment_failure is None and unit.pending == (TEST, "0" * 64)
    else:
        assert state.environment_failure.startswith(f"VERIFIER_SEMANTIC_AUTHORITY_REQUIRED: {vs.REASON_REGENERATION_NOT_ADMITTED}:")
        assert unit.pending is None and unit.denied == {TEST}


# ------------------------------------------------------------------ E. the second pass seam (after terminal regression, before apply)

MORE = "tests/test_more.py"


def test_a_generated_test_only_the_terminal_regression_executed_is_applied_without_a_semantic_review(tmp_path):
    """(was: a semantic card at the pass-before-apply seam, and a stop on cannot_decide.) No subject at either seam."""
    more = "from shop import page_size\n\n\ndef test_more():\n    assert page_size() > 0\n"
    plan = EngineeringPlan.model_validate({
        "plan_id": "p", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "x"}], "acceptance_criteria": [],
        "subtasks": [{"id": "s1", "description": "write the shop and its tests", "execution_method": "model",
                      "planned_files": [{"path": path, "action": "create"} for path in (LIB, TEST, MORE)],
                      "relevant_global_invariant_ids": ["gi1"], "verification": [{"type": "tool", "tool_name": "test", "description": "test"}]}]})

    def gate(_tree: Path, call: int) -> Dict[str, Any]:
        cases = [("tests.test_shop.test_size", "passed")] + ([("tests.test_more.test_more", "passed")] if call > 1 else [])
        return {"success": True, "output": f"{len(cases)} passed in 0.01s", "test_execution": {
            "completeness": "COMPLETE", "runner": "pytest",
            "test_cases": [{"identity": i, "classname": i.rsplit(".", 1)[0], "name": i.rsplit(".", 1)[1], "status": s} for i, s in cases]}}

    scene = Scene(lib=[LIB_20], test=[_test(20)], semantic=["expectation_valid", "cannot_decide"], gate=gate, plan=plan,
                  units={"s1": {LIB: LIB_20, TEST: _test(20), MORE: more}})
    scene.run(tmp_path)
    assert scene.subjects == [] and scene.rulings() == []
    assert (Path(scene.result.workspace) / MORE).read_text() == more


# ------------------------------------------------------------------ unknown provenance, and what is NOT a subject

@pytest.mark.parametrize("mode", ["human-in-the-loop", "guardrails"])
def test_an_executed_report_whose_generated_source_cannot_be_mapped_takes_the_ordinary_path(tmp_path, mode):
    """(was: unknown provenance -> needs review.) A generated test is not authority, so whether an executed case is its own decides nothing:
    nobody is asked and the gates' result stands as for any file."""
    broken = _test(20).replace("def test_size():", "def test_size(:")
    scene = Scene(lib=[LIB_20], test=[broken], semantic=["expectation_valid"],
                  gate=lambda _tree, _call: {"success": True, "output": "1 passed in 0.01s", "test_execution": _report("passed")})
    scene.run(tmp_path, mode=mode)
    assert scene.subjects == [] and scene.rulings() == []
    assert scene.stop().get("failure_category") != "verifier_semantic_authority_required"


def _brownfield_plan() -> EngineeringPlan:
    return EngineeringPlan.model_validate({
        "plan_id": "p", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "x"}], "acceptance_criteria": [],
        "subtasks": [{"id": "s1", "description": f"change {LIB}", "execution_method": "model", "planned_files": [{"path": LIB, "action": "modify"}],
                      "relevant_global_invariant_ids": ["gi1"], "verification": [{"type": "tool", "tool_name": "test", "description": "test"}]}]})


@pytest.mark.parametrize("result", [
    # the owner's control: a production change breaks the compilation of an unchanged pre-existing test - nothing executed, no subject exists
    {"success": False, "output": "[ERROR] COMPILATION ERROR :\n[ERROR] tests/test_old.py:[3,1] cannot find symbol page_size\n",
     "test_phase": {"phase_class": "TEST_SOURCE_COMPILE_FAILURE"}},
    # an unchanged pre-existing test executed and failed: mapping proves it is not run-authored
    {"success": False, "output": "tests/test_old.py F\n>       assert page_size() == 10\nE       assert 20 == 10\n\ntests/test_old.py:5: AssertionError\n1 failed in 0.01s",
     "test_execution": _report("failed", "tests.test_old.test_old")},
])
def test_a_production_change_that_fails_an_unchanged_pre_existing_test_is_outside_semantic_interception(tmp_path, result):
    old = "from shop import page_size\n\n\ndef test_old():\n    assert page_size() == 10\n"
    scene = Scene(lib=[LIB_20, LIB_20 + "# again\n", LIB_20 + "# and again\n"], test=[_test(20)], semantic=["expectation_valid"],
                  gate=lambda _tree, _call: dict(result), plan=_brownfield_plan(), base_files={LIB: LIB_10, "tests/test_old.py": old},
                  units={"s1": (LIB, lambda: scene._next(scene.lib))})
    scene.run(tmp_path, mode="guardrails")
    assert scene.rulings() == [] and scene.subjects == [], "WS3-C manufactured no subject and asked for no semantic review"
    assert len(scene.requested()) > 1, "the pre-WS3 repair path (the ordinary Developer retry) remained available"
    assert scene.stop().get("failure_category") != "verifier_semantic_authority_required"


# ------------------------------------------------------------------ expectation_valid: the verifier is fixed, production only by strict owner authority

def test_a_valid_generated_test_that_keeps_failing_against_wrong_production_never_lets_the_run_succeed(tmp_path):
    """(was: expectation_valid + a verifier-only locator -> a stop.) The test is right (20) and production is wrong (10); the Developer keeps the
    test and never fixes production here. Nothing is asked, and the run never turns green: a failing test is never applied or passed over."""
    scene = Scene(lib=[LIB_10], test=[_test(20)], semantic=["expectation_valid"])
    scene.run(tmp_path)
    assert scene.subjects == [] and scene.rulings() == [] and len(scene.requested()) > 2
    assert scene.stop().get("quality_gates_passed") is not True and scene.applied() == {LIB: None, TEST: None}


JLIB, JTEST = "src/main/java/com/example/Shop.java", "src/test/java/com/example/ShopTest.java"
POM = ('<project xmlns="http://maven.apache.org/POM/4.0.0">\n  <modelVersion>4.0.0</modelVersion>\n  <groupId>com.example</groupId>\n'
       "  <artifactId>shop</artifactId>\n  <version>1.0</version>\n</project>\n")


def _jlib(size: int) -> str:
    return f"package com.example;\n\npublic class Shop {{\n    public int pageSize() {{ return {size}; }}\n}}\n"


def _jtest(expected: int, marker: str = "V0") -> str:
    return ("package com.example;\n\nclass ShopTest {\n    @org.junit.jupiter.api.Test\n    void size() {  // " + marker + "\n"
            f"        org.junit.jupiter.api.Assertions.assertEquals({expected}, new Shop().pageSize());\n    }}\n}}\n")


def _java_gate(tree: Path, _call: int) -> Dict[str, Any]:
    """A JVM-shaped gate: on a mismatch the runtime's own stack trace carries a frame inside the production file (the locator the gate parses)."""
    if not (tree / JTEST).exists():
        return {"success": True, "output": "no tests ran"}
    expected = (tree / JTEST).read_text().split("assertEquals(")[1].split(",")[0]
    actual = (tree / JLIB).read_text().split("return ")[1].split(";")[0]
    report = lambda status: _report(status, "com.example.ShopTest.size")  # noqa: E731 - a two-use local shorthand
    if expected == actual:
        return {"success": True, "output": "Tests run: 1, Failures: 0, Errors: 0, Skipped: 0", "test_execution": report("passed")}
    return {"success": False, "test_execution": report("failed"), "output": (
        "[ERROR] Tests run: 1, Failures: 1, Errors: 0, Skipped: 0 <<< FAILURE! -- in com.example.ShopTest\n"
        f"org.opentest4j.AssertionFailedError: expected: <{expected}> but was: <{actual}>\n"
        "\tat com.example.Shop.pageSize(Shop.java:4)\n\tat com.example.ShopTest.size(ShopTest.java:6)\n")}


def test_a_valid_generated_test_with_a_production_locator_repairs_production_and_the_test_is_kept(tmp_path):
    """NEGATIVE CONTROL of VERIFIER-AS-DEVELOPMENT-ARTIFACT-001 (was: expectation_valid -> strict production owner). A genuine production defect
    (10, the goal says 20) caught by a valid generated test: the gate's locator names production, so the ordinary attribution targets production,
    the test is never regenerated, and the run ends with production repaired and the test byte for byte as written. Nobody is asked."""
    plan = EngineeringPlan.model_validate({
        "plan_id": "p", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "x"}], "acceptance_criteria": [],
        "subtasks": [{"id": "s1", "description": "write the shop and its test", "execution_method": "model",
                      "planned_files": [{"path": JLIB, "action": "create"}, {"path": JTEST, "action": "create"}],
                      "relevant_global_invariant_ids": ["gi1"], "verification": [{"type": "tool", "tool_name": "test", "description": "test"}]}]})
    # a second answer for the test exists (a weakened one): it must never be requested
    lib, test = [_jlib(10), _jlib(20)], [_jtest(20), _jtest(10, "WEAKENED")]
    scene = Scene(lib=lib, test=test, semantic=["expectation_valid"], gate=_java_gate, plan=plan,
                  base_files={"pom.xml": POM, ".gitignore": "target/\n"},
                  units={"s1": {JLIB: lambda: scene._next(lib), JTEST: lambda: scene._next(test)}})
    scene.names = (JLIB, JTEST)
    with patch("kriya.tools.lsp.find_jdtls", return_value=None):       # no language server: the gates are scripted, nothing here starts a JVM
        scene.run(tmp_path)
    assert scene.requested().count(JTEST) == 1, "the valid test was never offered for rewriting"
    assert scene.requested().count(JLIB) == 2 and scene.applied() == {JLIB: _jlib(20), JTEST: _jtest(20)}
    assert scene.subjects == [] and scene.rulings() == []


# ------------------------------------------------------------------ F. side routes

def _self_correction_scene(tmp_path, gate) -> Any:
    from kriya.core.kernel import Kernel

    real_init = Kernel.__init__

    def init(kernel, *args, **kwargs):
        real_init(kernel, *args, **kwargs)
        kernel.config.autonomy.self_correction_loop_enabled = True

    scene = Scene(lib=[LIB_20], test=[_test(10)], gate=gate)
    with patch.object(Kernel, "__init__", new=init):
        scene.run(tmp_path, mode="guardrails")
    # the REAL repair loop leaves its record on the failed gate's outcome (Failure.self_correction_attempt): that is how its run is observed
    calls = [outcome["type"] for outcome in scene.result.gate_outcomes if outcome.get("self_correction_attempt")]
    return scene, calls


def test_the_targeted_test_self_correction_never_runs_on_a_failing_run_authored_verifier(tmp_path):
    """The autonomous rewrite loop stays off a failing generated test; its correction is the governed Developer retry's (no stop any more)."""
    scene, calls = _self_correction_scene(tmp_path, None)
    assert calls == [], "the autonomous rewrite loop was not offered the run-authored verifier's failure"
    assert scene.rulings() == [] and len(scene.requested()) > 2, "the ordinary retry owns the correction"


def test_the_targeted_test_self_correction_is_unchanged_when_no_subject_is_identified(tmp_path):
    def gate(tree: Path, _call: int) -> Dict[str, Any]:
        result = dict(_gate_result(tree))
        result.pop("test_execution", None)
        return result

    scene, calls = _self_correction_scene(tmp_path, gate)
    assert calls and set(calls) == {"targeted_test"} and scene.rulings() == []


def test_the_side_route_guard_is_the_policy_owners_decision():
    unit = vs.UnitSemantics(ledger=vs.VerifierSemanticLedger(), run_id="r", plan_hash="p", unit_id="s1", goal=GOAL,
                            read_bytes={TEST: _test(10).encode(), LIB: LIB_20.encode()}.get)
    failing = {"success": False, "test_execution": _report("failed")}
    assert unit.autonomous_rewrite_permitted([LIB, TEST], {"success": False, "output": "x"})
    assert not unit.autonomous_rewrite_permitted([LIB, TEST], failing)
    assert unit.autonomous_rewrite_permitted([LIB], failing), "the failing test is not run-authored: historical behaviour"
    assert unit.autonomous_rewrite_permitted([LIB, TEST], {"success": True, "test_execution": _report("passed")})
    unparsable = vs.UnitSemantics(ledger=vs.VerifierSemanticLedger(), run_id="r", plan_hash="p", unit_id="s1", goal=GOAL,
                                  read_bytes={TEST: b"def test_size(:\n"}.get)
    assert not unparsable.autonomous_rewrite_permitted([TEST], failing), "unknown provenance of an executed case"
    unit.regenerating = (TEST, "0" * 64)
    assert not unit.autonomous_rewrite_permitted([LIB, TEST], {"success": False, "output": "x"}), "nothing is rewritten while the one answer is judged"


# ------------------------------------------------------------------ G. a direct run (no controller, no validated plan)

def _direct_unit(answer: str) -> Any:
    subjects: List[VerifierSemanticSubject] = []

    def review(subject: VerifierSemanticSubject) -> Any:
        subjects.append(subject)
        return _decide(answer, subject.fingerprint)

    files = {TEST: _test(10).encode(), LIB: LIB_20.encode()}
    unit = vs.unit_semantics(None, run_id="run-1", unit_id=None, goal=GOAL, structured_plan=None, allowlist_scope=False, attended=True,
                             callback=TypedApprovalCallback(lambda files, reason: True, lambda subject: None, None, review), read_bytes=files.get)
    unit.observe({"success": False, "test_execution": _report("failed")})
    return unit, subjects


def _direct_failure(unit: Any, located: List[str]) -> Any:
    return asyncio.run(unit.on_gate_failure(
        written=[LIB, TEST], failure_type="targeted_test", outcome="assert 20 == 10", locate=lambda: (located, []),
        is_workspace_artifact=lambda path: True, owners_of=lambda path: []))


@pytest.mark.parametrize("answer", ["expectation_invalid", "expectation_valid"])
def test_a_direct_run_failing_generated_test_is_not_asked_about_and_changes_nothing(answer):
    """(was: a direct run stopped NEEDS_REVIEW on either answer.) No question, no ruling, no write-deny, no scope change."""
    unit, subjects = _direct_unit(answer)
    assert not unit.regenerable and unit.plan_hash == vs.NO_STRUCTURED_PLAN
    for located in ([TEST], [LIB, TEST]):
        assert _direct_failure(unit, located).unchanged
    assert subjects == [] and unit.denied == set() and unit.pending is None
    ctx = SimpleNamespace(allowed_write_relpaths=[], write_scope_mode="UNRESTRICTED")
    with unit.attempt_scope(ctx, "ALLOWLIST"):
        assert (ctx.allowed_write_relpaths, ctx.write_scope_mode) == ([], "UNRESTRICTED")


def test_only_the_enforce_loop_gives_a_unit_a_structured_plan():
    """The direct-run trace, pinned: every ``run_generation_workflow`` call that passes a plan is the enforce loop's bounded-subtask invocation."""
    import re

    import kriya

    root = Path(kriya.__file__).parent
    passing = sorted(str(path.relative_to(root)) for path in root.rglob("*.py")
                     if re.search(r"structured_plan=(?!structured_plan\b|None\b|ctx\.|deps\.|self\.)\w", path.read_text(encoding="utf-8")))
    assert passing == ["workflow/enforce_loop.py"], passing


def test_the_typed_stop_is_one_category_and_relabels_nothing_else():
    from kriya.workflow.outcome import terminal_failure_category
    from kriya.workflow.state import GenerationState

    for reason in vs.REVIEW_REASON_CODES:
        state = GenerationState()
        state.environment_failure = vs.needs_review_message(vs.SubjectDecision(vs.Action.NEEDS_REVIEW, TEST, reason, "why"))
        assert terminal_failure_category(state) == "verifier_semantic_authority_required"
    other = GenerationState()
    other.environment_failure = "TEST FAILURE: VERIFIER_SEMANTIC_AUTHORITY_REQUIRED appears in the middle of a test's own output"
    assert terminal_failure_category(other) == "environment_failure"
    assert terminal_failure_category(GenerationState()) == "quality_gates_exhausted"


# ------------------------------------------------------------------ policy-level controls of the unit state (each kills a named mutant)

def _unit(files: Dict[str, bytes], answer: Optional[str] = None, **over: Any) -> Any:
    def review(subject: VerifierSemanticSubject) -> Any:
        return _decide(answer, subject.fingerprint)

    callback = TypedApprovalCallback(lambda files, reason: True, lambda subject: None, None, review) if answer else None
    return vs.UnitSemantics(ledger=vs.VerifierSemanticLedger(), run_id="r", plan_hash="p", unit_id="s1", goal=GOAL, regenerable=True,
                            attended=bool(answer), callback=callback, read_bytes=files.get, **over)


def _fail(unit: Any, located: List[str], owners: Any = lambda path: ["s1"]) -> Any:
    return asyncio.run(unit.on_gate_failure(written=[LIB, TEST], failure_type="targeted_test", outcome="x", locate=lambda: (located, []),
                                            is_workspace_artifact=lambda path: True, owners_of=owners))


@pytest.mark.parametrize("after, executed", [(_test(20, "V1"), True), (_test(10), True), (_test(20, "V1"), False)])
def test_the_pass_seam_never_write_denies_or_stops_on_a_generated_test(after, executed):
    """(was: the closed one-regeneration judgment.) Whatever bytes come back and whether a gate executed them, the pass seam rules nothing."""
    unit = _unit({TEST: after.encode(), LIB: LIB_20.encode()})
    if executed:
        unit.observe({"success": True, "test_execution": _report("passed")})
    for final in (False, True):
        assert asyncio.run(unit.on_gates_passed(written=[LIB, TEST], final=final)).unchanged
    assert unit.denied == set() and unit.regenerating is None and unit.pending is None


def test_unknown_provenance_on_a_failing_gate_rules_nothing_and_nobody_is_asked():
    unit = _unit({TEST: b"def test_size(:\n", LIB: LIB_20.encode()}, "expectation_valid")
    unit.observe({"success": False, "test_execution": _report("failed")})
    assert _fail(unit, [LIB]).unchanged and unit.denied == set()
    silent = _unit({TEST: b"def test_size(:\n"})
    silent.observe({"success": False, "output": "no structured report: nothing executed that can be mapped"})
    assert _fail(silent, [LIB]).unchanged


def test_no_locator_selects_a_production_owner_at_the_failure_seam():
    """(was: a verifier-only locator selected nobody, a production locator selected its owner and write-denied the test.) The seam selects no
    owner and write-denies nothing on either; the repair target is the ordinary attribution's."""
    for located in ([TEST], [LIB, TEST]):
        unit = _unit({TEST: _test(10).encode(), LIB: LIB_20.encode()}, "expectation_valid")
        unit.observe({"success": False, "test_execution": _report("failed")})
        assert _fail(unit, located).unchanged and unit.denied == set()


@pytest.mark.parametrize("budgets, expect_stop", [({}, False), ({"targeted_retry_count": 3}, True)])
def test_a_full_set_attempt_never_follows_a_verifier_that_may_not_be_written(budgets, expect_stop):
    """After expectation_valid (or a used regeneration) the verifier is no later attempt's target, and when the retry policy's next attempt is
    the full file set the unit stops for review instead of regenerating it."""
    from kriya.workflow import retry_strategy
    from kriya.workflow.state import GenerationState

    state = GenerationState()
    state.attempt_number = 1
    state.last_implicated_files = [LIB, TEST]
    for name, value in budgets.items():
        setattr(state.budgets, name, value)
    unit = _unit({})
    unit.denied.add(TEST)
    ctx = SimpleNamespace(verifier_semantic=unit, max_retries=4, targeted_max_retries=3)
    with patch.object(retry_strategy, "fallback_routing_for_context", return_value=SimpleNamespace(available=False)):
        retry_strategy._close_unadmitted_verifier_regeneration(state, ctx)
    assert state.last_implicated_files == [LIB], "the write-denied verifier is not a generation target"
    if expect_stop:
        assert state.environment_failure.startswith(f"VERIFIER_SEMANTIC_AUTHORITY_REQUIRED: {vs.REASON_FULL_REGENERATION_REFUSED}:")
    else:
        assert state.environment_failure is None


def test_every_unit_of_a_run_shares_the_one_ledger_and_a_direct_run_has_its_own(tmp_path):
    run = vs.RunSemantics(ledger=vs.VerifierSemanticLedger(), plan_hash="p", verification_contract_digest="c", goal=GOAL)
    make = lambda controller: vs.unit_semantics(controller, run_id="r", unit_id="s1", goal="unit text", structured_plan=_plan(),  # noqa: E731 - local shorthand
                                                allowlist_scope=True, attended=False, callback=None, read_bytes={}.get)
    first, second, direct = make(run), make(run), make(None)
    assert first.ledger is run.ledger and second.ledger is run.ledger and direct.ledger is not run.ledger
    assert (first.goal, first.plan_hash, first.verification_contract_digest, first.regenerable) == (GOAL, "p", "c", True)
    assert first.invariants == (("gi1", "x"),) and not direct.regenerable
    captured: List[Any] = []
    real_unit = WorkflowEngine.run_generation_workflow

    async def unit(engine, *args, **kwargs):
        captured.append(kwargs.get("verifier_semantic"))
        return await real_unit(engine, *args, **kwargs)

    other = {"id": "s2", "description": "write notes", "execution_method": "model", "planned_files": [{"path": "notes.txt", "action": "create"}],
             "relevant_global_invariant_ids": ["gi1"], "verification": [{"type": "tool", "tool_name": "compile", "description": "compile"}],
             "provides": ["notes"]}
    plan = _plan([other])
    plan = EngineeringPlan.model_validate({**plan.model_dump(mode="json"), "subtasks": [
        {**subtask.model_dump(mode="json"), "provides": subtask.provides or ["shop"]} for subtask in plan.subtasks]})
    with patch.object(WorkflowEngine, "run_generation_workflow", new=unit):
        run_enforce(tmp_path, plan=plan, goal=GOAL, on_tests=lambda validator: _gate_result(Path(validator.workspace_path)),
                    units={"s2": ("notes.txt", "notes\n"), "s1": {LIB: LIB_20, TEST: _test(20)}},
                    callback=TypedApprovalCallback(lambda files, reason: True, lambda subject: None, None,
                                                   lambda subject: VerifierSemanticDecision.decided_as("expectation_valid", subject.fingerprint)))
    assert len(captured) >= 2 and all(isinstance(item, vs.RunSemantics) for item in captured)
    assert len({id(item.ledger) for item in captured}) == 1, "the controller created one ledger and every invocation received it"


def test_every_generated_test_failure_is_handed_to_ordinary_attribution(tmp_path, monkeypatch):
    """(was: a ruled failure was never attributed.) With or without a structured report, the failing generated test goes to the ordinary
    attribution tiers, which choose the repair target."""
    from kriya.workflow import retry_strategy

    asked: List[str] = []
    real = retry_strategy.attribute_failure

    async def spy(failure, *args, **kwargs):
        asked.append(failure.type)
        return await real(failure, *args, **kwargs)

    monkeypatch.setattr(retry_strategy, "attribute_failure", spy)
    scene = Scene(lib=[LIB_20], test=[_test(10), _test(20, "V1")])
    scene.run(tmp_path / "reported")
    assert scene.applied() == {LIB: LIB_20, TEST: _test(20, "V1")} and asked and set(asked) <= {"targeted_test", "test"}, asked
    reported = len(asked)

    def unreported(tree: Path, _call: int) -> Dict[str, Any]:
        result = dict(_gate_result(tree))
        result.pop("test_execution", None)
        return result

    Scene(lib=[LIB_20], test=[_test(10)], gate=unreported).run(tmp_path / "unreported", mode="guardrails")
    assert len(asked) > reported, asked


# ------------------------------------------------------------------ locator identity: a production owner needs a UNIQUELY resolved member
# (owner ruling 2026-11-14 "ONE NEW AUTHORITY GAP": MEASURED before the fix - a bare `Parser.java` frame with src/a/Parser.java and
# src/b/Parser.java selected an owner over BOTH files, a full javac path was reduced to its basename, and uniqueness was judged only among the
# files the unit wrote.)

PA, PB, PT = "src/a/Parser.java", "src/b/Parser.java", "src/test/java/t/ParserTest.java"
PARSER_TEST = "package t;\n\nclass ParserTest {\n    void parses() { }\n}\n"
FRAME_A = "java.lang.IllegalStateException: bad token\n\tat a.Parser.parse(Parser.java:4)\n\tat t.ParserTest.parses(ParserTest.java:4)\n"
JDK_FRAME = "\tat java.base/java.nio.HeapByteBuffer.putLong(HeapByteBuffer.java:498)\n"


def _parser_plan(owner_of_b: str = "s1") -> EngineeringPlan:
    def unit(sid: str, paths: List[str]) -> Dict[str, Any]:
        return {"id": sid, "description": f"write {paths}", "execution_method": "model", "provides": [sid],
                "planned_files": [{"path": path, "action": "create"} for path in paths], "relevant_global_invariant_ids": ["gi1"],
                "verification": [{"type": "tool", "tool_name": "test", "description": "test"}]}
    units = [unit("s1", [PA, PT] + ([PB] if owner_of_b == "s1" else []))] + ([unit("s2", [PB])] if owner_of_b != "s1" else [])
    return EngineeringPlan.model_validate({"plan_id": "p", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "x"}],
                                           "acceptance_criteria": [], "subtasks": units})


def _owner_ruling(tmp_path: Path, output: str, *, members: List[str], written: Optional[List[str]] = None, owner_of_b: str = "s1",
                  scope: Any = None) -> Any:
    """The REAL failure seam (retry_strategy._generated_verifier_ruling) on a real workspace tree: the run-authored verifier failed, a person
    accepted its expectation, and the gate's own output is all the locator evidence there is."""
    from kriya.policy.filesystem import WriteScopeMode
    from kriya.workflow import retry_strategy
    from kriya.workflow.failure import Failure
    from kriya.workflow.state import GenerationState

    for member in members:
        (tmp_path / member).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / member).write_text(PARSER_TEST if member == PT else f"// {member}\n")
    unit = _unit({member: (tmp_path / member).read_bytes() for member in members}, "expectation_valid")
    unit.observe({"success": False, "test_execution": _report("failed", "t.ParserTest.parses")})
    state = GenerationState()
    state.all_files_written = type(state.all_files_written)(written or [path for path in members if path != "lib/Other.java"])
    ctx = SimpleNamespace(verifier_semantic=unit, structured_plan=_parser_plan(owner_of_b), worktree_path=str(tmp_path),
                          write_scope_mode=scope or WriteScopeMode.ALLOWLIST)
    failure = Failure(type="targeted_test", message=output, raw_output=output)
    return asyncio.run(retry_strategy._generated_verifier_ruling(state, ctx, failure)), state


@pytest.mark.parametrize("scenario", [
    "path_locator_shared_basename", "bare_shared_basename_same_owner", "bare_shared_basename_other_owner", "unwritten_member", "jdk_frame_and_one_member",
    "verifier_only", "external_frame", "non_member_path", "no_locator", "unowned_file", "two_owners", "no_allowlist_scope"])
def test_the_failure_seam_selects_no_owner_and_stops_nothing_for_any_locator(tmp_path, scenario, monkeypatch):
    """VERIFIER-AS-DEVELOPMENT-ARTIFACT-001 (was: the strict production-owner predicate over the gate's locators, after a person accepted the
    verifier). Every locator scenario it covered now produces no ruling: nobody is asked, nothing stops, the test is not write-denied. The
    unique-locator resolver itself keeps its own proof (test_the_unique_locator_resolver_never_picks_by_order_and_bounds_its_scan)."""
    from kriya.policy.filesystem import WriteScopeMode

    async def never_asked(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the person was asked about a generated test")
    monkeypatch.setattr(vs.VerifierSemanticLedger, "settle", never_asked)
    lexer = PB.replace("Parser", "Lexer")
    output, members, over = {
        "path_locator_shared_basename": ("[ERROR] src/a/Parser.java:[4,10] cannot find symbol\n", [PA, PB, PT], {}),
        "bare_shared_basename_same_owner": (FRAME_A, [PA, PB, PT], {}),
        "bare_shared_basename_other_owner": (FRAME_A, [PA, PB, PT], {"owner_of_b": "s2"}),
        "unwritten_member": (FRAME_A, [PA, PB, PT], {"written": [PA, PT], "owner_of_b": "s2"}),
        "jdk_frame_and_one_member": (JDK_FRAME + FRAME_A, [PA, PT, "lib/Other.java"], {}),
        "verifier_only": ("org.opentest4j.AssertionFailedError: expected 1\n\tat t.ParserTest.parses(ParserTest.java:4)\n", [PA, PT], {}),
        "external_frame": (JDK_FRAME, [PA, PT], {}),
        "non_member_path": ("[ERROR] /usr/lib/jvm/src/a/Other/Parser.java:[4,10] cannot find symbol\n", [PA, PT], {}),
        "no_locator": ("assert 20 == 10\n", [PA, PT], {}),
        "unowned_file": ("\tat x.Other.go(Other.java:2)\n" + FRAME_A.split("\n")[2] + "\n", [PA, PT, "lib/Other.java"], {}),
        "two_owners": ("\tat a.Parser.parse(Parser.java:4)\n\tat b.Lexer.next(Lexer.java:2)\n", [PA, PT, lexer], {"owner_of_b": "s2"}),
        "no_allowlist_scope": (FRAME_A, [PA, PT], {"scope": WriteScopeMode.UNRESTRICTED}),
    }[scenario]
    ruling, state = _owner_ruling(tmp_path, output, members=members, **over)
    assert ruling is None and state.environment_failure is None
    assert [event for event in state.run_events if event.kind == "verifier_semantic.ruling"] == []


def test_conflicting_deterministic_evidence_or_any_ambiguous_locator_selects_nobody_at_the_predicate():
    def decide(**over: Any) -> str:
        return vs.production_owner_authority(**{**dict(executed_failure=True, located_paths=[PA], verifier_paths=[PT],
                                                       is_workspace_artifact=lambda path: True, owners_of=lambda path: ["s1"]), **over}).reason_code
    assert decide() == vs.OWNER_SELECTED
    assert decide(conflicting_owner_ids=["s2"]) == "PRODUCTION_OWNER_CONFLICTING_EVIDENCE"
    assert decide(ambiguous_locators=["Parser.java"]) == "PRODUCTION_OWNER_LOCATOR_AMBIGUOUS", "one resolved locator does not outvote an ambiguous one"
    assert decide(ambiguous_locators=iter(["Parser.java"])) == "PRODUCTION_OWNER_LOCATOR_AMBIGUOUS"
    assert decide(executed_failure=False, ambiguous_locators=["Parser.java"]) == "PRODUCTION_OWNER_NO_EXECUTED_FAILURE"


def test_the_unique_locator_resolver_never_picks_by_order_and_bounds_its_scan(tmp_path):
    from kriya.workflow.failure_grounding import LOCATOR_MEMBER_SCAN_BOUND_EXCEEDED, resolve_unique_locator_artifacts

    for member in (PA, PB, "Parser.java", "src/a/Lexer.java"):
        (tmp_path / member).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / member).write_text("x\n")
    root = str(tmp_path)
    assert resolve_unique_locator_artifacts("(Parser.java:4)", root) == ([], ["Parser.java"])
    assert resolve_unique_locator_artifacts("(Lexer.java:4) (Parser.java:4) (Missing.java:1)", root) == (["src/a/Lexer.java"], ["Parser.java"])
    assert resolve_unique_locator_artifacts("src/a/Parser.java:[4,1]", root) == ([PA], [])
    assert resolve_unique_locator_artifacts("Parser.java:[4,1]", root) == ([], ["Parser.java"]), "a bare javac name is a bare name"
    nested = "/w/src/a/Parser.java:[4,1]"                 # ends with src/a/Parser.java AND with the root-level Parser.java: the root is unknown
    assert resolve_unique_locator_artifacts(nested, root) == ([], ["/w/src/a/Parser.java"])
    assert resolve_unique_locator_artifacts("src\\b\\Parser.java:[4,1]", root) == ([PB], [])
    assert resolve_unique_locator_artifacts("no locator here", root) == ([], [])
    assert resolve_unique_locator_artifacts("mysrc/a/Lexer.java:[4,1]", root) == ([], []), "a suffix must start at a path boundary"
    (tmp_path / "gone").mkdir()
    (tmp_path / "gone" / "Token.java").symlink_to(tmp_path / PA)
    assert resolve_unique_locator_artifacts("(Token.java:1)", root) == ([], []), "a symbolic link is not a member artifact"
    assert resolve_unique_locator_artifacts("(Lexer.java:4)", root, max_files_scanned=1) == ([], [LOCATOR_MEMBER_SCAN_BOUND_EXCEEDED])


# ------------------------------------------------------------------ VERIFIER-AS-DEVELOPMENT-ARTIFACT-001 (owner GO 2026-12-11): end to end

@pytest.mark.parametrize("mode", ["guardrails", "human-in-the-loop"])
def test_a_wrong_generated_test_is_corrected_by_the_ordinary_retry_and_nobody_is_asked_about_it(tmp_path, mode):
    """Through the real enforce controller: the generated test expects 10, the correct code returns 20. Before: an ask (attended) or a typed
    stop (unattended). Now: the ordinary retry targets the test, the Developer corrects it, the gates pass, and the only human prompt is the one
    review of the complete change (human-in-the-loop) - never a semantic question."""
    scene = Scene(lib=[LIB_20], test=[_test(10), _test(20)])
    scene.run(tmp_path, mode=mode)
    assert scene.subjects == [] and scene.rulings() == []
    assert scene.requested().count(TEST) == 2 and scene.requested().count(LIB) == 1, scene.requested()
    assert scene.applied() == {LIB: LIB_20, TEST: _test(20)}


_SKIPPED_TEST = "import pytest\nfrom shop import page_size\n\n\n@pytest.mark.skip\ndef test_size():\n    assert page_size() == 10\n"


def _gate_with_skip(tree: Path, _call: int) -> Dict[str, Any]:
    if (tree / TEST).exists() and (tree / TEST).read_text() == _SKIPPED_TEST:
        return {"success": True, "output": f"{TEST} s\n1 skipped in 0.01s", "test_execution": _report("skipped")}
    return _gate_result(tree)


@pytest.mark.parametrize("mode", ["guardrails", "human-in-the-loop"])
def test_a_generated_test_that_skips_its_failing_case_is_sent_back_and_the_real_correction_then_lands(tmp_path, mode):
    """Through the real enforce controller: the Developer first 'fixes' the wrong test by skipping the failing case. The pass seam refuses that
    (VERIFIER_FAILING_CASE_DROPPED) as an ordinary targeted test failure; the next attempt corrects the expectation, and the run applies it."""
    scene = Scene(lib=[LIB_20], test=[_test(10), _SKIPPED_TEST, _test(20)], gate=_gate_with_skip)
    scene.run(tmp_path, mode=mode)
    dropped = [r for r in scene.rulings() if r.get("action") == "failing_case_dropped"]
    assert len(dropped) == 1 and dropped[0]["path"] == TEST and dropped[0]["reason_code"] == "VERIFIER_FAILING_CASE_DROPPED", scene.rulings()
    assert scene.requested().count(TEST) == 3 and scene.subjects == [], scene.requested()
    assert scene.applied() == {LIB: LIB_20, TEST: _test(20)}, "the skipped version is never applied; the corrected one is"


# ------------------------------------------------------------------ the release rehearsal (owner GO 2026-12-11 "0.0.23 RELEASE CORRECTION", item 3)

def _candidate_root_holding(tmp_path: Path, path: str) -> str:
    import subprocess
    listed = subprocess.run(["git", "-C", str(tmp_path / "ws"), "worktree", "list", "--porcelain"], check=True, capture_output=True, text=True).stdout
    roots = [line.split(" ", 1)[1] for line in listed.splitlines() if line.startswith("worktree ")][1:]
    (root,) = [r for r in roots if (Path(r) / path).exists()]
    return root


@pytest.mark.usefixtures("requirements_closed")   # S6 (C-02): this rehearsal is about the approval and application, not requirement truth
@pytest.mark.parametrize("changed_after_display", [False, True])
def test_release_rehearsal_human_in_the_loop_wrong_generated_test_corrected_verified_and_applied_only_as_reviewed(tmp_path, changed_after_display):
    """ONE model-free human-in-the-loop workflow through the real enforce controller and the real unit: a generated test that is wrong (expects
    10; the goal says 20) fails its tests gate -> the ordinary targeted retry corrects ONLY the test (nobody is asked about its expectation) ->
    the gates run on the corrected candidate before anyone reviews it (project-controlled execution is always contained:
    tests/test_s8_host_branches_are_gone.py; here the gate executor is scripted) -> exactly ONE review, of the complete change as built (the
    corrected test, never the wrong one) -> exactly those bytes are applied.
    ``changed_after_display``: the candidate changes while the person answers (stands for any later writer); the existing binding refuses it
    (VERIFIED_CANDIDATE_EVIDENCE_STALE) and the project is untouched."""
    order: List[Any] = []
    shown: List[Dict[str, str]] = []
    answers = [_test(10), _test(20, "V1")]

    def gate(validator: Any) -> Dict[str, Any]:
        tree = Path(validator.workspace_path)
        order.append(("gate", (tree / TEST).read_text() if (tree / TEST).exists() else None))
        return _gate_result(tree)

    def callback(files: Any, reason: str) -> bool:
        del reason
        order.append("review")
        shown.append({item["filepath"]: item["content"] for item in files})
        if changed_after_display:
            (Path(_candidate_root_holding(tmp_path, TEST)) / TEST).write_text(_test(20, "NEVER SHOWN"))
        return True

    run = run_enforce(tmp_path, plan=_plan(), goal=GOAL, mode="human-in-the-loop", on_tests=gate, callback=callback,
                      units={"s1": {LIB: LIB_20, TEST: lambda: answers.pop(0) if len(answers) > 1 else answers[0]}})
    gates = [step for step in order if isinstance(step, tuple)]
    assert gates[0] == ("gate", _test(10)) and ("gate", _test(20, "V1")) in gates, "the wrong test failed, then the corrected one ran"
    assert order.count("review") == 1 and order[-1] == "review", "one review, after every gate"
    assert sorted(shown[0]) == sorted([LIB, TEST])
    assert "+    assert page_size() == 20" in shown[0][TEST] and "== 10" not in shown[0][TEST], "the review showed the corrected test"
    assert [event for event in run.events if event.kind.startswith("verifier_semantic")] == []
    legacy = run.result.legacy_result
    if changed_after_display:
        failure = legacy.get("workspace_commit_failure") or {}
        assert (failure.get("reason_code"), failure.get("workspace_state")) == ("VERIFIED_CANDIDATE_EVIDENCE_STALE", "UNCHANGED"), failure
        assert legacy["status"] != "success"
        assert not (Path(run.workspace) / TEST).exists() and not (Path(run.workspace) / LIB).exists()
    else:
        assert legacy["status"] == "success", legacy.get("error")
        assert (Path(run.workspace) / TEST).read_text() == _test(20, "V1") and (Path(run.workspace) / LIB).read_text() == LIB_20

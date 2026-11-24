"""ENFORCE-VERIFIED-NO-CHANGE-001: a planned unit may finish without a
mutation only when Kriya deterministically verifies it is already satisfied.

Live (Planner R1 replay, spring-framework-petclinic pet types cache, run
20261002T185607-1c2bf01d): s1 cached findPetTypes(); s2 was planned against
PetController, whose code already called the now-cached service method. The
Developer correctly answered NO CHANGE for s2; enforce counted it as
INCOMPLETE GENERATION ("never written"), the missing-file retry's NO CHANGE
became an attribution dispute, and the unit stopped.

A NO CHANGE answer is never success by itself: it asks Kriya to verify the
current candidate. The unit completes as VERIFIED_NO_CHANGE only when every
acceptance criterion of the unit is covered by deterministic gate evidence
of the final attempt (the milestone rule, kriya/workflow/milestone_
completion.py), after the normal gates and the terminal regression ran.

End to end through the real run_generation_workflow for a structured
subtask (s2 of a two-unit plan whose s1 change is already in the
workspace); the model is scripted at the transport, only the toolchain
gates are stubbed.
"""
import asyncio
import json
import subprocess
import sys
from unittest.mock import AsyncMock, patch

import pytest
from _protocol_responses import sentinel, wants_structured

from kriya.config import AppConfig
from kriya.core import model_runtime
from kriya.core.kernel import Kernel
from kriya.core.llm import LLMClient
from kriya.workflow.plan_schema import EngineeringPlan
from kriya.workflow.state import GenerationState
from kriya.workflow.workflow import WorkflowEngine

SERVICE = "shop/service.py"
CONTROLLER = "shop/controller.py"
INVENTED = "shop/invented.py"
SERVICE_SRC = "import functools\n\n\n@functools.lru_cache(maxsize=None)\ndef find_pet_types():\n    return ('cat', 'dog')\n"
CONTROLLER_SRC = "from shop.service import find_pet_types\n\n\ndef populate_pet_types():\n    return find_pet_types()\n"
GOAL = "Cache the pet types the same way the vets are cached."
# The real gate's pytest summary shape (measured in the live matrix logs).
TESTS_PASS = {"success": True, "output": "tests/test_shop.py .....\n=================== 5 passed in 0.10s ==================="}


def _plan(criterion):
    return EngineeringPlan.model_validate({
        "plan_id": "p", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "x"}],
        "acceptance_criteria": [criterion] if criterion else [],
        "subtasks": [
            {"id": "s1", "description": "cache find_pet_types", "execution_method": "model",
             "planned_files": [{"path": SERVICE, "action": "modify"}], "provides": ["cached"],
             "relevant_global_invariant_ids": ["gi1"],
             "acceptance_criteria_ids": [criterion["id"]] if criterion else [],
             "verification": [{"type": "tool", "tool_name": "compile", "description": "compile"}]},
            {"id": "s2", "description": "use the cached pet types in the controller", "execution_method": "model",
             "planned_files": [{"path": CONTROLLER, "action": "modify"}], "requires": ["cached"],
             "depends_on": ["s1"], "relevant_global_invariant_ids": ["gi1"], "acceptance_criteria_ids": [criterion["id"]] if criterion else [],
             "verification": [{"type": "tool", "tool_name": "test", "description": "run the tests"}]},
        ]})


TOOL_CRITERION = {"id": "ac1", "description": "pet types are cached", "method": "tool", "tool_name": "test"}
JUDGMENT_CRITERION = {"id": "ac1", "description": "pet types are cached", "method": "judgment"}


def _git(repo, *args):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "maintenance.auto=false", "-c", "gc.auto=0", *args], cwd=repo, check=True,
                   capture_output=True)


def _asked_path(system_prompt, known=None):
    """The file a structured Developer request is for (the path its response contract offers a FILE block for)."""
    for path in known or (CONTROLLER, SERVICE, INVENTED):
        if f'<<<KRIYA:FILE path="{path}">>>' in (system_prompt or ""):
            return path
    return CONTROLLER


def _run(tmp_path, *, criterion=TOOL_CRITERION, test_results=None, developer_answer=None, file_list=None, seen=None,
         compile_results=None, bounded=True):
    """s2 of the plan; the Developer answers NO CHANGE for the controller. ``file_list``: what the Developer's file-list step is answered
    (default: the controller only). ``seen``: a dict that receives the number of file-list requests and the path of every Developer request.
    ``compile_results``: the compile gate's answers in order (the last repeats). ``bounded=False``: a direct run - no plan, no write
    allow-list, no unit."""
    model_runtime.clear_model_runtime_cache()
    cfg = AppConfig()
    cfg.llm.model = "dev-model"
    cfg.llm.context_window = 32768
    cfg.llm.extra_body = {}
    cfg.llm_chain = []
    cfg.autonomy.mode = "guardrails"
    cfg.autonomy.run_verification_enabled = False
    cfg.autonomy.spec_compliance_enabled = False
    cfg.paths.skills = str(tmp_path / "skills")
    cfg.paths.memory = str(tmp_path / "memory")
    cfg.logging.file_enabled = False
    cfg.logging.run_file_enabled = False
    workspace = tmp_path / "ws"
    (workspace / "shop").mkdir(parents=True)
    (workspace / "shop/__init__.py").write_text("")
    (workspace / SERVICE).write_text(SERVICE_SRC)  # s1's change, already applied
    (workspace / CONTROLLER).write_text(CONTROLLER_SRC)
    _git(workspace, "init", "-q")
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-qm", "base + s1")
    developer = []

    async def transport(llm, client, model, system_prompt, user_prompt, *args, **kwargs):
        del llm, client, model, args, kwargs
        first = (system_prompt or "").splitlines()[0] if system_prompt else ""
        if "File List Planner" in first:
            if seen is not None:
                seen["file_list_calls"] = seen.get("file_list_calls", 0) + 1
            content = json.dumps({"files": list(file_list or [CONTROLLER])})
        elif "Developer Agent" in first:
            developer.append(user_prompt)
            if seen is not None:
                seen.setdefault("developer_paths", []).append(_asked_path(system_prompt))
            answer = developer_answer or (lambda sp: sentinel(
                CONTROLLER, analysis="populate_pet_types already calls the cached service.", no_change=True)
                if wants_structured(sp) else "NO CHANGE NEEDED: already calls the cached service.")
            content = answer(system_prompt)
        else:
            content = "Review: Approved"
        tokens = len(((system_prompt or "") + (user_prompt or "")).encode()) * 2 // 7
        return {"content": content, "reasoning_chars": 0, "prompt_tokens": tokens, "completion_tokens": 5,
                "finish_reason": "stop", "provider_metadata": {}}

    results = list(test_results or [TESTS_PASS] * 40)
    test_calls = []

    def tests(*args, **kwargs):
        del args, kwargs
        test_calls.append(1)
        _count_terminal_regression(seen)
        return results[min(len(test_calls), len(results)) - 1]

    events = []
    real_record = GenerationState.record_event

    def record(state, event):
        events.append(event)
        return real_record(state, event)

    compiles = list(compile_results or [{"success": True, "output": "ok"}])
    compile_calls = []

    def compile_gate(*args, **kwargs):
        del args, kwargs
        compile_calls.append(1)
        return compiles[min(len(compile_calls), len(compiles)) - 1]

    plan = _plan(criterion)
    scope = dict(allowed_write_relpaths=[CONTROLLER], structured_plan=plan, current_subtask_id="s2",
                 required_verification=[{"type": "tool", "tool_name": "test", "description": "run the tests"}]) if bounded else {}
    engine = WorkflowEngine(Kernel(config=cfg), LLMClient(cfg))
    with patch.object(LLMClient, "_request_once", new=transport), \
         patch.object(GenerationState, "record_event", new=record), \
         patch("kriya.tools.validate.PolymorphicValidator.run_compile_check", new=compile_gate), \
         patch("kriya.tools.validate.PolymorphicValidator.run_tests", new=tests):
        result = asyncio.run(engine.run_generation_workflow(
            goal=GOAL, workspace_path=str(workspace), predetermined_plan="use the cached pet types",
            predetermined_design="", predetermined_architect_files=[CONTROLLER],
            approval_callback=AsyncMock(return_value=True), **scope))
    return workspace, developer, events, result


def _bytes(workspace):
    return {p: (workspace / p).read_bytes() for p in (SERVICE, CONTROLLER)}


def test_a_deterministically_verified_no_change_unit_completes(tmp_path):
    workspace, developer, events, result = _run(tmp_path)
    assert developer, "the Developer was asked"
    assert result["quality_gates_passed"] is True, result.get("failure_category")
    assert result["files"] == []
    assert result["completion_kind"] == "VERIFIED_NO_CHANGE"
    assert _bytes(workspace) == {SERVICE: SERVICE_SRC.encode(), CONTROLLER: CONTROLLER_SRC.encode()}
    [verified] = [e.details for e in events if e.kind == "unit.verified_no_change"]
    assert verified["acceptance_coverage"][0]["criterion_id"] == "ac1"
    # The normal gates ran: the terminal regression is part of the evidence.
    assert any(e.kind == "terminal_regression.passed" for e in events)


def _refused(events):
    return [e.details for e in events if e.kind == "unit.verified_no_change_refused"]


def _not_completed(workspace, result):
    assert result["quality_gates_passed"] is False
    assert result["completion_kind"] is None
    assert _bytes(workspace) == {SERVICE: SERVICE_SRC.encode(), CONTROLLER: CONTROLLER_SRC.encode()}


def test_a_judgment_criterion_is_never_deterministic_evidence(tmp_path):
    """The live s2 shape: its only criterion was method=judgment."""
    workspace, _, events, result = _run(tmp_path, criterion=JUDGMENT_CRITERION)
    _not_completed(workspace, result)
    refusal = _refused(events)[0]["refusal"]
    assert refusal["code"] == "ACCEPTANCE_COVERAGE_INCOMPLETE" and refusal["criteria"] == {"ac1": "UNCOVERED"}


def test_a_unit_without_acceptance_criteria_cannot_prove_no_change(tmp_path):
    workspace, _, events, result = _run(tmp_path, criterion=None)
    _not_completed(workspace, result)
    assert _refused(events)[0]["refusal"]["code"] == "ACCEPTANCE_COVERAGE_UNAVAILABLE"


def test_tests_that_ran_nothing_are_not_evidence(tmp_path):
    vacuous = {"success": True, "output": "================== no tests ran in 0.01s =================="}
    workspace, _, events, result = _run(tmp_path, test_results=[vacuous] * 40)
    _not_completed(workspace, result)
    assert _refused(events)[0]["refusal"]["criteria"] == {"ac1": "NO_TESTS_EXECUTED"}


def test_an_unparseable_test_count_is_unknown_and_refuses(tmp_path):
    """UNKNOWN evidence: the runner's output gives no executed-test count."""
    unknown = {"success": True, "output": "custom runner: OK"}
    workspace, _, events, result = _run(tmp_path, test_results=[unknown] * 40)
    _not_completed(workspace, result)
    assert _refused(events)[0]["refusal"]["criteria"] == {"ac1": "NO_TESTS_EXECUTED"}


def test_a_failing_named_test_refuses_no_change(tmp_path):
    """The dependency's work is not actually satisfying the unit: tests fail
    on the current candidate, so the unit cannot complete as no-change."""
    failing = {"success": False, "output": "FAILED tests/test_shop.py::test_cached - AssertionError\n"
                                           "=================== 1 failed, 4 passed in 0.10s ==================="}
    workspace, _, events, result = _run(tmp_path, test_results=[failing] * 40)
    _not_completed(workspace, result)
    assert not any(e.kind == "unit.verified_no_change" for e in events)


def test_no_change_never_bypasses_the_terminal_regression(tmp_path):
    """The candidate gate's tests pass, the terminal full regression fails:
    no VERIFIED_NO_CHANGE - the decision is taken only after it passed."""
    failing = {"success": False, "output": "FAILED tests/test_other.py::test_x - AssertionError\n"
                                           "=================== 1 failed, 9 passed in 0.10s ==================="}
    workspace, _, events, result = _run(tmp_path, test_results=[TESTS_PASS, failing] * 20)
    _not_completed(workspace, result)
    assert not any(e.kind == "unit.verified_no_change" for e in events)


def test_the_verified_decision_follows_the_terminal_regression_and_binds_the_candidate(tmp_path):
    _, _, events, _ = _run(tmp_path)
    kinds = [e.kind for e in events]
    assert kinds.index("unit.no_change_proposed") < kinds.index("unit.verified_no_change")
    [verified] = [e.details for e in events if e.kind == "unit.verified_no_change"]
    assert verified["paths"] == [CONTROLLER] and verified["workspace_content_hash"]
    assert verified["acceptance_coverage"][0]["tests_executed"] == 5


def test_a_change_after_a_no_change_is_an_ordinary_mutation(tmp_path):
    """The proposal is per attempt: once the Developer writes, nothing is a
    no-change, and the normal path applies the edit."""
    answers = []

    def answer(system_prompt):
        answers.append(1)
        changed = CONTROLLER_SRC.replace("def populate_pet_types():\n",
                                         'def populate_pet_types():\n    """Cached pet types."""\n')
        assert wants_structured(system_prompt)
        return sentinel(CONTROLLER, analysis="document the cached call.", content=changed)

    workspace, _, events, result = _run(tmp_path, developer_answer=answer)
    assert result["quality_gates_passed"] is True and result["completion_kind"] is None
    assert not any(e.kind == "unit.no_change_proposed" for e in events)
    assert b"Cached pet types" in (workspace / CONTROLLER).read_bytes()


# -- the proposal and the predicate, edge by edge -----------------------------

from types import SimpleNamespace  # noqa: E402 - grouped with the unit tests below

from kriya.workflow.attempt import _verified_no_change_proposal  # noqa: E402
from kriya.workflow.verified_no_change import unit_coverage_items, verify_no_change_unit  # noqa: E402


def _ctx(tmp_path, *, structured=True):
    (tmp_path / "shop").mkdir(exist_ok=True)
    (tmp_path / CONTROLLER).write_text(CONTROLLER_SRC)
    return SimpleNamespace(structured_plan=_plan(TOOL_CRITERION) if structured else None,
                           current_subtask_id="s2" if structured else None, worktree_path=str(tmp_path),
                           reopened_owner=False)


NO_CHANGE = {"filepath": CONTROLLER, "content": None, "no_change": True}


def test_the_proposal_needs_an_enforce_unit_an_existing_file_and_no_earlier_write(tmp_path):
    state = SimpleNamespace(all_files_written=set(), identical_rewrites=set())
    ctx = _ctx(tmp_path)
    from kriya.workflow.operations import all_results_are_no_change
    assert all_results_are_no_change([NO_CHANGE]), "fixture must be the real NO CHANGE result shape"
    assert _verified_no_change_proposal(state, ctx, [NO_CHANGE], ["controller.py"]) == [CONTROLLER]
    # A direct (unstructured) run: unchanged behaviour.
    assert _verified_no_change_proposal(state, _ctx(tmp_path, structured=False), [NO_CHANGE], ["controller.py"]) == []
    # A planned file that does not exist is a missing artifact, never a no-change.
    missing = {**NO_CHANGE, "filepath": "shop/new_view.py"}
    assert _verified_no_change_proposal(state, ctx, [missing], ["new_view.py"]) == []
    # The unit already wrote in an earlier attempt.
    assert _verified_no_change_proposal(SimpleNamespace(all_files_written={CONTROLLER}, identical_rewrites=set()), ctx, [NO_CHANGE],
                                        ["controller.py"]) == []
    # Another expected file is still missing: incomplete, not a no-change.
    assert _verified_no_change_proposal(state, ctx, [NO_CHANGE], ["controller.py", "service.py"]) == []
    # Nothing missing: no proposal.
    assert _verified_no_change_proposal(state, ctx, [NO_CHANGE], []) == []


def _outcome(gate, success, output, attempt=2):
    return {"type": gate, "success": success, "output": output, "attempt": attempt}


def _verify(plan, outcomes, attempt=2, unit="s2"):
    from kriya.workflow.workflow import deterministic_gate_evidence
    result = {"deterministic_gate_evidence": deterministic_gate_evidence(outcomes, attempt),
              "acceptance_coverage": unit_coverage_items(plan, unit, outcomes, attempt)}
    return verify_no_change_unit(plan, unit, result)


PYTEST_5 = "=================== 5 passed in 0.10s ==================="


def test_the_predicate_accepts_only_final_attempt_tool_evidence():
    plan = _plan(TOOL_CRITERION)
    binding, refusal = _verify(plan, [_outcome("compile", True, "ok"), _outcome("regression_test", True, PYTEST_5)])
    assert refusal is None and binding["criteria"] == {"ac1": "PASS_WITH_TESTS"}
    # Evidence from an earlier attempt judged another candidate.
    _, refusal = _verify(plan, [_outcome("regression_test", True, PYTEST_5, attempt=1),
                                _outcome("compile", True, "ok")])
    assert refusal["criteria"] == {"ac1": "UNCOVERED"}
    # A failed gate.
    _, refusal = _verify(plan, [_outcome("regression_test", False, "=== 1 failed, 4 passed in 0.1s ===")])
    assert refusal["criteria"] == {"ac1": "FAILED"}


def test_compile_never_stands_in_for_a_test_criterion():
    plan = _plan(TOOL_CRITERION)
    _, refusal = _verify(plan, [_outcome("compile", True, "ok")])
    assert refusal["criteria"] == {"ac1": "UNCOVERED"}


def test_a_compile_criterion_is_covered_only_by_a_compile_gate_that_passed():
    plan = _plan({"id": "ac1", "description": "it builds", "method": "tool", "tool_name": "compile"})
    binding, refusal = _verify(plan, [_outcome("compile", True, "ok")])
    assert refusal is None and binding["criteria"] == {"ac1": "PASSED"}
    _, refusal = _verify(plan, [_outcome("compile", False, "error")])
    assert refusal["criteria"] == {"ac1": "FAILED"}


def test_every_criterion_of_the_unit_counts_even_one_a_later_unit_also_claims():
    """The 'due now' projection defers a criterion a downstream unit also
    claims; for a no-change unit that would make the check vacuous."""
    plan = _plan(JUDGMENT_CRITERION)
    _, refusal = _verify(plan, [_outcome("regression_test", True, PYTEST_5)])
    assert refusal["code"] == "ACCEPTANCE_COVERAGE_INCOMPLETE"




# ------------------------------------------------------------ NO-CHANGE-RUNTIME-PROOF-OWNER-001: the one exception, at the predicate
#
# The rule above stands with one exception (Stage C runs 1 and 6): a criterion no tool can prove, that the plan's ownership rule places with
# a later claimant, when a later claimant is a verification unit depending on this one that declares application-runtime verification.
# Then the binding is NO_CHANGE_DEFERRED_TO_RUNTIME_VERIFIER - never VERIFIED_NO_CHANGE - and proves nothing.

RUNTIME_VERIFICATION = {"type": "judgment", "description": "run it", "verifier_kind": "application_runtime", "requires_runtime_execution": True}
TEST_VERIFICATION = {"type": "tool", "tool_name": "test", "description": "run the tests"}


def _plan_with_verifier(*, criteria=(JUDGMENT_CRITERION,), unit_claims=("ac1",), verifier_claims=("ac1",), verifier_role="verification",
                        verification=RUNTIME_VERIFICATION, verifier_depends=("s2",)):
    """s1 changes the service, s2 (the unit under the predicate) is planned against the controller, s3 is the later unit."""
    base = _plan(None).model_dump(mode="json")
    base["acceptance_criteria"] = [dict(criterion) for criterion in criteria]
    base["subtasks"][0]["acceptance_criteria_ids"] = []
    base["subtasks"][1]["acceptance_criteria_ids"] = list(unit_claims)
    base["subtasks"][1]["provides"] = ["controller_done"]
    later = {"id": "s3", "description": "check it", "execution_method": "model", "depends_on": list(verifier_depends),
             "requires": ["controller_done"] if "s2" in verifier_depends else ["cached"], "relevant_global_invariant_ids": ["gi1"],
             "acceptance_criteria_ids": list(verifier_claims), "verification": [dict(verification)]}
    if verifier_role == "verification":
        later.update(execution_role="verification", planned_files=[])
    else:
        later.update(planned_files=[{"path": "shop/other.py", "action": "create"}], provides=["other"])
    base["subtasks"].append(later)
    return EngineeringPlan.model_validate(base)


def test_a_runtime_criterion_owned_by_a_later_runtime_verifier_is_deferred_and_nothing_is_marked_proven():
    binding, refusal = _verify(_plan_with_verifier(), [_outcome("compile", True, "ok"), _outcome("regression_test", True, PYTEST_5)])
    assert refusal is None
    assert binding == {"kind": "NO_CHANGE_DEFERRED_TO_RUNTIME_VERIFIER", "acceptance_coverage": [], "criteria": {"ac1": "UNCOVERED"},
                       "deferred_to": {"ac1": "s3"}}


@pytest.mark.parametrize("plan_kwargs", [
    {"verifier_claims": ()},                                                    # no later claimant at all
    {"verifier_claims": ("ac2",), "criteria": (JUDGMENT_CRITERION, {"id": "ac2", "description": "other", "method": "judgment"})},   # an unrelated criterion
    {"verification": TEST_VERIFICATION},                                        # a later verification unit without application-runtime execution
    {"verifier_role": "implementation", "verification": TEST_VERIFICATION},     # a later implementation unit (the rule this file already pins)
    {"verifier_role": "implementation"},                                        # an implementation unit, even one declaring a runtime check
    {"verifier_depends": ("s1",)},                                              # a runtime verifier that does not depend on this unit
])
def test_every_other_later_claimant_leaves_the_refusal_as_it_was(plan_kwargs):
    binding, refusal = _verify(_plan_with_verifier(**plan_kwargs), [_outcome("compile", True, "ok"), _outcome("regression_test", True, PYTEST_5)])
    assert binding is None and refusal["code"] == "ACCEPTANCE_COVERAGE_INCOMPLETE" and refusal["criteria"] == {"ac1": "UNCOVERED"}


MIXED = (JUDGMENT_CRITERION, {"id": "ac2", "description": "the tests pass", "method": "tool", "tool_name": "test"})


def test_mixed_criteria_keep_real_evidence_for_the_proven_one_and_leave_the_deferred_one_uncovered():
    plan = _plan_with_verifier(criteria=MIXED, unit_claims=("ac1", "ac2"))
    binding, refusal = _verify(plan, [_outcome("compile", True, "ok"), _outcome("regression_test", True, PYTEST_5)])
    assert refusal is None and binding["kind"] == "NO_CHANGE_DEFERRED_TO_RUNTIME_VERIFIER"
    assert binding["criteria"] == {"ac1": "UNCOVERED", "ac2": "PASS_WITH_TESTS"} and binding["deferred_to"] == {"ac1": "s3"}
    assert [item["criterion_id"] for item in binding["acceptance_coverage"]] == ["ac2"]          # only what a gate really proved


@pytest.mark.parametrize("outcomes,status", [
    ([_outcome("regression_test", False, "=== 1 failed, 4 passed in 0.1s ===")], "FAILED"),     # a failed tool criterion is never deferred
    ([_outcome("compile", True, "ok")], "UNCOVERED"),                                             # a tool criterion with no evidence is this unit's to prove
])
def test_a_tool_criterion_that_is_not_proven_refuses_the_unit_even_when_the_runtime_criterion_is_deferrable(outcomes, status):
    plan = _plan_with_verifier(criteria=MIXED, unit_claims=("ac1", "ac2"), verifier_claims=("ac1", "ac2"))
    binding, refusal = _verify(plan, outcomes)
    assert binding is None and refusal["code"] == "ACCEPTANCE_COVERAGE_INCOMPLETE" and refusal["criteria"]["ac2"] == status


def test_a_unit_with_no_criteria_is_still_refused_whatever_follows_it():
    binding, refusal = _verify(_plan_with_verifier(unit_claims=()), [_outcome("compile", True, "ok")])
    assert binding is None and refusal["code"] == "ACCEPTANCE_COVERAGE_UNAVAILABLE"


# ------------------------------------------------------------ RETRY-REQUEST-SCOPE-001: a plan unit's full-set retry asks for its own files
#
# MEASURED (Stage C run 20261120T070741-bcce2d0b, unit s6): after a refused no-change and a targeted retry, the full-set retry had no file
# list; the Developer's file-list step asked the (fallback) model, which named five files - four outside the unit's write scope, one
# invented. All five were generated twice and each attempt was refused whole. The scripted file-list answer below is that shape: the
# unit's own file, another unit's file and an invented one.

RUN6_FILE_LIST = [CONTROLLER, SERVICE, INVENTED]
UNLOCATED_COMPILE_FAILURE = {"success": False, "output": "BUILD FAILURE: the build did not complete"}      # names no file: nothing to target
CHANGED_CONTROLLER = CONTROLLER_SRC + "\n\ndef pet_type_count():\n    return len(find_pet_types())\n"


def _writes_whatever_it_is_asked_for():
    """A scripted Developer that writes the file each request is for; every answer differs (a retry is never an identical rewrite)."""
    calls = []

    def answer(system_prompt):
        calls.append(1)
        path = _asked_path(system_prompt)
        content = (CHANGED_CONTROLLER if path == CONTROLLER else f"# {path}\nVALUE = 1\n") + f"# answer {len(calls)}\n"
        return sentinel(path, analysis="write the file.", content=content) if wants_structured(system_prompt) else content
    return answer


def _said(result, seen):
    keys = ("status", "failure_category", "quality_gates_passed", "no_progress_reason", "files", "error")
    return f"seen={seen} result={ {key: str(result.get(key))[:200] for key in keys if result.get(key) is not None} }"


def test_a_plan_units_full_set_retry_requests_only_its_own_planned_file_and_never_asks_the_model_for_a_file_list(tmp_path):
    """The compile gate fails once with an output that names no file, so the retry is a full-set one. The unit (allow-list: the controller)
    is asked for the controller again - no file-list request, no request for another unit's or an invented file."""
    seen = {}
    _, developer, _, result = _run(tmp_path, developer_answer=_writes_whatever_it_is_asked_for(), file_list=RUN6_FILE_LIST, seen=seen,
                                   compile_results=[UNLOCATED_COMPILE_FAILURE, {"success": True, "output": "ok"}])
    assert len(developer) >= 2, f"a retry happened - {_said(result, seen)}"
    assert seen.get("file_list_calls", 0) == 0, f"the model is never asked which files a plan unit writes - {_said(result, seen)}"
    assert set(seen["developer_paths"]) == {CONTROLLER}, _said(result, seen)
    assert result["quality_gates_passed"] is True and result["files"] == [CONTROLLER], _said(result, seen)


def test_control_a_direct_run_without_a_plan_still_asks_the_model_for_its_file_list_on_a_full_set_retry(tmp_path):
    """Negative control: the same failure in a run with no plan, no unit and no write allow-list. Nothing bounds its files, so the retry's
    file list is the model's, as before."""
    seen = {}
    _, developer, _, result = _run(tmp_path, developer_answer=_writes_whatever_it_is_asked_for(), file_list=RUN6_FILE_LIST, seen=seen,
                                   compile_results=[UNLOCATED_COMPILE_FAILURE, {"success": True, "output": "ok"}], bounded=False)
    assert len(developer) >= 2, f"a retry happened - {_said(result, seen)}"
    assert seen.get("file_list_calls", 0) >= 1, f"an unbounded run still discovers its files - {_said(result, seen)}"
    assert INVENTED in seen["developer_paths"], _said(result, seen)


def test_run6_s6_shape_a_refused_no_change_is_retried_within_the_unit_only_and_the_repetition_is_measured(tmp_path):
    """The run-6 sequence on a unit no later runtime verifier covers (so it is still refused): NO CHANGE on every attempt. Every Developer
    request of every attempt is for the unit's own file and no file list is requested. MEASUREMENT (C7-2 item 5), reported in the assertion
    message and asserted last: the existing retry-progress counter ends the repetition with its own typed reason before the attempt cap."""
    seen = {}
    _, developer, events, result = _run(tmp_path, criterion=JUDGMENT_CRITERION, file_list=RUN6_FILE_LIST, seen=seen)
    vectors = [(e.attempt, e.details.get("classification"), e.details.get("consecutive_no_progress_attempts"))
               for e in events if e.kind == "retry.progress_vector"]
    terminal = [e.message for e in events if e.kind == "retry.no_progress_terminal"]
    measured = f"attempts={len(developer)} progress_vectors={vectors} no_progress_terminal={terminal} {_said(result, seen)}"
    assert result["quality_gates_passed"] is not True, measured
    assert seen.get("file_list_calls", 0) == 0 and set(seen["developer_paths"]) == {CONTROLLER}, measured
    assert terminal and result.get("no_progress_reason") == "RETRY_NO_PROGRESS_EXHAUSTED", f"MEASUREMENT - the counter did not end it: {measured}"


UNCACHED_SERVICE = "def find_pet_types():\n    return ('cat', 'dog')\n"


def _count_terminal_regression(seen):
    """RUN5-NO-CHANGE-ORDERING-001: counts a test-gate call made from inside the terminal regression (``seen["regressions"]``)."""
    if seen is None:
        return
    frame = sys._getframe(2)
    while frame is not None:
        if frame.f_code.co_name == "run_terminal_regression":
            seen["regressions"] = seen.get("regressions", 0) + 1
            return
        frame = frame.f_back


def _enforce(tmp_path, criterion, seen=None):
    """The live shape through the real WorkflowController enforce loop and
    the real workflow: s1 changes the service, s2 (planned against the
    controller) is answered NO CHANGE."""
    from kriya.workflow.workflow_controller import WorkflowController

    model_runtime.clear_model_runtime_cache()
    cfg = AppConfig()
    cfg.llm.model = "dev-model"
    cfg.llm.context_window = 32768
    cfg.llm.extra_body = {}
    cfg.llm_chain = []
    cfg.autonomy.mode = "guardrails"
    cfg.autonomy.run_verification_enabled = False
    cfg.autonomy.spec_compliance_enabled = False
    cfg.paths.skills = str(tmp_path / "skills")
    cfg.paths.memory = str(tmp_path / "memory")
    cfg.logging.file_enabled = False
    cfg.logging.run_file_enabled = False
    workspace = tmp_path / "ws"
    (workspace / "shop").mkdir(parents=True)
    (workspace / "shop/__init__.py").write_text("")
    (workspace / SERVICE).write_text(UNCACHED_SERVICE)
    (workspace / CONTROLLER).write_text(CONTROLLER_SRC)
    _git(workspace, "init", "-q")
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-qm", "base")

    async def transport(llm, client, model, system_prompt, user_prompt, *args, **kwargs):
        del llm, client, model, args, kwargs
        first = (system_prompt or "").splitlines()[0] if system_prompt else ""
        if "File List Planner" in first:
            path = SERVICE if SERVICE in (user_prompt or "") and CONTROLLER not in (user_prompt or "") else CONTROLLER
            content = '{"files": ["%s"]}' % path
        elif "Developer Agent" in first:
            if f'path="{SERVICE}"' in system_prompt or "cache find_pet_types" in (user_prompt or ""):
                content = sentinel(SERVICE, analysis="cache it.", content=SERVICE_SRC)
            else:
                content = sentinel(CONTROLLER, analysis="already calls the cached service.", no_change=True)
        else:
            content = "Review: Approved"
        tokens = len(((system_prompt or "") + (user_prompt or "")).encode()) * 2 // 7
        return {"content": content, "reasoning_chars": 0, "prompt_tokens": tokens, "completion_tokens": 5,
                "finish_reason": "stop", "provider_metadata": {}}

    events = []
    real_record = GenerationState.record_event

    def record(state, event):
        events.append(event)
        return real_record(state, event)

    engine = WorkflowEngine(Kernel(config=cfg), LLMClient(cfg))
    engine.planner.run = AsyncMock(return_value="structured plan")
    with patch.object(LLMClient, "_request_once", new=transport), \
         patch.object(GenerationState, "record_event", new=record), \
         patch("kriya.tools.validate.PolymorphicValidator.run_compile_check",
               new=lambda *a, **k: {"success": True, "output": "ok"}), \
         patch("kriya.tools.validate.PolymorphicValidator.run_tests", new=lambda *a, **k: _count_terminal_regression(seen) or TESTS_PASS), \
         patch("kriya.workflow.workflow_controller.parse_planner_structured_output", return_value=(object(), None)), \
         patch("kriya.workflow.workflow_controller.build_engineering_plan_from_planner_output",
               return_value=_plan(criterion)):
        result = asyncio.run(WorkflowController(engine).execute(GOAL, str(workspace), migration_mode="enforce"))
    return workspace, events, result


def test_the_live_shape_through_the_enforce_controller(tmp_path):
    workspace, events, result = _enforce(tmp_path, TOOL_CRITERION)
    by_id = {r.subtask_id: r for r in result.subtask_results}
    assert by_id["s1"].status.value == "completed" and by_id["s2"].status.value == "completed", \
        {k: (v.status, v.error) for k, v in by_id.items()}
    assert "VERIFIED_NO_CHANGE" in by_id["s2"].reason_codes and "VERIFIED_NO_CHANGE" not in by_id["s1"].reason_codes
    # s1's change committed; s2 changed nothing.
    assert (workspace / SERVICE).read_text() == SERVICE_SRC
    assert (workspace / CONTROLLER).read_text() == CONTROLLER_SRC
    assert result.legacy_result["status"] == "success"
    assert any(e.kind == "unit.verified_no_change" for e in events)


def test_the_live_shape_with_a_judgment_criterion_fails_closed_through_the_controller(tmp_path):
    workspace, events, result = _enforce(tmp_path, JUDGMENT_CRITERION)
    by_id = {r.subtask_id: r for r in result.subtask_results}
    assert by_id["s2"].status.value != "completed"
    assert result.legacy_result["status"] != "success"
    assert (workspace / CONTROLLER).read_text() == CONTROLLER_SRC
    assert any(e.kind == "unit.verified_no_change_refused" for e in events)


def test_a_no_change_verified_then_not_committed_is_not_reported_as_completed(tmp_path):
    """Verified, then the terminal commit refuses: the result never carries
    VERIFIED_NO_CHANGE (completion follows the whole attempt, not one gate)."""
    from kriya.workflow.terminal_commit import TerminalCommitOutcome

    refused = TerminalCommitOutcome(committed=False, workspace_state="UNCHANGED", commit_result="NOT_COMMITTED", transaction_id="t",
                                    reason_code="WORKSPACE_REVISION_CONFLICT", error=RuntimeError("revision moved"))
    with patch("kriya.workflow.workflow.commit_terminal_candidate", return_value=refused):
        workspace, _, events, result = _run(tmp_path)
    assert any(e.kind == "unit.verified_no_change" for e in events)
    _not_completed(workspace, result)


def test_a_later_attempt_never_inherits_an_earlier_no_change_completion(tmp_path):
    """Attempt 1 is verified no-change but not committed; attempt 2 writes a
    real change: the result is an ordinary change, never VERIFIED_NO_CHANGE."""
    from kriya.workflow.attempt import run_attempt

    state = GenerationState()
    state.completion_kind = "VERIFIED_NO_CHANGE"
    state.no_change_proposal = [CONTROLLER]
    ctx = SimpleNamespace(write_scope_mode=None, required_verification=[], architect_files=["../outside"],
                          worktree_path=str(tmp_path), max_retries=4, targeted_max_retries=3, chain=[])
    try:
        asyncio.run(run_attempt(state, ctx))
    except Exception:  # noqa: BLE001 - the attempt stops at the control-path guard; only the reset matters
        pass
    assert state.completion_kind is None and state.no_change_proposal == []


# ------------------------------------------------------------ RUN5-RESULT-FILES-TRUTH-001: a result names only what the workspace received
#
# MEASURED (B1 run 5, enforce 20261122T055313-301c67d0): s1's ConfigUtilsParser.java was established in the run's sandbox, the run stopped
# for review at s2 before any terminal commit and discarded its candidate - the workspace stayed at its base (independent oracle
# NO_CANDIDATE) - yet the CLI printed "Files written to workspace: ...ConfigUtilsParser.java" and the `.enforce` trace row recorded it as
# modified. The result's `files` is the run's candidate; `delivered_files` is what its terminal commit wrote.

def _enforce_trace_files():
    import sqlite3

    from kriya.core.state_paths import trace_db_path
    with sqlite3.connect(trace_db_path(AppConfig())) as conn:
        rows = conn.execute("select files_modified from runs where run_id like '%.enforce'").fetchall()
    assert len(rows) == 1, rows
    return rows[0][0]


def test_run5_shape_a_run_stopped_before_its_terminal_commit_delivered_nothing(tmp_path):
    workspace, _, result = _enforce(tmp_path, JUDGMENT_CRITERION)
    legacy = result.legacy_result
    assert legacy["status"] != "success"
    assert legacy["files"] == [SERVICE], "the candidate s1 established (the scenario)"
    assert legacy["delivered_files"] == []
    assert (workspace / SERVICE).read_text() == UNCACHED_SERVICE and (workspace / CONTROLLER).read_text() == CONTROLLER_SRC
    assert not _enforce_trace_files(), "the trace row names no file the run did not deliver"


def test_a_committed_run_delivers_exactly_what_its_terminal_commit_wrote(tmp_path):
    workspace, _, result = _enforce(tmp_path, TOOL_CRITERION)
    legacy = result.legacy_result
    assert legacy["status"] == "success"
    assert legacy["delivered_files"] == [SERVICE] and (workspace / SERVICE).read_text() == SERVICE_SRC
    operations = {operation["target_path"]: operation for operation in legacy["commit_evidence"]["operations"]}
    assert operations[CONTROLLER]["before"] == operations[CONTROLLER]["after"], \
        "the batch rewrote s2's verified-unchanged planned file byte-identically: written, not delivered"
    assert _enforce_trace_files() == SERVICE


_OLD = {"exists": True, "sha256": "0" * 64, "mode": 0o644}
_NEW = {"exists": True, "sha256": "1" * 64, "mode": 0o644}
_ABSENT = {"exists": False, "sha256": None, "mode": None}


def _op(path, before, after):
    return {"target_path": path, "before": before, "after": after}


@pytest.mark.parametrize("completed,evidence,expected", [
    (False, None, []),                                                                 # discarded, refused, UNCHANGED or UNCERTAIN
    (False, {"operations": [_op("a.py", _OLD, _NEW)]}, []),                           # an unfinished transaction proves nothing
    (True, {"operations": [_op("b.py", _OLD, _NEW), _op("a.py", _ABSENT, _NEW)]}, ["a.py", "b.py"]),   # modified and created
    (True, {"operations": [_op("d.py", _OLD, _ABSENT)]}, ["d.py"]),                    # deleted
    (True, {"operations": [_op("m.py", _OLD, {**_OLD, "mode": 0o755})]}, ["m.py"]),   # a mode change is a delivered change
    (True, {"operations": [_op("a.py", _OLD, _NEW), _op("s.py", _OLD, dict(_OLD))]}, ["a.py"]),   # byte-identical rewrite: not delivered
    (True, {"operations": []}, []),                                                    # a commit that had nothing to write
    (True, None, []),                                                                  # no transaction evidence: no delivery claimed
])
def test_delivered_files_follow_the_terminal_commit(completed, evidence, expected):
    from kriya.workflow.enforce_loop import _delivered_files
    assert _delivered_files(completed, evidence) == expected


def test_the_cli_never_calls_a_discarded_candidate_written(capsys):
    from kriya.cli import _echo_needs_review
    _echo_needs_review({"status": "needs_review", "quality_gates_passed": False, "files": [SERVICE], "delivered_files": []})
    out = capsys.readouterr().out
    assert "Files written to workspace" not in out
    assert f"Candidate files NOT applied to workspace (the run stopped before its terminal commit): {SERVICE}" in out


@pytest.mark.parametrize("res", [
    {"status": "needs_review", "quality_gates_passed": False, "files": [SERVICE], "delivered_files": [SERVICE]},   # enforce, delivered
    {"status": "needs_review", "quality_gates_passed": False, "files": [SERVICE]},                                 # direct (RDCG-B-001)
])
def test_the_cli_calls_delivered_files_written(capsys, res):
    from kriya.cli import _echo_needs_review
    _echo_needs_review(res)
    out = capsys.readouterr().out
    assert f"Files written to workspace: {SERVICE}" in out and "NOT applied" not in out


# ------------------------------------------------------------ RUN5-NO-CHANGE-ORDERING-001: a refusal the plan decides costs no regression
#
# MEASURED (B1 run 5, unit s2, attempts at 06:25 and 06:33): the Developer proposed NO CHANGE for a unit whose only criterion is
# method=judgment; each proposal ran the full terminal regression and was then refused VERIFIED_NO_CHANGE_REFUSED
# (ACCEPTANCE_COVERAGE_INCOMPLETE) - a refusal no regression result could change. The same decision is now taken before it.

def test_run5_shape_a_judgment_only_no_change_is_refused_before_any_terminal_regression(tmp_path):
    seen = {}
    workspace, _, events, result = _run(tmp_path, criterion=JUDGMENT_CRITERION, seen=seen)
    _not_completed(workspace, result)
    refusals = _refused(events)
    assert refusals and all(refusal["before_terminal_regression"] is True for refusal in refusals)
    assert {(r["refusal"]["code"], json.dumps(r["refusal"]["criteria"])) for r in refusals} == {("ACCEPTANCE_COVERAGE_INCOMPLETE", '{"ac1": "UNCOVERED"}')}
    assert seen.get("regressions", 0) == 0, f"{seen.get('regressions')} terminal regression(s) ran for a refusal the plan decided"


def test_a_unit_without_criteria_is_refused_before_any_terminal_regression(tmp_path):
    seen = {}
    workspace, _, events, result = _run(tmp_path, criterion=None, seen=seen)
    _not_completed(workspace, result)
    assert {r["refusal"]["code"] for r in _refused(events)} == {"ACCEPTANCE_COVERAGE_UNAVAILABLE"}
    assert seen.get("regressions", 0) == 0


def test_control_a_verifiable_no_change_still_runs_the_terminal_regression_before_its_one_verified_decision(tmp_path):
    seen = {}
    _, _, events, result = _run(tmp_path, seen=seen)
    assert result["completion_kind"] == "VERIFIED_NO_CHANGE"
    assert seen.get("regressions", 0) >= 1
    assert len([e for e in events if e.kind == "unit.verified_no_change"]) == 1
    assert not _refused(events)


def test_control_a_tool_criterion_failing_only_in_the_regression_is_still_decided_after_it(tmp_path):
    """The candidate gate's tests pass and the terminal regression fails: the regression ran and decided the attempt."""
    seen = {}
    failing = {"success": False, "output": "FAILED tests/test_other.py::test_x - AssertionError\n"
                                           "=================== 1 failed, 9 passed in 0.10s ==================="}
    workspace, _, events, result = _run(tmp_path, test_results=[TESTS_PASS, failing] * 20, seen=seen)
    _not_completed(workspace, result)
    assert seen.get("regressions", 0) >= 1
    assert not any(r.get("before_terminal_regression") for r in _refused(events))


def test_run5_shape_through_the_enforce_controller_runs_no_terminal_regression_for_the_refused_unit(tmp_path):
    seen = {}
    _, events, result = _enforce(tmp_path, JUDGMENT_CRITERION, seen=seen)
    assert result.legacy_result["status"] != "success"
    assert _refused(events) and all(r["before_terminal_regression"] is True for r in _refused(events))
    assert seen.get("regressions", 0) <= 1, f"{seen.get('regressions')}: only s1's own terminal regression may run, none for s2's refusals"


PASSING_EVIDENCE = [_outcome("compile", True, "ok"), _outcome("test", True, PYTEST_5), _outcome("regression_test", True, PYTEST_5)]


@pytest.mark.parametrize("plan,certain", [
    (_plan(JUDGMENT_CRITERION), True),                                                  # B1 run 5's s2
    (_plan(None), True),                                                                # no criterion: never proof
    (_plan(TOOL_CRITERION), False),                                                     # a gate decides it
    (_plan_with_verifier(), False),                                                     # deferred to a later runtime verifier
    (_plan_with_verifier(criteria=MIXED, unit_claims=("ac1", "ac2")), False),            # tool proven + runtime deferred
    (_plan_with_verifier(verifier_claims=()), True),                                    # no later claimant
    (_plan_with_verifier(verification=TEST_VERIFICATION), True),                         # a later verifier that runs no application
    (_plan_with_verifier(verifier_role="implementation"), True),                         # a later implementation unit
    (_plan_with_verifier(verifier_depends=("s1",)), True),                               # a runtime verifier not depending on this unit
])
def test_the_plan_decides_the_refusal_exactly_when_no_evidence_can_change_it(plan, certain):
    from kriya.workflow.verified_no_change import no_change_refusal_certain
    assert no_change_refusal_certain(plan, "s2") is certain
    # The same authority, fed the best evidence a gate could produce: a certain refusal still refuses.
    if certain:
        binding, refusal = _verify(plan, PASSING_EVIDENCE)
        assert binding is None and refusal is not None


# EXECUTION-UNIT-SELECTION-001 (P3): every case here is about what happens BETWEEN planned units, scripted per unit; the units stay apart.
pytestmark = pytest.mark.usefixtures("keep_planned_units")

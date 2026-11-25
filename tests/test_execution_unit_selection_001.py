"""EXECUTION-UNIT-SELECTION-001 (B1 Run 9, MEASURED): the Planner split one five-file refactor into three dependent units
and each paid the whole per-unit gate stack (s1 897 s, s2 614 s) before the callers' unit ran out of budget. The enforce
controller now executes a validated plan whose unit boundaries are provably not boundaries as ONE governed change set,
keeping the Planner's units as ordered steps; every real boundary keeps the units separate (typed). And
PLAN-INVARIANT-SCOPE-CONTRADICTION-001: Run 9's plan declared "All changes must be contained within the
maven-resolver-util module" while planning files in maven-resolver-impl - validation now refuses that plan (typed),
so a contradictory invariant can never be approved or merged.
"""
import asyncio

import pytest
from test_agentic_core_d3_self_correction_rebinding import GREEN, _run

from kriya.workflow import execution_units as eu
from kriya.workflow.plan_schema import (
    AcceptanceCriterion,
    EngineeringPlan,
    ExecutionMethod,
    FileAction,
    GlobalInvariant,
    PlannedFile,
    Subtask,
    VerificationMethod,
    VerificationMethodType,
    VerifierKind,
)
from kriya.workflow.plan_validation import PLAN_INVARIANT_SCOPE_CONTRADICTION, validate_plan
from kriya.workflow.triage import ChangeKind

P, U = "util/Parser.java", "util/Utils.java"
C1, C2, C3 = "impl/Layout.java", "impl/Trusted.java", "util/http/Http.java"
COMPILE = VerificationMethod(type=VerificationMethodType.TOOL, description="compile", tool_name="compile",
                             verifier_kind=VerifierKind.COMPILE)
TESTS = VerificationMethod(type=VerificationMethodType.TOOL, description="tests", tool_name="tests",
                           verifier_kind=VerifierKind.TEST)


def _unit(uid, files, depends=(), provides=(), requires=(), criteria=(), invariants=("gi1",), verification=(COMPILE,),
          action=FileAction.MODIFY, **extra):
    return Subtask(id=uid, description=f"step {uid}", execution_method=ExecutionMethod.MODEL, depends_on=list(depends),
                   planned_files=[PlannedFile(path=f, action=action if f != P else FileAction.CREATE) for f in files],
                   provides=list(provides), requires=list(requires), acceptance_criteria_ids=list(criteria),
                   relevant_global_invariant_ids=list(invariants), verification=list(verification), **extra)


def _run9_plan(**overrides):
    """The shape of Run 9's validated plan (3 units, compile verifiers, internal provides/requires, refactor_baseline s3)."""
    units = overrides.pop("units", None) or [
        _unit("s1", [P], provides=["parser"], criteria=["ac1"], invariants=["gi1", "gi2"]),
        _unit("s2", [U], depends=["s1"], provides=["deprecated"], requires=["parser"], criteria=["ac2"], invariants=["gi1", "gi3"]),
        _unit("s3", [C1, C2, C3], depends=["s1"], provides=["callers"], requires=["parser"], criteria=["ac3"]),
    ]
    return EngineeringPlan(plan_id="p", kind=ChangeKind.REFACTOR, subtasks=units, refactor_baseline="s3",
                           acceptance_criteria=[AcceptanceCriterion(id=f"ac{i}", description=f"c{i}") for i in (1, 2, 3)],
                           global_invariants=[GlobalInvariant(id=f"gi{i}", statement=f"i{i}") for i in (1, 2, 3)],
                           **overrides)


def _select(plan, tmp_path, **kwargs):
    options = {"workspace_path": str(tmp_path), "human_in_the_loop": False, "developer_prompt_tokens": 48864, **kwargs}
    return eu.select_execution_units(plan, [unit.id for unit in plan.subtasks], **options)


def test_the_run9_plan_runs_as_one_unit_with_every_criterion_invariant_and_file_preserved(tmp_path):
    selection = _select(_run9_plan(), tmp_path)
    assert selection.reason == eu.COALESCED and selection.source_unit_ids == ("s1", "s2", "s3")
    (unit,) = selection.plan.subtasks
    assert unit.id == "s1" and unit.depends_on == [] and selection.plan.refactor_baseline == "s1"
    assert [pf.path for pf in unit.planned_files] == [P, U, C1, C2, C3]
    assert unit.planned_files[0].action == FileAction.CREATE                            # never widened, actions kept
    assert unit.acceptance_criteria_ids == ["ac1", "ac2", "ac3"]
    assert unit.relevant_global_invariant_ids == ["gi1", "gi2", "gi3"] and unit.requires == []
    assert dict(selection.attribution) == {"ac1": ("s1",), "gi1": ("s1", "s2", "s3"), "gi2": ("s1",), "ac2": ("s2",),
                                           "gi3": ("s2",), "ac3": ("s3",)}
    assert unit.description.index("(planned unit s1)") < unit.description.index("(planned unit s2)") \
        < unit.description.index("(planned unit s3)")


@pytest.mark.parametrize("plan_kwargs, select_kwargs, reason", [
    ({"units": [_unit("s1", [P], provides=["parser"], verification=[TESTS]),
                _unit("s2", [U], depends=["s1"], requires=["parser"])]}, {}, eu.INTERMEDIATE_VERIFICATION_BOUNDARY),
    ({}, {"human_in_the_loop": True}, eu.APPROVAL_BOUNDARY_PER_UNIT),
    ({"units": [_unit("s1", [P]), _unit("s2", [U])]}, {}, eu.NOT_ONE_DEPENDENCY_COMPONENT),
    ({"units": [_unit("s1", [P]), _unit("s2", [U], depends=["s1"], requires=["elsewhere"])]}, {}, eu.EXTERNAL_REQUIREMENT),
    ({"units": [_unit("s1", [P]), _unit("s2", [f"f{i}.py" for i in range(8)], depends=["s1"])]}, {},
     eu.EXCEEDS_DEVELOPER_CONTEXT),
    ({}, {"resumed_unit_ids": ("s1", "s2")}, eu.RESUMED_UNIT_STATES),
    ({"units": [_unit("s1", [U]), _unit("s2", [U], depends=["s1"], action=FileAction.DELETE)]}, {}, eu.CONFLICTING_FILE_ACTIONS),
], ids=["upstream_test_verifier", "human_in_the_loop", "unrelated_units", "external_requirement", "too_many_files",
        "resumed_split_units", "delete_and_modify"])
def test_a_real_boundary_keeps_the_planners_units(tmp_path, plan_kwargs, select_kwargs, reason):
    plan = _run9_plan(**plan_kwargs)
    selection = _select(plan, tmp_path, **select_kwargs)
    assert (selection.reason, selection.plan) == (reason, plan)


def test_existing_sources_beyond_the_developer_window_keep_the_units(tmp_path):
    (tmp_path / "util").mkdir()
    (tmp_path / U).write_text("x" * 5000)
    assert _select(_run9_plan(), tmp_path, developer_prompt_tokens=2000).reason == eu.EXCEEDS_DEVELOPER_CONTEXT
    assert _select(_run9_plan(), tmp_path, developer_prompt_tokens=4000).reason == eu.COALESCED


@pytest.mark.usefixtures("requirements_closed", "complete_change_approved")
def test_the_enforce_controller_executes_a_cohesive_three_unit_plan_as_one_unit(tmp_path):
    a, b, c = "pkg/a.py", "pkg/b.py", "pkg/c.py"
    base = {"pkg/__init__.py": "", a: "def a():\n    return 1\n", b: "def b():\n    return 2\n", c: "def c():\n    return 3\n"}
    plan = EngineeringPlan(plan_id="three", kind=ChangeKind.TASK, subtasks=[
        _unit("s1", [a], provides=["a10"], invariants=[]),
        _unit("s2", [b], depends=["s1"], requires=["a10"], invariants=[]),
        _unit("s3", [c], depends=["s1"], requires=["a10"], invariants=[])])
    answers = {path: [f'Change it.\n<<<KRIYA:FILE path="{path}">>>\n{text.replace("return ", "return 1")}<<<KRIYA:END_FILE>>>\n']
               for path, text in base.items() if text}
    result, events, requests, workspace = _run(tmp_path, answers, loop_turns=[[]], compiles=[GREEN], base=base,
                                               goal="Make a, b and c return 11, 12 and 13.", enforce=True, plan=plan)
    assert result.get("quality_gates_passed") is True, result.get("status")
    assert sum(e.kind == "attempt.started" for e in events) == 1                # one unit, one attempt, one gate stack
    assert sorted(requests) == [a, b, c]
    assert [(workspace / p).read_text() for p in (a, b, c)] == ["def a():\n    return 11\n", "def b():\n    return 12\n",
                                                                 "def c():\n    return 13\n"]


def test_a_plan_whose_invariant_confines_the_change_to_a_module_its_own_files_leave_is_refused(tmp_path):
    def plan(statement):
        return EngineeringPlan(plan_id="p", kind=ChangeKind.TASK, global_invariants=[GlobalInvariant(id="gi1", statement=statement)],
                               subtasks=[_unit("s1", ["util/A.java", "impl/B.java"], verification=[])])
    for path in ("util/A.java", "impl/B.java"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("class X {}\n")
    run9 = ("All changes must be contained within the util module and must not affect any pom.xml files, existing tests, "
            "or unrelated files.")
    refused = asyncio.run(validate_plan(plan(run9), workspace_path=str(tmp_path)))
    assert PLAN_INVARIANT_SCOPE_CONTRADICTION in refused.reason_codes and "'gi1'" in " ".join(refused.errors)
    for unrelated in ("Changes are limited to the public API.", "Only in impl may callers change.",
                      "All changes must be contained within the util and impl modules."):
        assert PLAN_INVARIANT_SCOPE_CONTRADICTION not in asyncio.run(
            validate_plan(plan(unrelated), workspace_path=str(tmp_path))).reason_codes, unrelated


# replay10 (2026-11-25, MEASURED): the controller kept Run 9's three units as EXCEEDS_DEVELOPER_CONTEXT - "71022 existing source
# bytes (budget 65536)" - because it read llm.context_window, whose default (32768) applies when the window is set the way B1
# sets it (num_ctx 65536 + context_policy.max_context_tokens 65536). The room now comes from request_capacity, the one source
# every Developer request is fitted against.
B1_LLM = {"model": "qwen3-coder:30b-kriya-60a16193a400", "base_url": "http://localhost:11434/v1", "api_key": "local-key",
          "inference_runtime": "ollama_native", "max_tokens": 16384,
          "extra_body": {"options": {"num_ctx": 65536, "top_p": 0.8, "top_k": 20}},
          "context_policy": {"max_context_tokens": 65536}}
RUN9_EXISTING_SOURCE_BYTES = 71022


def test_the_developer_room_is_the_window_every_developer_request_is_fitted_against():
    from _strict_doubles import strict_config

    from kriya.workflow.context_budget import request_capacity
    from kriya.workflow.enforce_loop import _developer_prompt_room

    b1 = strict_config(llm=B1_LLM)
    room = _developer_prompt_room(b1)
    assert room == request_capacity(b1).tokens and room * 2 >= RUN9_EXISTING_SOURCE_BYTES      # Run 9's five files: coalesced
    # negative control: the same binding WITHOUT the num_ctx / admission-ceiling window falls back to the declared default
    plain = strict_config(llm={key: value for key, value in B1_LLM.items() if key not in ("extra_body", "context_policy")})
    assert _developer_prompt_room(plain) * 2 < RUN9_EXISTING_SOURCE_BYTES
    assert _developer_prompt_room(None) == 0

"""EXECUTION-UNIT-SELECTION-001 (B1 Run 9, MEASURED): the Planner split one five-file refactor into three dependent units
and each paid the whole per-unit gate stack (s1 897 s, s2 614 s) before the callers' unit ran out of budget. The enforce
controller now executes a validated plan whose unit boundaries are provably not boundaries as ONE governed change set,
keeping the Planner's units as ordered steps; every real boundary keeps the units separate (typed). And
PLAN-INVARIANT-SCOPE-CONTRADICTION-001: Run 9's plan declared "All changes must be contained within the
maven-resolver-util module" while planning files in maven-resolver-impl - validation now refuses that plan (typed),
so a contradictory invariant can never be approved or merged.
"""
import asyncio
from pathlib import Path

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
    room = _developer_prompt_room(b1, request_capacity)
    assert room == request_capacity(b1).tokens and room * 2 >= RUN9_EXISTING_SOURCE_BYTES      # Run 9's five files: coalesced
    # negative control: the same binding WITHOUT the num_ctx / admission-ceiling window falls back to the declared default
    plain = strict_config(llm={key: value for key, value in B1_LLM.items() if key not in ("extra_body", "context_policy")})
    assert _developer_prompt_room(plain, request_capacity) * 2 < RUN9_EXISTING_SOURCE_BYTES
    assert _developer_prompt_room(None, request_capacity) == 0


# INVARIANT-SCOPE-RECONCILIATION-001 (B1 run 10, MEASURED): the live Planner repeated gi1 verbatim through both bounded repairs;
# the plan was refused for PLAN_INVARIANT_SCOPE_CONTRADICTION although the files outside gi1 are the callers the goal requires.
RUN10_GI1 = ("All changes must be confined to the util module and must not affect any pom.xml files, existing tests, or "
             "unrelated files.")
RUN10_GOAL = ("In the util module, move the logic of ConfigUtils.parse into a new class. Migrate every existing caller of the "
              "ConfigUtils method in this repository to call the new class directly.")


def _contradicted(tmp_path, statement=RUN10_GI1, files=("util/A.java", "impl/B.java")):
    for path in files:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("class X {}\n")
    return EngineeringPlan(plan_id="p", kind=ChangeKind.TASK, subtasks=[_unit("s1", list(files), verification=[])],
                           global_invariants=[GlobalInvariant(id="gi1", statement=statement),
                                              GlobalInvariant(id="gi2", statement="Behave exactly as before.")])


def test_a_confinement_contradicted_only_by_goal_authorized_callers_is_cut_from_the_effective_plan(tmp_path):
    from kriya.workflow.plan_validation import INVARIANT_SCOPE_CLAUSE_EXCLUDED, reconcile_invariant_scope

    plan = _contradicted(tmp_path)
    effective, [disposition] = reconcile_invariant_scope(plan, goal=RUN10_GOAL, authorized_paths=["impl/B.java"])
    assert asyncio.run(validate_plan(effective, workspace_path=str(tmp_path))).valid is True
    gi1 = {g.id: g.statement for g in effective.global_invariants}
    assert gi1 == {"gi1": "All changes must not affect any pom.xml files, existing tests, or unrelated files.",
                   "gi2": "Behave exactly as before."}                               # id kept, the rest of gi1 and gi2 untouched
    assert (disposition["invariant_id"], disposition["disposition"], disposition["original_statement"],
            disposition["excluded_scope"], disposition["goal_authorized_files"]) == (
        "gi1", INVARIANT_SCOPE_CLAUSE_EXCLUDED, RUN10_GI1, "util", ["impl/B.java"])
    assert {g.id: g.statement for g in plan.global_invariants}["gi1"] == RUN10_GI1  # the input plan is never mutated


def test_a_statement_that_is_only_the_confinement_is_excluded_with_its_references(tmp_path):
    from kriya.workflow.plan_validation import INVARIANT_EXCLUDED, reconcile_invariant_scope

    plan = _contradicted(tmp_path, statement="All changes must be confined to the util module.")
    effective, [disposition] = reconcile_invariant_scope(plan, goal=RUN10_GOAL, authorized_paths=["impl/B.java"])
    assert disposition["disposition"] == INVARIANT_EXCLUDED and disposition["effective_statement"] is None
    assert [g.id for g in effective.global_invariants] == ["gi2"]
    assert all("gi1" not in unit.relevant_global_invariant_ids for unit in effective.subtasks)


@pytest.mark.parametrize("goal, authorized, statement", [
    (RUN10_GOAL, [], RUN10_GI1),                                                     # the outside file is not goal-authorized
    (RUN10_GOAL + " All changes must be confined to the util module.", ["impl/B.java"], RUN10_GI1),   # the USER confines it
    (RUN10_GOAL, ["impl/B.java"], "All changes are confined to the util module; tests must not change."),  # no exact cut
], ids=["unauthorized_planned_path", "explicit_user_confinement", "shape_not_cut_exactly"])
def test_anything_else_stays_a_refused_contradiction(tmp_path, goal, authorized, statement):
    from kriya.workflow.plan_validation import reconcile_invariant_scope

    plan = _contradicted(tmp_path, statement=statement)
    effective, dispositions = reconcile_invariant_scope(plan, goal=goal, authorized_paths=authorized)
    assert dispositions == [] and effective is plan
    refused = asyncio.run(validate_plan(effective, workspace_path=str(tmp_path)))
    assert PLAN_INVARIANT_SCOPE_CONTRADICTION in refused.reason_codes and "'gi1'" in " ".join(refused.errors)


def test_goal_authorized_callers_are_only_structural_production_callers_of_a_member_whose_callers_the_goal_migrates():
    from types import SimpleNamespace

    from kriya.code_intel.service import ci
    from kriya.workflow.goal_facts import goal_authorized_caller_paths

    def site(path, classification=ci.CALL_STRUCTURAL_CANDIDATE, in_test=False):
        return SimpleNamespace(path=path, classification=classification, in_test=in_test)

    sites = [site("impl/B.java"), site("impl/BTest.java", in_test=True), site("impl/Maybe.java", ci.CALL_AMBIGUOUS),
             site("util/ConfigUtils.java")]
    result = SimpleNamespace(state=ci.CALLERS_COMPLETE, targets=[SimpleNamespace(path="util/ConfigUtils.java")],
                             of_class=lambda cls: [s for s in sites if s.classification == cls])
    view = SimpleNamespace(callers_of=lambda name: result)
    migrate = ["Migrate every existing caller of the ConfigUtils method in this repository."]
    assert goal_authorized_caller_paths(view, RUN10_GOAL, migrate) == ["impl/B.java"]
    assert goal_authorized_caller_paths(view, RUN10_GOAL, ["Keep the ConfigUtils method deprecated."]) == []   # no migration asked
    assert goal_authorized_caller_paths(view, RUN10_GOAL, ["Migrate every caller of the Other method."]) == []  # another owner
    incomplete = SimpleNamespace(callers_of=lambda name: SimpleNamespace(state=ci.CALLERS_TOO_MANY_MENTIONS, targets=result.targets,
                                                                         of_class=result.of_class))
    assert goal_authorized_caller_paths(incomplete, RUN10_GOAL, migrate) == []                               # never guessed


# The exact Run 10 Planner outputs (attempt evidence 20261125T104815-6c06b45c, calls 1-3, bytes unchanged) through admission.
RUN10 = Path(__file__).parent / "fixtures" / "b1_run10"
RUN10_CALLERS = [   # goal_facts.goal_authorized_callers over Run 10's own structural index (measured 2026-11-25, model-free)
    "maven-resolver-impl/src/main/java/org/eclipse/aether/internal/impl/Maven2RepositoryLayoutFactory.java",
    "maven-resolver-impl/src/main/java/org/eclipse/aether/internal/impl/resolution/TrustedChecksumsArtifactResolverPostProcessor.java",
    "maven-resolver-util/src/main/java/org/eclipse/aether/util/connector/transport/http/HttpTransporterUtils.java",
]


def _run10_admission(tmp_path, call, authorized):
    from kriya.agents.contracts import parse_planner_structured_output
    from kriya.workflow.goal_facts import required_new_java_types
    from kriya.workflow.plan_schema import build_engineering_plan_from_planner_output
    from kriya.workflow.plan_validation import canonicalize_planned_file_actions, reconcile_invariant_scope
    from kriya.workflow.requirement_contract import requirement_set_for
    from kriya.workflow.static_checks import derive_stack_contract

    goal = (RUN10 / "goal.md").read_text()
    out, _issue = parse_planner_structured_output((RUN10 / f"planner_call{call}.json").read_text())
    plan = build_engineering_plan_from_planner_output(out, plan_id="r10", kind=ChangeKind.REFACTOR)
    workspace = tmp_path / f"ws{call}"
    for path in ("pom.xml", "maven-resolver-util/pom.xml", "maven-resolver-impl/pom.xml", *RUN10_CALLERS,
                 "maven-resolver-util/src/main/java/org/eclipse/aether/util/ConfigUtils.java"):
        (workspace / path).parent.mkdir(parents=True, exist_ok=True)
        (workspace / path).write_text("<project/>\n" if path.endswith("pom.xml") else "class X {}\n")
    plan, _ = canonicalize_planned_file_actions(plan, str(workspace))
    plan, dispositions = reconcile_invariant_scope(plan, goal=goal, authorized_paths=authorized)
    reqs = requirement_set_for(goal, None)
    result = asyncio.run(validate_plan(plan, workspace_path=str(workspace), require_model_planned_files=True,
                                       require_semantic_contracts=True, stack_contract=derive_stack_contract(goal),
                                       known_requirement_ids=reqs.ids, required_new_types=required_new_java_types(goal, str(workspace))))
    return plan, dispositions, result


def test_run10_real_planner_outputs_structural_errors_still_refused_the_final_plan_admitted(tmp_path):
    codes = {}
    for call in (1, 2, 3):
        plan, dispositions, result = _run10_admission(tmp_path, call, RUN10_CALLERS)
        codes[call] = sorted(set(result.reason_codes))
        [disposition] = dispositions
        assert disposition["invariant_id"] == "gi1" and disposition["original_statement"].startswith(
            "All changes must be confined to the maven-resolver-util module")
        assert {g.id: g.statement for g in plan.global_invariants}["gi1"] == (
            "All changes must not affect any pom.xml files, existing tests, or unrelated files.")
    assert PLAN_INVARIANT_SCOPE_CONTRADICTION not in sum(codes.values(), [])
    assert "PLANNED_ARTIFACT_PREREQUISITE_UNDECLARED" in codes[1] and "REFACTOR_BASELINE_MISSING" in codes[1]   # real errors kept
    assert codes[2] == ["PLANNED_ARTIFACT_PREREQUISITE_UNDECLARED"]
    assert codes[3] == []                                                               # the plan Run 10 refused: admitted


def test_run10_without_goal_authorization_the_contradiction_still_refuses_the_final_plan(tmp_path):
    """Negative control: the same final plan, with no goal-authorized caller (or one caller missing), stays refused."""
    for authorized in ([], RUN10_CALLERS[:1]):
        _plan, dispositions, result = _run10_admission(tmp_path / str(len(authorized)), 3, authorized)
        assert dispositions == [] and PLAN_INVARIANT_SCOPE_CONTRADICTION in result.reason_codes


def test_run10_reconciliation_never_widens_planned_files_and_an_index_only_file_authorizes_nothing(tmp_path):
    """Task A (owner mandate 2026-11-25): the structural caller list is evidence for REQ-3, never write authority. On the
    exact final Run 10 plan, an index-identified file the Planner did not plan (EXTRA) never enters any unit's planned files
    (the enforce write scope is built from planned files only), and the reconciled plan's planned files equal the unreconciled
    ones; with a real planned caller missing from the list, an index-only file in its place authorizes nothing."""
    extra = "maven-resolver-supplier/src/main/java/org/eclipse/aether/supplier/Extra.java"

    def planned(plan):
        return {unit.id: sorted(p.path for p in unit.planned_files) for unit in plan.subtasks}

    unreconciled, none, _refused = _run10_admission(tmp_path / "a", 3, [])
    reconciled, [disposition], admitted = _run10_admission(tmp_path / "b", 3, [*RUN10_CALLERS, extra])
    assert none == [] and admitted.valid is True
    assert planned(reconciled) == planned(unreconciled)
    assert extra not in sum(planned(reconciled).values(), []) and extra not in disposition["goal_authorized_files"]
    _plan, dispositions, result = _run10_admission(tmp_path / "c", 3, [*RUN10_CALLERS[1:], extra])
    assert dispositions == [] and PLAN_INVARIANT_SCOPE_CONTRADICTION in result.reason_codes

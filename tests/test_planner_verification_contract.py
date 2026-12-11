"""Planner Reliability R1: a verification unit's semantic contract is what
its own depends_on consumes.

Live (spring-framework-petclinic pet types cache, Planner R1 replay at
1354bf6): every implementation unit was well-formed, the terminal
verification unit owned no file, depended on all of them and declared
neither provides nor requires. SUBTASK_SEMANTIC_CONTRACT_MISSING's repair
returned the identical plan three times and the run ended in planning (the
same shape in 5 plans of 3 runs, both Spring tasks). The fixture is that
exact parsed plan.
"""
import asyncio
import json
import os
import subprocess

from kriya.workflow.plan_normalization import VERIFICATION_CONTRACT_DERIVED, derive_verification_contracts
from kriya.workflow.plan_schema import EngineeringPlan
from kriya.workflow.plan_validation import validate_plan

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "planner_live", "petclinic_xml_pettypes.json")


def _live():
    with open(FIXTURE) as handle:
        return EngineeringPlan.model_validate(json.load(handle))


def _workspace(root):
    for st in _live().subtasks:
        for pf in st.planned_files:
            path = root / pf.path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("package x;\nclass X {}\n")
    return str(root)


def _validate(plan, workspace):
    return asyncio.run(validate_plan(plan, workspace_path=workspace, require_model_planned_files=True,
                                     require_semantic_contracts=True))


def test_the_live_plan_gets_its_verification_contract_and_validates(tmp_path):
    workspace = _workspace(tmp_path)
    plan = _live()
    assert _validate(plan, workspace).reason_codes == ["SUBTASK_SEMANTIC_CONTRACT_MISSING"]
    normalized, records = derive_verification_contracts(plan)
    assert records == [{"reason_code": VERIFICATION_CONTRACT_DERIVED, "subtask": "s4",
                        "requires": ["petTypeCache"], "from_depends_on": ["s1", "s2", "s3"]}]
    assert normalized.subtask_by_id("s4").requires == ["petTypeCache"]
    assert _validate(normalized, workspace).reason_codes == []
    # Nothing else changes.
    assert [st.model_dump() for st in normalized.subtasks if st.id != "s4"] == \
           [st.model_dump() for st in plan.subtasks if st.id != "s4"]


def _plan(*subtasks):
    return EngineeringPlan.model_validate({
        "plan_id": "p", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "x"}],
        "subtasks": [{"execution_method": "model", "description": st["id"],
                      "verification": [{"type": "tool", "tool_name": "test", "verifier_kind": "test",
                                        "description": "run the tests"}],
                      **{**st, "planned_files": [{"action": "modify", **pf} for pf in st.get("planned_files", [])]}}
                     for st in subtasks]})


def test_no_contract_is_invented_when_the_dependencies_provide_nothing_or_there_are_none():
    plan = _plan({"id": "s1", "execution_role": "implementation", "planned_files": [{"path": "a.py"}]},
                 {"id": "s2", "execution_role": "verification", "depends_on": ["s1"]},
                 {"id": "s3", "execution_role": "verification"})
    assert derive_verification_contracts(plan) == (plan, [])


def test_only_verification_units_without_a_stated_contract_are_derived():
    plan = _plan({"id": "s1", "execution_role": "implementation", "planned_files": [{"path": "a.py"}],
                  "provides": ["a", "b"]},
                 {"id": "s2", "execution_role": "implementation", "planned_files": [{"path": "b.py"}],
                  "depends_on": ["s1"]},
                 {"id": "s3", "execution_role": "verification", "depends_on": ["s1"], "provides": ["checked"]},
                 {"id": "s4", "execution_role": "verification", "depends_on": ["s1", "s3"]},
                 {"id": "s5", "execution_role": "verification", "depends_on": ["s1"], "requires": ["a"]})
    normalized, records = derive_verification_contracts(plan)
    assert [r["subtask"] for r in records] == ["s4"]
    assert normalized.subtask_by_id("s4").requires == ["a", "b", "checked"]
    assert normalized.subtask_by_id("s2").requires == []  # an implementation unit is never derived
    assert normalized.subtask_by_id("s3").requires == []  # a stated contract is kept as-is
    assert normalized.subtask_by_id("s5").requires == ["a"]


def test_the_enforce_controller_runs_the_live_plan_without_a_repair_round(tmp_path):
    """Through the real WorkflowController enforce loop and validate_plan."""
    from unittest.mock import AsyncMock, patch

    from test_workflow_controller import _workflow_engine

    from kriya.workflow.workflow_controller import WorkflowController

    (tmp_path / "ws").mkdir()
    workspace = _workspace(tmp_path / "ws")
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "base"]):
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=workspace, check=True,
                       capture_output=True)
    engine = _workflow_engine()
    # The live plan names a Code Intelligence target; this workspace has no
    # index (PR-3 is covered by tests/test_planner_target_consistency.py).
    untargeted = EngineeringPlan.model_validate({**_live().model_dump(mode="json"), "subtasks": [
        {**st, "mutation_targets": []} for st in _live().model_dump(mode="json")["subtasks"]]})
    engine.planner.run = AsyncMock(return_value="structured plan")
    engine.engineering_triage.recompute_from_files = AsyncMock(side_effect=lambda route, **_: route)
    engine.run_generation_workflow = AsyncMock(
        return_value={"status": "success", "quality_gates_passed": True, "files": []})
    with patch("kriya.workflow.workflow_controller.parse_planner_structured_output", return_value=(object(), None)), \
         patch("kriya.workflow.workflow_controller.build_engineering_plan_from_planner_output",
               return_value=untargeted):
        asyncio.run(WorkflowController(engine).execute(
            "Cache the pet types the same way the vets are cached", workspace, migration_mode="enforce"))
    assert engine.planner.run.await_count == 1
    decisions = [json.loads(line) for line in open(os.path.join(workspace, ".kriya/control/decisions.jsonl"))]
    [normalized] = [d for d in decisions if d.get("type") == "structured_plan_normalized"]
    assert normalized["derived_contracts"][0]["subtask"] == "s4" and normalized["merges"] == []
    assert [d["valid"] for d in decisions if d.get("type") == "structured_plan_validation"] == [True]


def _edges(plan):
    return {st.id: st.depends_on for st in plan.subtasks}


def test_a_missing_dependency_edge_is_completed_only_when_validate_plan_would_name_exactly_that_edge(tmp_path):
    """PLAN-DEPENDENCY-COMPLETION-001 (live 20261211T212328-5bef7c06: "s8 requires 'protocol-parser' from 's3' but does not declare that
    provider in depends_on" cost a whole Planner round). The one-provider, cycle-free gap is completed and the plan then validates; every
    other gap is left exactly as it was, for validate_plan's own refusal."""
    from kriya.workflow.plan_normalization import DEPENDENCY_EDGE_COMPLETED, complete_semantic_dependency_edges
    impl = lambda sid, **kw: {"id": sid, "execution_role": "implementation", "planned_files": [{"path": f"{sid}.py"}],  # noqa: E731
                              "relevant_global_invariant_ids": ["gi1"], **kw}
    workspace = str(tmp_path)
    for name in ("s1", "s2", "s3", "s4"):
        (tmp_path / f"{name}.py").write_text("x = 1\n")
    # the live shape: the consumer states the requirement, its only provider is not in depends_on
    live = _plan(impl("s1", provides=["parser"]), impl("s2", provides=["config"]),
                 impl("s3", depends_on=["s2"], requires=["config", "parser"], provides=["app"]))
    assert "SEMANTIC_DEPENDENCY_EDGE_MISSING" in _validate(live, workspace).reason_codes
    completed, records = complete_semantic_dependency_edges(live)
    assert records == [{"reason_code": DEPENDENCY_EDGE_COMPLETED, "subtask": "s3", "depends_on": "s1", "requires": "parser"}]
    assert _edges(completed) == {"s1": [], "s2": [], "s3": ["s2", "s1"]}
    assert _validate(completed, workspace).valid
    # an edge that would close a cycle (the provider already depends on the consumer) - EDGE_CONFLICT, never added
    cyclic_edge = _plan(impl("s1", depends_on=["s2"], provides=["parser"]), impl("s2", requires=["parser"], provides=["x"]))
    assert complete_semantic_dependency_edges(cyclic_edge) == (cyclic_edge, [])
    assert "SEMANTIC_DEPENDENCY_EDGE_CONFLICT" in _validate(cyclic_edge, workspace).reason_codes
    # two providers of one capability - ambiguous, never chosen between
    ambiguous = _plan(impl("s1", provides=["parser"]), impl("s2", provides=["parser"]), impl("s3", requires=["parser"], provides=["y"]))
    assert complete_semantic_dependency_edges(ambiguous) == (ambiguous, [])
    # no provider (a unit requiring its own capability is refused by the schema itself, before any normalization)
    unprovided = _plan(impl("s1", requires=["nothing-provides-this"], provides=["z"]))
    assert complete_semantic_dependency_edges(unprovided) == (unprovided, [])
    # an already cyclic graph is never touched
    cycle = _plan(impl("s1", depends_on=["s2"], provides=["a"]), impl("s2", depends_on=["s1"], provides=["b"]), impl("s3", requires=["a"], provides=["c"]))
    assert complete_semantic_dependency_edges(cycle) == (cycle, [])
    # two gaps where completing the first makes the second a cycle: only the first is added, the second stays refused
    chained = _plan(impl("s1", requires=["b"], provides=["a"]), impl("s2", requires=["a"], provides=["b"]))
    completed, records = complete_semantic_dependency_edges(chained)
    assert [(r["subtask"], r["depends_on"]) for r in records] == [("s1", "s2")]
    assert "SEMANTIC_DEPENDENCY_EDGE_CONFLICT" in _validate(completed, workspace).reason_codes


def test_the_planner_example_runtime_verifier_is_dropped_for_a_request_that_does_not_run_the_application():
    """PLANNER-RUNTIME-VERIFIER-EXAMPLE-001: the prompt shows the canonical application_runtime verifier as the example's s2. A plan that
    copies it for a request that does not require running the application loses it (the existing PLAN-VERIFICATION-SCOPE-001 owner); a
    request that does require it keeps it unchanged."""
    from kriya.workflow.plan_normalization import scope_verification_to_requirements
    from kriya.workflow.planning_request import AUTHORITATIVE_PLANNER_SYSTEM_PROMPT, PLANNER_EXAMPLE_PLAN
    shown = PLANNER_EXAMPLE_PLAN["subtasks"][1]
    assert shown["verification"] == [{"type": "judgment", "description": "...", "verifier_kind": "application_runtime", "requires_runtime_execution": True}]
    assert '"verifier_kind": "application_runtime", "requires_runtime_execution": true' in AUTHORITATIVE_PLANNER_SYSTEM_PROMPT
    plan = EngineeringPlan.model_validate({
        "plan_id": "p", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "x"}],
        "acceptance_criteria": [{"id": "ac1", "description": "x", "method": "judgment"}],
        "subtasks": [{"id": "s1", "description": "x", "execution_method": "model", "execution_role": "implementation",
                      "planned_files": [{"path": "a.py", "action": "modify"}], "acceptance_criteria_ids": ["ac1"], "provides": ["a"],
                      "requirement_ids": ["REQ-1"],
                      "verification": [{"type": "tool", "tool_name": "compile", "verifier_kind": "compile", "description": "x"}]},
                     {**shown, "description": "x", "requires": ["a"],
                      "verification": [{**shown["verification"][0], "description": "x"}]}]})
    dropped, records = scope_verification_to_requirements(plan, False)
    assert [st.id for st in dropped.subtasks] == ["s1"] and records
    assert scope_verification_to_requirements(plan, True) == (plan, [])

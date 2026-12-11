"""SKILL-INTEGRATION-DECISION-AUTHORITY-001 (owner rulings 2026-11-18 after Stage B runs 8 and 9).

MEASURED in both runs (Planner request sha256 a17894de..., identical): an applicable skill offered two mutually exclusive start-up
mechanisms, the Planner was told three times to choose once, its answer carried no integration relationship, plan validation accepted the
plan, and the two subtasks each chose alone - incompatibly. SHARED-DECISION-AUTHORITY-001 could represent, validate and transport a decision
the Planner DECLARED; nothing machine-readable said a decision was REQUIRED.

The contract: a skill's ``integration_decisions`` metadata declares that a decision exists, its alternative ids (each with the skill's own
summary of what it means) and the planned artifacts that take part. The Planner only selects. Plan validation derives the participating
subtasks itself (declaration x ``planned_files``) and, when there are two or more, requires exactly one relationship with the canonical
decision id, exactly the declared alternative ids and exactly those subtasks - before any Developer runs. Unusable metadata stops the run
before the Planner is asked. A skill that declares nothing behaves as it always did.
"""
import inspect
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import test_shared_decision_authority_001 as sda
import yaml
from _strict_doubles import strict_engine

from kriya.skills import skill as skill_module
from kriya.skills.skill import SkillEngine, parse_integration_decisions
from kriya.workflow import enforce_loop, plan_validation, planner_repair, skill_conventions, skill_extraction
from kriya.workflow.plan_schema import EngineeringPlan
from kriya.workflow.plan_validation import (
    INTEGRATION_DECISION_PARTICIPANTS_NORMALIZED,
    PlanValidationResult,
    decision_participant_subtasks,
    integration_decision_findings,
    normalize_integration_decision_participants,
    required_integration_decision_findings,
    validate_plan,
)
from kriya.workflow.planning_request import integration_contracts_for
from kriya.workflow.skill_extraction import planning_skill_constraints
from kriya.workflow.triage import ChangeKind
from kriya.workflow.workflow_controller import WorkflowController

C = sda.C
GOAL = sda.GOAL                                   # "Build a codecwire exporter and a codecwire importer"
DECISION = "codecwire:wire-mode"                  # <skill name>:<local id>
RED, BLUE = "mode-red", "mode-blue"
RED_SUMMARY = "the exporter writes frames and the importer reads frames with the framed reader"
BLUE_SUMMARY = "the exporter writes lines and the importer reads lines with the line reader"
WIRE_MODE = {"id": "wire-mode",
             "alternatives": [{"id": RED, "summary": RED_SUMMARY}, {"id": BLUE, "summary": BLUE_SUMMARY}],
             "participants": ["exporter.py", "importer.py"]}
REQUIRED = [{"id": DECISION, "alternatives": [RED, BLUE], "participants": ["exporter.py", "importer.py"], "skill": "codecwire"}]


def _skill(root, name, tags, *, decisions=None, rules=(sda.MENU_RULE,), folder=None):
    path = os.path.join(root, folder or name)
    os.makedirs(path, exist_ok=True)
    meta = {"name": name, "description": "test skill", "category": "General", "verified": True, "tags": list(tags)}
    if decisions is not None:
        meta["integration_decisions"] = decisions
    with open(os.path.join(path, "skill.yaml"), "w", encoding="utf-8") as handle:
        yaml.safe_dump(meta, handle)
    with open(os.path.join(path, "rules.txt"), "w", encoding="utf-8") as handle:
        handle.write("\n".join(rules) + "\n")


@pytest.fixture
def skills_root(tmp_path):
    root = str(tmp_path.parent / f"{tmp_path.name}-skills")      # outside the workspace, as the operator's skills directory is
    _skill(root, "codecwire", ["codecwire"], decisions=[WIRE_MODE])
    return root


def _rel(rel_id=DECISION, *, alternatives=(RED, BLUE), selected=RED, producers=("s1",), consumers=("s2",)):
    return sda._rel(rel_id, alternatives=alternatives, selected=selected, producers=producers, consumers=consumers)


def _codes(plan, required=REQUIRED):
    return [code for code, _ in required_integration_decision_findings(plan, required)]


# ------------------------------------------------------------------------------------------------- the skill owns the declaration

def test_a_wellformed_declaration_parses_and_every_malformed_one_is_refused_whole():
    decisions, error = parse_integration_decisions([WIRE_MODE])
    assert error is None and [d.id for d in decisions] == ["wire-mode"]
    assert [(a.id, a.summary) for a in decisions[0].alternatives] == [(RED, RED_SUMMARY), (BLUE, BLUE_SUMMARY)]
    assert parse_integration_decisions(None) == ([], None)

    def broken(**changes):
        return [WIRE_MODE, {**WIRE_MODE, "id": "second", **changes}]       # a good entry first: nothing of it survives either

    for case in (
        "not a list",
        [WIRE_MODE, WIRE_MODE],                                             # one id declared twice
        broken(id=""), broken(id="a:b"), broken(id=" padded "),
        broken(alternatives=[{"id": RED, "summary": RED_SUMMARY}]),         # fewer than two
        broken(alternatives=[{"id": RED, "summary": RED_SUMMARY}, {"id": RED, "summary": BLUE_SUMMARY}]),
        broken(alternatives=[{"id": RED, "summary": ""}, {"id": BLUE, "summary": BLUE_SUMMARY}]),
        broken(alternatives=[{"id": "", "summary": RED_SUMMARY}, {"id": BLUE, "summary": BLUE_SUMMARY}]),
        broken(alternatives=[RED, BLUE]),                                   # ids without summaries
        broken(participants=[]), broken(participants=[""]), broken(participants=["/abs/x.py"]),
        broken(participants=["a/../b.py"]), broken(participants=["a\\b.py"]), broken(participants=[7]),
        [{**WIRE_MODE, "extra": 1}],
    ):
        decisions, error = parse_integration_decisions(case)
        assert decisions == [] and error, case


def test_the_loader_reads_the_declaration_only_where_skill_metadata_is_believed(tmp_path, skills_root):
    cfg = sda._config(tmp_path, skills_root)
    engine = SkillEngine.from_config(cfg, workspace_path=sda._workspace(tmp_path))
    engine.discover_and_load()
    loaded = engine.get_skill("codecwire")
    assert [d.id for d in loaded.integration_decisions] == ["wire-mode"] and loaded.integration_decisions_error is None

    inside = tmp_path / "ws" / "skills"                                      # a skill INSIDE the workspace: project-supplied bytes
    _skill(str(inside), "codecwire", ["codecwire"], decisions=[WIRE_MODE])
    project = SkillEngine.from_config(sda._config(tmp_path, str(inside)), workspace_path=sda._workspace(tmp_path))
    project.discover_and_load()
    assert project.get_skill("codecwire").integration_decisions == []       # no new trust level
    assert project.get_skill("codecwire").integration_decisions_error is None


def test_a_malformed_declaration_keeps_the_skill_and_marks_it_never_drops_it(tmp_path):
    root = str(tmp_path.parent / f"{tmp_path.name}-bad")
    _skill(root, "codecwire", ["codecwire"], decisions=[{**WIRE_MODE, "participants": []}])
    engine = SkillEngine.from_config(sda._config(tmp_path, root), workspace_path=sda._workspace(tmp_path))
    engine.discover_and_load()
    loaded = engine.get_skill("codecwire")
    assert loaded.rules == [sda.MENU_RULE]                                   # the skill is still there
    assert loaded.integration_decisions == [] and "participants" in loaded.integration_decisions_error

    found = planning_skill_constraints(sda._config(tmp_path, root), sda._workspace(tmp_path), GOAL)
    assert found.integration_decisions == () and len(found.authority_errors) == 1 and "codecwire" in found.authority_errors[0]


# ------------------------------------------------------------------------------------------------- one rendering, one selection

def test_the_rendered_skill_gives_every_reader_the_ids_and_what_they_mean(tmp_path, skills_root):
    cfg = sda._config(tmp_path, skills_root)
    engine = SkillEngine.from_config(cfg, workspace_path=sda._workspace(tmp_path))
    engine.discover_and_load()
    developer_side = skill_conventions.render_skill_conventions(engine.get_skill("codecwire"), engine, skill_extraction._split_rules_by_verification)
    found = planning_skill_constraints(cfg, sda._workspace(tmp_path), GOAL, skill_engine=engine)
    block, names = found

    assert block == skill_conventions.PLANNING_SKILL_CONSTRAINTS_HEADER + developer_side      # the Planner reads the Developer's rendering
    for text in (f"decision id: {DECISION}", f"alternative id: {RED} = {RED_SUMMARY}", f"alternative id: {BLUE} = {BLUE_SUMMARY}",
                 "participants: exporter.py, importer.py", sda.MENU_RULE):
        assert text in developer_side
    assert names == ["codecwire"] and found == (block, names)                                  # still the pair it always was
    assert list(found.integration_decisions) == REQUIRED and found.authority_errors == ()      # from the same selection


def test_a_skill_that_declares_nothing_is_rendered_and_selected_exactly_as_before(tmp_path):
    root = str(tmp_path.parent / f"{tmp_path.name}-plain")
    _skill(root, "codecwire", ["codecwire"])
    cfg = sda._config(tmp_path, root)
    engine = SkillEngine.from_config(cfg, workspace_path=sda._workspace(tmp_path))
    engine.discover_and_load()
    plain = engine.get_skill("codecwire")

    assert skill_conventions.render_integration_decisions(plain) == ""
    assert "Integration decisions" not in skill_conventions.render_skill_conventions(plain, engine, skill_extraction._split_rules_by_verification)
    found = planning_skill_constraints(cfg, sda._workspace(tmp_path), GOAL, skill_engine=engine)
    assert found.integration_decisions == () and found.authority_errors == ()
    assert "integration_decisions" not in json.dumps(engine.manifest_for(["codecwire"]))       # (the manifest holds a hash only)
    nothing = planning_skill_constraints(cfg, sda._workspace(tmp_path), "Write a haiku")
    assert nothing == ("", []) and nothing.integration_decisions == ()


def test_declaring_a_decision_changes_the_skills_manifest_identity(tmp_path, skills_root):
    plain_root = str(tmp_path.parent / f"{tmp_path.name}-plain")
    _skill(plain_root, "codecwire", ["codecwire"])

    def content_hash(root):
        engine = SkillEngine.from_config(sda._config(tmp_path, root), workspace_path=sda._workspace(tmp_path))
        engine.discover_and_load()
        return engine.manifest_for(["codecwire"])[0]["content_hash"]

    assert content_hash(skills_root) != content_hash(plain_root)


def test_two_skills_keep_their_decisions_apart_and_one_id_declared_twice_is_an_authority_error(tmp_path, skills_root):
    _skill(skills_root, "importkit", ["importer"], decisions=[{**WIRE_MODE, "participants": ["importer.py", "unrelated.py"]}],
           rules=("Importers validate their input.",))
    found = planning_skill_constraints(sda._config(tmp_path, skills_root), sda._workspace(tmp_path), GOAL)
    assert sorted(d["id"] for d in found.integration_decisions) == ["codecwire:wire-mode", "importkit:wire-mode"]
    assert found.authority_errors == ()

    _skill(skills_root, "codecwire", ["codecwire"], decisions=[WIRE_MODE], folder="codecwire-copy")   # a second folder, the same name
    again = planning_skill_constraints(sda._config(tmp_path, skills_root), sda._workspace(tmp_path), GOAL)
    assert any(DECISION in error and "more than one" in error for error in again.authority_errors)


# ------------------------------------------------------------------------------------------------- validation owns "is it recorded"

def test_a_required_decision_recorded_once_over_exactly_its_participants_is_accepted():
    assert _codes(sda._plan(_rel())) == []
    assert _codes(sda._plan(_rel(selected=BLUE, producers=("s2",), consumers=("s1",)))) == []


def test_an_omitted_required_decision_is_refused():
    assert _codes(sda._plan()) == ["INTEGRATION_DECISION_REQUIRED_MISSING"]
    assert _codes(sda._plan(_rel("d1"))) == ["INTEGRATION_DECISION_REQUIRED_MISSING"]          # a decision under another id is not it
    message = required_integration_decision_findings(sda._plan(), REQUIRED)[0][1]
    assert DECISION in message and RED in message and BLUE in message and "'s1', 's2'" in message


def test_alternatives_that_are_not_exactly_the_declared_ids_are_refused():
    for alternatives in ((RED, BLUE, "mode-green"), (RED, "mode-green"), (sda.RED, sda.BLUE), ()):
        assert _codes(sda._plan(_rel(alternatives=alternatives, selected=RED))) == ["INTEGRATION_DECISION_SELECTION_INVALID"], alternatives
    assert _codes(sda._plan(_rel(), _rel())) == ["INTEGRATION_DECISION_SELECTION_INVALID"]     # recorded twice


def test_a_relationship_over_a_subset_or_a_superset_of_the_derived_participants_is_refused():
    with_third = sda._plan(_rel(), extra_units=[sda._unit("s3", "pkg/importer.py")])
    assert decision_participant_subtasks(with_third, ["exporter.py", "*importer.py"]) == ["s1", "s2", "s3"]
    wide = [{**REQUIRED[0], "participants": ["exporter.py", "*importer.py"]}]
    assert _codes(with_third, wide) == ["INTEGRATION_DECISION_REQUIRED_MISSING"]               # the Planner named s1 and s2 only
    named_all = sda._plan(_rel(consumers=("s2", "s3")), extra_units=[sda._unit("s3", "pkg/importer.py")])
    assert _codes(named_all, wide) == []
    extra = sda._plan(_rel(consumers=("s2", "s9")), extra_units=[sda._unit("s9", "unrelated.py")])
    assert _codes(extra) == ["INTEGRATION_DECISION_REQUIRED_MISSING"]                          # s9 plans no participating file


def test_a_decision_whose_participants_reach_one_subtask_requires_nothing():
    one = [{**REQUIRED[0], "participants": ["exporter.py", "missing/*.py"]}]
    assert decision_participant_subtasks(sda._plan(), one[0]["participants"]) == ["s1"]
    assert _codes(sda._plan(), one) == []
    assert _codes(sda._plan(), None) == [] and _codes(sda._plan(), ()) == []


def test_participants_are_matched_on_planned_paths_only_case_sensitively_and_star_crosses_directories():
    plan = sda._plan(extra_units=[sda._unit("s3", "src/main/java/com/example/App.java"), sda._unit("s4", "src/main/resources/app.xml")])
    assert decision_participant_subtasks(plan, ["*App.java"]) == ["s3"]
    assert decision_participant_subtasks(plan, ["*app.java"]) == []                           # case-sensitive
    assert decision_participant_subtasks(plan, ["src/main/resources/*.xml"]) == ["s4"]
    assert decision_participant_subtasks(plan, ["src/*.java", "exporter.py"]) == ["s1", "s3"]  # '*' also matches '/'
    assert decision_participant_subtasks(plan, ["App.java"]) == []                            # the whole path, not a suffix


def test_two_decisions_of_two_skills_are_validated_independently():
    both = [REQUIRED[0], {**REQUIRED[0], "id": "importkit:wire-mode", "skill": "importkit"}]
    assert _codes(sda._plan(_rel()), both) == ["INTEGRATION_DECISION_REQUIRED_MISSING"]        # the second one is still owed
    assert _codes(sda._plan(_rel(), _rel("importkit:wire-mode", selected=BLUE)), both) == []


@pytest.mark.asyncio
async def test_validate_plan_refuses_the_plan_and_accepts_it_once_the_decision_is_recorded(tmp_path):
    ws = sda._workspace(tmp_path)
    missing = await validate_plan(sda._plan(), workspace_path=ws, required_integration_decisions=REQUIRED)
    assert not missing.valid and "INTEGRATION_DECISION_REQUIRED_MISSING" in missing.reason_codes
    recorded = await validate_plan(sda._plan(_rel()), workspace_path=ws, required_integration_decisions=REQUIRED)
    assert recorded.valid, recorded.errors
    outside = await validate_plan(sda._plan(_rel(selected="mode-green")), workspace_path=ws, required_integration_decisions=REQUIRED)
    assert not outside.valid and "INTEGRATION_DECISION_SELECTION_INVALID" in outside.reason_codes       # the existing selection check
    unaffected = await validate_plan(sda._plan(), workspace_path=ws)                                  # no declaration: as before
    assert unaffected.valid, unaffected.errors


def test_the_selected_id_reaches_every_participant_unchanged():
    plan = sda._plan(_rel(selected=BLUE), extra_units=[sda._unit("s9", "unrelated.py")])
    rebuilt = EngineeringPlan.model_validate(json.loads(plan.model_dump_json()))                   # the persisted plan
    for subtask_id in ("s1", "s2"):
        (contract,) = integration_contracts_for(rebuilt, subtask_id)
        assert contract["id"] == DECISION and contract["decision"] == {"alternatives": [RED, BLUE], "selected": BLUE}
    assert integration_contracts_for(rebuilt, "s9") == []


# ------------------------------------------------------------------------------------------------- the enforce run

async def _enforce(tmp_path, skills_root, plans):
    """The real controller and enforce loop. The Planner's parsed answers are ``plans`` in order; validation is the two real decision
    checks only (the rest of validate_plan is not this contract); the Developer is scripted as in the shared-decision file."""
    engine = strict_engine(sda._config(tmp_path, skills_root))
    engine.engineering_triage.classify = AsyncMock(return_value=sda._route())
    engine.planner.run = AsyncMock(return_value="plan")
    engine.planner.max_output_tokens = None
    developer_calls, validations = [], []

    async def developer(**kwargs):
        developer_calls.append(kwargs)
        files = list(kwargs["allowed_write_relpaths"] or [])
        for rel in files:
            path = os.path.join(kwargs["workspace_path"], rel)
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(f"# {rel}\n")
        evidence = [{"type": vm["type"], "tool_name": vm.get("tool_name"), "description": vm["description"], "passed": True}
                    for vm in kwargs.get("required_verification") or []]
        return {"status": "success", "quality_gates_passed": True, "files": files, "verification_results": evidence}

    async def decision_validation(plan, **kwargs):
        found = (integration_decision_findings(plan.integration_relationships)
                 + required_integration_decision_findings(plan, kwargs.get("required_integration_decisions")))
        validations.append({"required": kwargs.get("required_integration_decisions"), "developer_calls_so_far": len(developer_calls),
                            "codes": [code for code, _ in found]})
        return PlanValidationResult(valid=not found, errors=[message for _, message in found], reason_codes=[code for code, _ in found])

    engine.run_generation_workflow = developer
    with patch(f"{C}.parse_planner_structured_output", return_value=(MagicMock(), None)), \
            patch(f"{C}.build_engineering_plan_from_planner_output", side_effect=list(plans)), \
            patch(f"{C}.validate_plan", new=decision_validation), \
            patch(f"{C}.create_git_worktree", side_effect=lambda workspace: workspace):
        result = await WorkflowController(engine).execute(GOAL, str(tmp_path), migration_mode="enforce")
    requests = [call.args[0] for call in engine.planner.run.await_args_list]
    return result, requests, developer_calls, validations


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_enforce_accepts_a_recorded_decision_and_both_developers_carry_the_same_selected_id(tmp_path, skills_root):
    _result, requests, developer_calls, validations = await _enforce(
        tmp_path, skills_root, [sda._plan(_rel(), extra_units=[sda._unit("s9", "unrelated.py")])])

    assert len(requests) == 1 and f"decision id: {DECISION}" in requests[0] and f"alternative id: {RED} = {RED_SUMMARY}" in requests[0]
    assert validations[0]["required"] == tuple(REQUIRED) and validations[0]["codes"] == []
    # PLANNER-REQUIRED-DECISION-SURFACE-001: the decisions validation will demand are stated, from the same records, ahead of the skill text.
    surfaced = skill_conventions.render_required_integration_decisions(validations[0]["required"])
    assert surfaced and surfaced in requests[0] and f"alternatives: {RED}, {BLUE}" in surfaced
    assert requests[0].index(surfaced) < requests[0].index(skill_conventions.PLANNING_SKILL_CONSTRAINTS_HEADER)
    context = {call["current_subtask_id"]: call["supplementary_context"] for call in developer_calls}
    assert set(context) == {"s1", "s2", "s9"}
    for subtask_id in ("s1", "s2"):
        assert f'"id": "{DECISION}"' in context[subtask_id] and f'"selected": "{RED}"' in context[subtask_id]
    assert "integration_contracts" not in context["s9"]


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_enforce_refuses_an_omitted_decision_before_any_developer_and_the_planner_repairs_it(tmp_path, skills_root):
    _result, requests, developer_calls, validations = await _enforce(tmp_path, skills_root, [sda._plan(), sda._plan(_rel(selected=BLUE))])

    assert validations[0]["codes"] == ["INTEGRATION_DECISION_REQUIRED_MISSING"] and validations[0]["developer_calls_so_far"] == 0
    assert len(requests) == 2                                                    # the existing repair round, nothing new
    assert DECISION in requests[1] and "is exactly the decision id given in the error" in requests[1]
    assert f"decision id: {DECISION}" in requests[1]                             # the repair round is given the same skill text
    assert validations[1]["codes"] == [] and validations[1]["developer_calls_so_far"] == 0
    context = {call["current_subtask_id"]: call["supplementary_context"] for call in developer_calls}
    assert set(context) == {"s1", "s2"} and all(f'"selected": "{BLUE}"' in text for text in context.values())


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_enforce_never_executes_a_plan_whose_decision_stays_omitted(tmp_path, skills_root):
    result, requests, developer_calls, validations = await _enforce(tmp_path, skills_root, [sda._plan()] * 6)

    assert developer_calls == [] and len(requests) >= 2
    assert all(entry["codes"] == ["INTEGRATION_DECISION_REQUIRED_MISSING"] for entry in validations)
    assert "INTEGRATION_DECISION_REQUIRED_MISSING" in json.dumps(getattr(result, "legacy_result", result), default=str)


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_enforce_stops_before_the_planner_when_an_applicable_skills_decision_metadata_is_unusable(tmp_path):
    root = str(tmp_path.parent / f"{tmp_path.name}-bad")
    _skill(root, "codecwire", ["codecwire"], decisions=[{**WIRE_MODE, "alternatives": [{"id": RED, "summary": RED_SUMMARY}]}])
    result, requests, developer_calls, validations = await _enforce(tmp_path, root, [sda._plan(_rel())])

    assert requests == [] and validations == [] and developer_calls == []        # no Planner answer could repair this
    assert enforce_loop.SKILL_INTEGRATION_DECISIONS_INVALID in json.dumps(getattr(result, "legacy_result", result), default=str)


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_enforce_passes_validation_what_it_always_passed_when_no_skill_declares_a_decision(tmp_path):
    root = str(tmp_path.parent / f"{tmp_path.name}-plain")
    _skill(root, "codecwire", ["codecwire"])
    _result, requests, developer_calls, validations = await _enforce(tmp_path, root, [sda._plan()])

    assert len(requests) == 1 and "Integration decisions" not in requests[0] and "REQUIRED INTEGRATION DECISIONS" not in requests[0]
    assert validations[0]["required"] is None                                    # the keyword is not even passed
    assert {call["current_subtask_id"] for call in developer_calls} == {"s1", "s2"}


def test_every_plan_validation_of_the_enforce_loop_receives_the_declared_decisions():
    """A recovery revision is validated by the same call shape: none of the loop's validate_plan calls may omit the requirements, so a
    revised plan cannot drop a required decision. (The revision paths themselves are not driven here.)"""
    source = inspect.getsource(enforce_loop)
    calls = source.split("await deps.validate_plan(")[1:]
    assert len(calls) == 4
    for call in calls:
        assert "**decision_requirements," in call[:400]


def test_nothing_in_the_owning_code_names_a_product_or_a_bean():
    for owner in (parse_integration_decisions, skill_module.SkillIntegrationDecision, skill_conventions.render_integration_decisions,
                  skill_conventions.canonical_decision_id, skill_extraction.planning_skill_constraints,
                  skill_extraction.PlanningSkillConstraints, plan_validation.decision_participant_subtasks,
                  plan_validation.required_integration_decision_findings):
        text = inspect.getsource(owner).lower()
        assert "ignite" not in text and "spring" not in text and "bean" not in text, owner
    repair = inspect.getsource(planner_repair)
    assert "ignite" not in repair[repair.index("INTEGRATION_DECISION_REQUIRED_MISSING"):][:900].lower()


# ------------------------------------------------------------------------------------------------- the shipped skill that needed it

def test_the_shipped_skill_that_runs_8_and_9_used_declares_its_start_up_decision_over_the_two_units_that_disagreed():
    folder = Path(__file__).resolve().parents[1] / "skills" / "ignite-java17"
    decisions, error = parse_integration_decisions(yaml.safe_load((folder / "skill.yaml").read_text(encoding="utf-8")).get("integration_decisions"))
    assert error is None and [d.id for d in decisions] == ["spring-xml-startup-mechanism"]
    assert [a.id for a in decisions[0].alternatives] == ["direct-ignition-start", "spring-managed-ignite-bean"]

    def unit(sid, path, depends_on=()):
        return sda._unit(sid, path, depends_on)

    run9 = EngineeringPlan(plan_id="run9", kind=ChangeKind.TASK, subtasks=[
        unit("s1", "pom.xml"), unit("s2", "src/main/java/com/example/Protocol.java", ["s1"]),
        unit("s3", "src/main/java/com/example/ProtocolParser.java", ["s2"]), unit("s4", "src/main/resources/ignite-config.xml", ["s1"]),
        unit("s5", "src/main/java/com/example/App.java", ["s3", "s4"]),
        unit("s6", "src/test/java/com/example/ProtocolParserTest.java", ["s3"])])
    assert decision_participant_subtasks(run9, decisions[0].participants) == ["s4", "s5"]
    required = [{"id": "ignite-java17:spring-xml-startup-mechanism", "alternatives": [a.id for a in decisions[0].alternatives],
                 "participants": decisions[0].participants, "skill": "ignite-java17"}]
    assert _codes(run9, required) == ["INTEGRATION_DECISION_REQUIRED_MISSING"]                 # the plan both runs were given



# ------------------------------------------------------------------------------------------------- SKILL-INTEGRATION-DECISION-PARTICIPANTS-001
# Live (Scenario C, 2026-12-03, run 20261203T102036-47376f88, release d3b2b7b): the Planner planned App.java in two units (s5, s7) and, on the
# repair round, recorded the shipped skill's decision with the right id, alternatives and selection but named s4 and s5 only; the third
# answer was byte-identical and planning failed (INTEGRATION_DECISION_REQUIRED_MISSING, PLAN_REPAIR_NON_CONVERGENCE) before any unit ran.
# The fixtures are the three sealed Planner answers of that run (content digests a7534441..., d6879abb... twice).
LIVE_C = Path(__file__).parent / "fixtures" / "scenario_c_live_20261203"
SHIPPED_SKILLS = str(Path(__file__).resolve().parents[1] / "skills")
C_DECISION = "ignite-java17:spring-xml-startup-mechanism"


def _live_plan(call):
    from kriya.agents.contracts import parse_planner_structured_output
    from kriya.workflow.plan_schema import build_engineering_plan_from_planner_output

    out, issue = parse_planner_structured_output((LIVE_C / f"planner_call{call}.json").read_text(encoding="utf-8"))
    assert issue is None
    return build_engineering_plan_from_planner_output(out, plan_id="clive", kind=ChangeKind.TASK)


def _shipped_required(tmp_path):
    """What the enforce loop derives: the applicable shipped skill's declared decisions for the Scenario C goal (the real selection)."""
    workspace = tmp_path / "ws-c"
    workspace.mkdir(exist_ok=True)
    constraints = planning_skill_constraints(sda._config(tmp_path, SHIPPED_SKILLS), str(workspace),
                                             (LIVE_C / "goal.md").read_text(encoding="utf-8"))
    return tuple(constraints.integration_decisions), str(workspace)


def _relationship(plan, rel_id=C_DECISION):
    [rel] = [rel for rel in plan.integration_relationships if rel.id == rel_id]
    return rel


def test_the_sealed_live_answers_are_the_failure_the_participant_derivation_explains(tmp_path):
    required, _ = _shipped_required(tmp_path)
    assert [d["id"] for d in required] == [C_DECISION]
    first, second = _live_plan(1), _live_plan(2)
    assert (LIVE_C / "planner_call2.json").read_bytes() == (LIVE_C / "planner_call3.json").read_bytes()
    assert decision_participant_subtasks(second, required[0]["participants"]) == ["s4", "s5", "s7"]
    assert [p.path for p in second.subtask_by_id("s5").planned_files] == [p.path for p in second.subtask_by_id("s7").planned_files] == [
        "src/main/java/com/example/App.java"]
    assert _codes(first, required) == ["INTEGRATION_DECISION_REQUIRED_MISSING"]          # no decision recorded at all
    assert _codes(second, required) == ["INTEGRATION_DECISION_REQUIRED_MISSING"]         # recorded, over s4/s5 only
    rel = _relationship(second)
    assert rel.selected_alternative == "direct-ignition-start" and integration_decision_findings([rel]) == []


def test_the_derived_membership_is_completed_and_nothing_the_planner_chose_changes(tmp_path):
    required, _ = _shipped_required(tmp_path)
    second = _live_plan(2)
    normalized, [record] = normalize_integration_decision_participants(second, required)
    rel = _relationship(normalized)
    assert (rel.producer_subtask_ids, rel.consumer_subtask_ids) == (["s4", "s5"], ["s5", "s7"])   # s7 is downstream of both producers
    assert record == {"reason_code": INTEGRATION_DECISION_PARTICIPANTS_NORMALIZED, "decision_id": C_DECISION, "skill": "ignite-java17",
                      "selected_alternative": "direct-ignition-start", "derived_participants": ["s4", "s5", "s7"],
                      "before": {"producers": ["s4", "s5"], "consumers": ["s5"]},
                      "after": {"producers": ["s4", "s5"], "consumers": ["s5", "s7"]}}
    assert _codes(normalized, required) == []
    before, after = second.model_dump(mode="json"), normalized.model_dump(mode="json")
    assert before["subtasks"] == after["subtasks"] and before["global_invariants"] == after["global_invariants"]
    untouched = ("id", "kind", "alternatives", "selected_alternative", "relationship_statement", "participating_artifacts",
                 "acceptance_condition")
    assert {k: before["integration_relationships"][0][k] for k in untouched} == {k: after["integration_relationships"][0][k] for k in untouched}
    assert normalize_integration_decision_participants(normalized, required) == (normalized, [])   # idempotent


@pytest.mark.asyncio
async def test_the_full_validator_admits_the_normalized_second_answer_and_still_refuses_the_first(tmp_path):
    """The live admission order (parse -> build -> canonicalize -> ... -> normalize -> validate_plan with the run's declared decisions):
    the FULL validator, not only the decision checks. Answer 1 still needs the Planner's repair; answer 2 is admitted, so answer 3 (the
    identical repeat) is never needed."""
    from kriya.workflow.plan_normalization import (
        coalesce_same_file_owners,
        derive_verification_contracts,
        scope_verification_to_requirements,
    )
    from kriya.workflow.plan_validation import canonicalize_planned_file_actions
    from kriya.workflow.static_checks import derive_stack_contract
    from kriya.workflow.workflow_controller import goal_requires_runtime_behavior

    required, workspace = _shipped_required(tmp_path)
    goal = (LIVE_C / "goal.md").read_text(encoding="utf-8")
    codes = {}
    for call in (1, 2):
        plan, _ = canonicalize_planned_file_actions(_live_plan(call), workspace)
        plan, _ = coalesce_same_file_owners(plan)
        plan, _ = derive_verification_contracts(plan)
        plan, _ = scope_verification_to_requirements(plan, goal_requires_runtime_behavior(goal))
        plan, records = normalize_integration_decision_participants(plan, required)
        result = await validate_plan(plan, workspace_path=workspace, required_integration_decisions=required,
                                     require_model_planned_files=True, require_semantic_contracts=True,
                                     runtime_verification_required=goal_requires_runtime_behavior(goal),
                                     stack_contract=derive_stack_contract(goal))
        codes[call] = (sorted(set(result.reason_codes)), len(records))
    assert codes[1] == (["INTEGRATION_DECISION_REQUIRED_MISSING"], 0)
    assert codes[2] == ([], 1)


def _ordered(*units):
    return EngineeringPlan(plan_id="p", kind=ChangeKind.TASK, subtasks=list(units))


def _wide_plan(rel):
    """s1 exporter <- s2 importer <- s3 importer again (the live shape: one participating file planned in two ordered units)."""
    plan = sda._plan(rel, extra_units=[sda._unit("s3", "pkg/importer.py", ["s2"])])
    return plan, [{**REQUIRED[0], "participants": ["exporter.py", "*importer.py"]}]


def test_only_a_membership_mismatch_is_normalized_every_other_defect_is_left_for_the_planners_repair():
    plan, wide = _wide_plan(_rel())
    normalized, [record] = normalize_integration_decision_participants(plan, wide)
    assert record["after"] == {"producers": ["s1"], "consumers": ["s2", "s3"]} and _codes(normalized, wide) == []
    refused = {
        "absent": sda._plan(extra_units=[sda._unit("s3", "pkg/importer.py", ["s2"])]),
        "wrong id": _wide_plan(_rel("codecwire:other"))[0],
        "duplicate": sda._plan(_rel(), _rel(), extra_units=[sda._unit("s3", "pkg/importer.py", ["s2"])]),
        "alternatives": _wide_plan(_rel(alternatives=(RED, "mode-green")))[0],
        "extra alternative": _wide_plan(_rel(alternatives=(RED, BLUE, "mode-green")))[0],
        "no selection": _wide_plan(_rel(selected=""))[0],
        "selection outside": _wide_plan(_rel(selected="mode-green"))[0],
        "unknown unit": _wide_plan(_rel(consumers=("s2", "s99")))[0],
    }
    for name, bad in refused.items():
        unchanged, records = normalize_integration_decision_participants(bad, wide)
        assert records == [] and unchanged is bad, name
        assert _codes(bad, wide), name                                                     # still refused, exactly as before


def test_a_missing_participant_is_placed_whatever_its_order_because_a_decision_record_has_no_ordering():
    # SKILL-DECISION-RECORD-001: s3 plans a participating file and is ordered after neither unit - it is still a participant, and the
    # decision record (no ordering rule) is admitted; before, no "ordering-consistent role" existed and the plan went to repair.
    plan = sda._plan(_rel(), extra_units=[sda._unit("s3", "pkg/importer.py")])
    wide = [{**REQUIRED[0], "participants": ["exporter.py", "*importer.py"]}]
    normalized, [record] = normalize_integration_decision_participants(plan, wide)
    assert record["after"] == {"producers": ["s1"], "consumers": ["s2", "s3"]} and _codes(normalized, wide) == []
    assert plan_validation.skill_decision_record_ids(normalized, wide) == {DECISION}


def test_a_named_non_participant_is_removed_and_an_exact_or_unbound_decision_is_left_alone():
    extra = sda._plan(_rel(consumers=("s2", "s9")), extra_units=[sda._unit("s9", "unrelated.py", ["s1"])])
    normalized, [record] = normalize_integration_decision_participants(extra, REQUIRED)
    assert record["after"] == {"producers": ["s1"], "consumers": ["s2"]} and _codes(normalized, REQUIRED) == []
    exact = sda._plan(_rel())
    assert normalize_integration_decision_participants(exact, REQUIRED) == (exact, [])
    one = [{**REQUIRED[0], "participants": ["exporter.py", "missing/*.py"]}]
    assert normalize_integration_decision_participants(exact, one) == (exact, [])
    # a decision that binds ONE subtask requires nothing - its relationship is never rewritten, even into a self-relationship
    self_named = sda._plan(_rel(producers=("s1", "s2"), consumers=("s1",)))
    assert normalize_integration_decision_participants(self_named, one) == (self_named, [])
    assert normalize_integration_decision_participants(exact, None) == (exact, []) == normalize_integration_decision_participants(exact, ())


def test_every_plan_the_enforce_loop_validates_is_normalized_first():
    """Admission and each deterministic recovery revision: the derived membership follows the plan validate_plan judges."""
    source = inspect.getsource(enforce_loop)
    calls = source.split("await deps.validate_plan(")
    assert len(calls) == 5
    assert "plan, decision_participants = deps.normalize_integration_decision_participants(plan, required_decisions)" in calls[0][-4000:]
    for before, name in zip(calls[1:4], ("prerequisite_revision", "gap_revision", "revised_plan"), strict=True):
        assert f"{name} = _normalized_revision({name}," in before[-600:], name


async def _enforce_live(tmp_path, answers, *, normalizer=None):
    """The real controller and enforce loop over the sealed Planner answers: REAL parse, build and normalization; validation is the two
    real decision checks (the full validator is exercised above); the Developer is scripted."""
    engine = strict_engine(sda._config(tmp_path, SHIPPED_SKILLS))
    engine.engineering_triage.classify = AsyncMock(return_value=sda._route())
    engine.planner.run = AsyncMock(side_effect=[(LIVE_C / f"planner_call{call}.json").read_text(encoding="utf-8") for call in answers])
    engine.planner.max_output_tokens = None
    developer_calls, validations = [], []

    async def developer(**kwargs):
        developer_calls.append(kwargs)
        files = list(kwargs["allowed_write_relpaths"] or [])
        for rel in files:
            path = os.path.join(kwargs["workspace_path"], rel)
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(f"// {rel}\n")
        evidence = [{"type": vm["type"], "tool_name": vm.get("tool_name"), "description": vm["description"], "passed": True}
                    for vm in kwargs.get("required_verification") or []]
        return {"status": "success", "quality_gates_passed": True, "files": files, "verification_results": evidence}

    async def decision_validation(plan, **kwargs):
        found = (integration_decision_findings(plan.integration_relationships)
                 + required_integration_decision_findings(plan, kwargs.get("required_integration_decisions")))
        validations.append({"codes": [code for code, _ in found], "developer_calls_so_far": len(developer_calls), "plan": plan})
        return PlanValidationResult(valid=not found, errors=[message for _, message in found], reason_codes=[code for code, _ in found])

    engine.run_generation_workflow = developer
    patches = [patch(f"{C}.validate_plan", new=decision_validation), patch(f"{C}.create_git_worktree", side_effect=lambda workspace: workspace)]
    if normalizer is not None:
        patches.append(patch(f"{C}.normalize_integration_decision_participants", new=normalizer))
    with patches[0], patches[1], (patches[2] if len(patches) > 2 else patch.dict(os.environ, {})):
        # knowledge_risk_confirmed: KnowledgeGuard is not this contract (the live desktop run passed it with the shipped skill's coverage)
        result = await WorkflowController(engine).execute((LIVE_C / "goal.md").read_text(encoding="utf-8"), str(tmp_path),
                                                          migration_mode="enforce", knowledge_risk_confirmed=True)
    return result, engine.planner.run.await_count, developer_calls, validations


def _ledger(tmp_path, kind):
    from kriya.control.persistence import decision_ledger_path
    with open(decision_ledger_path(str(tmp_path)), encoding="utf-8") as handle:
        return [row for row in (json.loads(line) for line in handle if line.strip()) if row["type"] == kind]


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_enforce_replay_of_the_live_answers_admits_answer_two_and_every_participant_carries_the_one_selection(tmp_path):
    _result, planner_calls, developer_calls, validations = await _enforce_live(tmp_path, (1, 2, 3))

    assert planner_calls == 2                                                          # answer 3 is never needed
    assert [v["codes"] for v in validations[:2]] == [["INTEGRATION_DECISION_REQUIRED_MISSING"], []]
    assert validations[1]["developer_calls_so_far"] == 0                               # admitted before any Developer
    [normalized] = [row for row in _ledger(tmp_path, "structured_plan_normalized") if row.get("integration_decision_participants")]
    [record] = normalized["integration_decision_participants"]
    assert record["after"] == {"producers": ["s4", "s5"], "consumers": ["s5", "s7"]} and normalized["repair_attempt"] == 1
    # identity: the plan validate_plan admitted is the plan persisted and scheduled
    admitted = validations[1]["plan"]
    from kriya.control.persistence import load_approved_plan
    document = load_approved_plan(str(tmp_path), validations[1]["plan"].plan_id)
    persisted = {rel["id"]: rel for rel in document["plan"]["integration_relationships"]}[C_DECISION]
    assert (persisted["producer_subtask_ids"], persisted["consumer_subtask_ids"]) == (["s4", "s5"], ["s5", "s7"])
    assert _relationship(admitted).model_dump(mode="json") == persisted
    contexts = {call["current_subtask_id"]: call["supplementary_context"] for call in developer_calls}
    for unit in ("s4", "s5", "s7"):
        assert f'"id": "{C_DECISION}"' in contexts[unit] and '"selected": "direct-ignition-start"' in contexts[unit], unit
    assert "integration_contracts" not in contexts["s2"]


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_mutant_without_the_normalization_reproduces_the_live_planning_failure(tmp_path):
    result, planner_calls, developer_calls, validations = await _enforce_live(
        tmp_path, (1, 2, 3), normalizer=lambda plan, required: (plan, []))

    assert developer_calls == [] and planner_calls == 3
    assert [v["codes"] for v in validations] == [["INTEGRATION_DECISION_REQUIRED_MISSING"]] * 3
    text = json.dumps(getattr(result, "legacy_result", result), default=str)
    assert "INTEGRATION_DECISION_REQUIRED_MISSING" in text and "PLAN_REPAIR_NON_CONVERGENCE" in text


# ------------------------------------------------------------------------------------------------- PLANNER-REQUIRED-DECISION-SURFACE-001
# Live (QpidSpringJmsProtocol, 2026-12-11, run 20261211T095325-cf961d66, app 0.0.18 / backend e8e460f): the first Planner answer had no
# integration_relationships key and planned pom.xml in the last unit; validation refused it with exactly
# ['SEMANTIC_DEPENDENCY_EDGE_CONFLICT', 'INTEGRATION_DECISION_REQUIRED_MISSING']. Fixtures are the sealed answer (content digest cb630609...)
# and the goal (launch-record goal digest bb4ad60b...), extracted verbatim from the run's attempt evidence.
LIVE_Q = Path(__file__).parent / "fixtures" / "plan_replay_qpid_20261211"


@pytest.mark.asyncio
async def test_the_recorded_first_plan_of_2026_12_11_is_still_refused_exactly_as_live_and_its_decision_is_surfaced(tmp_path):
    """The request change must not touch the authority: the unchanged validator still refuses the recorded answer with the live codes, and
    the block the Planner is now given names exactly the decision that refusal is about."""
    import hashlib

    from kriya.agents.contracts import parse_planner_structured_output
    from kriya.workflow.plan_normalization import coalesce_same_file_owners
    from kriya.workflow.plan_schema import build_engineering_plan_from_planner_output
    from kriya.workflow.plan_validation import canonicalize_planned_file_actions

    answer, goal = (LIVE_Q / "planner_attempt0.json").read_text(encoding="utf-8"), (LIVE_Q / "goal.md").read_text(encoding="utf-8")
    assert hashlib.sha256(answer.encode()).hexdigest().startswith("cb6306094b3313d2"), "the sealed answer was altered"
    assert hashlib.sha256(goal.encode()).hexdigest().startswith("bb4ad60ba447580907e4"), "the sealed goal was altered"
    workspace = tmp_path / "ws-q"
    workspace.mkdir()
    required = tuple(planning_skill_constraints(sda._config(tmp_path, SHIPPED_SKILLS), str(workspace), goal).integration_decisions)
    assert [decision["id"] for decision in required] == [C_DECISION]
    output, issue = parse_planner_structured_output(answer)
    assert issue is None
    plan = build_engineering_plan_from_planner_output(output, plan_id="qlive", kind=ChangeKind.TASK)
    plan, _ = canonicalize_planned_file_actions(plan, str(workspace))
    plan, _ = coalesce_same_file_owners(plan)
    result = await validate_plan(plan, workspace_path=str(workspace), required_integration_decisions=required)
    assert result.valid is False
    assert sorted(set(result.reason_codes)) == ["INTEGRATION_DECISION_REQUIRED_MISSING", "SEMANTIC_DEPENDENCY_EDGE_CONFLICT"]
    surfaced = skill_conventions.render_required_integration_decisions(required)
    assert f"decision id: {C_DECISION} (skill: ignite-java17); alternatives: {', '.join(required[0]['alternatives'])}" in surfaced
    assert f"participants: {', '.join(required[0]['participants'])}" in surfaced
    assert skill_conventions.render_required_integration_decisions(()) == ""


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_the_live_2026_12_11_planner_answers_now_get_through_the_real_planning_loop(tmp_path):
    """Live run 20261211T095325-cf961d66 ended PLANNING_ERROR after two repair rounds (answers: decision missing + pom.xml cycle; decision
    record without alternatives/selection + roles in both lists + the asked-for cycle fix refused as SEMANTIC_CONTRACT_REGRESSION_REJECTED;
    the same record again). The REAL controller, enforce loop, normalization and FULL validate_plan over the three sealed answers: planning is
    admitted on the first repair answer, before any Developer, with the Planner's own stated choice as the selection."""
    goal = (LIVE_Q / "goal.md").read_text(encoding="utf-8")
    engine = strict_engine(sda._config(tmp_path, SHIPPED_SKILLS))
    engine.engineering_triage.classify = AsyncMock(return_value=sda._route())
    engine.engineering_triage.recompute_from_files = AsyncMock(side_effect=lambda route, **_kwargs: route)
    engine.planner.run = AsyncMock(side_effect=[(LIVE_Q / f"planner_attempt{n}.json").read_text(encoding="utf-8") for n in range(3)])
    engine.planner.max_output_tokens = None
    developer_calls = []

    async def developer(**kwargs):
        developer_calls.append(kwargs)
        return {"status": "failure", "quality_gates_passed": False, "files": [], "verification_results": []}

    engine.run_generation_workflow = developer
    with patch(f"{C}.create_git_worktree", side_effect=lambda workspace: workspace):
        await WorkflowController(engine).execute(goal, str(tmp_path), migration_mode="enforce", knowledge_risk_confirmed=True)
    validations = _ledger(tmp_path, "structured_plan_validation")
    assert [row["valid"] for row in validations][:2] == [False, True] and engine.planner.run.await_count == 2
    [completed] = [record for row in _ledger(tmp_path, "structured_plan_normalized")
                   for record in row.get("integration_decision_participants") or []
                   if record["reason_code"] == "PLAN_INTEGRATION_DECISION_RECORD_COMPLETED"]
    assert completed["after"]["selected_alternative"] == "direct-ignition-start"
    assert "roles" not in completed                                       # SKILL-DECISION-RECORD-001: the split is never rewritten
    assert developer_calls, "the admitted plan reached the Developer"


# --------------------------------------------------------------------------- SKILL-DECISION-RECORD-001: a decision is not an artifact edge
# Live run 20261211T122546-0f20c60b (Kriya-0.0.21, backend 63f9f21) ended PLANNING_ERROR: all three Planner answers recorded the Ignite
# start-up decision with a valid selection over the derived units s4/s6 but named the later unit (s6) the producer; the artifact rule
# "providers upstream" refused each as PLANNED_ARTIFACT_PROVIDER_NOT_UPSTREAM. Fixtures: the three sealed answers (content digests
# a68ac5b8..., 02f6651f... twice) and the goal (launch-record goal digest 57c0f72d...), extracted verbatim from the run's attempt evidence.
LIVE_Q2 = Path(__file__).parent / "fixtures" / "plan_replay_qpid_20261211_122546"


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_the_live_122546_answers_are_admitted_on_the_first_repair_with_only_the_genuine_verification_defect_refused(tmp_path):
    """REAL controller, enforce loop, normalization and FULL validate_plan over the sealed answers: answer 0 is refused for its genuine
    s5 judgment-only verification ALONE; answer 1 (which fixed it) is admitted, with no file-reference obligation for the decision."""
    import hashlib

    goal = (LIVE_Q2 / "goal.md").read_text(encoding="utf-8")
    assert hashlib.sha256(goal.encode()).hexdigest().startswith("57c0f72d1c9799f8fe85"), "the sealed goal was altered"
    answers = [(LIVE_Q2 / f"planner_attempt{n}.json").read_text(encoding="utf-8") for n in range(3)]
    assert [hashlib.sha256(a.encode()).hexdigest()[:16] for a in answers] == ["a68ac5b8e065898a", "02f6651f0647dcc0", "02f6651f0647dcc0"]
    engine = strict_engine(sda._config(tmp_path, SHIPPED_SKILLS))
    engine.engineering_triage.classify = AsyncMock(return_value=sda._route())
    engine.engineering_triage.recompute_from_files = AsyncMock(side_effect=lambda route, **_kwargs: route)
    engine.planner.run = AsyncMock(side_effect=answers)
    engine.planner.max_output_tokens = None
    developer_calls = []

    async def developer(**kwargs):
        developer_calls.append(kwargs)
        return {"status": "failure", "quality_gates_passed": False, "files": [], "verification_results": []}

    engine.run_generation_workflow = developer
    with patch(f"{C}.create_git_worktree", side_effect=lambda workspace: workspace):
        await WorkflowController(engine).execute(goal, str(tmp_path), migration_mode="enforce", knowledge_risk_confirmed=True)
    validations = _ledger(tmp_path, "structured_plan_validation")
    assert [row["valid"] for row in validations][:2] == [False, True] and engine.planner.run.await_count == 2
    assert validations[0]["reason_codes"] == ["VERIFICATION_EVIDENCE_PATH_MISSING"]
    assert developer_calls, "the admitted plan reached the Developer"
    # the admitted, persisted plan hands the selection to BOTH participating units' Developers
    from kriya.control.persistence import approved_plan_path

    [plan_file] = Path(approved_plan_path(str(tmp_path), "p")).parent.glob("*.json")
    plan = EngineeringPlan.model_validate(json.loads(plan_file.read_text(encoding="utf-8"))["plan"])
    for unit in ("s4", "s6"):
        [contract] = [c for c in integration_contracts_for(plan, unit) if c["id"] == C_DECISION]
        assert contract["decision"]["selected"] == "direct-ignition-start", unit


@pytest.mark.asyncio
async def test_only_an_authoritative_decision_record_skips_the_artifact_rules_and_its_stale_obligation_is_retired(tmp_path):
    from kriya.workflow.obligations import ObligationLedger

    ws = sda._workspace(tmp_path)
    backwards = _rel(producers=("s2",), consumers=("s1",))                     # s2 depends on s1: the live shape
    admitted = await validate_plan(sda._plan(backwards), workspace_path=ws, required_integration_decisions=REQUIRED)
    assert admitted.valid, admitted.errors
    refused = {
        "ordinary artifact edge": (sda._rel("ir1", alternatives=(), selected="", producers=("s2",), consumers=("s1",)), REQUIRED),
        "decision-shaped, not declared": (sda._rel("made-up", producers=("s2",), consumers=("s1",)), REQUIRED),
        "declared, no applicable skill": (backwards, None),
        "declared, alternatives not the skill's": (_rel(alternatives=(RED, "mode-green"), producers=("s2",), consumers=("s1",)), REQUIRED),
    }
    for name, (rel, required) in refused.items():
        result = await validate_plan(sda._plan(rel), workspace_path=ws, required_integration_decisions=required)
        assert "PLANNED_ARTIFACT_PROVIDER_NOT_UPSTREAM" in result.reason_codes, name
    # an earlier draft recorded the decision partially (an artifact edge, obligation seeded); the repaired record retires it
    ledger = ObligationLedger()
    partial = _rel(alternatives=(RED, "mode-green"))
    await validate_plan(sda._plan(partial), workspace_path=ws, required_integration_decisions=REQUIRED, obligation_ledger=ledger)
    assert ledger.current(f"plan.integration.{DECISION}").terminal_required is True
    await validate_plan(sda._plan(backwards), workspace_path=ws, required_integration_decisions=REQUIRED, obligation_ledger=ledger)
    assert ledger.current(f"plan.integration.{DECISION}").terminal_required is False

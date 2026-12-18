"""GOAL-MARKDOWN-SEGMENTATION-001 + DEV-ENTRY-RUN-UNVERIFIED-001 (owner GO 2026-12-08).

Recorded reproducer: desktop run 20261207T140750-463bc63f (Kriya 0.0.12, runtime_profile production, no verification
authority) refused a 5745-char Markdown goal before any model call: VERIFICATION_AUTHORITY_REQUIRED for 101 of 103 statements,
heading fragments ("## 1.", "Application requirements") among them. The raw goal is not stored by Kriya; the fixture is rebuilt
from the recorded statements and is accepted only because the pre-fix segmenter turns it into exactly the 103 recorded texts
(``recorded_statements_before.json``, asserted below against the pre-fix behaviour's own output shape).

Proven here:
  1. Markdown headings are whole statements with a heading origin, decided NON_CLAIM; a lead-in carries into its list items;
     every recorded obligation text is still present; a plain goal's identity is unchanged.
  2. Production seals run_unverified: the real WorkflowController admits the recorded goal and reaches the Planner, while an
     explicit "block" still refuses it before the Planner (VERIFICATION_AUTHORITY_REQUIRED).
  3. Terminal truth (requirements.blocking_requirements, the one owner): under run_unverified an UNVERIFIED or UNKNOWN
     requirement blocks success; the legacy record policy (non-production only) does not; production refuses record.
"""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kriya.config import AppConfig
from kriya.config.resolution import production_sealed_value_satisfied, runtime_profile_preset_fields
from kriya.workflow.obligations import ObligationLedger
from kriya.workflow.requirement_scopes import statement_scope
from kriya.workflow.requirements import (
    ORIGIN_HEADING,
    ORIGIN_LIST_ITEM,
    VERIFICATION_AUTHORITY_REQUIRED,
    RequirementOutcome,
    blocking_requirements,
    derive_requirements,
    record_requirement_verdicts,
    requirement_outcomes,
    seed_requirement_obligations,
    statement_origins,
)

FIXTURES = Path(__file__).parent / "fixtures" / "dev_entry_run_unverified_001"
RECORDED_GOAL = (FIXTURES / "recorded_markdown_goal.md").read_text()
RECORDED_BEFORE = json.loads((FIXTURES / "recorded_statements_before.json").read_text())


def _non_claims(goal):
    origins = statement_origins(goal)
    return {r.id: r.text for r in derive_requirements(goal).requirements
            if statement_scope(r.id, r.text, origin=origins[r.id], test_files=()).is_non_claim}


# ---------------------------------------------------------------- 1. Markdown goal segmentation
def test_recorded_goal_headings_are_whole_non_claims_and_no_obligation_text_is_lost():
    requirements = derive_requirements(RECORDED_GOAL).requirements
    origins = statement_origins(RECORDED_GOAL)
    texts = [r.text for r in requirements]
    headings = [r.text for r in requirements if origins[r.id] == ORIGIN_HEADING]
    assert len(RECORDED_BEFORE) == 103 and len(requirements) == 88
    assert headings[:3] == ["# Goal: Spring XML + Embedded Qpid JMS + Apache Ignite 2.18.0 Integration",
                            "## 1. Application requirements", "## 2. Protocol.java"] and len(headings) == 10
    assert not any(t in ("## 1.", "Application requirements", "Protocol.java") for t in texts)  # the recorded fragments
    non_claims = _non_claims(RECORDED_GOAL)
    assert set(non_claims.values()) == set(headings) | {"Requirements:"}  # headings + the one bare label, nothing else
    joined = "\n".join(texts)
    assert [t for t in RECORDED_BEFORE if t not in joined] == []  # every recorded statement survives, whole or inside an item


def test_a_lead_in_is_carried_by_each_of_its_list_items_with_their_own_ids():
    requirements = derive_requirements(RECORDED_GOAL).requirements
    origins = statement_origins(RECORDED_GOAL)
    members = [r for r in requirements if r.text.startswith("The class must contain these members: ")]
    assert [r.text.split(": ", 1)[1] for r in members] == [
        "`int protocolVersion`", "`int softwareVersion`", "`int dataLength`", "`long time`", "`byte[] body`"]
    assert {origins[r.id] for r in members} == {ORIGIN_LIST_ITEM}
    assert "The class must contain these members:" not in [r.text for r in requirements]  # not a separate claim any more
    assert not any(_non_claims(RECORDED_GOAL).get(r.id) for r in members)  # the obligations stay claims


@pytest.mark.parametrize("goal, expected", [
    # a bare label lead-in stays its own (non-claim) statement and its items are not prefixed
    ("Requirements:\n- Add a run() function.\n- Return 0.\n", ["Requirements:", "Add a run() function.", "Return 0."]),
    # a lead-in followed by no list is an ordinary statement; a blank line between lead-in and list keeps the relation
    ("Do this:\n\nAnd then stop.\n", ["Do this:", "And then stop."]),
    ("The module must export:\n\n- `run`\n- `stop`\n",
     ["The module must export: `run`", "The module must export: `stop`"]),
    # "#" not followed by a space is not a heading; a plain goal is unchanged
    ("#hashtag is text. Add a run() function.\n", ["#hashtag is text.", "Add a run() function."]),
])
def test_segmentation_negative_and_boundary_controls(goal, expected):
    assert [r.text for r in derive_requirements(goal).requirements] == expected


# ---------------------------------------------------------------- 2. entry policy through the real controller
async def _controller_run(tmp_path, policy, **legacy_kwargs):
    from kriya.workflow import workflow_controller as wc
    from kriya.workflow.plan_schema import ChangeKind
    from kriya.workflow.triage import EngineeringRoute, ExecutionWeight, ImpactVector, RiskClass
    (tmp_path / "README.md").write_text("project\n")
    cfg = AppConfig()
    cfg.autonomy.spec_compliance_enabled = True
    # As the recorded desktop run: production's offline knowledge policy and the bundled Skills. Since KNOWLEDGE-GUARD-NOVELTY-001 (afb3f6e,
    # 2026-12-12) "Spring Framework 5.3.29" is a coordinate no bundled Skill covers, so the guard clears only with the operator's acknowledgement
    # (knowledge_risk_confirmed, as `-y` / the permissive knowledge policy pass it); without it the strict stop below is the valid refusal.
    cfg.knowledge.offline_mode = True
    cfg.paths.skills = str(Path(__file__).resolve().parent.parent / "skills")
    cfg.autonomy.requirement_unknown_policy = policy
    cfg.autonomy.requirement_unverified_policy = policy
    we = MagicMock()
    we.engineering_triage.classify = AsyncMock(return_value=EngineeringRoute(
        kind=ChangeKind.TASK, impact=ImpactVector(), initial_risk_class=RiskClass.LOW,
        current_risk_class=RiskClass.LOW, max_observed_risk_class=RiskClass.LOW, execution_weight=ExecutionWeight.LIGHT))
    we.kernel = SimpleNamespace(config=cfg)
    we.planner.run = AsyncMock(side_effect=RuntimeError("PLANNER_BOUNDARY_REACHED"))  # model-free: stop at the first Planner call
    we.acceptance = None
    try:
        result = await wc.WorkflowController(we).execute(RECORDED_GOAL, str(tmp_path), migration_mode="enforce", **legacy_kwargs)
    except RuntimeError as error:
        assert str(error) == "PLANNER_BOUNDARY_REACHED"
        result = None
    return we, result


def test_production_seals_run_unverified_accepts_block_and_refuses_record():
    for key in (("autonomy", "requirement_unverified_policy"), ("autonomy", "requirement_unknown_policy")):
        assert runtime_profile_preset_fields("production")[key] == "run_unverified"
        assert production_sealed_value_satisfied(key, "block") and production_sealed_value_satisfied(key, "run_unverified")
        assert not production_sealed_value_satisfied(key, "record")  # production never inherits success-with-UNVERIFIED


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_without_the_acknowledgement_the_strict_knowledge_guard_stops_the_recorded_goal_before_the_planner(tmp_path):
    """The valid refusal the two runs below acknowledge: no plan review is offered, so the uncovered Spring coordinate stops the run before
    the Planner (a structural gap: offline, the release date is unknown and no bundled Skill covers it), whatever the requirement policy."""
    we, result = await _controller_run(tmp_path, "run_unverified")
    legacy = result.legacy_result
    assert legacy["status"] == "knowledge_gap" and we.planner.run.await_count == 0
    assert [(g["library"], g["version"], g["release_date"], g["risk_level"]) for g in legacy["gap_report"]["gaps"]] == [
        ("org.springframework:spring-context", "5.3.29", None, "MEDIUM")]
    assert "No verified skill file" in legacy["gap_report"]["gaps"][0]["reason"]


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_run_unverified_admits_the_recorded_goal_and_reaches_the_planner(tmp_path):
    we, result = await _controller_run(tmp_path, "run_unverified", knowledge_risk_confirmed=True)
    assert we.planner.run.await_count == 1, getattr(result, "legacy_result", None)
    assert "Protocol" in str(we.planner.run.await_args)  # the operator's goal reached the Planner


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_explicit_block_still_refuses_the_recorded_goal_before_the_planner(tmp_path):
    we, result = await _controller_run(tmp_path, "block", knowledge_risk_confirmed=True)
    legacy = result.legacy_result
    assert legacy["failure_category"] == "verification_authority_required"
    assert legacy["reason_codes"] == [VERIFICATION_AUTHORITY_REQUIRED] and legacy["quality_gates_passed"] is False
    assert we.planner.run.await_count == 0 and not we.run_generation_workflow.called


# ---------------------------------------------------------------- 3. terminal truth (the one owner)
def _ledger_with(outcome, requirements):
    """UNVERIFIED: a model "satisfied" claim (never proof, FS-1B); UNKNOWN: no verdict recorded at all."""
    ledger = ObligationLedger()
    seed_requirement_obligations(ledger, requirements)
    if outcome is RequirementOutcome.UNVERIFIED:
        record_requirement_verdicts(ledger, requirements, {rid: (RequirementOutcome.SATISFIED, "model claim")
                                                           for rid in requirements.ids},
                                    revision=1, evidence_fingerprint="fp", source="test")
    assert set(requirement_outcomes(ledger, requirements).values()) == {
        outcome if outcome is RequirementOutcome.UNVERIFIED else RequirementOutcome.PENDING}
    return ledger


@pytest.mark.parametrize("outcome", [RequirementOutcome.UNVERIFIED, RequirementOutcome.PENDING])
def test_run_unverified_blocks_success_for_unverified_and_no_verdict_requirements(outcome):
    requirements = derive_requirements("Add a run() function to app.py.\n")
    ledger = _ledger_with(outcome, requirements)
    blocked = blocking_requirements(ledger, requirements, unknown_policy="run_unverified", unverified_policy="run_unverified")
    assert [r.id for r, _o in blocked] == ["REQ-1"]
    strict = blocking_requirements(ledger, requirements, unknown_policy="block", unverified_policy="block")
    assert [r.id for r, _o in strict] == ["REQ-1"]  # identical to block at the terminal
    legacy = blocking_requirements(ledger, requirements, unknown_policy="record", unverified_policy="record")
    assert legacy == []  # the documented non-production compatibility exception (discriminates the two rows above)

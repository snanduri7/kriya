"""GOAL-CLARIFICATION-001 (owner GO 2026-12-08, Kriya 0.0.14): goal understanding and clarification, end to end and model-free.

The live path is exercised through the REAL WorkflowController (enforce mode) with only the Planner transport scripted:
  1. an ambiguous goal stops with GOAL_CLARIFICATION_REQUIRED after ONE Planner call, before any unit runs; the question set is persisted in
     the human-decision store (outside the workspace) and the launch record carries the typed state;
  2. a clear goal never stops and costs no extra call (the next Planner call is the ordinary plan repair);
  3. answers are validated and written once (identical re-submission idempotent, a different one refused), and survive a "restart" (a fresh
     read from disk);
  4. the continuation run (new run id, continues_from) re-derives REQ-C from the exact answers BEFORE planning, labels them as authoritative
     user decisions in the Planner request and grounds every unit's goal in them; an answered question is never asked again; the round limit
     is a typed stop;
  5. identity: no answer = the unchanged goal identity; answers change the effective identity; a closed requirement contract refuses them.
"""
import dataclasses
import inspect
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner

from kriya.config import AppConfig
from kriya.workflow import goal_clarification as gc
from kriya.workflow.requirement_contract import (
    REQUIREMENT_CONTRACT_CLARIFIED,
    RequirementContractError,
    requirement_set_for,
)
from kriya.workflow.requirements import derive_requirements, goal_identity

GOAL = "Add a cache to the user lookup service. Keep the public API unchanged."
QUOTE = "Add a cache to the user lookup service"


def _decision(classification="REQUIRED", *, qid="q1", quote=QUOTE, question="Where should cached entries live?", options=None, default=None):
    entry = {"classification": classification, "id": qid, "goal_quote": quote, "question": question,
             "why": "an in-memory and an on-disk cache are materially different implementations", "requirement_ids": ["REQ-1", "REQ-9"],
             "options": [{"id": "mem", "label": "In memory, per process"}, {"id": "disk", "label": "On disk, shared"}] if options is None else options}
    if default is not None:
        entry["default"] = default
    return entry


def _plan_text(decisions):
    return json.dumps({"goal_understanding": decisions, "global_invariants": [], "subtasks": []})


# ---------------------------------------------------------------- the deterministic validation (the model proposes, the workflow decides)
def test_assessment_asks_only_anchored_required_questions_and_discloses_every_other_proposal():
    entries = [
        {"classification": "RESOLVED", "id": "r1", "question": "Which language?"},
        _decision(),
        _decision(qid="q2", quote="a quote the goal never says", question="Which eviction policy?"),
        _decision("OPTIONAL", qid="q3", question="How long do entries live?", default="10 minutes"),
        _decision("OPTIONAL", qid="q4", question="Maximum size?"),  # no default: cannot be a disclosed assumption
        _decision(qid="q5", question="Where should cached entries live?"),  # duplicate question
        {"classification": "MAYBE", "question": "?"},
        _decision(qid="q6", question="Should misses be cached?", options=[{"id": "a", "label": "yes"}]),  # one option: free text
    ]
    result = gc.assess_goal_understanding(_plan_text(entries), goal=GOAL, requirement_ids=["REQ-1", "REQ-2"])
    assert [q.id for q in result.required] == ["q1", "q6"]
    assert result.required[0].requirement_ids == ("REQ-1",)                 # an unknown id is dropped, never trusted
    assert result.required[0].options[0].label == "In memory, per process" and result.required[1].options == ()
    assert [(d.id, d.default) for d in result.defaults] == [("q3", "10 minutes")]
    assert result.resolved == 1 and result.proposed == len(entries)
    assert {(r.id, r.reason_code) for r in result.rejected} == {
        ("q2", gc.REJECT_QUOTE_NOT_IN_GOAL), ("q4", gc.REJECT_OPTIONAL_WITHOUT_DEFAULT), ("q5", gc.REJECT_DUPLICATE), ("d7", gc.REJECT_MALFORMED)}


def test_a_clear_goal_has_no_question_and_the_bound_holds():
    assert gc.assess_goal_understanding(_plan_text([]), goal=GOAL, requirement_ids=["REQ-1"]).required == ()
    assert gc.assess_goal_understanding("not json at all", goal=GOAL, requirement_ids=["REQ-1"]).proposed == 0
    many = [_decision(qid=f"q{i}", question=f"Question {i}?") for i in range(1, 6)]
    result = gc.assess_goal_understanding(_plan_text(many), goal=GOAL, requirement_ids=["REQ-1"])
    assert len(result.required) == gc.MAX_REQUIRED_QUESTIONS
    assert [r.reason_code for r in result.rejected] == [gc.REJECT_OVER_LIMIT] * 2


# ---------------------------------------------------------------- the real controller (enforce), Planner transport scripted
async def _controller_run(tmp_path, planner_answers, bound=None):
    from kriya.workflow import workflow_controller as wc
    from kriya.workflow.plan_schema import ChangeKind
    from kriya.workflow.triage import EngineeringRoute, ExecutionWeight, ImpactVector, RiskClass
    workspace = tmp_path / "ws"   # an empty folder (greenfield): admitted without a Git baseline
    workspace.mkdir(exist_ok=True)
    cfg = AppConfig()
    cfg.autonomy.spec_compliance_enabled = True
    cfg.knowledge.offline_mode = True
    cfg.paths.skills = str(Path(__file__).resolve().parent.parent / "skills")
    cfg.autonomy.requirement_unknown_policy = "run_unverified"
    cfg.autonomy.requirement_unverified_policy = "run_unverified"
    we = MagicMock()
    we.engineering_triage.classify = AsyncMock(return_value=EngineeringRoute(
        kind=ChangeKind.TASK, impact=ImpactVector(), initial_risk_class=RiskClass.LOW,
        current_risk_class=RiskClass.LOW, max_observed_risk_class=RiskClass.LOW, execution_weight=ExecutionWeight.LIGHT))
    we.kernel = SimpleNamespace(config=cfg)
    we.planner.run = AsyncMock(side_effect=planner_answers)
    we.acceptance = None
    we.goal_clarifications = bound
    we.goal_clarification_disclosure = None
    try:
        result = await wc.WorkflowController(we).execute(GOAL, str(workspace), migration_mode="enforce")
    except RuntimeError as error:
        assert str(error) == "PLANNER_BOUNDARY_REACHED"
        result = None
    return we, result


BOUNDARY = RuntimeError("PLANNER_BOUNDARY_REACHED")


@pytest.mark.asyncio
async def test_ambiguous_goal_stops_after_one_planner_call_and_persists_the_questions(tmp_path):
    we, result = await _controller_run(tmp_path, [_plan_text([_decision()]), BOUNDARY])
    assert result is not None, "the run must stop for clarification, not reach a second Planner call"
    legacy = result.legacy_result
    assert legacy["failure_type"] == gc.GOAL_CLARIFICATION_REQUIRED, legacy
    assert legacy["status"] == "clarification_required" and legacy["quality_gates_passed"] is False and legacy["files"] == []
    assert we.planner.run.await_count == 1 and not we.run_generation_workflow.called   # nothing generated
    run_id = legacy["run_id"]
    view = gc.clarification_status(str(tmp_path / "ws"), run_id)            # read back from disk (what a restarted app sees)
    assert view["status"] == gc.GOAL_CLARIFICATION_REQUIRED and view["answers"] is None
    assert view["questions"]["goal"] == GOAL and [q["id"] for q in view["questions"]["questions"]] == ["q1"]
    store = Path(gc._paths(str(tmp_path / "ws"), run_id)[0])
    assert tmp_path not in store.parents and oct(store.stat().st_mode & 0o777) == "0o600"   # outside the repository, private
    from kriya.control.launch import _goal_clarification_field
    field = _goal_clarification_field(legacy)["goal_clarification"]
    assert field["status"] == gc.GOAL_CLARIFICATION_REQUIRED and field["question_count"] == 1
    assert field["questions_digest"] == view["questions"]["questions_digest"]
    assert set(field) == {"status", "run_id", "round", "question_count", "questions_digest", "assumptions", "rejected"}  # identities and counts only, no text


@pytest.mark.asyncio
async def test_clear_goal_never_stops_and_adds_no_model_call(tmp_path):
    we, result = await _controller_run(tmp_path, [_plan_text([]), BOUNDARY])
    # the empty plan goes to the ordinary bounded repair (the 2nd call) - no clarification stop, no extra understanding call
    assert result is None and we.planner.run.await_count == 2
    first_request = we.planner.run.await_args_list[0].args[0]
    assert "Authoritative user decisions" not in first_request
    assert we.planner.run.await_args_list[0].kwargs["response_schema"]["required"][0] == "goal_understanding"  # written first, on the same call


def _stop_and_answer(tmp_path, answers):
    """A persisted stop (as the controller writes it) and the person's submitted answers."""
    stop = gc.GoalClarificationRequired(gc.assess_goal_understanding(_plan_text([_decision()]), goal=GOAL, requirement_ids=["REQ-1"]), round=1)
    gc.save_question_set(str(tmp_path), "run-1", GOAL, stop, None)
    return gc.submit_answers(str(tmp_path), "run-1", answers)


def test_answers_are_validated_written_once_and_survive_a_restart(tmp_path):
    with pytest.raises(gc.ClarificationError) as missing:
        _stop_and_answer(tmp_path, [])
    assert missing.value.code == gc.ANSWERS_INVALID
    for bad in ([{"question_id": "q1", "option_id": "nope"}], [{"question_id": "q9", "text": "x"}],
                [{"question_id": "q1", "option_id": "mem", "text": "also"}], [{"question_id": "q1", "text": "   "}]):
        with pytest.raises(gc.ClarificationError):
            gc.submit_answers(str(tmp_path), "run-1", bad)
    stored = gc.submit_answers(str(tmp_path), "run-1", [{"question_id": "q1", "option_id": "mem"}])
    assert stored["answers"][0]["answer"] == "In memory, per process" and stored["answers"][0]["source"] == gc.SOURCE_SELECTED_OPTION
    assert gc.submit_answers(str(tmp_path), "run-1", [{"question_id": "q1", "option_id": "mem"}])["answers_digest"] == stored["answers_digest"]
    with pytest.raises(gc.ClarificationError) as changed:
        gc.submit_answers(str(tmp_path), "run-1", [{"question_id": "q1", "text": "on disk"}])
    assert changed.value.code == gc.ANSWERS_ALREADY_SUBMITTED
    after_restart = gc.clarification_status(str(tmp_path), "run-1")
    assert after_restart["status"] == "ANSWERED" and after_restart["answers"]["answers_digest"] == stored["answers_digest"]


@pytest.mark.asyncio
async def test_continuation_delivers_the_exact_answer_to_the_planner_and_grounds_units_in_it(tmp_path):
    _stop_and_answer(tmp_path, [{"question_id": "q1", "text": "Use a  bounded LRU in memory"}])
    bound = gc.bind_continuation(str(tmp_path), "run-1")
    assert bound.goal == GOAL and bound.statements == ("User decision - Where should cached entries live? Answer: Use a bounded LRU in memory",)
    we, result = await _controller_run(tmp_path, [BOUNDARY], bound=bound)
    assert result is None and we.planner.run.await_count == 1
    request = we.planner.run.await_args.args[0]
    assert "=== Authoritative user decisions" in request
    assert "REQ-C1: Q: Where should cached entries live?  A: Use a bounded LRU in memory" in request
    assert "REQ-C1: User decision - Where should cached entries live? Answer: Use a bounded LRU in memory" in request  # the requirements block
    grounded = gc.grounded_goal(GOAL, bound)
    assert grounded.startswith(GOAL) and "A: Use a bounded LRU in memory" in grounded and gc.grounded_goal(GOAL, None) == GOAL


@pytest.mark.asyncio
async def test_an_answered_question_is_never_asked_again_and_new_rounds_are_bounded(tmp_path):
    _stop_and_answer(tmp_path, [{"question_id": "q1", "option_id": "disk"}])
    bound = gc.bind_continuation(str(tmp_path), "run-1")
    # the Planner repeats the answered question: rejected ALREADY_ANSWERED, the run plans on (the repair call is the next one)
    we, result = await _controller_run(tmp_path, [_plan_text([_decision(qid="qX")]), BOUNDARY], bound=bound)
    assert result is None and we.planner.run.await_count == 2
    # a genuinely new question past the last round: typed GOAL_CLARIFICATION_ROUND_LIMIT, nothing generated
    # PLAN-REVIEW-001: the limit counts the rounds that answered QUESTIONS (plan-review corrections are not question rounds), so the last round's answer is in it
    answers = tuple(dataclasses.replace(a, round=r) for r in range(1, gc.MAX_CLARIFICATION_ROUNDS + 1) for a in bound.answers)
    last = gc.BoundClarifications(bound.origin_run_id, bound.goal, bound.goal_sha256, answers, gc.MAX_CLARIFICATION_ROUNDS, bound.answers_digest)
    new_question = _decision(qid="q7", quote="Keep the public API unchanged", question="May the constructor gain a parameter?")
    we, result = await _controller_run(tmp_path, [_plan_text([new_question]), BOUNDARY], bound=last)
    assert result.legacy_result["failure_type"] == gc.GOAL_CLARIFICATION_ROUND_LIMIT and not we.run_generation_workflow.called
    assert result.legacy_result["continues_from"] == "run-1"


def test_effective_goal_identity_and_closed_contract_refusal():
    assert goal_identity(GOAL) == derive_requirements(GOAL).goal_digest                 # unanswered: the identity every sealed authority bound
    answered = derive_requirements(GOAL, ("User decision - Q Answer: A",))
    assert answered.goal_digest == goal_identity(GOAL, ("User decision - Q Answer: A",)) != goal_identity(GOAL)
    assert answered.ids[-1] == "REQ-C1"
    contract = SimpleNamespace(requirement_set=derive_requirements(GOAL))
    with pytest.raises(RequirementContractError) as refused:
        requirement_set_for(GOAL, contract, ("User decision - Q Answer: A",))
    assert refused.value.reason_code == REQUIREMENT_CONTRACT_CLARIFIED


def test_a_plan_must_serve_every_answered_decision():
    plan = SimpleNamespace(subtasks=[SimpleNamespace(requirement_ids=["REQ-1"], mutation_targets=[])])
    assert gc.unserved_clarifications(plan, ["REQ-1", "REQ-C1"]) == ["REQ-C1"]
    plan.subtasks[0].requirement_ids.append("REQ-C1")
    assert gc.unserved_clarifications(plan, ["REQ-1", "REQ-C1"]) == []


def test_cli_refuses_a_continuation_with_its_own_goal_or_a_closed_contract(tmp_path):
    from kriya.cli import main
    contract = tmp_path / "req.json"
    contract.write_text("{}")
    for args in (["generate", "--continue-clarification", "run-1", "another goal"],
                 ["generate", "--continue-clarification", "run-1", "--requirements", str(contract)]):
        outcome = CliRunner().invoke(main, args)
        assert outcome.exit_code == 2 and "--continue-clarification cannot be combined" in outcome.output, outcome.output


def _schema_valid(definition, instance):
    """The desktop's own contract (ui/kup/schema/workspace.schema.json) accepts what Kriya serves."""
    import jsonschema

    schema = json.loads((Path(__file__).resolve().parent.parent / "ui/kup/schema/workspace.schema.json").read_text(encoding="utf-8"))
    jsonschema.validate(instance, {"$ref": f"#/$defs/{definition}", "$defs": schema["$defs"]})


def test_pending_lists_a_stopped_run_until_a_continuation_starts_and_kup_errors_stay_in_the_closed_vocabulary(tmp_path):
    from kriya.kup import clarification_ops, policy

    ws = str(tmp_path)
    assert gc.pending_clarifications(ws) == []
    stop = gc.GoalClarificationRequired(gc.assess_goal_understanding(_plan_text([_decision()]), goal=GOAL, requirement_ids=["REQ-1"]), round=1)
    gc.save_question_set(ws, "run-1", GOAL, stop, None)
    [open_one] = gc.pending_clarifications(ws)
    assert (open_one["run_id"], open_one["answered"], open_one["question_count"], open_one["error"]) == ("run-1", False, 1, None)
    gc.submit_answers(ws, "run-1", [{"question_id": "q1", "option_id": "mem"}])
    assert gc.pending_clarifications(ws)[0]["answered"] is True
    status = clarification_ops.status(None, {"workspace": ws, "run_id": "run-1"}, "r1", None)
    assert status["error"] is None and status["data"]["continuation"] is None
    _schema_valid("GoalClarificationStatus", status["data"])
    _schema_valid("GoalClarificationPending", clarification_ops.pending(None, {"workspace": ws}, "r2", None)["data"])
    # a continuation is recorded (informational, never a lock): the run is no longer pending, and the same answers still bind
    gc.mark_continued(ws, "run-1", "run-2")
    gc.mark_continued(ws, "run-1", "run-2")
    assert gc.pending_clarifications(ws) == []
    assert gc.clarification_status(ws, "run-1")["continuation"]["continued_by"] == ["run-2"]
    assert gc.bind_continuation(ws, "run-1").goal == GOAL
    # refusals travel in KUP's closed error vocabulary with the clarification's own code as the reason
    missing = clarification_ops.status(None, {"workspace": ws, "run_id": "run-9"}, "r3", None)["error"]
    assert (missing["code"], missing["reason"]) == (policy.REVIEW_NOT_FOUND, gc.QUESTIONS_NOT_FOUND)
    changed = clarification_ops.answer(None, {"workspace": ws, "run_id": "run-1", "answers_json": json.dumps([{"question_id": "q1", "text": "disk"}])}, "r4", None)["error"]
    assert (changed["code"], changed["reason"]) == (policy.INVALID_REQUEST, gc.ANSWERS_ALREADY_SUBMITTED)
    assert {missing["code"], changed["code"]} <= set(policy.ERROR_CODES)


def test_the_launched_continuation_reads_the_goal_from_the_store_and_records_itself_only_once_its_launch_is_open(tmp_path, monkeypatch):
    import kriya.cli as cli
    from kriya.application import RunService
    from kriya.control import review_channel as rc

    ws = tmp_path / "proj"
    ws.mkdir()
    monkeypatch.setattr(RunService, "build_preflight", lambda self, ctx, workspace, config, tool_visibility=None: {"ready": True, "blockers": [], "state": {"directory": "/x", "source": "default"}})

    def no_channel(fd=rc.CHANNEL_FD, **kwargs):
        raise rc.ChannelUnavailable("CHANNEL_NOT_PROVIDED")

    monkeypatch.setattr(rc, "open_review_channel_from_fd", no_channel)
    seen = []

    def body(ctx, goal, file, yes, knowledge_policy, ack, resume, resume_id, json_output, from_milestones, output, continue_clarification=None):
        seen.append((goal, continue_clarification, gc.pending_clarifications(str(ws))))
        output.result = {"status": "success", "quality_gates_passed": True}

    monkeypatch.setattr(cli, "_generate_impl", body)
    monkeypatch.chdir(ws)
    stop = gc.GoalClarificationRequired(gc.assess_goal_understanding(_plan_text([_decision()]), goal=GOAL, requirement_ids=["REQ-1"]), round=1)
    gc.save_question_set(str(ws), "20261010T090909-00000001", GOAL, stop, None)
    argv = ["generate", "--json", "--launch-id", "20261010T101010-abcdef01", "--continue-clarification=20261010T090909-00000001"]
    refused = CliRunner().invoke(cli.main, argv, input="")             # no answers submitted yet: refused before any run, nothing recorded
    assert refused.exit_code != 0 and gc.ANSWERS_NOT_FOUND in refused.output and seen == []
    assert gc.load_continuation(str(ws), "20261010T090909-00000001") is None
    gc.submit_answers(str(ws), "20261010T090909-00000001", [{"question_id": "q1", "option_id": "mem"}])
    argv[3] = "20261010T101011-abcdef02"
    result = CliRunner().invoke(cli.main, argv, input="")             # nothing on stdin: the goal is the stopped run's own
    assert result.exit_code == 0, result.output
    [(goal, continued, pending_during_run)] = seen
    assert goal == GOAL and continued == "20261010T090909-00000001" and pending_during_run == []
    assert gc.load_continuation(str(ws), "20261010T090909-00000001")["continued_by"] == ["20261010T101011-abcdef02"]


def test_a_launched_stop_reaches_the_desktop_as_kriya_typed_launch_state_and_its_questions(tmp_path, monkeypatch):
    """The link between the stop and the window: the controller's own stop result, sealed by the REAL launch (LaunchSession.finish), read back through KUP
    launch.status (the desktop's schema accepts it) and clarification.status keyed by the same run id (desktop run id = launch id)."""
    import kriya.cli as cli
    from kriya.application import RunService
    from kriya.cli_output import result_exit_code
    from kriya.control import review_channel as rc
    from kriya.kup.cli_ops import run_kup_operation

    ws = tmp_path / "proj"
    ws.mkdir()
    lid = "20261010T101010-abcdef01"
    monkeypatch.setattr(RunService, "build_preflight", lambda self, ctx, workspace, config, tool_visibility=None: {"ready": True, "blockers": [], "state": {"directory": "/x", "source": "default"}})

    def no_channel(fd=rc.CHANNEL_FD, **kwargs):
        raise rc.ChannelUnavailable("CHANNEL_NOT_PROVIDED")

    def body(ctx, goal, file, yes, knowledge_policy, ack, resume, resume_id, json_output, from_milestones, output, continue_clarification=None):
        # exactly what WorkflowController's GoalClarificationRequired branch produces
        stop = gc.GoalClarificationRequired(gc.assess_goal_understanding(_plan_text([_decision()]), goal=goal, requirement_ids=["REQ-1"]), round=1)
        record = gc.save_question_set(str(ws), lid, goal, stop, None)
        output.result = gc.stop_result(stop, run_id=lid, record=record, record_error=None, bound=None)
        sys.exit(result_exit_code(output.result))                    # as the real _generate_impl ends: the one exit table

    monkeypatch.setattr(rc, "open_review_channel_from_fd", no_channel)
    monkeypatch.setattr(cli, "_generate_impl", body)
    monkeypatch.chdir(ws)
    result = CliRunner().invoke(cli.main, ["generate", "--json", "--launch-id", lid], input=GOAL)
    assert result.exit_code == 1, result.output                      # a stop is never a success
    status = run_kup_operation(AppConfig(), {"operation": "launch.status", "workspace": str(ws), "launch_id": lid})
    assert status["error"] is None, status
    ended = status["data"]["launch"]["ended"]
    assert ended["goal_clarification"]["status"] == gc.GOAL_CLARIFICATION_REQUIRED and ended["goal_clarification"]["question_count"] == 1
    assert ended["goal_clarification"]["run_id"] == lid and ended["failure_category"] == gc.GOAL_CLARIFICATION_REQUIRED
    _schema_valid("LaunchStatus", status["data"])
    questions = run_kup_operation(AppConfig(), {"operation": "clarification.status", "workspace": str(ws), "run_id": lid})
    assert questions["error"] is None and questions["data"]["questions"]["goal"] == GOAL
    assert [q["id"] for q in questions["data"]["questions"]["questions"]] == ["q1"]


def _bound_continuation(ws):
    """The stopped run's answered decision, bound exactly as the continuation CLI binds it."""
    stop = gc.GoalClarificationRequired(gc.assess_goal_understanding(_plan_text([_decision()]), goal=TERMINAL_GOAL, requirement_ids=["REQ-1"]), round=1)
    gc.save_question_set(ws, "run-1", TERMINAL_GOAL, stop, None)
    gc.submit_answers(ws, "run-1", [{"question_id": "q1", "option_id": "mem"}])
    return gc.bind_continuation(ws, "run-1")


TERMINAL_GOAL = "Add a cache to the user lookup service in a.py."


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_a_continued_run_reaches_the_terminal_with_its_answer_judged_exactly_like_the_goals_own_requirement(tmp_path):
    """The continuation past planning, through the REAL enforce terminal (requirement derivation, sealed verification contract, terminal gates, commit,
    the real requirement_outcomes reader and requirement truth; only the Planner and the unit scripted - tests/test_e12_enforce_characterization.py):
    REQ-C is a requirement of the run with the same claim class and closer as the goal's own statement and the same outcome under the same (here: no)
    closure evidence. How it closes on its OWN evidence is proven on the real ledger below."""
    from test_e12_enforce_characterization import _enforce, _enforce_engine, _plan_of, _unit

    from kriya.control.run_coordinator import begin_mutating_run

    we = _enforce_engine(tmp_path)
    we.goal_clarifications = _bound_continuation(str(tmp_path))
    truth = "OPEN_REQUIREMENTS"
    with begin_mutating_run(str(tmp_path)):
        result, _calls = await _enforce(we, tmp_path, _plan_of(_unit("s1", requirement_ids=["REQ-1", "REQ-C1"])), goal=TERMINAL_GOAL)
    legacy = result.legacy_result
    request = we.planner.run.await_args_list[0].args[0]
    assert "REQ-C1: Q: Where should cached entries live?  A: In memory, per process" in request
    rows = {row["id"]: row for row in legacy["requirements"]["requirements"]}
    assert set(rows) == {"REQ-1", "REQ-C1"} and rows["REQ-C1"]["source"] == "clarification"
    outcomes = legacy["requirements"]["outcomes"]
    assert outcomes["REQ-C1"] == outcomes["REQ-1"]                          # judged exactly like the goal's own requirement
    assert legacy["requirement_truth"]["status"] == truth and legacy["requirement_truth"]["total"] == 2
    assert legacy["continues_from"] == "run-1" and legacy["goal_clarification"]["status"] == "ANSWERED"
    assert legacy["requirements"]["goal_digest"] == goal_identity(TERMINAL_GOAL, we.goal_clarifications.statements) != goal_identity(TERMINAL_GOAL)
    from kriya.workflow.requirement_scopes import statement_scope
    from kriya.workflow.requirements import statement_origins
    origins = statement_origins(TERMINAL_GOAL, we.goal_clarifications.statements)
    scopes = {rid: statement_scope(rid, row["text"], origin=origins[rid], test_files=[]) for rid, row in rows.items()}
    assert (scopes["REQ-C1"].scopes, scopes["REQ-C1"].claims) == (scopes["REQ-1"].scopes, scopes["REQ-1"].claims) == (("BEHAVIOR",), ("BEHAVIOR",))


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [gc.NOT_ASKED_REQUIREMENT_CONTRACT, gc.NOT_ASKED_VERIFICATION_AUTHORITY, gc.NOT_ASKED_REQUIREMENT_DISPOSITIONS,
                                    gc.NOT_ASKED_ACCEPTANCE])
async def test_a_run_bound_to_the_goals_exact_identity_never_stops_and_discloses_what_it_did_not_ask(tmp_path, monkeypatch, reason):
    """Explicit dispositions (GO D): answers would change the effective goal identity these artifacts are bound to, so a continuation could
    never bind them - such a run proceeds on the goal as written (the pre-0.0.14 behaviour) and names the REQUIRED decisions it did not ask,
    with the closed reason; it never stops on a question it cannot continue from. (kriya fix and --from-milestones never reach the gate: fix
    runs run_generation_workflow directly and milestones plan through the milestone planner; a resumed run is never assessed.)"""
    real = dict(gc._identity_bindings())
    monkeypatch.setattr(gc, "_identity_bindings", lambda: tuple((r, (lambda engine: object()) if r == reason else real[r]) for r in real))
    we, result = await _controller_run(tmp_path, [_plan_text([_decision()]), BOUNDARY])
    assert result is None and we.planner.run.await_count == 2                  # no stop: the run went on to its ordinary plan repair
    disclosure = we.goal_clarification_disclosure
    assert disclosure["asked"] == [] and disclosure["not_asked"]["reason"] == reason
    assert [q["id"] for q in disclosure["not_asked"]["questions"]] == ["q1"]
    assert gc.pending_clarifications(str(tmp_path / "ws")) == []               # nothing persisted to answer


def test_an_mr_part_is_never_asked_and_an_unbound_run_may_be():
    from kriya.workflow.acceptance_oracle import bound_acceptance
    from kriya.workflow.authority_bundle import bound_authority_bundle
    from kriya.workflow.requirement_contract import bound_requirement_contract
    from kriya.workflow.requirement_disposition import bound_dispositions
    # the gate consults exactly the four accessors that bind an artifact to the goal's exact identity (no copy of their rules)
    assert gc._identity_bindings() == ((gc.NOT_ASKED_REQUIREMENT_CONTRACT, bound_requirement_contract), (gc.NOT_ASKED_VERIFICATION_AUTHORITY, bound_authority_bundle),
                                       (gc.NOT_ASKED_REQUIREMENT_DISPOSITIONS, bound_dispositions), (gc.NOT_ASKED_ACCEPTANCE, bound_acceptance))
    engine = SimpleNamespace()
    assert gc.asking_suppressed(engine, "prepare") == gc.NOT_ASKED_MULTI_REPOSITORY
    assert gc.asking_suppressed(engine, None) is None


def test_reqc_closes_only_on_its_own_closure_evidence_through_the_one_requirement_reader():
    """Non-circular closure proof on the real ledger and the real requirement_outcomes: REQ-C1 is closed by deterministic closure evidence recorded
    for REQ-C1 itself, exactly as REQ-1 is - REQ-1's evidence never closes it, and the answer is never a verdict or proof by itself."""
    from kriya.workflow.obligations import ObligationLedger
    from kriya.workflow.requirements import (
        RequirementOutcome,
        derive_requirements,
        record_requirement_closure,
        record_requirement_verdicts,
        requirement_obligation_id,
        requirement_outcomes,
    )

    reqs = derive_requirements(TERMINAL_GOAL, ("User decision - Where should cached entries live? Answer: In memory, per process",))
    ledger = ObligationLedger()
    record_requirement_verdicts(ledger, reqs, {r.id: (RequirementOutcome.UNVERIFIED, "judged") for r in reqs.requirements},
                                revision="r1", evidence_fingerprint="fp1", source="test")
    assert requirement_outcomes(ledger, reqs) == {"REQ-1": RequirementOutcome.UNVERIFIED, "REQ-C1": RequirementOutcome.UNVERIFIED}

    def close(rid):
        record_requirement_closure(ledger, reqs, rid, evidence_id=ledger.current(requirement_obligation_id(rid)).evidence["evidence_id"],
                                   method="test", detail={}, source="test", revision="r1")
    close("REQ-1")
    assert requirement_outcomes(ledger, reqs) == {"REQ-1": RequirementOutcome.CLOSED_BY_EVIDENCE, "REQ-C1": RequirementOutcome.UNVERIFIED}
    close("REQ-C1")
    assert requirement_outcomes(ledger, reqs) == {"REQ-1": RequirementOutcome.CLOSED_BY_EVIDENCE, "REQ-C1": RequirementOutcome.CLOSED_BY_EVIDENCE}


# ---------------------------------------------------------------- PLAN-REVIEW-001 (owner GO 2026-12-11): confirm the validated plan before the Developer
# Through the REAL enforce terminal (tests/test_e12_enforce_characterization.py helpers: only the Planner and the unit are scripted).

def _reviewer(answer_for):
    from kriya.policy.approval import TypedApprovalCallback
    seen = []

    def review(subject):
        seen.append(subject)
        return answer_for(subject)
    return TypedApprovalCallback(lambda files, reason: True, lambda subject: None, plan_review_callback=review), seen


async def _reviewed_run(tmp_path, answer_for, *, bound=None, plan_units=None, **autonomy):
    from test_e12_enforce_characterization import _enforce, _enforce_engine, _plan_of, _unit

    from kriya.control.run_coordinator import begin_mutating_run
    we = _enforce_engine(tmp_path, **autonomy)
    we.goal_clarifications = bound
    callback, seen = _reviewer(answer_for)
    with begin_mutating_run(str(tmp_path)):
        result, calls = await _enforce(we, tmp_path, _plan_of(*(plan_units or [_unit("s1")])), goal=TERMINAL_GOAL, approval_callback=callback)
    return we, result.legacy_result, calls, seen


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_plan_review_shows_the_validated_plan_and_approve_continues_the_same_run_without_a_model_call(tmp_path):
    from kriya.policy.approval import PlanReviewDecision
    we, legacy, calls, seen = await _reviewed_run(tmp_path, lambda s: PlanReviewDecision("approve", s.fingerprint))
    assert len(seen) == 1 and we.planner.run.await_count == 1                   # one Planner call: the review added none
    assert [c["current_subtask_id"] for c in calls] == ["s1"]                   # the same run reached the Developer after Approve
    summary = seen[0].summary
    assert summary["goal"] == TERMINAL_GOAL and [u["id"] for u in summary["units"]] == ["s1"]
    assert summary["units"][0]["files"] == [{"path": "a.py", "action": "create"}] and summary["requirements"][0]["id"] == "REQ-1"
    assert gc.pending_clarifications(str(tmp_path)) == []                       # an approved review is not offered again
    assert legacy["run_id"] and legacy.get("failure_type") not in (gc.PLAN_REVIEW_UNANSWERED, gc.PLAN_REVIEW_CHANGES_REQUESTED)


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_request_changes_stops_before_the_developer_and_the_linked_replan_carries_the_correction_to_planner_and_developer(tmp_path):
    from test_e12_enforce_characterization import _unit

    from kriya.policy.approval import PlanReviewDecision
    _we, legacy, calls, seen = await _reviewed_run(
        tmp_path, lambda s: PlanReviewDecision("request_changes", s.fingerprint, None, "Use a bounded LRU cache of 100 entries"))
    assert calls == [] and legacy["failure_type"] == gc.PLAN_REVIEW_CHANGES_REQUESTED and legacy["status"] == "clarification_required"
    assert legacy["goal_clarification"]["kind"] == "plan_review"
    bound = gc.bind_continuation(str(tmp_path), legacy["run_id"])              # the linked replan, exactly as the continuation CLI binds it
    correction = f"User decision - {gc.PLAN_REVIEW_QUESTION} Answer: Use a bounded LRU cache of 100 entries"
    assert bound.statements == (correction,) and bound.answers[0].source == gc.SOURCE_PLAN_REVIEW
    from kriya.policy.approval import PlanReviewDecision as D
    we2, legacy2, calls2, seen2 = await _reviewed_run(tmp_path, lambda s: D("approve", s.fingerprint), bound=bound,
                                                      plan_units=[_unit("s1", requirement_ids=["REQ-1", "REQ-C1"])])
    assert f"REQ-C1: Q: {gc.PLAN_REVIEW_QUESTION}  A: Use a bounded LRU cache of 100 entries" in we2.planner.run.await_args_list[0].args[0]
    assert len(seen2) == 1 and seen2[0].fingerprint != seen[0].fingerprint     # a fresh review of the new plan; the old one is never reused
    assert seen2[0].summary["prior_corrections"] == ["Use a bounded LRU cache of 100 entries"]
    assert [c["current_subtask_id"] for c in calls2] == ["s1"] and "Use a bounded LRU cache of 100 entries" in json.dumps(calls2[0], default=str)
    assert legacy2["continues_from"] == legacy["run_id"]


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_cancel_generates_nothing_and_a_stale_or_missing_decision_never_continues_and_survives_a_restart(tmp_path):
    from kriya.policy.approval import PlanReviewDecision
    _we, legacy, calls, _seen = await _reviewed_run(tmp_path, lambda s: PlanReviewDecision("cancel", s.fingerprint))
    assert calls == [] and legacy["failure_type"] == gc.PLAN_REVIEW_CANCELLED and legacy["status"] == "failure"
    # an Approve bound to another plan (changed identity) is never honoured: the run stops unconfirmed
    _we, legacy, calls, _seen = await _reviewed_run(tmp_path, lambda s: PlanReviewDecision("approve", "sha256:" + "0" * 64))
    assert calls == [] and legacy["failure_type"] == gc.PLAN_REVIEW_UNANSWERED
    # nobody decided (the app quit, the review expired): nothing generated; after a "restart" the review is found again with its plan summary,
    # and a replan without corrections binds every earlier decision
    _we, legacy, calls, _seen = await _reviewed_run(tmp_path, lambda s: PlanReviewDecision.none("APPROVAL_REVIEW_EXPIRED"))
    assert calls == [] and legacy["failure_type"] == gc.PLAN_REVIEW_UNANSWERED and legacy["status"] == "clarification_required"
    pending = [p for p in gc.pending_clarifications(str(tmp_path)) if p["run_id"] == legacy["run_id"]]
    assert pending and pending[0]["kind"] == "plan_review"
    view = gc.clarification_status(str(tmp_path), legacy["run_id"])
    assert view["questions"]["plan_review"]["units"][0]["id"] == "s1" and view["questions"]["questions"][0]["optional"] is True
    gc.submit_answers(str(tmp_path), legacy["run_id"], [])
    assert gc.bind_continuation(str(tmp_path), legacy["run_id"]).statements == ()


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_a_run_without_a_review_channel_or_with_the_review_switched_off_never_pauses(tmp_path):
    from test_e12_enforce_characterization import _enforce, _enforce_engine, _plan_of, _unit

    from kriya.control.run_coordinator import begin_mutating_run
    we = _enforce_engine(tmp_path)
    with begin_mutating_run(str(tmp_path)):   # CLI / CI / qualification: a plain callback has no plan-review channel
        _result, calls = await _enforce(we, tmp_path, _plan_of(_unit("s1")), goal=TERMINAL_GOAL, approval_callback=lambda files, reason: True)
    assert [c["current_subtask_id"] for c in calls] == ["s1"]
    _we, _legacy, calls, seen = await _reviewed_run(tmp_path, lambda s: None, confirm_plan_before_implementation=False)
    assert seen == [] and [c["current_subtask_id"] for c in calls] == ["s1"]
    # a port that answers "never asked" (None: no person can be asked, e.g. a CLI run): the run continues, nothing is left pending
    _we, _legacy, calls, seen = await _reviewed_run(tmp_path, lambda s: None)
    assert len(seen) == 1 and [c["current_subtask_id"] for c in calls] == ["s1"] and gc.pending_clarifications(str(tmp_path)) == []


def test_kriya_generate_installs_the_plan_review_port_only_inside_a_desktop_launch(monkeypatch):
    """The CLI builds its TypedApprovalCallback with the plan-review port ONLY when a desktop launch is open (the launch opens before the run is built);
    a terminal / CI `kriya generate` has no port, so the enforce loop never enters the review."""
    import kriya.cli as cli
    import kriya.control.launch as launch
    source = inspect.getsource(cli)
    assert "_plan_review_decision if _launch_is_active() else None)" in source
    monkeypatch.setattr(launch, "_ACTIVE", None)
    assert cli._launch_is_active() is False


def test_plan_review_over_the_real_desktop_channel_carries_approve_and_the_persons_corrections_and_refuses_changes_without_them(tmp_path):
    """The live desktop path (a real LaunchSession, the real private review channel and waiter, the host simulator deciding on the socket):
    Approve arrives bound; Request Changes arrives with the person's exact corrections read back from the durable record; Request Changes without
    corrections is refused on the channel (the review stays open, nothing is decided)."""
    import asyncio
    import copy

    from test_launch_approval import _session, _wait_pending

    from kriya.control import launch as launch_module
    from kriya.control.persistence import load_launch_record
    from kriya.control.run_coordinator import begin_mutating_run
    from kriya.policy.approval import PlanReviewDecision, PlanReviewSubject

    def run(scenario, folder):
        folder.mkdir()
        subject = PlanReviewSubject(run_id="20261211T120000-abcdef12", plan_hash="sha256:" + "2c" * 32, effective_goal_sha256="g" * 64,
                                    config_fingerprint="c" * 64, changes_allowed=True, summary={"goal": GOAL, "units": [{"id": "s1"}]})
        canonical, session, host = _session(folder)
        out = {}

        async def main_():
            awaiting = launch_module.request_plan_review(subject)
            assert awaiting is not None
            task = asyncio.ensure_future(awaiting)
            pending = await _wait_pending(canonical)
            out["pending"] = copy.deepcopy(pending)
            out["scenario"] = await asyncio.to_thread(scenario, host, pending)
            out["decision"] = await asyncio.wait_for(task, 20)
            out["record"] = load_launch_record(canonical, session.launch_id)["pending_approval"]
        try:
            with begin_mutating_run(canonical):
                asyncio.run(main_())
        finally:
            session.finish(0, None, None)
            host.close()
        return subject, out

    subject, out = run(lambda host, pending: host.decide("approve"), tmp_path / "a")
    assert out["pending"]["kind"] == "plan_review" and out["pending"]["plan_review"]["units"] == [{"id": "s1"}]
    assert out["pending"]["decisions"] == ["approve", "request_changes", "cancel"] and out["pending"]["candidate_digest"] == subject.fingerprint
    assert out["decision"] == PlanReviewDecision("approve", subject.fingerprint) and out["record"]["status"] == "DECIDED"

    corrections = "Keep the cache in memory.\nBound it to 100 entries."
    subject, out = run(lambda host, pending: host.decide("request_changes", rationale=corrections), tmp_path / "b")
    assert out["decision"] == PlanReviewDecision("request_changes", subject.fingerprint, None, corrections)
    assert out["record"]["decision"]["rationale"] == corrections

    # PLAN-CORRECTION-AUTHORITY-001: the "Change the plan" box travels in its own field, alone or beside the product text; a plan text on any other
    # decision is refused on the channel (the review stays open)
    plan_text = "Make s9 depend on s4."
    subject, out = run(lambda host, pending: host.decide("request_changes", plan_corrections=plan_text), tmp_path / "d")
    assert out["decision"] == PlanReviewDecision("request_changes", subject.fingerprint, None, None, plan_text)
    assert out["record"]["decision"]["plan_corrections"] == plan_text and "rationale" not in out["record"]["decision"]

    def plan_text_on_approve_refused(host, pending):
        return host.decide("approve", plan_corrections=plan_text), host.decide("request_changes", rationale=corrections, plan_corrections=plan_text)
    subject, out = run(plan_text_on_approve_refused, tmp_path / "e")
    assert out["scenario"][0]["accepted"] is False and out["scenario"][1]["accepted"] is True
    assert out["decision"] == PlanReviewDecision("request_changes", subject.fingerprint, None, corrections, plan_text)

    def refused_then_cancel(host, pending):
        refused = host.decide("request_changes")
        return refused, host.decide("cancel")
    subject, out = run(refused_then_cancel, tmp_path / "c")
    assert out["scenario"][0]["accepted"] is False and out["scenario"][1]["accepted"] is True
    assert out["decision"] == PlanReviewDecision("cancel", subject.fingerprint)


# -- PLAN-REVIEW-VERIFICATION-TRUTH (owner DECISION 0.0.25, 2026-12-11) ---------------------------------------------------------------

def _sealed_165724_plan(drop_runtime: bool = False):
    import copy
    import json as _json
    from pathlib import Path as _Path

    from kriya.workflow.plan_schema import EngineeringPlan as _Plan
    data = _json.loads((_Path(__file__).parent / "fixtures" / "plan_review_20261211_165724" / "planner_response.json").read_text())
    data = {**copy.deepcopy(data), "plan_id": "p", "kind": "task"}   # the sealed Planner answer of run 20261211T165724-33b9c0e5, unchanged
    if drop_runtime:
        data["subtasks"] = [st for st in data["subtasks"] if st["id"] != "s9"]
        data["integration_relationships"] = []
    return _Plan.model_validate(data)


def test_the_plan_review_states_what_each_check_proves_not_the_planners_claim():
    """Live 20261211T165724-33b9c0e5: the review showed "compile Verify Spring context configuration loads without errors" for s5-s8. Now a compile
    check says it builds and does not run, names the unit whose application run proves the runtime behaviour, and the note says so once."""
    from types import SimpleNamespace as _NS

    from kriya.workflow.goal_clarification import plan_review_summary
    summary = plan_review_summary(_sealed_165724_plan(), goal="g", requirement_set=_NS(requirements=[]), bound=None, disclosure=None)
    shown = {unit["id"]: unit["verification"] for unit in summary["units"]}
    for unit_id in ("s5", "s6", "s7", "s8"):
        assert shown[unit_id] == ["compile: the code and resources build (does not run them); its runtime behaviour is proven by s9"], shown[unit_id]
    assert not any("loads without errors" in text or "syntax is correct" in text for texts in shown.values() for text in texts)
    assert shown["s4"] == ["tests: the project's tests run and must pass"]
    assert shown["s9"][0].startswith("application run: proven only by running the application")
    assert "proven only when s9 runs the application" in summary["note"]
    assert [unit["depends_on"] for unit in summary["units"]][8] == ["s1", "s5", "s6", "s7", "s8"]   # display only: the plan is not changed

    without_run = plan_review_summary(_sealed_165724_plan(drop_runtime=True), goal="g", requirement_set=_NS(requirements=[]), bound=None, disclosure=None)
    assert "No step runs the application" in without_run["note"]
    assert all(text == "compile: the code and resources build (does not run them)" for unit in without_run["units"] if unit["id"] != "s4"
               for text in unit["verification"])


# -- PLAN-CORRECTION-AUTHORITY-001 (owner GO 0.0.26, live 20261211T170709-65161015) ----------------------------------------------------------

PLAN_FIX = "Make s1 write b.py instead of a.py."
REQUIREMENT = "The cache holds at most 100 entries."


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_a_plan_correction_reaches_only_the_planner_and_its_change_is_shown_as_awaiting_the_persons_confirmation(tmp_path):
    """The "Change the plan" box: recorded as a plan correction (never REQ-C), given to the replan's Planner as PC1 (never to a Developer), never demanded
    of a unit (live: PLAN_CLARIFICATION_UNSERVED for a plan-structure instruction), and shown at the next review as a DETECTED change for the person to
    judge - bound into that review's fingerprint."""
    from test_e12_enforce_characterization import _unit

    from kriya.policy.approval import PlanReviewDecision as D
    _we, legacy, calls, seen = await _reviewed_run(tmp_path, lambda s: D("request_changes", s.fingerprint, None, None, PLAN_FIX))
    assert calls == [] and legacy["failure_type"] == gc.PLAN_REVIEW_CHANGES_REQUESTED
    bound = gc.bind_continuation(str(tmp_path), legacy["run_id"])
    assert bound.statements == () and [a.source for a in bound.plan_corrections] == [gc.SOURCE_PLAN_CORRECTION]
    assert bound.effective_goal_sha256 == goal_identity(TERMINAL_GOAL)     # the goal identity is unchanged: a plan correction is not a goal decision
    assert dict(bound.reviewed_plan_units).keys() == {"s1"}

    claims = json.dumps({"correction_dispositions": [{"id": "PC1", "status": "applied", "unit_ids": ["s1"]}]})
    from test_e12_enforce_characterization import _enforce, _enforce_engine, _plan_of

    from kriya.control.run_coordinator import begin_mutating_run
    we2 = _enforce_engine(tmp_path)
    we2.goal_clarifications = bound
    we2.planner.run.return_value = claims
    callback, seen2 = _reviewer(lambda subject: D("approve", subject.fingerprint))
    with begin_mutating_run(str(tmp_path)):
        result, calls2 = await _enforce(we2, tmp_path, _plan_of(_unit("s1", path="b.py")), goal=TERMINAL_GOAL, approval_callback=callback)
    request = we2.planner.run.await_args_list[0].args[0]
    assert f"PC1: {PLAN_FIX}" in request and "REQ-C" not in request
    assert we2.planner.run.await_count == 1                                      # admitted at once: no PLAN_CLARIFICATION_UNSERVED repair
    assert [c["current_subtask_id"] for c in calls2] == ["s1"] and PLAN_FIX not in json.dumps(calls2[0], default=str)   # never a Developer instruction
    summary = seen2[0].summary
    assert not any(r["id"].startswith("REQ-C") for r in summary["requirements"])
    shown = summary["plan_corrections"]
    assert [(c["id"], c["text"], c["status"], c["units"]) for c in shown] == [("PC1", PLAN_FIX, gc.CORRECTION_CHANGE_DETECTED, ["s1"])]
    assert "Check that the change is what you asked for" in shown[0]["detail"]
    assert seen2[0].corrections_digest is not None and result.legacy_result["continues_from"] == legacy["run_id"]


def _bound_with(*answers, units=(("s1", "d1"), ("s2", "d2")), round_=2):
    return gc.BoundClarifications(origin_run_id="r", goal="g", goal_sha256=goal_identity("g"), answers=tuple(answers), round=round_,
                                  answers_digest="x", reviewed_plan_units=units)


@pytest.mark.parametrize("claims, digests, status, detail", [
    ([], {"s1": "d1", "s2": "d2"}, "unresolved", "did not report"),
    ([{"id": "PC1", "status": "not_applied", "reason": "s4 does not exist"}], {"s1": "d1", "s2": "d2"}, "unresolved", "did not apply"),
    ([{"id": "PC1", "status": "applied", "unit_ids": ["s1"]}], {"s1": "d1", "s2": "d2"}, "contradicted", "s1 did not change"),
    ([{"id": "PC1", "status": "applied", "unit_ids": []}], {"s1": "dX", "s2": "d2"}, "contradicted", "names no step"),
    ([{"id": "PC1", "status": "applied", "unit_ids": ["s9"]}], {"s1": "dX", "s2": "d2"}, "contradicted", "s9, which is in neither plan"),
    ([{"id": "PC1", "status": "applied", "unit_ids": ["s1", "s2"]}], {"s1": "dX", "s2": "d2"}, "contradicted", "s2 did not change"),
    ([{"id": "PC1", "status": "applied", "unit_ids": ["s1", "s2"]}], {"s1": "dX"}, "change_detected", "s1, s2 changed"),   # s2 removed: a change
    ([{"id": "PC1", "status": "maybe", "unit_ids": ["s1"]}], {"s1": "dX", "s2": "d2"}, "unresolved", "did not report"),    # malformed: dropped
])
def test_a_planner_disposition_is_a_claim_only_the_canonical_plans_can_turn_into_a_detected_change(monkeypatch, claims, digests, status, detail):
    correction = gc.ClarificationAnswer(gc.PLAN_REVIEW_PLAN_QUESTION_ID, gc.PLAN_REVIEW_PLAN_QUESTION, PLAN_FIX, gc.SOURCE_PLAN_CORRECTION, round=2)
    monkeypatch.setattr(gc, "plan_unit_digests", lambda plan: digests)
    text = json.dumps({"subtasks": [], "correction_dispositions": claims})
    [row] = gc.reconcile_plan_corrections(_bound_with(correction), object(), gc.correction_dispositions_of(text))
    assert row["status"] == status and detail in row["detail"], row
    assert row["status"] != "applied"                                             # nothing is ever shown as done


def test_earlier_and_historical_answers_keep_their_meaning():
    old = gc.ClarificationAnswer("plan-review", "What should Kriya change in this plan?", "Make s9 depend on s4.", gc.SOURCE_PLAN_REVIEW, round=1)
    earlier_fix = gc.ClarificationAnswer(gc.PLAN_REVIEW_PLAN_QUESTION_ID, gc.PLAN_REVIEW_PLAN_QUESTION, PLAN_FIX, gc.SOURCE_PLAN_CORRECTION, round=1)
    product = gc.ClarificationAnswer(gc.PLAN_REVIEW_QUESTION_ID, gc.PLAN_REVIEW_QUESTION, REQUIREMENT, gc.SOURCE_PLAN_REVIEW, round=2)
    bound = _bound_with(old, earlier_fix, product, units=())
    # a pre-0.0.26 plan-review answer (no kind) is still a product requirement: REQ-C1, demanded of a unit; the new product box is REQ-C2
    assert bound.statements == (old.statement(), product.statement())
    assert "REQ-C1: Q: What should Kriya change in this plan?" in gc.authoritative_decisions_block(bound) and PLAN_FIX not in gc.grounded_goal("g", bound)
    from kriya.workflow.plan_schema import EngineeringPlan
    plan = EngineeringPlan.model_validate({"plan_id": "p", "kind": "task", "subtasks": [
        {"id": "s1", "description": "d", "execution_method": "model", "requirement_ids": ["REQ-C1"]}]})
    assert gc.unserved_clarifications(plan, ["REQ-1", "REQ-C1", "REQ-C2"]) == ["REQ-C2"]   # the product answer cannot bypass coverage
    assert gc.plan_review_corrections_used(bound) == 2                                     # rounds, not answers
    [row] = gc.reconcile_plan_corrections(bound, plan, [])
    assert row["status"] == gc.CORRECTION_EARLIER and "PC1: " + PLAN_FIX in gc.plan_corrections_block(bound)


def test_the_review_fingerprint_binds_the_shown_corrections_and_is_unchanged_without_them():
    from kriya.policy.approval import PlanReviewSubject
    base = dict(run_id="r", plan_hash="h", effective_goal_sha256="g", config_fingerprint="c", changes_allowed=True, summary={})
    plain = PlanReviewSubject(**base)
    assert plain.fingerprint == PlanReviewSubject(**base, corrections_digest=None).fingerprint
    assert len({plain.fingerprint, PlanReviewSubject(**base, corrections_digest="a").fingerprint,
                PlanReviewSubject(**base, corrections_digest="b").fingerprint}) == 3


def test_a_unit_digest_ignores_requirement_tags_and_whitespace_but_not_content():
    from kriya.workflow.plan_schema import EngineeringPlan

    def digest(**unit):
        return gc.plan_unit_digests(EngineeringPlan.model_validate({"plan_id": "p", "kind": "task", "subtasks": [
            {"id": "s1", "description": "write a.py", "execution_method": "model", **unit}]}))["s1"]
    assert digest() == digest(requirement_ids=["REQ-1"]) == digest(description="write  a.py ")
    assert digest() != digest(depends_on=["s0"]) and digest() != digest(description="write b.py")


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_a_product_change_given_at_the_plan_review_cannot_bypass_implementation_coverage(tmp_path):
    """Both boxes filled: the plan text is PC1 (Planner only), the product text is REQ-C1 - mandatory. A replan that serves no REQ-C1 is refused
    PLAN_CLARIFICATION_UNSERVED and never reaches a Developer, exactly as any answered goal decision."""
    from test_e12_enforce_characterization import _unit

    from kriya.policy.approval import PlanReviewDecision as D
    _we, legacy, _calls, _seen = await _reviewed_run(tmp_path, lambda s: D("request_changes", s.fingerprint, None, REQUIREMENT, PLAN_FIX))
    bound = gc.bind_continuation(str(tmp_path), legacy["run_id"])
    assert bound.statements == (f"User decision - {gc.PLAN_REVIEW_QUESTION} Answer: {REQUIREMENT}",) and len(bound.plan_corrections) == 1
    we2, legacy2, calls2, seen2 = await _reviewed_run(tmp_path, lambda s: D("approve", s.fingerprint), bound=bound, plan_units=[_unit("s1")])
    assert calls2 == [] and seen2 == [] and "PLAN_CLARIFICATION_UNSERVED" in json.dumps(legacy2, default=str)
    assert we2.planner.run.await_count == 3                                      # the existing bounded repair, then refused


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_a_refused_first_plan_is_repaired_with_the_persons_own_words_and_the_repair_reports_the_correction(tmp_path):
    """The live shape: the first replanned plan is refused (here: the product answer REQ-C1 is served by no unit), so the plan the person reviews comes from
    a REPAIR round. Measured live 20261211T170709-65161015: the repair requests carried neither the person's decision nor their text. Now every repair round
    is given both (REQ-C and PC), the repaired answer's dispositions are the ones reconciled, and the review shows the detected change."""
    from test_e12_enforce_characterization import _enforce, _enforce_engine, _plan_of, _unit

    from kriya.control.run_coordinator import begin_mutating_run
    from kriya.policy.approval import PlanReviewDecision as D
    _we, legacy, _calls, _seen = await _reviewed_run(tmp_path, lambda s: D("request_changes", s.fingerprint, None, REQUIREMENT, PLAN_FIX))
    bound = gc.bind_continuation(str(tmp_path), legacy["run_id"])
    plan = _plan_of(_unit("s1"))
    claims = json.dumps({"correction_dispositions": [{"id": "PC1", "status": "applied", "unit_ids": ["s1"]}]})

    async def planner(*_args, **_kwargs):
        if we2.planner.run.await_count == 1:
            return "plan"                                                        # attempt 0: serves no REQ-C1, reports nothing
        repaired = _unit("s1", path="b.py", requirement_ids=["REQ-C1"])          # the repair: s1 now writes b.py and serves REQ-C1
        plan.subtasks[0] = repaired
        return claims
    we2 = _enforce_engine(tmp_path)
    we2.goal_clarifications = bound
    we2.planner.run.side_effect = planner
    callback, seen2 = _reviewer(lambda subject: D("approve", subject.fingerprint))
    with begin_mutating_run(str(tmp_path)):
        result, calls2 = await _enforce(we2, tmp_path, plan, goal=TERMINAL_GOAL, approval_callback=callback)
    assert we2.planner.run.await_count == 2
    repair_request = we2.planner.run.await_args_list[1].args[0]
    assert "PLAN_CLARIFICATION_UNSERVED" in repair_request
    assert f"REQ-C1: Q: {gc.PLAN_REVIEW_QUESTION}  A: {REQUIREMENT}" in repair_request and f"PC1: {PLAN_FIX}" in repair_request
    [shown] = seen2[0].summary["plan_corrections"]
    assert (shown["status"], shown["units"]) == (gc.CORRECTION_CHANGE_DETECTED, ["s1"])
    # PLANNER-REQUIREMENT-COVERAGE-001: the composed request of BOTH rounds, as handed to the model: the shape shows requirement_ids and the rule says
    # REQ-C must be assigned; the person's product decision is REQ-C1 and their plan correction stays PC1 - never a requirement id.
    for call in we2.planner.run.await_args_list:
        system, request = call.kwargs["system_prompt_override"], call.args[0]
        assert '"requirement_ids": ["REQ-1"]' in system and "every REQ-C<n> must be on the subtask(s) that implement it" in system
        assert '"verifier_kind": "application_runtime", "requires_runtime_execution": true' in system   # PLANNER-RUNTIME-VERIFIER-EXAMPLE-001
        assert f"REQ-C1: Q: {gc.PLAN_REVIEW_QUESTION}  A: {REQUIREMENT}" in request and f"PC1: {PLAN_FIX}" in request
        assert "REQ-C2" not in request and f"Q: {gc.PLAN_REVIEW_PLAN_QUESTION}" not in request
    assert [c["current_subtask_id"] for c in calls2] == ["s1"] and result.legacy_result["continues_from"] == legacy["run_id"]


# ---------------------------------------------------------------- KNOWLEDGE-GUARD-NOVELTY-001 (owner GO 0.0.31, 2026-12-12)
# Live 20261212T080035-2702f87e: the goal names "Spring Framework 5.3.29"; the Planner's s1 restated it as "Spring 5.3.29" and the unit's Stage 0 stopped the
# run (knowledge_gap 'spring') after the plan review, with no desktop answer. The fixture is the run's sealed goal (sha256 eeee6889...= the RunRecord's
# goal_hash) and its admitted plan (content hash 13e8ff7bcf1d = the unit's plan_fingerprint). Through the REAL controller, KnowledgeGuard, SkillEngine,
# repository skills (byte-identical to the packaged ones) and enforce terminal; only the Planner and the unit are scripted.

_NOVELTY = os.path.join(os.path.dirname(__file__), "fixtures", "knowledge_novelty_20261212")
_REPO_SKILLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "skills")


def _sealed_goal_and_plan(**s1_changes):
    from kriya.workflow.plan_schema import EngineeringPlan
    with open(os.path.join(_NOVELTY, "goal.md"), encoding="utf-8") as handle:
        goal = handle.read()
    with open(os.path.join(_NOVELTY, "plan.json"), encoding="utf-8") as handle:
        plan = EngineeringPlan.model_validate(json.load(handle))
    if s1_changes:
        plan.subtasks[0] = plan.subtasks[0].model_copy(update=s1_changes)
    return goal, plan


async def _sealed_run(tmp_path, answer_for, plan, goal, *, reviewed=True):
    from test_e12_enforce_characterization import _enforce, _enforce_engine

    from kriya.control.run_coordinator import begin_mutating_run
    we = _enforce_engine(tmp_path)
    we.kernel.config.paths.skills = _REPO_SKILLS
    we.kernel.config.knowledge.offline_mode = True   # as the live production profile (runtime_profile_preset_fields: knowledge.offline_mode)
    we.goal_clarifications = None
    callback, seen = _reviewer(answer_for) if reviewed else (lambda files, reason: True, [])
    with begin_mutating_run(str(tmp_path)):
        result, calls = await _enforce(we, tmp_path, plan, goal=goal, approval_callback=callback)
    return we, result.legacy_result, calls, seen


def _unit_stage0_gaps(we, call, workspace):
    """Exactly what the unit's Stage 0 decides (check_knowledge_guard): its guard on its own text, less what the run resolved."""
    from kriya.skills.skill import SkillEngine
    from kriya.tools.knowledge import KnowledgeGuard
    from kriya.workflow.stage_knowledge_guard import unit_knowledge_guard
    from kriya.workflow.workflow import unresolved_knowledge_report
    guard = unit_knowledge_guard(we.kernel.config, call["skill_engine_override"], KnowledgeGuard, SkillEngine, run_engine=True)
    return [g["library"] + "@" + g["version"]
            for g in unresolved_knowledge_report(guard.check_goal(call["goal"], workspace), call["resolved_knowledge_coordinates"]).gaps]


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_the_sealed_run_shows_the_goals_spring_as_the_users_own_limitation_and_an_approve_lets_s1_start(tmp_path):
    from kriya.policy.approval import PlanReviewDecision
    goal, plan = _sealed_goal_and_plan()
    we, legacy, calls, seen = await _sealed_run(tmp_path, lambda s: PlanReviewDecision("approve", s.fingerprint), plan, goal)
    limitations = seen[0].summary["knowledge_limitations"]
    # the goal's own dependency, at the goal's version, named by the user - never "introduced by the unit"
    assert [(x["library"], x["version"], x["source"]) for x in limitations] == [("org.springframework:spring-context", "5.3.29", "goal")]
    assert "s1" in limitations[0]["units"] and "No verified skill" in limitations[0]["reason"]
    assert seen[0].knowledge_limitations_digest and "training knowledge" in seen[0].summary["knowledge_limitation_note"]
    # Approve: the same run reaches the Developer for s1 (live: stopped there), and no unit's Stage 0 has a gap left
    assert calls and calls[0]["current_subtask_id"] == "s1"
    assert all(_unit_stage0_gaps(we, call, str(tmp_path)) == [] for call in calls)
    # the acknowledgement is recorded as what it is, and makes nothing known: Spring is still not covered by any Skill
    acknowledged = [json.loads(line) for line in open(os.path.join(str(tmp_path), ".kriya", "control", "decisions.jsonl"), encoding="utf-8")
                    if '"knowledge_limitation.acknowledged"' in line]
    assert acknowledged[0]["coordinates"] == ["org.springframework:spring-context@5.3.29"] and acknowledged[0]["sources"] == {
        "org.springframework:spring-context@5.3.29": "goal"}
    assert calls[0]["skill_engine_override"].covers_library(["org.springframework:spring-context", "spring-context"], (_REPO_SKILLS,)) is not True
    assert sorted(os.listdir(_REPO_SKILLS)) == ["activemq-artemis", "binary-wire-protocol", "ignite-java17", "qpid"]


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_a_changed_version_and_an_unlisted_dependency_are_the_plans_own_limitations_and_cancel_starts_nothing(tmp_path):
    from kriya.policy.approval import PlanReviewDecision
    goal, plan = _sealed_goal_and_plan(description="Create pom.xml with Spring 6.2.0 and org.example:new-lib:9.0.0")
    _we, legacy, calls, seen = await _sealed_run(tmp_path, lambda s: PlanReviewDecision("cancel", s.fingerprint), plan, goal)
    shown = {(x["library"], x["version"]): (x["source"], x["units"]) for x in seen[0].summary["knowledge_limitations"]}
    assert shown[("org.springframework:spring-context", "5.3.29")][0] == "goal"
    assert shown[("org.springframework:spring-context", "6.2.0")] == ("planning", ["s1"])      # another version: not the user's, a gap of its own
    assert shown[("org.example:new-lib", "9.0.0")] == ("planning", ["s1"])                     # a dependency only the Planner names
    # after the goal's 5.3.29 is acknowledged, 6.2.0 is still not resolved (exact coordinate, never the library at every version)
    from kriya.tools.knowledge import gap_resolved
    assert not gap_resolved({"library": "org.springframework:spring-context", "version": "6.2.0"}, ["org.springframework:spring-context@5.3.29"])
    assert gap_resolved({"library": "org.springframework:spring-context", "version": "5.3.29"}, ["org.springframework:spring-context@5.3.29"])
    # Cancel (a refused acknowledgement): no Developer, nothing written to the project
    assert calls == [] and legacy["failure_type"] == gc.PLAN_REVIEW_CANCELLED and not os.path.exists(os.path.join(str(tmp_path), "pom.xml"))


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_a_knowledge_limitation_nobody_acknowledged_never_reaches_a_unit_and_without_a_review_the_strict_stop_is_unchanged(tmp_path):
    from kriya.policy.approval import PlanReviewDecision
    goal, plan = _sealed_goal_and_plan()
    # "never asked" or an expired review: the limitations are not acknowledged - the run stops before any Developer call
    for answer in (lambda s: None, lambda s: PlanReviewDecision.none("APPROVAL_REVIEW_EXPIRED")):
        _we, legacy, calls, seen = await _sealed_run(tmp_path, answer, plan, goal)
        assert len(seen) == 1 and calls == [] and legacy["failure_type"] == gc.PLAN_REVIEW_UNANSWERED
    # an Approve of another subject (limitations not as shown) is never an acknowledgement
    _we, legacy, calls, _seen = await _sealed_run(tmp_path, lambda s: PlanReviewDecision("approve", "sha256:" + "0" * 64), plan, goal)
    assert calls == [] and legacy["failure_type"] == gc.PLAN_REVIEW_UNANSWERED
    # no plan-review channel (CLI, CI): the goal's gap stops the run before planning, exactly as before
    we, legacy, calls, _seen = await _sealed_run(tmp_path, None, plan, goal, reviewed=False)
    assert legacy["status"] == "knowledge_gap" and we.planner.run.await_count == 0 and calls == []
    assert [g["library"] for g in legacy["gap_report"]["gaps"]] == ["org.springframework:spring-context"]

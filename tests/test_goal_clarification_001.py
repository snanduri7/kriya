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
import json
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
    last = gc.BoundClarifications(bound.origin_run_id, bound.goal, bound.goal_sha256, bound.answers, gc.MAX_CLARIFICATION_ROUNDS, bound.answers_digest)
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

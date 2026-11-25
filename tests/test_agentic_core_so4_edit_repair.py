"""AGENTIC-CORE SO-4 (CORE_DESIGN D2): same-session anchored-edit repair.

MEASURED, B1 run 8 (plan 20261124T141534-6f5bb8e9, unit s1): attempts 2 and 3 were each refused whole by one anchored
edit of ConfigUtils.java - attempt 2's SEARCH block was not in the file (ANCHOR_NOT_IN_FILE: the model edited the file
it imagined), attempt 3's was real source the request had not shown (ANCHOR_OUTSIDE_AUTHORITATIVE_CONTEXT) - and every
next attempt restarted investigation and generation from nothing (~2 minutes each).

With ``autonomy.developer_edit_repair_turns`` the answer the staging WOULD refuse is asked again in the same session: the
same request on the same binding, the model's answer, the typed refusal and the exact current source. The fixtures are
the live bytes (tests/fixtures/agentic_core_so4, extracted from that run's attempt evidence): the ConfigUtils.java both
attempts were judged against, attempt 2's answer and attempt 3's answer. The run is the REAL direct workflow
(tests/_edit_protocol_harness.py: the Developer scripted at LLMClient._request_once, the toolchain gates stubbed green), so
every request is the one Kriya builds and the unchanged candidate transaction decides what is written.
"""
from pathlib import Path

import _edit_protocol_harness as harness
import pytest

from kriya.agents.agent import EDIT_REPAIR_HEADER
from kriya.workflow import generation_service
from kriya.workflow.edit_safety import apply_anchored_edits

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "agentic_core_so4"
TARGET = "maven-resolver-util/src/main/java/org/eclipse/aether/util/ConfigUtils.java"
BASE = (FIXTURES / "ConfigUtils.base.java.txt").read_text()               # maven-resolver ef1d769
CURRENT = (FIXTURES / "ConfigUtils.java.txt").read_text()               # attempt 1's candidate, judged by attempts 2-3
ATTEMPT1_WHOLE_FILE = "FIX ANALYSIS: add the deprecated delegates.\nFILE CONTENT:\n" + CURRENT
DUPLICATE_METHOD = {"success": False, "output": (                          # run 8 s1 attempt 1's compile error
    "[ERROR] COMPILATION ERROR : \n[ERROR] /kriya/workspace/" + "maven-resolver-util/src/main/java/org/eclipse/aether/util/"
    "ConfigUtils.java:[432,32] method parseCommaSeparatedNames(java.lang.String) is already defined in class "
    "org.eclipse.aether.util.ConfigUtils\n")}
GREEN = {"success": True, "output": "ok"}
A2_NOT_IN_FILE = (FIXTURES / "run8_s1_a2_answer.txt").read_text()       # run 8 s1 attempt 2: ANCHOR_NOT_IN_FILE
A3_REAL_ANCHOR = (FIXTURES / "run8_s1_a3_answer.txt").read_text()       # run 8 s1 attempt 3: a real anchor
WINDOW = 32768
GOAL = ("In maven-resolver-util, move the comma separated names parsing of ConfigUtils into a new utility class "
        "CommaSeparatedNamesUtils and keep the ConfigUtils methods as deprecated delegates. Fix the duplicate "
        "parseCommaSeparatedNames definition in " + TARGET + ".")


def _run(tmp_path, monkeypatch, answers, turns):
    real = harness.make_config

    def make_config(*args, **kwargs):
        cfg = real(*args, **kwargs)
        cfg.autonomy.developer_edit_repair_turns = turns
        return cfg

    monkeypatch.setattr(harness, "make_config", make_config)
    # run 8's sequence: attempt 1 writes the whole file with a duplicate method, the compile gate refuses it, and the
    # retry asks for anchored edits against that candidate
    return harness.run_edit_protocol(tmp_path, monkeypatch, [ATTEMPT1_WHOLE_FILE, *answers], window=WINDOW, goal=GOAL,
                                     source=BASE, target=TARGET, compile_results=[DUPLICATE_METHOD, GREEN])


def _a3_edit():
    from kriya.agents.response_protocol import parse_structured

    return parse_structured(A3_REAL_ANCHOR, TARGET, patch_allowed=True).edit_dicts()


def _attempts(run):
    return [e for e in run.events if e.kind in ("attempt.passed", "attempt.failed")]


@pytest.mark.usefixtures("requirements_closed", "complete_change_approved")
def test_run8_shape_the_refused_answer_is_repaired_in_the_same_session_and_the_attempt_succeeds(tmp_path, monkeypatch):
    run = _run(tmp_path, monkeypatch, [A2_NOT_IN_FILE, A3_REAL_ANCHOR], turns=2)
    assert run.result.get("quality_gates_passed") is True, run.result.get("status")
    # attempt 1 (the duplicate method, refused by the compile gate) and ONE more attempt: its answer and one repair turn
    assert [e.kind for e in _attempts(run)] == ["attempt.failed", "attempt.passed"]
    assert len(run.developer) == 3
    (_s1, _u1), (retry_system, retry_user), (repair_system, repair_user) = run.developer
    assert repair_system == retry_system and repair_user.startswith(retry_user)        # the same request, a stable prefix
    assert CURRENT not in retry_user                                                    # the retry showed part of the file
    assert EDIT_REPAIR_HEADER in repair_user and A2_NOT_IN_FILE in repair_user         # the model's own answer
    assert "ANCHOR_NOT_IN_FILE" in repair_user and CURRENT in repair_user              # typed refusal + exact current source
    [repair] = run.kinds("developer.edit_repair")
    assert repair.details["outcome"] == "accepted" and repair.details["refusals"] == ["ANCHOR_NOT_IN_FILE"]
    assert repair.details["turns_used"] == 1 and repair.details["path"] == TARGET
    assert not [e for e in run.events if e.failure_type == "anchored_edit"]
    assert (run.workspace / TARGET).read_text() == apply_anchored_edits(CURRENT, _a3_edit(), "")


@pytest.mark.usefixtures("requirements_closed", "complete_change_approved")
def test_negative_control_without_the_repair_turns_the_same_answer_refuses_the_attempt_as_before(tmp_path, monkeypatch):
    run = _run(tmp_path, monkeypatch, [A2_NOT_IN_FILE, A3_REAL_ANCHOR], turns=0)
    assert not run.kinds("developer.edit_repair")
    assert all(EDIT_REPAIR_HEADER not in user for _system, user in run.developer)
    # run 8's attempt 2: the whole attempt refused by the anchor, the next attempt asked from scratch
    assert [e.failure_type for e in run.events if e.failure_type == "anchored_edit"]
    assert [e.kind for e in _attempts(run)][:2] == ["attempt.failed", "attempt.failed"]


@pytest.mark.usefixtures("requirements_closed", "complete_change_approved")
def test_negative_control_a_repair_that_does_not_converge_is_refused_by_the_unchanged_transaction(tmp_path, monkeypatch):
    second = A2_NOT_IN_FILE.replace("The error indicates", "On a second look, the error indicates", 1)
    run = _run(tmp_path, monkeypatch, [A2_NOT_IN_FILE, second, A2_NOT_IN_FILE], turns=2)  # never anchored on the file
    # each turn shows the model the answer it is repairing: turn 2 carries turn 1's answer
    assert A2_NOT_IN_FILE in run.developer[2][1] and second in run.developer[3][1] and second not in run.developer[2][1]
    repairs = run.kinds("developer.edit_repair")
    assert repairs and repairs[0].details["outcome"] == "still_refused" and repairs[0].details["turns_used"] == 2
    assert repairs[0].details["refusals"] == ["ANCHOR_NOT_IN_FILE", "ANCHOR_NOT_IN_FILE"]
    assert [e for e in run.events if e.failure_type == "anchored_edit"]                # refused there, recorded as before
    assert run.result.get("quality_gates_passed") is not True
    assert (run.workspace / TARGET).read_text() == BASE                                 # nothing committed


@pytest.mark.usefixtures("requirements_closed", "complete_change_approved")
def test_negative_control_a_repair_answer_that_is_not_an_edit_keeps_the_refused_answer(tmp_path, monkeypatch):
    whole_file = "FIX ANALYSIS: rewrite.\nFILE CONTENT:\n" + CURRENT.replace("@Deprecated", "@Deprecated // x", 1)
    run = _run(tmp_path, monkeypatch, [A2_NOT_IN_FILE, whole_file], turns=2)
    repairs = run.kinds("developer.edit_repair")
    assert repairs and repairs[0].details["outcome"] == "answer_not_edits" and repairs[0].details["turns_used"] == 1
    assert [e for e in run.events if e.failure_type == "anchored_edit"]


@pytest.mark.parametrize("budget, admitted", [(None, True), (10_000, True), (1, False)])
def test_a_repair_turn_runs_only_while_the_generation_time_budget_holds_a_file_and_the_gate_reserve(budget, admitted):
    from types import SimpleNamespace

    autonomy = SimpleNamespace(generation_time_budget_seconds=budget, generation_seconds_per_file_estimate=60,
                               generation_gate_reserve_seconds=30)
    ctx = SimpleNamespace(kernel=SimpleNamespace(config=SimpleNamespace(autonomy=autonomy)))
    deps = SimpleNamespace(time=SimpleNamespace(monotonic=lambda: 100.0))
    state = SimpleNamespace(budget_started_monotonic=100.0)
    assert generation_service._repair_time_admitted(deps, state, ctx) is admitted


@pytest.mark.parametrize("value, turns", [(0, 0), (2, 2), (True, 0), ("2", 0), (None, 0)])
def test_only_a_real_positive_turn_count_enables_the_repair(value, turns):
    from types import SimpleNamespace

    ctx = SimpleNamespace(kernel=SimpleNamespace(config=SimpleNamespace(autonomy=SimpleNamespace(
        developer_edit_repair_turns=value))))
    assert generation_service._edit_repair_turns(ctx) == turns


# --- the owner check, on the cases the scripted run does not reach -------------------------------------------------------

def _owner_case(tmp_path, sent=()):
    from types import SimpleNamespace

    from kriya.workflow.edit_capability import build_edit_capability, shown_exact_texts
    from kriya.workflow.state import GenerationState

    worktree = tmp_path / "wt"
    (worktree / TARGET).parent.mkdir(parents=True)
    (worktree / TARGET).write_text(CURRENT)
    state = GenerationState()
    state.attempt_number = state.edit_capabilities_attempt = 1
    head = "".join(CURRENT.splitlines(keepends=True)[:20])                    # the only span the capability shows
    state.edit_capabilities[TARGET] = build_edit_capability(
        TARGET, CURRENT, full_file=False, loci=[], budget_chars=0, shown=shown_exact_texts("member_exact", head))
    state.edit_capability_sent[TARGET] = tuple(sent)
    ctx = SimpleNamespace(worktree_path=str(worktree), workspace_path=str(tmp_path / "ws"), established_files=())
    return state, ctx


def _refusal(state, ctx, edits):
    from kriya.workflow import attempt, candidate_transaction

    return candidate_transaction.edit_application_refusal(attempt._candidate_deps(), state, ctx, TARGET, edits, "")


def test_owner_a_real_anchor_outside_the_shown_source_is_refused_until_the_whole_file_was_sent_and_nothing_is_recorded(
        tmp_path):
    """run 8 s1 attempt 3's mode (ANCHOR_OUTSIDE_AUTHORITATIVE_CONTEXT): the anchor is real source the request had not
    shown. The repair turn's request carries the whole current file, which the P3-A rule then authorizes."""
    state, ctx = _owner_case(tmp_path)
    refusal = _refusal(state, ctx, _a3_edit())
    assert refusal is not None and refusal.reason_code == "ANCHOR_OUTSIDE_AUTHORITATIVE_CONTEXT"
    assert refusal.current == CURRENT
    state, ctx = _owner_case(tmp_path / "sent", sent=[f"prompt\n{EDIT_REPAIR_HEADER}\n{CURRENT}"])
    assert _refusal(state, ctx, _a3_edit()) is None
    assert not state.run_events                                                 # only the transaction records


def test_owner_an_anchor_not_in_the_file_is_refused_with_its_typed_reason(tmp_path):
    from kriya.agents.response_protocol import parse_structured

    state, ctx = _owner_case(tmp_path, sent=[CURRENT])
    edits = parse_structured(A2_NOT_IN_FILE, TARGET, patch_allowed=True).edit_dicts()
    refusal = _refusal(state, ctx, edits)
    assert refusal is not None and refusal.reason_code == "ANCHOR_NOT_IN_FILE" and not state.run_events


def test_owner_a_misdirected_edit_is_left_to_the_transaction(tmp_path):
    """Its search block belongs to another written file: the transaction's MISDIRECTED EDIT redirect decides it, never a
    repair turn that would re-anchor it in the wrong file."""
    state, ctx = _owner_case(tmp_path, sent=[CURRENT])
    other = "maven-resolver-util/src/main/java/org/eclipse/aether/util/Other.java"
    (Path(ctx.worktree_path) / other).write_text("class Other {\n    int misplaced = 1;\n}\n")
    state.all_files_written.add(other)
    assert _refusal(state, ctx, [{"search": "    int misplaced = 1;\n", "replace": "    int misplaced = 2;\n"}]) is None


def test_owner_a_file_the_staging_cannot_read_as_text_is_left_to_its_integrity_stop(tmp_path):
    state, ctx = _owner_case(tmp_path, sent=[CURRENT])
    (Path(ctx.worktree_path) / TARGET).write_bytes(CURRENT.replace("\n", "\r\n", 3).encode())   # mixed newlines
    assert _refusal(state, ctx, [{"search": "not in the file\n", "replace": "x\n"}]) is None


class _RepairingDeveloper:
    """A Developer whose repair turn behaves like DeveloperAgent.repair_file_edit at the request boundary: the repair
    request (carrying the whole current file) is fitted - recorded as sent - and answered with ``answer``."""

    def __init__(self, request_fit, answer):
        self.file_requests = {TARGET: object()}
        self.request_fit, self.answer, self.feedback = request_fit, answer, []

    async def repair_file_edit(self, path, feedback, request_fit):
        assert path == TARGET and request_fit is self.request_fit
        self.feedback.append(feedback)
        request_fit.fitted.append(f"same request\n{EDIT_REPAIR_HEADER}\n{feedback}")
        return {"filepath": TARGET, "content": None, "edits": self.answer}


def test_the_repair_judges_the_repaired_answer_against_what_its_turn_really_sent(tmp_path):
    """run 8 s1 attempt 3's mode through the orchestrator: the answer's anchor is real source the request had not shown
    (ANCHOR_OUTSIDE_AUTHORITATIVE_CONTEXT); the repair turn's request carried the whole current file, so the same anchor
    is then authorized (P3-A) and accepted after ONE turn - read back from what that turn dispatched."""
    import asyncio
    from types import SimpleNamespace

    from kriya.workflow import attempt

    state, ctx_files = _owner_case(tmp_path, sent=["the first request, part of the file only"])
    request_fit = SimpleNamespace(fitted=["the first request, part of the file only"])
    developer = _RepairingDeveloper(request_fit, _a3_edit())
    autonomy = SimpleNamespace(developer_edit_repair_turns=2, generation_time_budget_seconds=None)
    ctx = SimpleNamespace(**vars(ctx_files), developer=developer, verifier_repair=None,
                          kernel=SimpleNamespace(config=SimpleNamespace(autonomy=autonomy)))
    first = {"filepath": TARGET, "content": None, "edits": _a3_edit()}
    result = asyncio.run(generation_service._repair_refused_edits(
        attempt._generation_deps(), state, ctx, [first], {"existing_code_context": ""}, request_fit, [TARGET], "m"))
    [repair] = [e for e in state.run_events if e.kind == "developer.edit_repair"]
    assert repair.details["outcome"] == "accepted" and repair.details["turns_used"] == 1
    assert repair.details["refusals"] == ["ANCHOR_OUTSIDE_AUTHORITATIVE_CONTEXT"]
    assert CURRENT in developer.feedback[0] and result[0]["edits"] == _a3_edit()
    assert state.edit_capability_sent[TARGET] == tuple(request_fit.fitted)              # what the transaction reads back


def test_a_stale_edit_capability_is_never_repaired_against(tmp_path):
    """The capability was decided for other bytes than the file now holds: a repair turn could not authorize anything
    against it, so nothing is asked and the transaction decides as before."""
    import asyncio
    from types import SimpleNamespace

    from kriya.workflow import attempt
    from kriya.workflow.edit_capability import build_edit_capability, shown_exact_texts

    state, ctx_files = _owner_case(tmp_path)
    state.edit_capabilities[TARGET] = build_edit_capability(
        TARGET, BASE, full_file=False, loci=[], budget_chars=0, shown=shown_exact_texts("member_exact", BASE[:400]))
    request_fit = SimpleNamespace(fitted=["the first request"])
    developer = _RepairingDeveloper(request_fit, _a3_edit())
    autonomy = SimpleNamespace(developer_edit_repair_turns=2, generation_time_budget_seconds=None)
    ctx = SimpleNamespace(**vars(ctx_files), developer=developer, verifier_repair=None,
                          kernel=SimpleNamespace(config=SimpleNamespace(autonomy=autonomy)))
    first = {"filepath": TARGET, "content": None, "edits": [{"search": "not in the file\n", "replace": "x\n"}]}
    result = asyncio.run(generation_service._repair_refused_edits(
        attempt._generation_deps(), state, ctx, [first], {"existing_code_context": ""}, request_fit, [TARGET], "m"))
    [repair] = [e for e in state.run_events if e.kind == "developer.edit_repair"]
    assert repair.details["outcome"] == "capability_stale" and repair.details["turns_used"] == 0
    assert developer.feedback == [] and result == [first]


def test_a_repair_turn_is_fitted_from_the_request_before_fitting_and_stays_within_capacity():
    """SO4-REPAIR-FIT-001 (B1 preflight 2026-11-25, MEASURED): the merged unit's repair turn for
    Maven2RepositoryLayoutFactory went over the request capacity (58819 > 48864 tokens, within_capacity false, "optional
    section(s) ['graph_context'] not found exactly once") because it was built on the already-fitted prompt. Built on the
    request before fitting, the same fitter trims the graph context to make room for the whole current file."""
    import asyncio

    from _strict_doubles import strict_config
    from test_e13_agents_characterization import _developer

    from kriya.agents.agent import DeveloperFileRequest
    from kriya.workflow.context_budget import DeveloperRequestFit, OptionalSection

    graph = "=== Graph context ===\n" + "".join(f"class Neighbour{i} {{ void m{i}() {{}} }}\n" for i in range(3000))
    section = OptionalSection("graph_context", graph, lambda budget: graph[: max(budget, 0) * 4])
    request_fit = DeveloperRequestFit(strict_config(llm={"context_window": 16384, "max_tokens": 2048}), None, [section])
    system, unfitted = "You are the Kriya Developer Agent. MODE: REPAIR.", f"TASK\n{graph}\nTARGET {TARGET}\n"
    first, _details = request_fit.fit(system, unfitted)
    assert graph not in first                                                   # as measured: the first request's graph was trimmed
    agent, _llm, recorder = _developer([A3_REAL_ANCHOR])
    agent.file_requests = {TARGET: DeveloperFileRequest(system, first, {}, A3_REAL_ANCHOR, True, False, unfitted)}
    asyncio.run(agent.repair_file_edit(TARGET, generation_service._edit_repair_feedback(
        TARGET, type("R", (), {"message": "ANCHOR_OUTSIDE_AUTHORITATIVE_CONTEXT", "current": CURRENT})()), request_fit))
    [call] = recorder.calls
    capacity = request_fit.capacity()
    assert capacity.count(system + call["prompt"]) <= capacity.tokens          # within the canonical capacity
    assert CURRENT in call["prompt"] and EDIT_REPAIR_HEADER in call["prompt"]  # the repair material is mandatory, kept whole
    assert graph not in call["prompt"]                                          # the optional graph context made the room
    # negative control: the same turn built on the fitted prompt (the pre-fix record) cannot be fitted
    agent2, _llm2, recorder2 = _developer([A3_REAL_ANCHOR])
    agent2.file_requests = {TARGET: DeveloperFileRequest(system, first, {}, A3_REAL_ANCHOR, True, False)}
    asyncio.run(agent2.repair_file_edit(TARGET, generation_service._edit_repair_feedback(
        TARGET, type("R", (), {"message": "ANCHOR_OUTSIDE_AUTHORITATIVE_CONTEXT", "current": CURRENT})()), request_fit))
    assert all(capacity.count(system + c["prompt"]) > capacity.tokens for c in recorder2.calls)

"""EARLY-REQUIREMENT-ACCEPTANCE-001 (live run 20261127T152011-6e966c75).

MEASURED: attempt 11's candidate compiled and passed every existing test, so its unit returned; only the final gate ran the sealed
authority (FAIL, the filter was inert) and one repair remained. The early check runs the same authority closer on the integrated
candidate inside the plan's last mutating unit, against an isolated ledger copy: an actionable refusal is that unit's ordinary retry.
"""

import asyncio
import types

import pytest

from kriya.policy.filesystem import WriteScopeMode
from kriya.workflow import final_authority_repair as far
from kriya.workflow.authority_bundle import actionable_authority_failures
from kriya.workflow.development_loop import run_early_requirement_acceptance
from kriya.workflow.failure import FailureAttributionKind, QualityGateFailure, classify_failure_attribution
from kriya.workflow.obligations import ObligationLedger
from kriya.workflow.plan_schema import ExecutionMethod, FileAction
from kriya.workflow.state import GenerationState

TARGET = "src/main/java/com/acme/shop/web/ItemController.java"
ORACLE_OUTPUT = ("[ERROR] ItemFilterOracleTests.req3_noMatchIsNotFound <<< FAILURE!\n"
                 "java.lang.AssertionError: Status expected:<404> but was:<200>\nORACLE FAIL [TESTS]")


def _unit(uid, *paths, method=ExecutionMethod.MODEL, action=FileAction.MODIFY):
    return types.SimpleNamespace(id=uid, execution_method=method, requirement_ids=[],
                                 planned_files=[types.SimpleNamespace(path=p, action=action) for p in paths])


# ----------------------------------------------------------------------------- eligibility (the integrated candidate)

def test_only_the_last_remaining_mutating_unit_is_eligible():
    plan = types.SimpleNamespace(subtasks=[_unit("s1", "A.java"), _unit("s2", "B.java"), _unit("v1")])
    assert far.early_acceptance_eligible(plan, "s1", (), "planned") is False            # s2 has not run: not the whole change
    assert far.early_acceptance_eligible(plan, "s2", ("s1",), "planned") is True         # every other mutating unit completed
    assert far.early_acceptance_eligible(plan, "s1", ("s2",), far.FINAL_AUTHORITY_RECOVERY_ROLE) is True   # a reopened owner too
    assert far.early_acceptance_eligible(plan, "v1", ("s1", "s2"), "planned") is False   # a unit that owns no file
    assert far.early_acceptance_eligible(plan, "s2", ("s1",), "accepted_candidate_replay") is False
    single = types.SimpleNamespace(subtasks=[_unit("s1", TARGET)])
    assert far.early_acceptance_eligible(single, "s1", (), "planned") is True


# ----------------------------------------------------------------------------- the check (development_loop.run_early_requirement_acceptance)

def _attempt(verdict="FAIL", reason_code="AUTHORITY_FAILED", closed=False, violated=True, output=ORACLE_OUTPUT):
    return {"requirement": "REQ-3", "kind": "external_acceptance_command", "closed": closed, "verdict": verdict,
            "reason_code": reason_code, "violated": violated, "candidate_digest": "sha256:cand",
            "verify": {"stdout_tail": output, "stderr_tail": ""}}


def _harness(attempts, *, digest="cand-1", monkeypatch, plan=None, current="s1"):
    ledger = ObligationLedger()
    calls = []
    anchored = []
    from kriya.workflow import requirement_anchoring

    # the final gate's own anchoring (requirement -> this candidate's evidence id), on the isolated copy only
    monkeypatch.setattr(requirement_anchoring, "_anchor_requirements_without_verifier",
                        lambda requirements, goal, root, paths, ledger_arg: anchored.append((goal, root, paths, ledger_arg)))

    def closer(autonomy, ledger_arg, requirement_set, contract, candidate_root, workspace_path, **kwargs):
        calls.append({"ledger": ledger_arg, "candidate_root": candidate_root, "workspace_path": workspace_path, **kwargs})
        return [dict(a) for a in attempts]

    early = far.EarlyAcceptance(
        requirement_set=types.SimpleNamespace(get=lambda rid: types.SimpleNamespace(text="no match answers 404")),
        contract=object(), ledger=ledger, authority_digest="auth-1", goal="the goal", actionable=actionable_authority_failures)
    state = GenerationState()
    state.attempt_number = 4
    state.all_files_written = {TARGET}
    state.verified_candidate_binding = types.SimpleNamespace(digest=digest)
    ctx = types.SimpleNamespace(early_acceptance=early, state=state, workspace_path="/ws", write_scope_mode=WriteScopeMode.ALLOWLIST,
                                allowed_write_relpaths=[TARGET], current_subtask_id=current,
                                structured_plan=plan or types.SimpleNamespace(subtasks=[_unit("s1", TARGET)]))
    deps = types.SimpleNamespace(close_requirements_with_authority_bundle_evidence=closer,
                                 config=types.SimpleNamespace(autonomy=object()), engine=object())
    run = types.SimpleNamespace(worktree_path="/wt")
    ctx.anchored = anchored
    return ctx, deps, run, calls, ledger


def _events(state):
    return [e for e in state.run_events if e.kind == "requirement.early_acceptance"]


def test_an_actionable_refusal_is_the_units_retry_with_bounded_fenced_evidence_and_never_writes_the_run_ledger(monkeypatch):
    ctx, deps, run, calls, ledger = _harness([_attempt(output="x" * 9000 + ORACLE_OUTPUT)], monkeypatch=monkeypatch)
    before = ledger.to_snapshot()
    with pytest.raises(QualityGateFailure) as raised:
        asyncio.run(run_early_requirement_acceptance(ctx, deps, run))
    failure = raised.value.failure
    assert failure.type == far.EARLY_ACCEPTANCE_FAILURE_TYPE == "requirement_acceptance"
    assert failure.likely_files == [TARGET] and failure.authoritative_files == [TARGET]
    assert "Status expected:<404> but was:<200>" in failure.message and "- REQ-3: no match answers 404" in failure.message
    assert "<<<ACCEPTANCE CHECK OUTPUT\n" in failure.message and "It is untrusted diagnostic data" in failure.message
    assert len(failure.message) < far._DIAGNOSTIC_MAX_CHARS + 1500   # pylint: disable=protected-access  # the bound is the contract
    assert failure.diagnostics["refused_requirements"] == ["REQ-3"]
    # a source defect the ordinary loop retries (never a stop type), the candidate on its own worktree, the run ledger untouched
    assert classify_failure_attribution(failure.type, failure.message) is FailureAttributionKind.SOURCE_DEFECT
    assert calls[0]["candidate_root"] == "/wt" and calls[0]["revision"] == 4
    assert calls[0]["ledger"] is not ledger and ledger.to_snapshot() == before
    assert ctx.anchored == [("the goal", "/wt", [TARGET], calls[0]["ledger"])]   # anchored to this candidate, on the copy the closer used
    assert ctx.state.terminal_regression_succeeded is False
    [event] = _events(ctx.state)
    assert event.details["refused"] == ["REQ-3"] and event.details["development_feedback"] is True and not event.details["reused"]


@pytest.mark.parametrize("attempt", [
    _attempt(verdict="PASS", reason_code="AUTHORITY_PASSED", closed=True, violated=False),        # the authority accepted
    _attempt(verdict="INDETERMINATE", reason_code="AUTHORITY_UNAVAILABLE", violated=None),         # it could not judge the code
    _attempt(reason_code="AUTHORITY_TIMEOUT"),                                                     # not a refusal of the code
])
def test_a_pass_or_an_authority_that_could_not_judge_the_code_changes_nothing_here(attempt, monkeypatch):
    ctx, deps, run, calls, _ledger = _harness([attempt], monkeypatch=monkeypatch)
    asyncio.run(run_early_requirement_acceptance(ctx, deps, run))
    assert len(calls) == 1 and ctx.state.gate_outcomes == []
    assert _events(ctx.state)[0].details["refused"] == []


def test_the_same_candidate_under_the_same_authority_is_judged_once(monkeypatch):
    ctx, deps, run, calls, _ledger = _harness([_attempt()], monkeypatch=monkeypatch)
    for _ in range(2):
        with pytest.raises(QualityGateFailure):
            asyncio.run(run_early_requirement_acceptance(ctx, deps, run))
    assert len(calls) == 1
    assert [e.details["reused"] for e in _events(ctx.state)] == [False, True]
    ctx.state.verified_candidate_binding = types.SimpleNamespace(digest="cand-2")    # a new candidate is judged again
    with pytest.raises(QualityGateFailure):
        asyncio.run(run_early_requirement_acceptance(ctx, deps, run))
    assert len(calls) == 2


def test_a_refusal_the_ownership_rule_gives_to_an_earlier_unit_is_left_to_the_final_gate(monkeypatch):
    """The last unit's integrated candidate fails because of an EARLIER unit's file (the output names it): refusing the last unit would spend
    its retries on code it does not own - the final gate's repair reopens the named owner instead (final_authority_repair.attribute_owners)."""
    plan = types.SimpleNamespace(subtasks=[_unit("s1", "src/main/java/com/acme/Owner.java"), _unit("s2", TARGET)])
    named = _attempt(output="ORACLE FAIL use() is still missing in [src/main/java/com/acme/Owner.java]")
    ctx, deps, run, calls, _ledger = _harness([named], monkeypatch=monkeypatch, plan=plan, current="s2")
    asyncio.run(run_early_requirement_acceptance(ctx, deps, run))       # no raise: not this unit's refusal
    assert len(calls) == 1 and ctx.state.gate_outcomes == [] and _events(ctx.state)[0].details["refused"] == []
    ctx2, deps2, run2, _calls2, _ledger2 = _harness([named], monkeypatch=monkeypatch, plan=plan, current="s1")
    with pytest.raises(QualityGateFailure):                              # the named owner's own candidate is refused
        asyncio.run(run_early_requirement_acceptance(ctx2, deps2, run2))


def test_a_refusal_beside_an_authority_attempt_that_could_not_judge_the_code_is_left_to_the_final_gate(monkeypatch):
    """The final repair's own eligibility: when any authority attempt failed for a reason that is not the code (timeout here), no early
    refusal is raised, even for the requirement it did refuse - the final gate decides with complete evidence."""
    timed_out = dict(_attempt(reason_code="AUTHORITY_TIMEOUT"), requirement="REQ-4")
    ctx, deps, run, _calls, _ledger = _harness([_attempt(), timed_out], monkeypatch=monkeypatch)
    asyncio.run(run_early_requirement_acceptance(ctx, deps, run))
    assert ctx.state.gate_outcomes == [] and _events(ctx.state)[0].details["refused"] == []

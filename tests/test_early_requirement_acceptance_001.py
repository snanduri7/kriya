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


def test_an_actionable_refusal_is_the_units_retry_without_the_hidden_output_and_never_writes_the_run_ledger(monkeypatch):
    ctx, deps, run, calls, ledger = _harness([_attempt(output="x" * 9000 + ORACLE_OUTPUT)], monkeypatch=monkeypatch)
    before = ledger.to_snapshot()
    with pytest.raises(QualityGateFailure) as raised:
        asyncio.run(run_early_requirement_acceptance(ctx, deps, run))
    failure = raised.value.failure
    assert failure.type == far.EARLY_ACCEPTANCE_FAILURE_TYPE == "requirement_acceptance"
    assert failure.likely_files == [TARGET] and failure.authoritative_files == [TARGET]
    assert "- REQ-3: no match answers 404" in failure.message
    # AUTHORITY-OUTPUT-CONFIDENTIALITY-001: the hidden check's output never reaches the retry (neither its lines nor its bulk); the file it
    # names by path is Kriya's own fact about a file the Developer holds
    assert "Status expected" not in failure.message and "ItemFilterOracleTests" not in failure.message and "xxxx" not in failure.message
    assert "ORACLE FAIL" not in failure.raw_output and "ACCEPTANCE CHECK OUTPUT" not in failure.message
    assert "The check's own output is confidential" in failure.message and len(failure.message) < 1500
    assert failure.diagnostics["refused_requirements"] == ["REQ-3"]
    # a source defect the ordinary loop retries (never a stop type), the candidate on its own worktree, the run ledger untouched
    assert classify_failure_attribution(failure.type, failure.message) is FailureAttributionKind.SOURCE_DEFECT
    assert calls[0]["candidate_root"] == "/wt" and calls[0]["revision"] == 4
    assert calls[0]["ledger"] is not ledger and ledger.to_snapshot() == before
    assert ctx.anchored == [("the goal", "/wt", [TARGET], calls[0]["ledger"])]   # anchored to this candidate, on the copy the closer used
    assert ctx.state.terminal_regression_succeeded is False
    [event] = _events(ctx.state)
    assert event.details["refused"] == ["REQ-3"] and event.details["development_feedback"] is True and not event.details["reused"]
    # ... while the operator's evidence keeps what the hidden check printed (mirrored to the evidence store; never a prompt)
    [verdict] = event.details["verdicts"]
    assert "Status expected:<404> but was:<200>" in verdict["operator_only_output"]["stdout_tail"]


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


# ----------------------------------------------------------------------------- AUTHORITY-OUTPUT-CONFIDENTIALITY-001: the model-facing boundary

MARKER = "KRIYA-HIDDEN-MARKER-5c1e"   # a hidden oracle's own bytes (an echoed hidden test, a case value): never in a model request


def test_no_byte_of_a_hidden_authoritys_output_reaches_any_model_text_while_attribution_still_reads_it():
    from kriya.workflow import authority_bundle as ab

    attempt = _attempt(output=f"{MARKER} stdout case value\nORACLE FAIL [REQ-3] in [{TARGET}]\n")
    attempt["verify"]["stderr_tail"] = f"{MARKER} stderr: javac echo of HiddenOracleTest.java\n"
    actionable, blocking = ab.actionable_authority_failures([attempt])
    assert not blocking and MARKER in actionable["REQ-3"], "the raw output stays the operator's evidence and attribution's input"
    plan = types.SimpleNamespace(subtasks=[_unit("s1", "Other.java"), _unit("s2", TARGET)])
    assert far.attribute_owners(plan, actionable) == (["s2"], "planned_file"), "attribution still reads the exact path in the raw output"
    statements = {"REQ-3": "no match answers 404"}
    texts = {
        "visible": far.model_visible_refusal(actionable, [TARGET, "Other.java"]),
        "recovery": far.recovery_context(owner_id="s2", owner_files=[TARGET], requirements=statements, diagnostics=actionable),
        "early": far.early_acceptance_text(requirements=statements, owner_files=[TARGET], diagnostics=actionable),
        "triage": far.triage_text(requirements=statements, diagnostics=actionable, candidate_files=[TARGET, "Other.java"]),
    }
    for name, text in texts.items():
        assert MARKER not in text and "ORACLE FAIL" not in text and "javac" not in text, (name, text)
        assert f'It names these files of the candidate: ["{TARGET}"]' in text, (name, text)
    assert all("- REQ-3: no match answers 404" in texts[name] for name in ("recovery", "early", "triage"))
    # a file the output does not name is never claimed; a file outside the given set is never revealed
    assert far.model_visible_refusal(actionable, ["Other.java"]).endswith("It names none of the candidate files listed here by path.")

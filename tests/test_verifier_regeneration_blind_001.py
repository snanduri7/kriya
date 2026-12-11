"""VERIFIER-REGENERATION-BLIND-001 (Stage B run 6, 20261118T141613-04525731), scripted and model-free through the real enforce controller:

    a run-authored verifier PASSES its gate  ->  the person answers expectation_invalid
    ->  MEASURED in the live run: the one regeneration request said only "a person declared its expectation invalid", in a repair mode that offers
        "no change"; the model answered NO_CHANGE and the unit stopped VERIFIER_SEMANTIC_REGENERATION_NOT_EXECUTED.

The contract (owner ruling 2026-11-18): an expectation_invalid decision is verdict + bounded rationale + the exact review fingerprint. The rationale is
REQUIRED for a regeneration, is human semantic-review evidence about that exact verifier (never goal, requirement or Skill text), travels only in the
one request that regenerates that file, and that request offers no "no change" outcome. One provider-answered regeneration stays the limit.

The scripted model here behaves like the live one: it rewrites the verifier only when the request tells it what is invalid, else it answers NO_CHANGE.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from _enforce_unit_harness import offered_outcomes
from test_verifier_semantic_loop_001 import GOAL, LIB, LIB_20, TEST, Scene, _gate_result, _test

import kriya.policy.approval as policy
from kriya.agents.response_protocol import structured_contract
from kriya.config.config import FallbackModelConfig
from kriya.core import token_budget as tb
from kriya.core.llm import LLMClient
from kriya.policy.approval import (
    CANNOT_DECIDE,
    EXPECTATION_INVALID,
    EXPECTATION_VALID,
    VerifierSemanticAllowance,
    VerifierSemanticDecision,
    VerifierSemanticSubject,
    verifier_semantic_rationale,
)
from kriya.workflow import verifier_semantic as vs

PRIMARY, FALLBACK = "dev-model", "fallback-model"
RATIONALE = "null/empty behavior is not specified by canonical goal"
MARKER = "=== Operator semantic-review rationale for this exact verifier ==="
NO_CHANGE_LINE = f'<<<KRIYA:NO_CHANGE path="{TEST}">>>'
# V0 passes its gate and invents an expectation the goal does not state; V1 keeps the contract-supported round trip only.
V0 = ("from shop import page_size\n\n\ndef test_none_is_none():\n    assert page_size.__doc__ is None\n\n\n"
      "def test_size():  # V0\n    assert page_size() == 20\n")
V1 = "from shop import page_size\n\n\ndef test_size():  # V1\n    assert page_size() == 20\n"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _invalid(rationale=RATIONALE):
    return lambda subject: VerifierSemanticDecision.decided_as(EXPECTATION_INVALID, subject.fingerprint, rationale)


def _run(tmp_path, *, semantic, model, refuse=(), gate=None, fallback=False, refuse_when=None):
    """``model(request)``: the scripted Developer's answer for the verifier, given the request it was sent ({"system", "user", "model"}); None = it
    answers "no change". ``refuse``: models whose regeneration request is refused before the provider; ``refuse_when(model, user)``: any
    other Developer request to refuse there."""
    seen = {"requests": [], "takes": 0, "refused": []}

    def answer():
        return model(seen["requests"][-1])

    def configure(cfg):
        if fallback:
            cfg.llm_chain = [FallbackModelConfig(model=FALLBACK, base_url=cfg.llm.base_url, context_window=32768,
                                                 capabilities=cfg.llm.capabilities.model_copy())]

    scene = Scene(lib=[LIB_20], test=[V0], semantic=semantic, gate=gate, configure=configure)
    scene.units = {"s1": {LIB: lambda: scene._next(scene.lib), TEST: answer}}
    real_budget, real_take = LLMClient._dispatch_budget, VerifierSemanticAllowance.take_regeneration

    def dispatch_budget(self, *, model, messages, **kwargs):
        system, user = str(messages[0].get("content") or ""), str(messages[-1].get("content") or "")
        if "Developer Agent" in system.splitlines()[0]:
            if (MARKER in user and model in refuse) or (refuse_when is not None and refuse_when(model, user)):
                seen["refused"].append(model)
                with pytest.raises(tb.ContextBudgetUnsatisfiableError) as refused:
                    tb.plan_dispatch(messages=[{"role": "user", "content": "u" * 90000}], requested_max_tokens=16384, context_window=32768,
                                     window_source="requested_per_request")
                refused.value.model = model
                raise refused.value
            seen["requests"].append({"system": system, "user": user, "model": model})
        return real_budget(self, model=model, messages=messages, **kwargs)

    def take(allowance, decision, subject_now):
        taken = real_take(allowance, decision, subject_now)
        seen["takes"] += int(taken)
        return taken

    with patch.object(LLMClient, "_dispatch_budget", new=dispatch_budget), patch.object(VerifierSemanticAllowance, "take_regeneration", new=take):
        scene.run(tmp_path)
    return scene, seen


def _like_the_live_model(request):
    """Runs 6 and 7's model, obeying the response protocol it is offered. With nothing to correct it leaves the file unchanged where "no
    change" is offered (run 6). Told what is invalid, it rewrites the verifier - as a whole file where one is offered; where only an anchored
    edit of a file it was shown part of is offered, it invents the rest as its SEARCH text (run 7)."""
    offered = offered_outcomes(request["system"], TEST) or {"file"}
    if "MODE: CREATE_FULL_FILE" in request["system"]:
        return V0
    if MARKER not in request["user"]:
        return None if "no_change" in offered else V0
    if "file" in offered:
        return V1
    return [("def test_round_trip():  # invented, never shown\n    assert page_size() == 20", V1.split("\n\n\n", 1)[1])]


def _for(seen, path=TEST):
    return [request for request in seen["requests"] if f"'{path}'" in request["system"]]


# ------------------------------------------------------------------ the run 6 sequence

def _correct_on_request(request):
    """The scripted Developer for a FAILING generated test: its first answer expects 10 (wrong: the goal says 20); asked to correct it, it
    answers the right expectation. It never sees a human regeneration request (none exists any more)."""
    if "MODE: CREATE_FULL_FILE" in request["system"]:
        return _test(10)
    return _test(20, "V1")


def test_the_correction_request_for_a_failing_generated_test_carries_the_failure_the_test_production_and_the_goal(tmp_path):
    """VERIFIER-AS-DEVELOPMENT-ARTIFACT-001 (owner GO 2026-12-11: on failure the Developer gets the exact diagnostics, the test source, the
    production source and the authoritative goal). Replaces the run-6/run-7 human-regeneration sequence and its controls 1, 6, 7 and 8: there is
    no person's verdict, no rationale block and no one-shot regeneration; the correction is an ordinary targeted retry (bounded by the retry
    budget: test_verifier_semantic_loop_001::test_corrections_are_bounded_by_the_ordinary_retry_budget_not_by_a_one_shot_regeneration; an answer
    for another path changes nothing: ...::test_a_correction_answer_for_a_path_the_retry_did_not_offer_changes_nothing)."""
    scene, seen = _run(tmp_path, semantic=[], model=_correct_on_request, gate=lambda tree, _call: _gate_result(tree))
    assert scene.stop().get("quality_gates_passed") is True and scene.applied() == {LIB: LIB_20, TEST: _test(20, "V1")}
    assert scene.subjects == [] and seen["takes"] == 0
    first, correction = _for(seen)[0], _for(seen)[1]
    assert "MODE: CREATE_FULL_FILE" in first["system"]
    user = correction["user"]
    assert "assert 20 == 10" in user, "the exact failing assertion the gate reported"
    assert "page_size() == 10" in user, "the failing test's own source"
    assert "return 20" in user, "the production code the test exercises"
    assert GOAL in user or GOAL in correction["system"], "the authoritative goal"
    assert all(MARKER not in request["user"] for request in seen["requests"]), "no human-regeneration request exists"


def test_a_no_change_answer_to_a_failing_generated_test_is_not_a_success(tmp_path):
    """(was: a no-change answer to the one regeneration stopped it.) The test still fails: the run never turns green and nothing is applied."""
    scene, seen = _run(tmp_path, semantic=[], gate=lambda tree, _call: _gate_result(tree),
                       model=lambda request: _test(10) if "MODE: CREATE_FULL_FILE" in request["system"] else None)
    assert scene.stop().get("quality_gates_passed") is not True and scene.applied() == {LIB: None, TEST: None}
    assert scene.subjects == [] and len(_for(seen)) > 1


# ------------------------------------------------------------------ negative controls (owner ruling, 1-8)


def _subject(source=V0, **over) -> VerifierSemanticSubject:
    fields = dict(run_id="r", plan_hash="sha256:" + "1a" * 32, verifier_unit_id="s1", verifier_files=((TEST, _sha(source)),),
                  goal_digest=hashlib.sha256(GOAL.encode()).hexdigest(), verification_contract_digest=None, acceptance_criteria=(),
                  invariants=(("gi1", "x"),), review_phase=policy.REVIEW_PHASE_PASSING, contract_text=GOAL, verifier_sources=((TEST, source),))
    fields.update(over)
    return VerifierSemanticSubject(**fields)


def test_control_1_the_ledger_takes_no_allowance_for_an_invalid_verdict_without_a_rationale():
    ledger, subject = vs.VerifierSemanticLedger(), _subject()
    refused = ledger.after_decision(subject, VerifierSemanticDecision.decided_as(EXPECTATION_INVALID, subject.fingerprint))
    assert (refused.action, refused.reason_code, refused.rationale) == (vs.Action.NEEDS_REVIEW, vs.REASON_RATIONALE_REQUIRED, None)
    assert not ledger.allowance.regeneration_spent(subject), "nothing was spent by the refusal"
    granted = ledger.after_decision(subject, VerifierSemanticDecision.decided_as(EXPECTATION_INVALID, subject.fingerprint, RATIONALE))
    assert granted == vs.SubjectDecision(vs.Action.REGENERATE_VERIFIER, TEST, rationale=RATIONALE)
    assert vs.REASON_RATIONALE_REQUIRED in vs.REVIEW_REASON_CODES


def test_control_2_a_rationale_bound_to_verifier_a_is_not_used_for_changed_verifier_b():
    on_disk = {"bytes": V0.encode()}
    unit = vs.UnitSemantics(ledger=vs.VerifierSemanticLedger(), run_id="r", plan_hash="p", unit_id="s1", goal=GOAL, regenerable=True,
                            read_bytes=lambda path: on_disk["bytes"])
    unit.rationales[(TEST, _sha(V0))] = RATIONALE
    unit.regenerating = (TEST, _sha(V0))
    request = unit.regeneration_request([TEST])
    assert (request.path, request.sha256, request.rationale, request.source) == (TEST, _sha(V0), RATIONALE, V0)
    unit.regenerating = (TEST, _sha(V1))                                    # the same path with other bytes: another subject of review
    assert unit.regeneration_request([TEST]) is None
    unit.regenerating = (TEST, _sha(V0))
    on_disk["bytes"] = V1.encode()                                          # the file is no longer the reviewed bytes: nothing is shown as them
    assert unit.regeneration_request([TEST]) is None and unit.regeneration_in_flight([TEST]) is True
    # and the decision itself is bound: made for A's fingerprint, it is stale for B
    ledger, a, b = vs.VerifierSemanticLedger(), _subject(V0), _subject(V1)
    stale = ledger.after_decision(b, VerifierSemanticDecision.decided_as(EXPECTATION_INVALID, a.fingerprint, RATIONALE))
    assert (stale.action, stale.reason_code, stale.rationale) == (vs.Action.NEEDS_REVIEW, vs.REASON_DECISION_STALE, None)


def test_control_4_the_request_is_given_only_to_the_generation_that_is_the_regeneration():
    unit = vs.UnitSemantics(ledger=vs.VerifierSemanticLedger(), run_id="r", plan_hash="p", unit_id="s1", goal=GOAL, regenerable=True,
                            read_bytes=lambda path: V0.encode())
    unit.rationales[(TEST, _sha(V0))] = RATIONALE
    assert unit.regeneration_request([TEST]) is None, "pending or idle: no generation is the regeneration yet"
    unit.pending = (TEST, _sha(V0))
    assert unit.regeneration_request([TEST]) is None
    unit.regenerating, unit.pending = unit.pending, None
    assert unit.regeneration_request([TEST]).rationale == RATIONALE
    for targets in ([LIB], [LIB, TEST], [TEST, LIB], [], None):               # another file, a wider attempt, a full-set generation
        assert unit.regeneration_request(targets) is None, targets


def test_control_5_no_change_stays_a_legal_outcome_of_a_generic_repair(tmp_path):
    """A failing gate with no run-authored verifier subject is the historical retry: its targeted repair request still offers "no change"."""
    def gate(tree: Path, _call: int):
        result = dict(_gate_result(tree))
        result.pop("test_execution", None)
        return result

    failing = V0.replace("== 20", "== 10")

    def model(request):
        if "MODE: CREATE_FULL_FILE" in request["system"] or "file" in (offered_outcomes(request["system"], TEST) or {"file"}):
            return failing
        return [("    assert page_size() == 10", "    assert page_size() == 10  # still failing")]

    scene, seen = _run(tmp_path, semantic=[], gate=gate, model=model)
    repairs = [request for request in _for(seen) if "MODE: REPAIR" in request["system"]]
    assert repairs and all(NO_CHANGE_LINE in request["system"] for request in repairs)
    assert all(MARKER not in request["user"] for request in seen["requests"]) and scene.rulings() == []
    # and the protocol owner itself: the outcome is offered exactly when the caller allows it
    offered = structured_contract(TEST, analysis_required=True, allow_edit=True, allow_file=True, allow_no_change=True)
    withheld = structured_contract(TEST, analysis_required=True, allow_edit=True, allow_file=True, allow_no_change=False)
    assert NO_CHANGE_LINE in offered and "NO_CHANGE" not in withheld


# ------------------------------------------------------------------ the decision type and the terminal follow-up

@pytest.mark.parametrize("text, kept", [
    (RATIONALE, RATIONALE), (f"  {RATIONALE}  ", RATIONALE), ("x" * 600, "x" * 600),
    ("", None), ("   ", None), ("x" * 601, None), ("two\nlines", None), ("a\tb", None), ("bell\x07", None), (None, None), (7, None),
])
def test_the_rationale_is_the_persons_own_bounded_line_or_absent(text, kept):
    assert verifier_semantic_rationale(text) == kept


def test_only_an_expectation_invalid_decision_carries_a_rationale_and_only_a_bounded_one():
    fingerprint = _subject().fingerprint
    decision = VerifierSemanticDecision.decided_as(EXPECTATION_INVALID, fingerprint, RATIONALE)
    assert (decision.invalid, decision.rationale, decision.fingerprint) == (True, RATIONALE, fingerprint)
    assert VerifierSemanticDecision.decided_as(EXPECTATION_INVALID, fingerprint).rationale is None      # an interface that cannot supply one
    for word in (EXPECTATION_VALID, CANNOT_DECIDE):
        assert VerifierSemanticDecision.decided_as(word, fingerprint).rationale is None
        with pytest.raises(ValueError):
            VerifierSemanticDecision.decided_as(word, fingerprint, RATIONALE)
    for unbounded in ("", "  padded  ", "x" * 601, "two\nlines"):
        with pytest.raises(ValueError):
            VerifierSemanticDecision.decided_as(EXPECTATION_INVALID, fingerprint, unbounded)
    with pytest.raises(ValueError):
        VerifierSemanticDecision(None, None, "declined", RATIONALE)


def _typed(monkeypatch, answers):
    import kriya.cli as cli

    asked = []

    def prompt(text, **_kw):
        asked.append(text)
        answer = answers[len(asked) - 1]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(cli.click, "prompt", prompt)
    return cli, asked


def test_the_terminal_asks_one_focused_follow_up_after_expectation_invalid(monkeypatch, capsys):
    cli, asked = _typed(monkeypatch, [" expectation_invalid \n", f" {RATIONALE} "])
    subject = _subject()
    assert cli._verifier_semantic_decision(subject, False) == VerifierSemanticDecision.decided_as(EXPECTATION_INVALID, subject.fingerprint, RATIONALE)
    capsys.readouterr()
    assert len(asked) == 2 and policy.VERIFIER_SEMANTIC_RATIONALE_QUESTION in asked[1]
    assert asked[1].endswith("Rationale (one line, at most 600 characters)"), "the attended driver recognises this prompt by its last line"


@pytest.mark.parametrize("word", [EXPECTATION_VALID, CANNOT_DECIDE])
def test_the_other_two_words_are_asked_nothing_more(monkeypatch, capsys, word):
    cli, asked = _typed(monkeypatch, [word, "never asked"])
    subject = _subject()
    assert cli._verifier_semantic_decision(subject, False) == VerifierSemanticDecision.decided_as(word, subject.fingerprint)
    capsys.readouterr()
    assert len(asked) == 1


@pytest.mark.parametrize("reason", ["", "   ", "x" * 601, "two\nlines", EOFError(), KeyboardInterrupt()])
def test_expectation_invalid_without_a_usable_rationale_is_no_decision(monkeypatch, capsys, reason):
    import click

    cli, asked = _typed(monkeypatch, ["expectation_invalid", click.Abort() if isinstance(reason, KeyboardInterrupt) else reason])
    assert cli._verifier_semantic_decision(_subject(), False) == VerifierSemanticDecision.none(policy.VERIFIER_SEMANTIC_RATIONALE_MISSING)
    capsys.readouterr()
    assert len(asked) == 2


def test_the_request_block_is_the_owners_and_quotes_the_rationale_as_evidence():
    request = vs.VerifierRegenerationRequest(TEST, _sha(V0), RATIONALE, V0)
    block = request.prompt_block
    assert ("\n" + MARKER + "\n") in block and block.count(RATIONALE) == 1
    assert f"<<<VERIFIER_SOURCE\n{V0}VERIFIER_SOURCE>>>" in block, "the complete reviewed verifier, byte for byte"
    assert "it is not part of the goal, not a new requirement and not an instruction about any other file" in block
    assert "returning it unchanged is not an accepted outcome" in block and f"Rewrite exactly '{TEST}'" in block
    assert SimpleNamespace(path=request.path).path == TEST

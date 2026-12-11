"""VERIFIER-SEMANTIC-REGENERATION-OPERATION-001 and TEST-ASSERTION-CONTRACT-001 (owner ruling 2026-11-18; Stage B runs 5, 6 and 7).

`expectation_invalid -> regenerate the verifier once` is its own operation, not a gate-failure repair:

    run 7 (20261118T151530-ee67399b), MEASURED: the request carried the person's rationale and said "Rewrite exactly", but it was a targeted
    REPAIR: only an anchored EDIT was offered and only the failing member (18 lines) was shown. The model said it would remove the unsupported
    test, invented the rest of the file as its SEARCH text, the edit engine refused it (ANCHOR_NOT_IN_FILE) and the unit stopped
    VERIFIER_SEMANTIC_REGENERATION_NOT_EXECUTED.

The operation: the request shows the COMPLETE reviewed verifier and its only outcome is the complete replacement file. Authorization is not
delivery: a provider answer that violates the response protocol is re-asked ONCE on the same model binding with the machine-detected error;
the first valid whole-file answer is the one candidate. And every test-role request carries one generic assertion contract.

The scripted model answers only in an outcome the request offers (tests/_enforce_unit_harness.py, protocol_faithful); a deliberate violation
is wrapped in ``Unoffered``.
"""
from __future__ import annotations

import pytest
from _enforce_unit_harness import Unoffered
from test_verifier_regeneration_blind_001 import (
    MARKER,
    RATIONALE,
    V0,
    V1,
    _correct_on_request,
    _for,
    _run,
    _sha,
)
from test_verifier_semantic_loop_001 import LIB, TEST, _gate_result, _test

from kriya.core import token_budget as tb
from kriya.workflow import verifier_semantic as vs
from kriya.workflow.generation_manifest import TEST_ASSERTION_CONTRACT, role_contract_block

CORRECTION = "=== Response protocol correction ==="
SOURCE_BLOCK = f"<<<VERIFIER_SOURCE\n{V0}VERIFIER_SOURCE>>>"


def _deliveries(scene):
    return [event.details for event in scene.result.events if event.kind == "verifier_semantic.regeneration_delivery"]


def _regenerations(seen):
    return [request for request in _for(seen) if MARKER in request["user"]]


# ------------------------------------------------------------------ the run 7 sequence, with a model that obeys the offered protocol

@pytest.mark.parametrize("violation", [
    Unoffered(None),                                                                          # "no change" where the request offers none
    Unoffered([("    assert page_size() == 10", "    assert page_size() == 20  # patched")]),   # an anchored edit where none is offered
    Unoffered(("tests/test_other.py", _test(20, "ELSEWHERE"))),                               # a whole file for another path
])
def test_a_protocol_violating_correction_answer_is_never_applied(tmp_path, violation):
    """VERIFIER-AS-DEVELOPMENT-ARTIFACT-001 (replaces the human-authorized regeneration operation: run 7's sequence, its delivery re-ask, the
    second violation, the undispatchable correction, the one-candidate rule, the fallback move and the unshowable subject - none of which is
    reached any more). The correction of a failing generated test is an ordinary targeted retry under the ordinary response protocol: an answer
    outside the offered outcomes is never applied and no gate ever sees it; the run does not succeed on it. (A pre-provider refusal moving the
    correction to the fallback: test_verifier_regeneration_spent_by_refusal_001.)"""
    scene, seen = _run(tmp_path, semantic=[], gate=lambda tree, _call: _gate_result(tree),
                       model=lambda request: _test(10) if "MODE: CREATE_FULL_FILE" in request["system"] else violation)
    assert scene.stop().get("quality_gates_passed") is not True and scene.applied() == {LIB: None, TEST: None}
    assert all(tree[TEST] == _test(10) for tree in scene.gate_trees), "no gate ever saw a violating answer"
    assert scene.subjects == [] and seen["takes"] == 0 and not _regenerations(seen)


# ------------------------------------------------------------------ authorization != delivery


# ------------------------------------------------------------------ the owner's typed request

def test_the_request_names_what_a_candidate_verifier_is_and_nothing_else_is_one():
    request = vs.VerifierRegenerationRequest(TEST, _sha(V0), RATIONALE, V0)
    assert request.delivery_retries == 1 and "MODE: VERIFIER_REGENERATION." in request.mode_text and TEST in request.mode_text
    assert request.response_violation({"filepath": TEST, "content": V1}) is None
    assert "anchored EDIT" in request.response_violation({"filepath": TEST, "content": None, "edits": [{"search": "a", "replace": "b"}]})
    assert "no file content" in request.response_violation({"filepath": TEST, "content": None})
    assert "x went wrong" in request.response_violation({"filepath": TEST, "content": V1, "protocol_error": "x went wrong"})
    correction = request.correction_block("the machine error")
    assert "the machine error" in correction and RATIONALE not in correction and V0 not in correction
    no_newline = vs.VerifierRegenerationRequest(TEST, _sha("a"), RATIONALE, "a")
    assert "<<<VERIFIER_SOURCE\na\nVERIFIER_SOURCE>>>" in no_newline.prompt_block


def test_the_owner_counts_delivery_retries_and_candidates_apart():
    unit = vs.UnitSemantics(ledger=vs.VerifierSemanticLedger(), run_id="r", plan_hash="p", unit_id="s1", goal="g", regenerable=True)
    refused = unit.note_delivery({"filepath": TEST, "content": None, "protocol_error": "bad",
                                  "regeneration_delivery_retry": {"violation": "bad", "model": "m", "outcome": "violated_again"}})
    assert (refused["delivery_retries"], refused["candidates"], refused["candidate_produced"], refused["candidate_sha256"]) == (1, 0, False, None)
    produced = unit.note_delivery({"filepath": TEST, "content": V1})
    assert (produced["delivery_retries"], produced["candidates"], produced["candidate_sha256"]) == (1, 1, _sha(V1))
    assert (unit.delivery_retries, unit.candidates) == (1, 1)


# ------------------------------------------------------------------ TEST-ASSERTION-CONTRACT-001: every test-role request, nothing else

RULE = ("every assertion must be entailed by the Authoritative Goal or this unit's assigned acceptance criteria. Existing code is the candidate "
        "under test and may establish APIs/signatures, but its behavior is not authority for expected behavior. Do not assert outcomes for "
        "inputs/cases whose semantics the contract does not define.")


def test_every_test_role_request_carries_the_assertion_contract_and_no_other_request_does(tmp_path):
    """TEST-ASSERTION-CONTRACT-001 under VERIFIER-AS-DEVELOPMENT-ARTIFACT-001: the planned test request AND the correction of the failing
    generated test each carry the one rule that every assertion must be entailed by the Authoritative Goal - the authority a correction is
    justified against. No production request carries it."""
    scene, seen = _run(tmp_path, semantic=[], model=_correct_on_request, gate=lambda tree, _call: _gate_result(tree))
    assert scene.stop().get("quality_gates_passed") is True
    test_requests, other_requests = _for(seen), _for(seen, LIB)
    assert len(test_requests) == 2 and other_requests
    assert all(request["user"].count(RULE) == 1 for request in test_requests), "the planned request and the correction alike"
    assert all(RULE not in request["user"] and RULE not in request["system"] for request in other_requests)
    assert all(RULE not in request["system"] for request in test_requests), "a contract paragraph of the request, not a system instruction"


@pytest.mark.parametrize("path, carries", [
    ("tests/test_shop.py", True), ("src/test/java/com/example/ProtocolParserTest.java", True), ("pkg/widget_test.go", True),
    ("spec/models/user_spec.rb", True), ("shop.py", False), ("src/main/java/com/example/ProtocolParser.java", False), ("pom.xml", False),
    ("README.md", False),
])
def test_the_contract_is_keyed_on_the_file_role_alone(path, carries):
    assert role_contract_block(path) == (TEST_ASSERTION_CONTRACT if carries else "")
    for word in ("null", "Java", "Ignite", "JUnit", "pytest"):
        assert word.lower() not in TEST_ASSERTION_CONTRACT.lower()
    assert RULE in TEST_ASSERTION_CONTRACT


def test_the_context_refusal_used_here_is_the_real_type():
    with pytest.raises(tb.ContextBudgetUnsatisfiableError):
        tb.plan_dispatch(messages=[{"role": "user", "content": "u" * 90000}], requested_max_tokens=16384, context_window=32768,
                         window_source="requested_per_request")

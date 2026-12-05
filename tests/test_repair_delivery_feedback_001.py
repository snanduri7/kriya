"""REPAIR-DELIVERY-FEEDBACK-001 + EMPTY-FILE-CONTRACT-001 (+ scope C, the ignite_unclosed_resource message), owner GO 2026-12-05.

MEASURED on Scenario D live-7 (backend 04455da, evidence 20261205T162323-56be0384) and reproduced at 3e7b762 through the real enforce
controller with the recorded answers below (tests/fixtures/repair_delivery_feedback_001, digest-checked):
- s6 attempt 2 answered the open ignite_unclosed_resource finding with a one-sided try-with-resources edit; the structural pre-check
  refused it (correctly), but the refusal REPLACED the open finding, so the attempt-3 request said "1 unclosed '{'" about a file it showed
  balanced, never showed the refused edit, and the model sent it again byte for byte (attempt 3);
- the unsent identical request (attempt 4) and the unservable fallback (attempts 5-6) followed; attempt 6's FALLBACK_MODEL_INCOMPATIBLE
  went to failure attribution - a triage model call with nothing observed;
- the refused-candidate evidence recorded the untouched pre-edit file as the "proposed" content;
- the terminal named only the model-route stop.
These tests replay that trajectory through the real controller (only the model transport and the external gates are scripted) and
assert the corrected requests, attribution, evidence and terminal report, plus the s4 empty-file contract.
"""
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import patch

import _enforce_unit_harness as harness
import pytest
from _enforce_unit_harness import Raw

from kriya.agents.response_protocol import (
    FILE_CONTENT_PLACEHOLDER,
    PROTOCOL_IDENTITIES,
    STRUCTURED,
    parse_structured,
    structured_contract,
)
from kriya.config.config import FallbackModelConfig, ModelCapabilities
from kriya.workflow.failure import Failure, FileLocation
from kriya.workflow.plan_schema import EngineeringPlan

pytestmark = pytest.mark.usefixtures("requirements_closed", "complete_change_approved")

FIXTURES = Path(__file__).parent / "fixtures" / "repair_delivery_feedback_001"
MANIFEST = json.loads((FIXTURES / "MANIFEST.json").read_text(encoding="utf-8"))


def _sealed(name: str) -> str:
    data = (FIXTURES / name).read_bytes()
    assert "sha256:" + hashlib.sha256(data).hexdigest() == MANIFEST[name], f"{name} is not the recorded live-7 content"
    return data.decode("utf-8")


POM, MAIN, PROPS = "pom.xml", "src/main/java/com/example/MainApplication.java", "src/main/resources/system.properties"
ANSWER_1 = _sealed("developer_answer.seq341.txt")      # s6 attempt 1: the file, Ignite never closed
REPAIR_2 = _sealed("repair_answer.seq368.txt")         # s6 attempt 2: a one-sided `try (...) {` edit
REPAIR_3 = _sealed("repair_answer.seq396.txt")         # s6 attempt 3: the same edit again
TRIAGE = _sealed("triage_answer.seq477.txt")           # the triage answer live-7 got at attempt 6 (named ProtocolParser.java)
ONE_SIDED_OPEN = 'try (Ignite ignite = Ignition.start("applicationContext.xml")) {'
STRUCTURAL_FEEDBACK = "Feedback on your previous response (the failure above is still unresolved"

# A correct, complete repair of the open finding: try-with-resources opened at the call AND closed after the last use, as two pairs.
CLOSE_SEARCH = ('                    System.out.println("[VERIFICATION] FAIL: No message received");\n'
                "                }\n"
                "            }\n")
COMPLETE_REPAIR = [
    ('            Ignite ignite = Ignition.start("applicationContext.xml");\n', f"            {ONE_SIDED_OPEN}\n"),
    (CLOSE_SEARCH, CLOSE_SEARCH + "            }\n"),
]


def plan() -> EngineeringPlan:
    compile_ = {"type": "tool", "tool_name": "compile", "description": "compile"}
    return EngineeringPlan.model_validate({
        "plan_id": "live7", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "Java 17"}],
        "acceptance_criteria": [{"id": "ac1", "description": "The application compiles.", "method": "judgment"}],
        "subtasks": [
            {"id": "s1", "description": "Create the Maven project", "execution_method": "model", "planned_files": [{"path": POM, "action": "create"}],
             "provides": ["maven-project-setup"], "acceptance_criteria_ids": ["ac1"], "relevant_global_invariant_ids": ["gi1"], "verification": [compile_]},
            {"id": "s6", "description": "Implement the main application", "execution_method": "model",
             "planned_files": [{"path": MAIN, "action": "create"}], "depends_on": ["s1"], "requires": ["maven-project-setup"],
             "acceptance_criteria_ids": ["ac1"], "relevant_global_invariant_ids": ["gi1"], "verification": [compile_]},
        ]})


def _live_models(cfg):
    """The primary's edit capabilities as in the live-7 kriya.yaml, and a fallback that cannot admit an s6 repair request, so the attempt
    ends CONTEXT_BUDGET_UNSATISFIABLE, then FALLBACK_MODEL_INCOMPATIBLE (unchanged by this correction). The REFUSAL is live-7's; its numbers
    are not: live-7's fallback (qwen3.6:35b, context_window 65536, ollama_native) was refused because its qualified byte floor (1.6852
    bytes/token) bounds the s6 request at 68347 prompt tokens (69627 with the output reserve and margin) - MEASURED, attempt-evidence
    20261205T162323-56be0384. This harness has no qualification record (default byte bound), so the same refusal is reproduced
    deterministically with a small 8192-token fallback window instead."""
    cfg.llm.context_window = 65536
    cfg.llm.capabilities = ModelCapabilities(native_tool_calls=True, json_mode=True, reliable_multiline_json=False, streaming=True,
                                             max_tool_argument_chars=8192, preferred_edit_protocol="small_native_tools")
    cfg.llm_chain = [FallbackModelConfig(model="fallback-model", base_url=cfg.llm.base_url, context_window=8192,
                                         capabilities=ModelCapabilities(preferred_edit_protocol="small_native_tools"))]


def run_s6(tmp_path, answers: List[Any]):
    queue = list(answers)
    texts: List[str] = []

    def answer(text):
        texts.append(text)
        assert queue, "an unexpected extra Developer request for MainApplication.java"
        return queue.pop(0)

    triage_prompts: List[str] = []

    def triage(prompt):
        triage_prompts.append(prompt)
        return TRIAGE

    with patch("kriya.tools.lsp.find_jdtls", return_value=None):
        run = harness.run_enforce(tmp_path, plan=plan(), goal="Create the Java 17 Ignite+Qpid application",
                                  units={"s1": (POM, "<project/>\n"), "s6": (MAIN, answer)}, base_files={".gitignore": "target/\n"},
                                  execute_kwargs={"knowledge_risk_confirmed": True}, configure=_live_models, triage_reply=triage)
    run.texts, run.triage_prompts = texts, triage_prompts
    return run


def _failures(run):
    return [(e.attempt, e.failure_type) for e in run.events if e.kind == "failure.recorded"]


def _error_section(text: str) -> str:
    start = text.index("=== Previous Error to Fix ===")
    return text[start:text.index("This is a TARGETED fix attempt", start)]


# ------------------------------------------------------------------------------------------------ the live-7 s6 trajectory


@pytest.fixture(scope="module")
def live7_s6(tmp_path_factory):
    """Recorded answers 1-3, then the attempt-2 edit for any later request (live: attempt 4 was refused unsent, 5-6 never reached a model)."""
    return run_s6(tmp_path_factory.mktemp("live7"), [Raw(ANSWER_1), Raw(REPAIR_2), Raw(REPAIR_3)] + [Raw(REPAIR_2)] * 6)


def test_the_replay_reaches_the_live_stop_and_the_stop_decision_is_unchanged(live7_s6):
    legacy = live7_s6.result.legacy_result
    assert legacy["status"] == "failed" and legacy["failure_category"] == "fallback_model_incompatible"
    assert _failures(live7_s6) == [(1, "static_rule_violation"), (2, "structural_corruption"), (3, "structural_corruption"),
                                   (4, "repair_request_unchanged"), (5, "context_budget_unsatisfiable"), (6, "fallback_incompatible")]
    assert len(live7_s6.texts) == 3   # attempts 1-3 reached the primary; 4 was refused unsent, 5-6 before any request


def test_the_attempt_3_request_keeps_the_open_finding_and_shows_the_refused_edit(live7_s6):
    section = _error_section(live7_s6.texts[2])
    # the open finding stays THE failure to fix - with its real call site (scope C)
    assert section.startswith("=== Previous Error to Fix ===\nFailure type: static_rule_violation\n")
    assert "Failure type: structural_corruption" not in section
    assert "[ignite_unclosed_resource] src/main/java/com/example/MainApplication.java calls Ignition.start(...) at line 35 (MainApplication.java:35)" in section
    # the refusal is feedback beside it: reason, deterministic locator, "not applied", and the refused pair itself
    feedback = section[section.index(STRUCTURAL_FEEDBACK):]
    assert "[structural_corruption] STRUCTURAL CORRUPTION in src/main/java/com/example/MainApplication.java: 1 unclosed '{' brace(s)" in feedback
    assert "Your edit was NOT applied; the file is unchanged." in feedback
    assert f"edit #1: its REPLACE opens 1 more '{{' than its SEARCH, and nothing in the edit closes it - line 35 of the resulting file: `{ONE_SIDED_OPEN}`" in feedback
    refused = feedback[feedback.index("Your refused answer, NOT applied"):]
    assert "edit #1\nSEARCH:\n" in refused and "REPLACE:\n" in refused and ONE_SIDED_OPEN in refused
    assert "redundant full-file dump" not in feedback   # the stock hint was wrong for this edit
    # the current revision shown is the unchanged one, and the source at the finding's line is shown again
    assert ">> 35:             Ignite ignite = Ignition.start(\"applicationContext.xml\");" in live7_s6.texts[2]


def test_the_attempt_2_request_already_names_the_call_site(live7_s6):
    assert "at line 35 (MainApplication.java:35)" in _error_section(live7_s6.texts[1])
    assert STRUCTURAL_FEEDBACK not in live7_s6.texts[1]


def test_no_attribution_model_call_after_a_refusal_that_sent_nothing(live7_s6):
    # baseline 3e7b762: 1 triage call at attempt 6 (FALLBACK_MODEL_INCOMPATIBLE), naming ProtocolParser.java from no observation
    assert live7_s6.triage_prompts == []
    assert not any("triaging" in call for call in live7_s6.model_calls)


def test_the_terminal_reports_the_open_finding_then_the_refused_repairs_then_the_route_stop(live7_s6):
    from kriya.workflow.enforce_loop import unit_stop_message

    legacy = live7_s6.result.legacy_result
    cause = legacy["terminal_cause"]
    assert cause["failure_category"] == "fallback_model_incompatible" and cause["reason"].startswith("FALLBACK_MODEL_INCOMPATIBLE:")
    diagnostics = cause["diagnostics"]
    assert len(diagnostics["open_findings"]) == 1 and "ignite_unclosed_resource" in diagnostics["open_findings"][0]
    assert [(r["attempt"], r["type"], r["files"]) for r in diagnostics["refused_repairs"]] == [
        (2, "structural_corruption", [MAIN]), (3, "structural_corruption", [MAIN])]
    assert diagnostics["stop"].startswith("FALLBACK_MODEL_INCOMPATIBLE:")
    message = unit_stop_message({"failure_category": "fallback_model_incompatible", "environment_failure": diagnostics["stop"],
                                 "terminal_diagnostics": diagnostics})
    order = [message.index("ignite_unclosed_resource"), message.index("Repairs refused before they touched the candidate (NOT applied)"),
             message.index("Then the run stopped: FALLBACK_MODEL_INCOMPATIBLE")]
    assert order == sorted(order)


def test_the_cli_prints_the_open_finding_before_the_route_stop(live7_s6, capsys):
    from kriya.cli import _print_terminal_diagnostics

    _print_terminal_diagnostics(live7_s6.result.legacy_result)
    out = capsys.readouterr().out
    assert "[APPLICATION FINDING STILL OPEN]" in out and "ignite_unclosed_resource" in out and "attempt 2: [structural_corruption]" in out
    assert "not only a model-route or environment problem" in out
    _print_terminal_diagnostics({"failure_category": "fallback_model_incompatible", "environment_failure": "FALLBACK_MODEL_INCOMPATIBLE: x"})
    assert capsys.readouterr().out == ""   # nothing outstanding: nothing printed (the category block alone, as before)


# ------------------------------------------------------------------------------------------------ the two continuations


def test_a_repeated_malformed_edit_stays_refused_and_is_never_attributed(tmp_path):
    run = run_s6(tmp_path, [Raw(ANSWER_1), Raw(REPAIR_2), Raw(REPAIR_2), Raw(REPAIR_2)] + [Raw(REPAIR_2)] * 4)
    refused = [attempt for attempt, kind in _failures(run) if kind == "structural_corruption"]
    assert refused[:2] == [2, 3]
    assert run.triage_prompts == []
    # every request after a refusal names the open finding first, never the refusal
    for text in run.texts[1:]:
        assert _error_section(text).startswith("=== Previous Error to Fix ===\nFailure type: static_rule_violation\n")
    assert not (run.workspace / MAIN).exists() or ONE_SIDED_OPEN not in (run.workspace / MAIN).read_text()


def test_a_correct_complete_repair_after_the_refusal_reaches_the_next_gate(tmp_path):
    run = run_s6(tmp_path, [Raw(ANSWER_1), Raw(REPAIR_2), COMPLETE_REPAIR])
    assert _failures(run) == [(1, "static_rule_violation"), (2, "structural_corruption")]
    assert run.result.legacy_result["status"] == "success", run.result.legacy_result.get("failure_category")
    written = (run.workspace / MAIN).read_text()
    assert ONE_SIDED_OPEN in written and written.count("{") == written.count("}")
    assert run.triage_prompts == []


# ------------------------------------------------------------------------------------------------ the active-failure decision


def _state(primary=None):
    return SimpleNamespace(last_failure=primary, latest_attempt_feedback=None, refused_repairs=[], attempt_number=3, environment_failure=None)


def _finding():
    return Failure(type="static_rule_violation", message="STATIC RULE VIOLATION: [ignite_unclosed_resource] x", attempt=1)


def test_a_delivery_refusal_is_feedback_beside_a_candidate_finding():
    from kriya.workflow.retry_strategy import settle_active_failure

    finding, refusal = _finding(), Failure(type="structural_corruption", message="m", likely_files=[MAIN], attempt=2)
    state = _state(finding)
    assert settle_active_failure(state, refusal, finding) is False
    assert state.last_failure is finding and state.latest_attempt_feedback is refusal
    assert state.refused_repairs == [{"attempt": 2, "type": "structural_corruption", "files": [MAIN], "reason": "m"}]


def test_negative_control_a_genuine_candidate_failure_supersedes_the_prior_finding():
    from kriya.workflow.retry_strategy import settle_active_failure

    finding, compile_error = _finding(), Failure(type="compile", message="cannot find symbol", attempt=3)
    state = _state(finding)
    assert settle_active_failure(state, compile_error, finding) is True
    assert state.last_failure is compile_error and state.latest_attempt_feedback is None and state.refused_repairs == []


def test_a_delivery_refusal_with_no_candidate_finding_yet_is_still_the_active_failure():
    from kriya.workflow.retry_strategy import settle_active_failure

    first, second = (Failure(type="structural_corruption", message="a", attempt=1), Failure(type="anchored_edit", message="b", attempt=2))
    state = _state()
    assert settle_active_failure(state, first, None) is True and state.last_failure is first
    assert settle_active_failure(state, second, first) is True and state.last_failure is second


@pytest.mark.parametrize("route", ["fallback_incompatible", "context_budget_unsatisfiable", "model_binding_not_qualified", "repair_request_unchanged"])
def test_a_refusal_that_sent_nothing_never_replaces_the_open_finding_or_the_feedback(route):
    from kriya.workflow.retry_strategy import is_no_work_refusal, settle_active_failure

    finding, feedback = _finding(), Failure(type="structural_corruption", message="m", attempt=2)
    state = _state(finding)
    state.latest_attempt_feedback = feedback
    assert settle_active_failure(state, Failure(type=route, message="r", attempt=5), finding) is False
    assert state.last_failure is finding and state.latest_attempt_feedback is feedback
    assert is_no_work_refusal(Failure(type=route, message="r"), None)


def test_executed_failures_are_still_attributed():
    from kriya.workflow.retry_strategy import is_no_work_refusal

    for executed in ("compile", "static_rule_violation", "structural_corruption", "test", "runtime_verification"):
        assert not is_no_work_refusal(Failure(type=executed, message="x"), None), executed
    assert is_no_work_refusal(Failure(type="general_error", message="x"), "CONTEXT_BUDGET_UNSATISFIABLE")


# ------------------------------------------------------------------------------------------------ refused-edit evidence


def _capture_refused(monkeypatch, failure):
    from kriya.core.attempt_evidence import scope

    emitted = []
    monkeypatch.setattr(scope, "_unit_inputs", lambda: SimpleNamespace(previous={"attempt": failure.attempt, "staged": False, "proposals": []}))
    monkeypatch.setattr(scope, "emit", lambda kind, payload, content=None, **_: emitted.append((kind, dict(payload), content)))
    scope._record_refused_candidate(failure, failure.type)
    return emitted, scope._digest_of


def test_refused_edit_evidence_separates_the_base_the_edits_and_the_would_be_content(monkeypatch):
    base, would_be = "class A {\n}\n", "class A {\n  void f() {\n}\n"
    edits = [{"search": "class A {\n", "replace": "class A {\n  void f() {\n"}]
    failure = Failure(type="structural_corruption", message="m", failed_content={MAIN: base}, attempted_edits=edits,
                      proposed_content={MAIN: would_be}, file_locations=[FileLocation(filepath=MAIN)], attempt=2)
    emitted, digest = _capture_refused(monkeypatch, failure)
    by_path = {payload["path"]: (payload, content) for _, payload, content in emitted}
    payload, content = by_path[MAIN]
    assert payload["applied"] is False and payload["decision"] == "REFUSED" and payload["reason_code"] == "structural_corruption"
    assert payload["proposed_digest"] == digest(would_be) and payload["base_digest"] == digest(base) != payload["proposed_digest"]
    assert content == {"proposed": would_be}   # never the pre-edit bytes (live-7 records 382/410)
    edits_payload, edits_content = by_path[None]
    assert edits_payload["attempted_edits"] == 1 and edits_payload["applied"] is False and edits_content == {"attempted_edits": edits}


def test_an_edit_refusal_without_would_be_content_records_the_base_only_as_a_digest(monkeypatch):
    base = "class A {}\n"
    failure = Failure(type="anchored_edit", message="m", failed_content={MAIN: base}, attempted_edits=[{"search": "x", "replace": "y"}],
                      attempt=2)
    emitted, digest = _capture_refused(monkeypatch, failure)
    payload, content = next((p, c) for _, p, c in emitted if p["path"] == MAIN)
    assert payload["proposed_digest"] == "NOT_APPLICABLE" and payload["base_digest"] == digest(base) and content is None


# ------------------------------------------------------------------------------------------------ the edit-site refusal itself


def test_the_structural_refusal_carries_the_locator_and_the_would_be_content():
    from kriya.workflow.edit_safety import find_structural_corruption, locate_edit_brace_imbalance

    original = "class A {\n    void f() {\n        int x = 1;\n    }\n}\n"
    edits = [{"search": "        int x = 1;\n", "replace": "        try (R r = open()) {\n        int x = 1;\n"}]
    result = original.replace(edits[0]["search"], edits[0]["replace"])
    assert find_structural_corruption("A.java", result)   # the one authority is unchanged and still refuses
    assert locate_edit_brace_imbalance("A.java", edits, result) == (
        "edit #1: its REPLACE opens 1 more '{' than its SEARCH, and nothing in the edit closes it - line 3 of the resulting file: "
        "`try (R r = open()) {`")
    balanced = [edits[0], {"search": "    }\n}\n", "replace": "        }\n    }\n}\n"}]
    assert "edit #1" in locate_edit_brace_imbalance("A.java", balanced, "")  # a locator only: it reports deltas, never decides
    assert locate_edit_brace_imbalance("a.py", edits, result) == ""


# ------------------------------------------------------------------------------------------------ scope C: the rule's message


def test_the_ignite_finding_names_the_real_call_site_and_detection_is_unchanged():
    from kriya.workflow.static_checks import IgniteUnclosedResourceCheck

    source = ANSWER_1.split('<<<KRIYA:FILE path="src/main/java/com/example/MainApplication.java">>>\n', 1)[1].split("<<<KRIYA:END_FILE>>>")[0]
    message = IgniteUnclosedResourceCheck().check({MAIN: source})
    line = source.splitlines().index('            Ignite ignite = Ignition.start("applicationContext.xml");') + 1
    assert line == 35 and f"at line {line} (MainApplication.java:{line})" in message
    assert '`Ignite ignite = Ignition.start("applicationContext.xml");`' in message
    shifted = "// a\n// b\n" + source
    assert "at line 37 (MainApplication.java:37)" in IgniteUnclosedResourceCheck().check({MAIN: shifted})   # the real line, never fixed
    repaired = source.replace(*COMPLETE_REPAIR[0]).replace(*COMPLETE_REPAIR[1])
    assert IgniteUnclosedResourceCheck().check({MAIN: repaired}) is None


def test_the_finding_identity_is_unchanged_by_the_message():
    from kriya.workflow.failure_grounding import build_failure_signature
    from kriya.workflow.static_checks import IgniteUnclosedResourceCheck

    source = ANSWER_1.split(">>>\n", 1)[1].split("<<<KRIYA:END_FILE>>>")[0]
    a = IgniteUnclosedResourceCheck().check({MAIN: source})
    b = IgniteUnclosedResourceCheck().check({MAIN: "// moved\n" + source})
    assert a != b
    signature = build_failure_signature("static_rule_violation", f"[ignite_unclosed_resource] {a}")
    assert signature == build_failure_signature("static_rule_violation", f"[ignite_unclosed_resource] {b}")
    assert signature == ("static_rule_violation", ("static_rule", "ignite_unclosed_resource", MAIN))


# ------------------------------------------------------------------------------------------------ EMPTY-FILE-CONTRACT-001


OLD_NOTE = "(every line you write ends with a newline in the file)"
NEW_NOTE = "(every line you write ends with a newline in the file; a file with no content has nothing between the two lines)"


def _props_plan() -> EngineeringPlan:
    return EngineeringPlan.model_validate({
        "plan_id": "live7s4", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "Java 17"}],
        "acceptance_criteria": [{"id": "ac1", "description": "The broker reads its system properties.", "method": "judgment"}],
        "subtasks": [{"id": "s4", "description": "Create the broker system properties", "execution_method": "model",
                      "planned_files": [{"path": PROPS, "action": "create"}], "acceptance_criteria_ids": ["ac1"],
                      "relevant_global_invariant_ids": ["gi1"],
                      "verification": [{"type": "tool", "tool_name": "compile", "description": "compile"}]}]})


def test_the_s4_first_request_now_states_how_an_empty_file_is_written(tmp_path):
    """The live-7 s4 system prompt (seq209), replayed through the real controller: byte-identical except the one clause."""
    recorded = _sealed("system_properties_request_system.seq209.txt")
    placeholder_answer = _sealed("system_properties_answer.seq210.txt")
    texts: List[str] = []
    answers = [Raw(placeholder_answer), Raw(f'<<<KRIYA:FILE path="{PROPS}">>>\n<<<KRIYA:END_FILE>>>\n')]

    def answer(text):
        texts.append(text)
        return answers.pop(0)

    run = harness.run_enforce(tmp_path, plan=_props_plan(), goal="Create the broker system properties", units={"s4": (PROPS, answer)},
                              base_files={".gitignore": "target/\n"}, execute_kwargs={"knowledge_risk_confirmed": True})
    assert recorded.count(OLD_NOTE) == 1 and NEW_NOTE not in recorded
    assert texts[0].startswith(recorded.replace(OLD_NOTE, NEW_NOTE))
    # strict parsing is unchanged: the literal placeholder is still refused, the empty block is accepted and writes an empty file
    assert _failures(run) == [(1, "operation_contract")] and len(texts) == 2   # the placeholder refused (live-7 s4 attempt 1, same type)
    assert FILE_CONTENT_PLACEHOLDER in placeholder_answer and run.result.legacy_result["status"] == "success"
    assert (run.workspace / PROPS).read_text() == ""


def test_the_parser_accepts_an_empty_file_block_and_still_refuses_the_placeholder():
    empty = parse_structured(f'<<<KRIYA:FILE path="{PROPS}">>>\n<<<KRIYA:END_FILE>>>\n', PROPS)
    assert empty.reason_code is None and empty.content == ""
    placeholder = parse_structured(_sealed("system_properties_answer.seq210.txt"), PROPS)
    assert placeholder.reason_code is not None and placeholder.content is None
    assert FILE_CONTENT_PLACEHOLDER in structured_contract(PROPS, analysis_required=False, allow_edit=False, allow_file=True,
                                                           allow_no_change=False)


def test_the_protocol_identity_moved_with_the_contract_text():
    assert PROTOCOL_IDENTITIES[STRUCTURED] == "kriya_sentinel_v3"
    contract = structured_contract(PROPS, analysis_required=False, allow_edit=False, allow_file=True, allow_no_change=False)
    assert contract.count(NEW_NOTE) == 1 and re.search(re.escape(OLD_NOTE) + r"(?!;)", contract) is None

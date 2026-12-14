"""ADAPTIVE-DEVELOPER-001 (owner GO 2026-12-14, M1 Checkpoint A): the adaptive Developer through the REAL controller.

The desktop launch of the brownfield fix (tests/test_brownfield_fix_1c95b257.py's rehearsal, the project live run 4dc96b32 fixed) with
``autonomy.developer_mode: adaptive``: the REAL WorkflowController and workflow under the desktop's resolved configuration plus the live
folder's settings (fallback chain, convergence repair mode, self-correction loop enabled), the REAL parse of the live Planner's own answer
(planner_live_4dc96b32.json, byte for byte the sealed response blob of live run 20261214T151559-4dc96b32: three planned files), the REAL
Spring XML class check on a model of the dependency set judging the bytes on disk, the recorded application output, the final approval and
the commit. Scripted: the model (the tool conversation through ``LLMClient.complete_with_tools``, every other role as the harness
answers), the Maven process and the application executor.
"""
import hashlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import _enforce_unit_harness as harness
import pytest
from test_brownfield_fix_1c95b257 import (
    FIXED,
    GOAL,
    IGFS_BLOCK,
    JUDGE,
    PROJECT,
    REAL_RUN_EVIDENCE,
    XML,
    application,
    dependency_repository,
    live_configuration,
    unexpected_log_records,
)

from kriya.config.authority import classify_field, value_gated_field_classification
from kriya.config.config import AppConfig
from kriya.core.llm import LLMClient
from kriya.core.model_runtime import _native_messages
from kriya.policy.approval import PlanReviewDecision, RuntimeCommandDecision, TypedApprovalCallback
from kriya.workflow import adaptive_developer
from kriya.workflow.self_correction import _to_openai_tool_call_dicts

FIX = Path(__file__).parent / "fixtures" / "brownfield_fix_1c95b257"
LIVE_PLAN = (FIX / "planner_live_4dc96b32.json").read_text(encoding="utf-8")
XML_ONLY_PLAN = (FIX / "planner.json").read_text(encoding="utf-8")
MAIN = "src/main/java/com/example/MainApplication.java"


def _calls(*calls):
    return {"content": "", "tool_calls": [{"id": f"call_{i}", "name": name, "arguments": args} for i, (name, args) in enumerate(calls)]}


def _done(text="The bean is removed and the build check passes."):
    return {"content": text, "tool_calls": []}


def _patch(path, search, replace=""):
    return ("apply_patch", {"filepath": path, "edits": [{"search": search, "replace": replace}]})


def rehearse(tmp_path, turns: List[Any], *, plan: str = LIVE_PLAN, max_turns: int = 16, configure=None, on_run=application):
    """One desktop launch with the adaptive Developer. ``turns``: the scripted model's answer to each tool-conversation request, in order
    (a callable gets the messages it is answering). Every request's messages are recorded on ``run.conversation``."""
    conversation: List[List[Dict[str, Any]]] = []
    finals: List[Any] = []
    repository = dependency_repository(tmp_path / "deps")

    async def model(self, messages, tools, **kwargs):
        del self, tools
        assert kwargs.get("model_override") is None, "the adaptive conversation runs on the primary model only"
        conversation.append(json.loads(json.dumps(messages)))
        if len(conversation) > len(turns):
            return _done("I cannot do more.")
        turn = turns[len(conversation) - 1]
        return turn(messages) if callable(turn) else turn

    def on_compile(validator, files):   # the real adapter step after a successful mvn compile, on this model of the dependency set
        from unittest.mock import patch as _patch_

        from kriya.capabilities.maven import spring_xml_compile_result
        with _patch_.object(type(validator), "_maven_cache_dir", lambda _self: repository):
            return spring_xml_compile_result(validator, list(files or []))

    def change(files, reason):
        if "This is the complete change this run will apply" in reason:
            finals.append([(f["filepath"], f.get("content")) for f in files])
        return True

    def configured(cfg):
        live_configuration(cfg)
        cfg.autonomy.repair_mode = "convergence"            # the live folder's settings (~/delete/10/test/kriya.yaml)
        cfg.autonomy.self_correction_loop_enabled = True
        cfg.autonomy.self_correction_loop_max_turns = 8
        cfg.autonomy.developer_mode = "adaptive"
        cfg.autonomy.developer_adaptive_max_turns = max_turns
        cfg.llm.capabilities.native_tool_calls = True
        if configure is not None:
            configure(cfg)

    callback = TypedApprovalCallback(change, lambda subject: RuntimeCommandDecision(subject.fingerprint), None, None,
                                     lambda subject: PlanReviewDecision("approve", subject.fingerprint))
    from unittest.mock import patch
    with patch.object(LLMClient, "complete_with_tools", new=model):
        run = harness.run_enforce(
            tmp_path, plan=None, planner_text=plan, goal=GOAL, run_verification=True, judge_reply=JUDGE, on_run=on_run,
            app_output=REAL_RUN_EVIDENCE, units={}, base_files=PROJECT, callback=callback,
            execute_kwargs={"knowledge_risk_confirmed": True}, configure=configured, on_compile=on_compile, protocol_faithful=True)
    run.conversation, run.finals = conversation, finals
    return run


def adaptive_events(run) -> List[Any]:
    return [e for e in run.events if e.kind == adaptive_developer.ADAPTIVE_CONVERSATION_EVENT]


def why(run) -> str:
    legacy = run.result.legacy_result
    return (f"status={legacy.get('status')!r} error={str(legacy.get('error'))[:500]!r} category={legacy.get('failure_category')!r} "
            f"codes={legacy.get('reason_codes')} conversation_requests={len(run.conversation)} developer_text_requests={run.developer_calls} "
            f"adaptive={[e.details for e in adaptive_events(run)]} gates={[(g.get('type'), g.get('success')) for g in run.gate_outcomes]}")


def committed(run) -> Dict[str, str]:
    return {p: (run.workspace / p).read_text(encoding="utf-8") for p in PROJECT}


def tool_results(messages) -> List[str]:
    return [m["content"] for m in messages if m["role"] == "tool"]


FIXING_CONVERSATION = [
    _calls(("recompile", {})),
    _calls(("read_file", {"filepath": XML})),
    _calls(_patch(XML, IGFS_BLOCK)),
    _calls(("recompile", {})),
    _done(),
]


# ------------------------------------------------------------------------------------------------------------- the full path

def test_an_adaptive_unit_observes_corrects_and_its_exact_bytes_are_verified_approved_and_committed(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    run = rehearse(tmp_path, FIXING_CONVERSATION)
    legacy = run.result.legacy_result
    assert legacy.get("status") == "success", why(run)
    # one conversation, no pipeline Developer request of any kind
    assert run.developer_calls == [] and len(run.conversation) == 5, why(run)
    (event,) = adaptive_events(run)
    assert event.details["resolved"] is True and event.details["written"] == [XML], why(run)
    assert event.details["writable_files"] == sorted([XML, MAIN, "pom.xml"]), "the unit's planned write scope, and nothing else"
    # the model saw the REAL failing check of the bytes on disk first, then the real passing one
    first, passing = tool_results(run.conversation[1])[0], tool_results(run.conversation[4])[-1]
    assert first.startswith("FAILURE") and "SPRING_XML_UNRESOLVED" in first and "FileSystemConfiguration" in first
    assert passing.startswith("SUCCESS")
    # the bytes the conversation wrote are the bytes bound, approved, verified at runtime and committed
    (bound,) = [e for e in run.events if e.kind == "candidate.self_correction_bound"]
    assert bound.source == "gate.adaptive_developer.self_correction"
    after = committed(run)
    assert after[XML] == FIXED and {p for p in PROJECT if after[p] != PROJECT[p]} == {XML}, "only the XML changed; the other planned files untouched"
    assert bound.details["after_sha256"] == {XML: hashlib.sha256(FIXED.encode()).hexdigest()}
    # the final approval shows the complete change: the XML's diff; the two untouched planned files carry no change
    assert len(run.finals) == 1 and [path for path, diff in run.finals[0] if diff] == [XML], why(run)
    assert run.executed, "runtime verification ran the application on the conversation's bytes"
    assert not any(m.getMessage().startswith(("CONVERGENCE_STARTED", "Self-correction micro-loop")) for m in caplog.records)
    assert unexpected_log_records(caplog.records) == []


LIVE_362D9AFF = json.loads((Path(__file__).parent / "fixtures" / "adaptive_m1" / "developer_conversation1_live_362d9aff.json")
                           .read_text(encoding="utf-8"))


def _sealed_turns(doc) -> List[Dict[str, Any]]:
    """The sealed Developer answers, byte for byte, as LLMClient.complete_with_tools hands them to the loop (arguments decoded)."""
    return [{"content": t["content"], "tool_calls": [{"id": c["id"], "name": c["name"], "arguments": json.loads(c["arguments"])}
                                                     for c in t["tool_calls"]]} for t in doc["turns"]]


def test_the_live_362d9aff_conversation_replayed_reaches_the_verified_fix_without_a_done(tmp_path, caplog):
    """ADAPTIVE-COMPLETION-001: live run 20261214T201414-362d9aff (0.0.43) discarded this conversation. Its 16 sealed answers patch the
    XML at turn 5, check (SUCCESS) twice, then explore until the turn budget ends - never a completion request. Replayed through the real
    controller, the final bytes' own passing check decides: the candidate goes through the unit's gates, runtime verification and the
    governed final approval, and only ignite-config.xml changes."""
    caplog.set_level(logging.INFO)
    turns = _sealed_turns(LIVE_362D9AFF)
    assert len(turns) == 16 and all(t["tool_calls"] for t in turns), "the sealed conversation never asked to complete"
    (search,) = [c["arguments"]["edits"][0]["search"] for t in turns for c in t["tool_calls"] if c["name"] == "apply_patch"]
    assert search + "\n" == IGFS_BLOCK, "the model's patch removes exactly the IGFS property block"
    run = rehearse(tmp_path, turns, max_turns=16)
    legacy = run.result.legacy_result
    assert legacy.get("status") == "success", why(run)
    assert len(run.conversation) == 16 and run.developer_calls == [], "one conversation of exactly the sealed 16 turns"
    (event,) = adaptive_events(run)
    assert event.details["resolved"] is True and event.details["written"] == [XML], why(run)
    assert event.details["incidents"] == [{"source": "self_correction", "type": "turn_budget_exhausted", "final_check": "SUCCESS",
                                           "message": "the conversation used its 16 turn(s) without a completion request"}]
    assert "list_compiled_output" in event.details["tools"], "the sealed call is replayed"
    results = tool_results(run.conversation[-1])
    assert "ERROR: unknown tool 'list_compiled_output'." in results
    assert not any("nothing was actually compiled" in r or "classpath actually resolve" in r for r in results)
    after = committed(run)
    assert after[XML] == FIXED, "the IGFS block and its emptied line are removed; nothing else in the XML changes"
    assert {p for p in PROJECT if after[p] != PROJECT[p]} == {XML}, "only ignite-config.xml changed"
    (bound,) = [e for e in run.events if e.kind == "candidate.self_correction_bound"]
    assert bound.details["after_sha256"] == {XML: hashlib.sha256(after[XML].encode()).hexdigest()}
    assert len(run.finals) == 1 and [path for path, diff in run.finals[0] if diff] == [XML], why(run)
    assert run.executed, "runtime verification ran the application on the conversation's bytes"
    assert unexpected_log_records(caplog.records) == []


# ------------------------------------------------------------------------------------------------------------- negative controls

def test_a_completion_request_without_a_passing_check_never_succeeds_and_the_real_diagnostics_return_to_the_conversation(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    run = rehearse(tmp_path, [_done("Done, it works now.")] * 6, max_turns=3)
    legacy = run.result.legacy_result
    assert legacy.get("status") != "success", why(run)
    # the model's "done" was answered by a real check, whose real output went back into the SAME conversation
    feedback = [m["content"] for m in run.conversation[1] if m["role"] == "user"][-1]
    assert feedback.startswith("Kriya ran recompile for your completion request") and "SPRING_XML_UNRESOLVED" in feedback, why(run)
    assert run.conversation[1][:2] == run.conversation[0][:2], "the same conversation continues"
    unresolved = [g for g in run.gate_outcomes if g.get("type") == adaptive_developer.ADAPTIVE_UNRESOLVED_FAILURE]
    assert unresolved and "SPRING_XML_UNRESOLVED" in unresolved[0].get("output", "") + json.dumps(unresolved[0]), why(run)
    # no pipeline generation or recovery of any kind ran for the adaptive unit
    assert run.developer_calls == [], why(run)
    messages = [r.getMessage() for r in caplog.records]
    assert not any(m.startswith(("CONVERGENCE_STARTED", "Trying ONE targeted fix", "Self-correction micro-loop", "OWNER_RECOVERY")) for m in messages)
    assert committed(run) == PROJECT and run.finals == [], "nothing approved, nothing applied"


@pytest.mark.parametrize("repair_mode", ["convergence", "recovery"])   # the live folder's mode, and the packaged default
def test_an_out_of_scope_write_is_refused_and_stops_the_unit_as_plan_scope_insufficient(tmp_path, caplog, repair_mode):
    caplog.set_level(logging.INFO)

    def mode(cfg):
        cfg.autonomy.repair_mode = repair_mode
    turns = [_calls(_patch(MAIN, "public class MainApplication", "public final class MainApplication")), _done("I changed the main class.")]
    run = rehearse(tmp_path, turns, plan=XML_ONLY_PLAN, max_turns=4, configure=mode)
    legacy = run.result.legacy_result
    assert legacy.get("status") != "success", why(run)
    (event,) = adaptive_events(run)
    assert event.details["tools"] == ["apply_patch"], "the loop stops at the first write outside the planned scope"
    assert event.details["scope_conflict_files"] == [MAIN] and event.details["written"] == []
    assert [g.get("type") for g in run.gate_outcomes] == ["plan_scope_conflict"], why(run)
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("PLAN_SCOPE_INSUFFICIENT subtask=s1") and "adaptive mode revises no plan" in m for m in messages)
    assert not any(m.startswith(("OWNER_RECOVERY", "PLAN_SCOPE_REVISION")) or "hit the bound" in m for m in messages)
    assert legacy.get("reason_codes") == ["PLAN_SCOPE_REVISION_REQUIRED"], why(run)
    assert len(run.conversation) == 1 and run.developer_calls == [], "one conversation, no retry and no plan revision"
    assert committed(run) == PROJECT


def test_a_retry_is_a_fresh_conversation_given_the_last_real_failure(tmp_path, caplog):
    """Attempt 1 ends unresolved; the retry owner's second attempt is a NEW conversation on the primary model whose task carries attempt
    1's real check output. The live folder's fallback chain is not used by an adaptive unit (Checkpoint A: primary model only)."""
    caplog.set_level(logging.INFO)

    def second_conversation_start(messages):
        assert len(messages) == 2, "a new conversation: system + task only"
        return _calls(("recompile", {}))
    turns = [_done("done")] * 4 + [second_conversation_start, _calls(_patch(XML, IGFS_BLOCK)), _calls(("recompile", {})), _done()]
    run = rehearse(tmp_path, turns, max_turns=4)
    events = adaptive_events(run)
    assert [e.details["resolved"] for e in events] == [False, True], why(run)
    assert run.result.legacy_result.get("status") == "success", why(run)
    task = run.conversation[4][1]["content"]
    assert "The previous attempt failed with this real result" in task and "SPRING_XML_UNRESOLVED" in task, task[-800:]
    assert committed(run)[XML] == FIXED and run.developer_calls == []
    assert not any("fallback" in r.getMessage().lower() and "model" in r.getMessage().lower() for r in caplog.records
                   if r.levelno >= logging.WARNING), why(run)


def test_a_unit_gate_failure_after_a_resolved_conversation_gets_no_second_repair_owner(tmp_path, caplog):
    """The conversation's build check passes, then the unit's runtime verification fails (the application exits 1 whatever the bytes).
    The runtime-verification and compile self-correction micro-loops are enabled in this configuration; for an adaptive unit neither
    runs: the retry owner's next attempt is the only correction, a fresh conversation, and nothing is applied."""
    caplog.set_level(logging.INFO)

    def failing_application(validator, commands):
        del validator
        return {"success": False, "returncode": 1, "output": "Exception in thread main", "timed_out": False,
                "steps": [{"command": list(c), "exit_code": 1, "stdout": "", "stderr": "Exception in thread main", "timed_out": False}
                          for c in commands]}
    run = rehearse(tmp_path, FIXING_CONVERSATION + FIXING_CONVERSATION, on_run=failing_application)
    assert run.result.legacy_result.get("status") != "success", why(run)
    assert len(adaptive_events(run)) == adaptive_developer.ADAPTIVE_MAX_ATTEMPTS and run.developer_calls == [], why(run)
    assert all(e.details["resolved"] for e in adaptive_events(run))
    messages = [r.getMessage() for r in caplog.records]
    assert not any(m.startswith(("Self-correction micro-loop", "CONVERGENCE_STARTED", "Trying ONE targeted fix", "OWNER_RECOVERY"))
                   for m in messages), why(run)
    assert not [e for e in run.events if e.kind == "candidate.self_correction_bound" and e.source != "gate.adaptive_developer.self_correction"]
    assert run.finals == [] and committed(run) == PROJECT


# ------------------------------------------------------------------------------------------------------------- refusals and configuration

def _ctx(config, **fields):
    base = dict(post_source_review_guard=None, defer_execution_until_source_review_enabled=False, kernel=SimpleNamespace(config=config))
    base.update(fields)
    return SimpleNamespace(**base)


def test_each_typed_refusal_happens_before_any_model_request():
    from tests._strict_doubles import strict_config
    capable = strict_config(llm={"capabilities": {"native_tool_calls": True}})
    assert adaptive_developer.refusal_before_conversation(_ctx(capable), False) is None
    cases = {
        adaptive_developer.ADAPTIVE_AFTER_SOURCE_REVIEW: (_ctx(capable, post_source_review_guard=lambda: True), False),
        adaptive_developer.ADAPTIVE_REQUIRES_FINAL_CHANGE_REVIEW: (_ctx(capable, defer_execution_until_source_review_enabled=True), False),
        adaptive_developer.ADAPTIVE_MODEL_NOT_TOOL_CAPABLE: (_ctx(strict_config(llm={"capabilities": {"native_tool_calls": False}})), False),
        adaptive_developer.ADAPTIVE_FALLBACK_TRANSITION_UNSUPPORTED: (_ctx(capable), True),
    }
    for code, (ctx, fallback) in cases.items():
        refusal = adaptive_developer.refusal_before_conversation(ctx, fallback)
        assert refusal is not None and refusal.reason_code == code, code


def test_the_mode_is_value_gated_authority_and_fails_closed():
    assert value_gated_field_classification("autonomy", "developer_mode", "pipeline").value == "repository_safe"
    assert value_gated_field_classification("autonomy", "developer_mode", "adaptive").value == "security_authority"
    assert classify_field("autonomy", "developer_adaptive_max_turns").value == "repository_safe"
    assert adaptive_developer.adaptive_enabled(AppConfig()) is False
    with pytest.raises(ValueError):
        AppConfig.model_validate({"autonomy": {"developer_mode": "agentic"}})
    with pytest.raises(ValueError):
        AppConfig.model_validate({"autonomy": {"developer_mode": "adaptive", "best_of_n_first_attempt": 3}})


# ------------------------------------------------------------------------------------------------------------- NATIVE-TOOL-RESULT-NAME-001

def _loop_messages(calls):
    """The messages the tool loop appends for one assistant turn and its results (self_correction.py's own shapes)."""
    assistant = {"role": "assistant", "content": "", "tool_calls": _to_openai_tool_call_dicts(calls)}
    return [{"role": "user", "content": "task"}, assistant] + [
        {"role": "tool", "tool_call_id": call["id"], "content": f"result of {call['name']}"} for call in calls]


def test_every_native_tool_result_is_attributed_to_its_own_call():
    calls = [{"id": "call_0", "name": "read_file", "arguments": {"filepath": XML}}, {"id": "call_1", "name": "recompile", "arguments": {}}]
    native = _native_messages(_loop_messages(calls))
    assert [m.get("tool_name") for m in native if m["role"] == "tool"] == ["read_file", "recompile"]
    assert all("tool_call_id" not in m for m in native), "no unsupported field is sent to the native API"


def test_a_malformed_or_ambiguous_tool_result_is_never_given_a_guessed_name():
    duplicate = [{"id": "call_0", "name": "read_file", "arguments": {}}, {"id": "call_0", "name": "recompile", "arguments": {}}]
    assert [m.get("tool_name") for m in _native_messages(_loop_messages(duplicate)) if m["role"] == "tool"] == [None, None]
    messages = _loop_messages([{"id": "call_0", "name": "read_file", "arguments": {}}])
    messages.append({"role": "tool", "tool_call_id": "call_9", "content": "orphan"})                  # names no call of the turn
    messages.append({"role": "tool", "content": "no id"})
    assert [m.get("tool_name") for m in _native_messages(messages) if m["role"] == "tool"] == ["read_file", None, None]
    later = _loop_messages([{"id": "call_0", "name": "read_file", "arguments": {}}])
    later += [{"role": "assistant", "content": "plain"}, {"role": "tool", "tool_call_id": "call_0", "content": "stale"}]
    assert _native_messages(later)[-1].get("tool_name") is None, "a result is attributed only within its own assistant turn"


# ------------------------------------------------------------------------------------------------------------- SPRING-XML-REFUSAL-EVIDENCE-001

def test_a_spring_xml_refusal_keeps_the_maven_runs_containment_evidence_and_stays_a_failure(tmp_path):
    """Through the real Maven compile adapter (documented patch point ``_run_maven_cmd``): a contained ``mvn compile`` that exited 0 and
    carried its toolchain evidence, followed by the Spring XML class check refusing the live XML. Before the fix the refusal dict was
    returned as it was: the evidence of the run it followed was lost (MEASURED in the M0 probe: refused checks had no evidence)."""
    from unittest.mock import patch

    from test_spring_xml_class_resolution import LIVE_XML, corrected, make_repository, workspace_with

    from kriya.tools.validate import PolymorphicValidator
    evidence = {"toolchain_identity": {"image": "maven:3.9-eclipse-temurin-17", "digest": "sha256:" + "ab" * 32}}
    clean_build = {"returncode": 0, "stdout": "BUILD SUCCESS", "stderr": "", **evidence}
    live = open(LIVE_XML, encoding="utf-8").read()
    m2 = make_repository(str(tmp_path))
    ws = workspace_with(str(tmp_path), live)
    with patch.object(PolymorphicValidator, "_run_maven_cmd", lambda self, goals, cwd, *a, **k: dict(clean_build)), \
            patch.object(PolymorphicValidator, "_maven_cache_dir", lambda self: m2):
        refused = PolymorphicValidator(ws).run_compile_check([XML])
        with open(f"{ws}/{XML}", "w", encoding="utf-8") as handle:
            handle.write(corrected(live))
        passed = PolymorphicValidator(ws).run_compile_check([XML])
    assert refused["success"] is False and "SPRING_XML_UNRESOLVED" in refused["output"], "the refusal stays a refusal"
    assert refused.get("toolchain_identity") == evidence["toolchain_identity"], "the refusal keeps the evidence of the run it followed"
    assert passed["success"] is True and passed.get("toolchain_identity") == evidence["toolchain_identity"]

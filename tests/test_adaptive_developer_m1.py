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
from test_d5_runtime_resource_grounding import GF_MAIN, GF_XML, LIVE_S8_FILES, _s8_workspace

from kriya.config.authority import classify_field, value_gated_field_classification
from kriya.config.config import AppConfig
from kriya.core.llm import LLMClient
from kriya.core.model_runtime import _native_messages
from kriya.policy.approval import PlanReviewDecision, RuntimeCommandDecision, TypedApprovalCallback
from kriya.workflow import adaptive_developer, enforce_loop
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


def rehearse(tmp_path, turns: List[Any], *, plan: str = LIVE_PLAN, max_turns: int = 16, configure=None, on_run=application,
             runtime=None, judge: Any = JUDGE, on_tests=None):
    """One desktop launch with the adaptive Developer. ``turns``: the scripted model's answer to each tool-conversation request, in order
    (a callable gets the messages it is answering). Every request's messages are recorded on ``run.conversation``."""
    conversation: List[List[Dict[str, Any]]] = []
    models: List[Any] = []
    offered: List[List[str]] = []
    checked: List[List[str]] = []
    finals: List[Any] = []
    repository = dependency_repository(tmp_path / "deps")

    async def model(self, messages, tools, **kwargs):
        del self
        models.append(kwargs.get("model_override"))       # None = the primary; a fallback only by the retry owner's selection
        offered.append(sorted(tool["function"]["name"] for tool in tools))
        conversation.append(json.loads(json.dumps(messages)))
        if len(conversation) > len(turns):
            return _done("I cannot do more.")
        turn = turns[len(conversation) - 1]
        return turn(messages) if callable(turn) else turn

    def on_compile(validator, files):   # the real adapter step after a successful mvn compile, on this model of the dependency set
        from unittest.mock import patch as _patch_

        from kriya.capabilities.maven import spring_xml_compile_result
        checked.append(sorted(files or []))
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

    runtime_asks: List[Any] = []

    def runtime_review(subject):
        runtime_asks.append(subject)
        return runtime(subject) if runtime is not None else RuntimeCommandDecision(subject.fingerprint)

    callback = TypedApprovalCallback(change, runtime_review, None, None,
                                     lambda subject: PlanReviewDecision("approve", subject.fingerprint))
    from unittest.mock import patch
    with patch.object(LLMClient, "complete_with_tools", new=model):
        run = harness.run_enforce(
            tmp_path, plan=None, planner_text=plan, goal=GOAL, run_verification=True, judge_reply=judge, on_run=on_run, on_tests=on_tests,
            app_output=REAL_RUN_EVIDENCE, units={}, base_files=PROJECT, callback=callback,
            execute_kwargs={"knowledge_risk_confirmed": True}, configure=configured, on_compile=on_compile, protocol_faithful=True)
    run.conversation, run.finals, run.models, run.offered, run.runtime_asks = conversation, finals, models, offered, runtime_asks
    run.checked = checked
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
    """Attempt 1 ends unresolved; the retry owner's second attempt is a NEW conversation whose task carries attempt 1's real check output.
    ADAPTIVE-DEVELOPER-002: the retry owner's fallback selection decides its model - the live folder's chain entry, tool-capable here, so the
    fresh conversation goes to it (model.transition recorded), never a pipeline generation."""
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
    assert run.models == [None] * 4 + ["fallback-model"] * 4, run.models
    assert [e.details["model"] for e in events] == ["dev-model", "fallback-model"]
    transitions = [e for e in run.events if e.kind == "model.transition"]
    assert [e.details["fallback"] for e in transitions] == [False, True], [e.details for e in transitions]


def test_a_fallback_without_native_tool_calls_is_skipped_typed_and_the_fresh_conversation_stays_on_the_primary(tmp_path, caplog):
    """ADAPTIVE-DEVELOPER-002 (the live folder's real shape: its llm_chain entry declares no capabilities, so it resolves to the conservative
    profile without native tool calls): the fallback selection skips it for THIS attempt with ADAPTIVE_MODEL_NOT_TOOL_CAPABLE (recorded) and
    the fresh conversation stays on the primary - never a refusal of the retry, never a pipeline generation."""
    caplog.set_level(logging.INFO)
    from kriya.config.config import ModelCapabilities

    def no_tools(cfg):
        cfg.llm_chain[0].capabilities = ModelCapabilities(native_tool_calls=False, json_mode=True)
    turns = [_done("done")] * 4 + [_calls(_patch(XML, IGFS_BLOCK)), _calls(("recompile", {})), _done()]
    run = rehearse(tmp_path, turns, max_turns=4, configure=no_tools)
    events = adaptive_events(run)
    assert [e.details["resolved"] for e in events] == [False, True], why(run)
    assert run.result.legacy_result.get("status") == "success", why(run)
    assert run.models == [None] * 7, run.models
    selections = [e for e in run.events if e.kind == "model.fallback_selection"]
    reasons = [reason for e in selections for item in (e.details.get("rejected") or []) for reason in item.get("reasons", [])]
    assert any(reason.startswith("ADAPTIVE_MODEL_NOT_TOOL_CAPABLE") for reason in reasons), [e.details for e in selections]
    assert all(e.details.get("primary_route") for e in selections if e.details.get("rejected")), [e.details for e in selections]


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
    assert adaptive_developer.refusal_before_conversation(_ctx(capable)) is None
    cases = {
        adaptive_developer.ADAPTIVE_AFTER_SOURCE_REVIEW: _ctx(capable, post_source_review_guard=lambda: True),
        adaptive_developer.ADAPTIVE_REQUIRES_FINAL_CHANGE_REVIEW: _ctx(capable, defer_execution_until_source_review_enabled=True),
        adaptive_developer.ADAPTIVE_MODEL_NOT_TOOL_CAPABLE: _ctx(strict_config(llm={"capabilities": {"native_tool_calls": False}})),
    }
    for code, ctx in cases.items():
        refusal = adaptive_developer.refusal_before_conversation(ctx)
        assert refusal is not None and refusal.reason_code == code, code
    # ADAPTIVE-DEVELOPER-002: a fallback is no longer a refusal - the retry owner's selection decides (see the two retry tests above)
    assert not hasattr(adaptive_developer, "ADAPTIVE_FALLBACK_TRANSITION_UNSUPPORTED")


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


# ---------------------------------------------------------------------------------------- ADAPTIVE-DEVELOPER-002 (Checkpoint B)

NEW_FILE = "src/main/java/com/example/StartupCheck.java"
NEW_SOURCE = "package com.example;\n\nfinal class StartupCheck {\n    private StartupCheck() {\n    }\n}\n"


def _plan_with_create(path: str = NEW_FILE) -> str:
    plan = json.loads(LIVE_PLAN)
    plan["subtasks"][0]["planned_files"].append({"path": path, "action": "create", "environment_requirements": [],
                                                 "requires_capabilities": [], "preserved_references": []})
    return json.dumps(plan)


def test_a_planned_create_and_edits_to_several_files_are_one_governed_candidate_and_an_unplanned_create_is_refused(tmp_path, caplog):
    """write_file creates exactly the validated plan's ``create`` of the unit (AuthorizedFileWriter, the revision it was absent at), the
    conversation edits two existing files, and every write is bound, verified, approved and committed as one candidate. A creation the plan
    does not authorize writes nothing, is recorded, and the conversation goes on; write_file never replaces an existing file."""
    caplog.set_level(logging.INFO)
    unplanned = "src/main/java/com/example/Extra.java"
    main_old = PROJECT[MAIN].splitlines(keepends=True)[0]
    turns = [
        _calls(("write_file", {"filepath": unplanned, "content": "class Extra {}\n"}),
               ("write_file", {"filepath": XML, "content": FIXED})),
        _calls(("write_file", {"filepath": NEW_FILE, "content": NEW_SOURCE})),
        _calls(("read_file", {"filepath": XML}), ("read_file", {"filepath": MAIN})),
        _calls(_patch(XML, IGFS_BLOCK), _patch(MAIN, main_old, main_old + "// started by Kriya's adaptive Developer\n")),
        _calls(("retest", {})),
        _calls(("recompile", {})),
        _done(),
    ]
    run = rehearse(tmp_path, turns, plan=_plan_with_create())
    assert run.result.legacy_result.get("status") == "success", why(run)
    results = tool_results(run.conversation[1])
    assert results[0].startswith("REFUSED: 'src/main/java/com/example/Extra.java' is not a file the approved plan has this unit create"), results
    assert results[1].startswith(f"ERROR: '{XML}' is an existing file; edit it with apply_patch"), results
    assert "write_file" in run.offered[0] and "retest" in run.offered[0]
    assert NEW_FILE in run.checked[0], "the conversation's build check judges the file it created"
    retest = tool_results(run.conversation[5])[-1]
    assert retest.startswith("SUCCESS: [tests:"), retest
    (event,) = adaptive_events(run)
    assert event.details["creatable_files"] == [NEW_FILE]
    assert event.details["refused_operations"] == [{"tool": "write_file", "path": unplanned, "reason_code": "NOT_A_PLANNED_CREATE"}]
    assert sorted(event.details["written"]) == sorted([NEW_FILE, XML, MAIN])
    workspace = run.workspace
    assert (workspace / NEW_FILE).read_text(encoding="utf-8") == NEW_SOURCE
    assert (workspace / XML).read_text(encoding="utf-8") == FIXED
    assert (workspace / MAIN).read_text(encoding="utf-8") == PROJECT[MAIN].replace(main_old, main_old + "// started by Kriya's adaptive Developer\n", 1)
    assert not (workspace / unplanned).exists()
    (final,) = run.finals
    assert sorted(path for path, diff in final if diff) == sorted([NEW_FILE, XML, MAIN]), final   # the created file is shown


def test_run_app_runs_the_judged_command_under_one_approval_and_returns_the_real_outcome_without_deciding_the_attempt(tmp_path, caplog,
                                                                                                                      monkeypatch):
    """run_app is the runtime-verification gate on the current bytes: the judged command, asked for approval on first use and reused for
    the identical approved command set, the real application output fed back (failing, then passing after the fix). A run inside the
    conversation is evidence, not the attempt's verdict: its failed outcome does not remain on the attempt, and the unit's own runtime
    gate runs again on the final bytes after the conversation."""
    caplog.set_level(logging.INFO)
    from kriya.workflow.state import GenerationState

    restored: List[Any] = []
    real_restore = GenerationState.restore_gate_outcomes

    def spy(state, outcomes, *, source):
        restored.append((len(state.gate_outcomes) - len(outcomes), [o.get("success") for o in state.gate_outcomes[len(outcomes):]], source))
        return real_restore(state, outcomes, source=source)
    monkeypatch.setattr(GenerationState, "restore_gate_outcomes", spy)
    turns = [_calls(("run_app", {})), _calls(_patch(XML, IGFS_BLOCK)), _calls(("run_app", {})), _calls(("recompile", {})), _done()]
    run = rehearse(tmp_path, turns)
    assert run.result.legacy_result.get("status") == "success", why(run)
    first, second = tool_results(run.conversation[1])[0], tool_results(run.conversation[3])[-1]
    assert first.startswith("FAILURE:") and "FileSystemConfiguration" in first, first[:600]
    assert second.startswith("SUCCESS:") and REAL_RUN_EVIDENCE in second, second[:600]
    assert len(run.runtime_asks) == 1, "one approval for the identical command set, reused by the second run_app and the unit's gate"
    assert len(run.executed) == 3, run.executed      # two run_app calls and the unit's own runtime gate after the conversation
    assert all(command == run.executed[0] for command in run.executed) and run.executed[0][0][-1] == "exec:exec", run.executed
    assert [list(c) for c in run.runtime_asks[0].commands] == run.executed[0], "the reviewed command is exactly the executed one"
    # each run inside the conversation left its outcome (the failing one, then the passing one) and the attempt's outcomes were restored
    assert restored == [(1, [False], "adaptive_developer.run_app"), (1, [True], "adaptive_developer.run_app")], restored


def test_a_changed_runtime_command_is_reviewed_again_and_a_declined_one_never_runs(tmp_path, caplog):
    """The approval binds the exact command set (RuntimeCommandDecision fingerprint): after an edit the judge is asked again, and a different
    command is a new review. Declining it means nothing runs and the model is told so - no fallback, no other execution path."""
    caplog.set_level(logging.INFO)
    judged = json.loads(JUDGE)
    other = dict(judged, run_commands=[["mvn", "-q", "-o", "compile", "exec:exec"]])
    replies = iter([judged, other])

    def judge(_unit):
        return next(replies, other)

    def review(subject):
        return RuntimeCommandDecision(subject.fingerprint if len(asks) == 0 else None)
    asks: List[Any] = []

    def counted(subject):
        decision = review(subject)
        asks.append(subject)
        return decision
    turns = [_calls(("run_app", {})), _calls(_patch(XML, IGFS_BLOCK)), _calls(("run_app", {})), _calls(("recompile", {})), _done()]
    run = rehearse(tmp_path, turns, judge=judge, runtime=counted)
    assert len(asks) == 2 and asks[0].fingerprint != asks[1].fingerprint, [a.commands for a in asks]
    second = tool_results(run.conversation[3])[-1]
    assert second.startswith("NOT RUN: the runtime command was not approved"), second
    assert len(run.executed) == 1 and [list(c) for c in asks[0].commands] == run.executed[0], run.executed   # only the approved command ran


def test_search_tools_answer_through_the_investigation_dispatcher_and_its_read_authority(tmp_path, caplog, monkeypatch):
    """With a dependency-graph index the conversation is offered find_symbol / find_callers / search_code / inspect_member, answered by the
    investigation dispatcher (its AuthorizedFileReader); a sensitive path is refused. Without an index they are not offered."""
    caplog.set_level(logging.INFO)
    from kriya.analyzer.graph import DependencyGraph
    from kriya.workflow import attempt as attempt_module

    db = tmp_path / "graph" / "dependency_graph.db"
    db.parent.mkdir()
    graph = DependencyGraph(str(db))
    graph.index_file(MAIN, PROJECT[MAIN], 1.0)
    graph.close()
    monkeypatch.setattr(attempt_module, "_dependency_graph_db_path", lambda _ctx: str(db))
    turns = [_calls(("find_symbol", {"symbol": "main"}), ("inspect_member", {"path": ".env"})),
             _calls(_patch(XML, IGFS_BLOCK)), _calls(("recompile", {})), _done()]
    run = rehearse(tmp_path, turns, configure=lambda cfg: None)
    assert run.result.legacy_result.get("status") == "success", why(run)
    assert {"find_symbol", "find_callers", "search_code", "inspect_member"} <= set(run.offered[0])
    found, sensitive = tool_results(run.conversation[1])
    assert MAIN in found, found
    assert sensitive.startswith("ERROR"), sensitive


def test_without_an_index_the_search_tools_are_not_offered(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    run = rehearse(tmp_path, FIXING_CONVERSATION)
    assert run.result.legacy_result.get("status") == "success", why(run)
    assert not {"find_symbol", "find_callers", "search_code", "inspect_member"} & set(run.offered[0]), run.offered[0]


def test_a_later_unit_reads_the_files_earlier_units_of_the_run_created_but_writes_only_its_own(tmp_path):
    """Greenfield (rehearsal 20261217T120840-68ed1fe1): s8 was offered NO readable file - the earlier units' created files are untracked and
    were missing from the readable set although its build check judged them. Established files are readable; the write scope is unchanged."""
    from kriya.policy.filesystem import WriteScopeMode

    for rel in ("src/Protocol.java", "src/ignite-config.xml", "secret.env"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x", encoding="utf-8")
    deps = SimpleNamespace(tracked_files=lambda root: [], read_allowed=lambda root, path: not path.endswith(".env"),
                           planned_creates=lambda ctx: ["src/Main.java"])
    ctx = SimpleNamespace(write_scope_mode=WriteScopeMode.ALLOWLIST, allowed_write_relpaths=["src/Main.java"], architect_files=["src/Main.java"],
                          worktree_path=str(tmp_path), structured_plan=object(),
                          established_files=["src/Protocol.java", "src/ignite-config.xml", "secret.env"])
    scope = adaptive_developer.adaptive_scope(deps, ctx, SimpleNamespace(all_files_written=[]))
    assert scope.readable == ["src/Protocol.java", "src/ignite-config.xml"]   # the authorized reader still refuses secret.env
    assert scope.writable == [] and scope.creatable == ("src/Main.java",)


# ---------------------------------------------------------------- ADAPTIVE-OWNER-RECOVERY-001 (owner GO 0.0.46, 2026-12-17)

def _owner_recovery_case(tmp_path, *, run_failure=True, written_at_run=None, final_written=None, final_check="SUCCESS",
                         scope_conflict_files=(), allowed=(GF_MAIN,)):
    """s8 of live 3d3244e0 at the end of its unresolved conversation: its run_app result, the conversation's writes, its final check."""
    from kriya.policy.filesystem import WriteScopeMode
    from kriya.workflow.failure import Failure

    root = _s8_workspace(tmp_path)
    failure = Failure(type="run_verification", message="RUNTIME VERIFICATION FAILURE",
                      raw_output=(Path(__file__).parent / "fixtures" / "d5_runtime_resource" / "live_3d3244e0_s8_workdir.txt").read_text(),
                      authority="deterministic")
    written = {GF_MAIN: "rev-main"}
    tools = adaptive_developer.AdaptiveTools(schemas=[], handlers={})
    tools.executions["run_app"] = {"failure": failure if run_failure else None, "written": dict(written_at_run or written)}
    result = SimpleNamespace(incidents=[{"final_check": final_check}], final_compile_output="BUILD OK",
                             written_revisions=dict(final_written or written), scope_conflict_files=list(scope_conflict_files))
    state = SimpleNamespace(all_files_written=[GF_MAIN], plan_scope_conflict=None)
    ctx = SimpleNamespace(established_files=[p for p in LIVE_S8_FILES if p != GF_MAIN], worktree_path=str(root),
                          write_scope_mode=WriteScopeMode.ALLOWLIST, allowed_write_relpaths=list(allowed), architect_files=[GF_MAIN],
                          current_subtask_id="s8")
    return state, ctx, result, tools


def test_the_unresolved_conversations_real_runtime_failure_grounds_the_earlier_units_file(tmp_path):
    from kriya.workflow.attempt import _ground_adaptive_failure

    state, ctx, result, tools = _owner_recovery_case(tmp_path, scope_conflict_files=[GF_XML])
    assert _ground_adaptive_failure(state, ctx, result, tools) == [GF_XML]
    conflict = state.plan_scope_conflict
    assert (conflict["attribution_tier"], conflict["grounded_evidence_basis"], conflict["required_files"], conflict["failure_type"]) == (
        "locator", "adaptive_final_bytes", [GF_XML], "run_verification")
    assert "#system['user.dir']/ignite-work" in conflict["raw_evidence"]
    assert enforce_loop.adaptive_owner_recovery_refusal(conflict) is None


@pytest.mark.parametrize("case", ["model_request_only", "stale_run", "passing_run", "own_file"])
def test_a_model_request_a_stale_or_passing_run_or_an_in_scope_target_grants_no_owner_recovery(tmp_path, case):
    """The model's attempted write of the XML never grounds it; a run superseded by a later write, a passing run, and a grounded file the
    unit may itself write give nothing either."""
    from kriya.workflow.attempt import _ground_adaptive_failure

    kwargs = {"scope_conflict_files": [GF_XML]}
    if case == "model_request_only":
        kwargs["run_failure"] = False
    elif case == "stale_run":
        kwargs["final_written"] = {GF_MAIN: "rev-main-later"}
    elif case == "passing_run":
        kwargs["run_failure"] = False
        kwargs["scope_conflict_files"] = []
    elif case == "own_file":
        kwargs["allowed"] = (GF_MAIN, GF_XML)
    state, ctx, result, tools = _owner_recovery_case(tmp_path, **kwargs)
    assert _ground_adaptive_failure(state, ctx, result, tools) == []
    assert state.plan_scope_conflict is None


def _conflict(**overrides):
    return {"classification": "PLAN_SCOPE_DEFECT", "required_files": [GF_XML], "attribution_tier": "locator",
            "grounded_evidence_basis": "adaptive_final_bytes", **overrides}


def _exec_plan(owner="s6", artifact=GF_XML, action="must_change"):
    from kriya.workflow.recovery_plan import RecoveryAction

    participant = SimpleNamespace(artifact=artifact, recovery_action=RecoveryAction(action))
    return SimpleNamespace(groups=(SimpleNamespace(owner_subtask_id=owner, participants=(participant,)),))


ORDER = ["s1", "s2", "s3", "s4", "s5", "s6", "s7", "s8"]
DONE = {sid: "completed" for sid in ORDER[:7]}


@pytest.mark.parametrize(("conflict", "plan", "states", "expected"), [
    (_conflict(), _exec_plan(), DONE, None),
    (_conflict(attribution_tier="self_correction", grounded_evidence_basis=None), _exec_plan(), DONE, "ADAPTIVE_OWNER_RECOVERY_UNGROUNDED"),
    (_conflict(attribution_tier="architectural_owner"), _exec_plan(), DONE, "ADAPTIVE_OWNER_RECOVERY_UNGROUNDED"),
    (_conflict(grounded_evidence_basis=None), _exec_plan(), DONE, "ADAPTIVE_OWNER_RECOVERY_UNGROUNDED"),
    ({}, _exec_plan(), DONE, "ADAPTIVE_OWNER_RECOVERY_UNGROUNDED"),
    (_conflict(), _exec_plan(), {**DONE, "s6": "needs_review"}, "ADAPTIVE_OWNER_RECOVERY_OWNER_NOT_EARLIER_COMPLETED"),
    (_conflict(), _exec_plan(owner="s8"), DONE, "ADAPTIVE_OWNER_RECOVERY_OWNER_NOT_EARLIER_COMPLETED"),
    (_conflict(), _exec_plan(owner="s9"), DONE, "ADAPTIVE_OWNER_RECOVERY_OWNER_NOT_EARLIER_COMPLETED"),
    (_conflict(), _exec_plan(artifact="src/main/resources/applicationContext.xml"), DONE, "ADAPTIVE_OWNER_RECOVERY_SCOPE_NOT_GROUNDED"),
    (_conflict(), _exec_plan(action="may_change"), DONE, None),       # the canonical decision-participant route, for the grounded file only
    (_conflict(), _exec_plan(action="verify"), DONE, "ADAPTIVE_OWNER_RECOVERY_SCOPE_NOT_GROUNDED"),
])
def test_only_a_grounded_conflict_reopens_only_its_completed_earlier_owner_for_only_the_grounded_file(conflict, plan, states, expected):
    assert enforce_loop.adaptive_owner_recovery_refusal(conflict, plan, "s8", ORDER, states) == expected


def test_a_reopened_units_conversation_is_given_the_recovery_evidence_first():
    ctx = SimpleNamespace(goal="G", plan="P", design="", skills_prompt="", recovery_contract_block="MUST FIX: the relative workDirectory")
    text = adaptive_developer.task_text(ctx, SimpleNamespace(error_context=""))
    assert text.startswith("Why this unit is running again") and "MUST FIX: the relative workDirectory" in text
    assert "Why this unit" not in adaptive_developer.task_text(SimpleNamespace(**{**vars(ctx), "recovery_contract_block": ""}),
                                                               SimpleNamespace(error_context=""))


def test_a_repair_conversation_never_answers_a_file_the_candidate_already_changed_as_unchanged():
    """ADAPTIVE-REPAIR-CARRIED-WRITE-NO-CHANGE-001 (MEASURED, Priority-2 kit FAIL control, 2026-12-18): attempt 1 fixed Protocol.java and
    passed its gates; the sealed acceptance check refused it; the targeted repair conversation ran on that kept candidate and wrote nothing.
    Its answer must name only the two files the candidate never changed - answering Protocol.java NO CHANGE contradicted the candidate, so
    the no-change proposal was rejected whole and the run stopped INCOMPLETE GENERATION before the acceptance check judged the repair."""
    from kriya.workflow import spec_compliance
    from kriya.workflow.operations import CodeOperation, classify_result_operation

    planned = [MAIN := "src/main/java/com/example/MainApplication.java", PROTO := "src/main/java/com/example/Protocol.java",
               PARSER := "src/main/java/com/example/ProtocolParser.java"]
    answered = adaptive_developer.untouched_planned_files(planned, written_now=set(), writable=planned, candidate_written={PROTO})
    assert answered == [MAIN, PARSER]
    # the same answer on a fresh attempt (nothing carried) and the conversation's own writes are unchanged behaviour
    assert adaptive_developer.untouched_planned_files(planned, {PROTO}, planned, set()) == [MAIN, PARSER]
    assert adaptive_developer.untouched_planned_files(planned, set(), [MAIN], set()) == [MAIN]

    # the consumer's verdict on exactly those answers, as the measured attempt 2 had them (the run's state and plan shapes, no stand-in logic)
    class _Plan:
        @staticmethod
        def subtask_by_id(_sid):
            return type("S", (), {"planned_files": [type("F", (), {"path": p})() for p in planned]})()

    from types import SimpleNamespace
    deps = SimpleNamespace(classify_result_operation=classify_result_operation, CodeOperation=CodeOperation)
    import os
    import tempfile
    with tempfile.TemporaryDirectory() as root:
        for path in planned:
            os.makedirs(os.path.dirname(os.path.join(root, path)), exist_ok=True)
            open(os.path.join(root, path), "w", encoding="utf-8").close()
        state = type("St", (), {"identical_rewrites": set(), "all_files_written": {PROTO}})()
        ctx = type("C", (), {"structured_plan": _Plan(), "current_subtask_id": "s1", "worktree_path": root})()
        missing = ["MainApplication.java", "ProtocolParser.java"]
        fixed = [{"filepath": p, "content": None, "edits": None} for p in answered]
        assert spec_compliance._verified_no_change_proposal(deps, state, ctx, fixed, missing) == [MAIN, PARSER]
        measured = [{"filepath": p, "content": None, "edits": None} for p in (PROTO, PARSER, MAIN)]   # the pre-fix answer (probe, attempt 2)
        assert spec_compliance._verified_no_change_proposal(deps, state, ctx, measured, missing) == []

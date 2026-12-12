"""OWNER-RECOVERY-PERMITTED-SCOPE-001 (owner GO 2026-12-04, Scenario D live-4, run 20261204T205757-a6c4684c, backend e841b97).

MEASURED live: s7's runtime verification failed with ``NoSuchBeanDefinitionException: No bean named 'igniteNode'`` at MainApp.java:35. The
cross-owner recovery reopened s6 (approved files: applicationContext.xml, MainApp.java) with a write scope of MainApp.java ONLY. The model's
first answer was right - a no-op MainApp edit plus a FILE block for applicationContext.xml adding the IgniteSpringBean 'igniteNode' - and was
refused as INVALID_EDIT_PROTOCOL ("block names applicationContext.xml, expected MainApp.java"). Attempts 2-4 then sent byte-identical
requests (the no-op feedback never reached the model) and the recovery ended on an unservable fallback.

The contract now (owner rulings 1-5): the grounded required targets are what the recovery generates and must return; every file the persisted
approved plan gives the owner MAY be changed by the same answer (a change-set sibling), never required; a well-formed block for a file outside
the approved files is refused typed PLAN_SCOPE_REVISION_REQUIRED; the unresolved failure and the latest attempt's feedback are separate facts in
the next request; an identical request is never sent twice.

Through the REAL controller and workflow (tests/_enforce_unit_harness.py: only the model transport, the toolchain gates and the application
executor are scripted). The recorded live-4 artifacts are the fixtures (tests/fixtures/owner_recovery_permitted_scope_001/MANIFEST.json): s6's
two files as they stood at the recovery boundary, s7's runtime output, and the four recorded recovery answers, replayed byte for byte.
"""
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import _enforce_unit_harness as harness
import pytest
from _enforce_unit_harness import Raw

from kriya.agents.response_protocol import INVALID_EDIT_PROTOCOL, PLAN_SCOPE_REVISION_REQUIRED, parse_structured
from kriya.workflow.enforce_loop import owner_recovery_permitted_scope, owner_recovery_required_files_addressed
from kriya.workflow.plan_schema import EngineeringPlan

# A scripted enforce run driven to its end: the requirement outcome and the complete-change approval are stated, as for every such file
# (tests/conftest.py PRE_S6_S7_SCRIPTED_RUN_FILES).
pytestmark = pytest.mark.usefixtures("requirements_closed", "complete_change_approved")

FIXTURES = Path(__file__).parent / "fixtures" / "owner_recovery_permitted_scope_001"
POM, XML, MAIN = "pom.xml", "src/main/resources/applicationContext.xml", "src/main/java/com/example/MainApp.java"
RECORDED_MAIN = (FIXTURES / "MainApp.java.seq430").read_text(encoding="utf-8")
RECORDED_XML = (FIXTURES / "applicationContext.xml.seq431").read_text(encoding="utf-8")
RUNTIME_OUTPUT = (FIXTURES / "runtime_output.seq611.txt").read_text(encoding="utf-8")
ANSWER_1, ANSWER_2, ANSWER_3, ANSWER_4 = ((FIXTURES / f"recovery_answer.seq{seq}.txt").read_text(encoding="utf-8")
                                          for seq in (659, 686, 714, 742))
BEAN = 'id="igniteNode"'
RECOVERY_MARKER = "ACTIVE CROSS-OWNER RECOVERY REQUIREMENT"
GOAL = ("Create a Java 17 Maven application that uses Spring XML configuration to start an embedded Apache Ignite node and a Qpid JMS "
        "connection factory. Run the application and confirm it prints the [RESULT] line.")
JUDGE = {"should_run": True, "execution_mode": "finite_command", "run_commands": [["mvn", "-q", "compile", "exec:exec"]],
         "managed_service": None, "command_source": "goal_explicit", "input_channel": "none",
         "success_criteria": "The output contains the [RESULT] line", "reasoning": "the goal asks to run it"}
APP_OK = "[RESULT] transport=BytesMessage, equals=true\n"


def test_fixtures_are_the_recorded_live_bytes():
    manifest = json.loads((FIXTURES / "MANIFEST.json").read_text(encoding="utf-8"))
    for name, digest in manifest.items():
        if not name.startswith("_"):
            assert "sha256:" + hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest() == digest, name
    assert BEAN not in RECORDED_XML and 'getBean("igniteNode")' in RECORDED_MAIN
    assert "No bean named 'igniteNode' available" in RUNTIME_OUTPUT and "MainApp.java:35" in RUNTIME_OUTPUT
    assert f'<<<KRIYA:FILE path="{XML}">>>' in ANSWER_1 and BEAN in ANSWER_1      # the right fix, as a sibling block


def live_plan() -> EngineeringPlan:
    """The live-4 approved plan's shape on this path: s6 owns the XML and MainApp (that order), s7 is the verification-only runtime unit."""
    compile_ = {"type": "tool", "tool_name": "compile", "description": "compile"}
    return EngineeringPlan.model_validate({
        "plan_id": "live4", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "Java 17"}],
        "acceptance_criteria": [{"id": "ac1", "description": "The application prints the [RESULT] line when run.", "method": "judgment"}],
        "subtasks": [
            {"id": "s1", "description": "Create the Maven project", "execution_method": "model", "planned_files": [{"path": POM, "action": "create"}],
             "provides": ["maven-project-setup"], "acceptance_criteria_ids": ["ac1"], "relevant_global_invariant_ids": ["gi1"], "verification": [compile_]},
            {"id": "s6", "description": "Implement the main application and its Spring XML context", "execution_method": "model",
             "planned_files": [{"path": XML, "action": "create"}, {"path": MAIN, "action": "create"}], "depends_on": ["s1"],
             "requires": ["maven-project-setup"], "provides": ["main-application"], "acceptance_criteria_ids": ["ac1"],
             "relevant_global_invariant_ids": ["gi1"], "verification": [compile_]},
            {"id": "s7", "description": "Run the main application", "execution_method": "model", "execution_role": "verification",
             "planned_files": [], "depends_on": ["s6"], "requires": ["main-application"], "acceptance_criteria_ids": ["ac1"],
             "relevant_global_invariant_ids": ["gi1"],
             "verification": [{"type": "judgment", "description": "Verify the application prints the [RESULT] line",
                               "verifier_kind": "application_runtime", "requires_runtime_execution": True}]},
        ]})


class Model:
    """The scripted Developer for s6: the planned answers are the recorded live files; every recovery request for MainApp.java is answered,
    in order, from ``recovery_answers`` (recorded completions are replayed verbatim), one for applicationContext.xml (its own request, made
    only when a sibling answer for it was proposed but is not adoptable under its operation) from ``xml_answers``. Every request text is
    kept, per file, to compare requests."""

    def __init__(self, recovery_answers: List[Any], xml_answers: List[Any] = ()) -> None:
        self.queues = {MAIN: list(recovery_answers), XML: list(xml_answers)}
        self.requests: List[Dict[str, str]] = []

    def answer(self, path: str, planned: str):
        def source(text: str) -> Any:
            recovery = RECOVERY_MARKER in text
            self.requests.append({"path": path, "recovery": recovery, "text": text})
            if not recovery:
                return planned
            assert self.queues[path], f"an unexpected extra recovery request for {path}"
            return self.queues[path].pop(0)
        return source

    def recovery_requests(self) -> List[Dict[str, str]]:
        return [request for request in self.requests if request["recovery"]]


def app(validator, commands):
    """The application fails exactly as live-4's s7 did until the context defines the igniteNode bean (or MainApp stops asking for it)."""
    root = Path(validator.workspace_path)
    if BEAN in (root / XML).read_text(encoding="utf-8") or 'getBean("igniteNode")' not in (root / MAIN).read_text(encoding="utf-8"):
        return None
    return {"success": False, "returncode": 1, "output": RUNTIME_OUTPUT, "timed_out": False,
            "steps": [{"command": list(command), "exit_code": 1, "stdout": "", "stderr": RUNTIME_OUTPUT, "timed_out": False}
                      for command in commands]}


def run_live4(tmp_path, recovery_answers: List[Any], xml_answers: List[Any] = ()):
    model = Model(recovery_answers, xml_answers)

    def live_window(cfg):
        cfg.llm.context_window = 65536          # live-4's served window

    with patch("kriya.tools.lsp.find_jdtls", return_value=None):
        run = _run_enforce(tmp_path, model, live_window)
    run.model = model
    return run


def _run_enforce(tmp_path, model, configure):
    return harness.run_enforce(
        tmp_path, plan=live_plan(), goal=GOAL, run_verification=True, judge_reply=JUDGE, app_output=APP_OK, on_run=app,
        units={"s1": (POM, "<project/>\n"),
               "s6": {XML: model.answer(XML, RECORDED_XML), MAIN: model.answer(MAIN, RECORDED_MAIN)}},
        base_files={".gitignore": "target/\n"}, execute_kwargs={"knowledge_risk_confirmed": True}, configure=configure)


def _why(run) -> str:
    legacy = run.result.legacy_result
    failures = [(e.attempt, e.failure_type, str(e.message)[:160]) for e in run.events if e.kind == "failure.recorded"]
    return (f"status={legacy.get('status')!r} error={str(legacy.get('error'))[:300]!r} executed={len(run.executed)} "
            f"recovery_requests={[r['path'] for r in run.model.recovery_requests()]} failures={failures}")


def _recovery_failures(run) -> List[Any]:
    return [e for e in run.events if e.kind == "failure.recorded" and e.failure_type not in ("run_verification",)]


# ---------------------------------------------------------------------------------------------- the live-4 boundary, replayed


def test_live4_recorded_first_answer_repairs_the_co_owned_context_and_the_application_runs(tmp_path):
    """Before (e841b97): the recorded answer was refused INVALID_EDIT_PROTOCOL and the recovery never converged. After: its
    applicationContext.xml block is adopted as a change-set sibling, MainApp's no-op edit is that file's no-change, and s7 passes."""
    run = run_live4(tmp_path, [Raw(ANSWER_1)])
    legacy = run.result.legacy_result

    assert legacy["status"] == "success", _why(run)
    recovery = run.model.recovery_requests()
    assert [r["path"] for r in recovery] == [MAIN], _why(run)            # ONE request, for the required target; the XML is not requested
    assert f"may name only '{MAIN}'" not in recovery[0]["text"]
    assert XML in recovery[0]["text"] and "you MAY change them" in recovery[0]["text"]   # offered as a permitted, unrequested sibling
    assert not [e for e in _recovery_failures(run) if "INVALID_EDIT_PROTOCOL" in str(e.message)], _why(run)
    assert BEAN in (run.workspace / XML).read_text(encoding="utf-8")
    assert (run.workspace / MAIN).read_text(encoding="utf-8") == RECORDED_MAIN   # the required target, legitimately unchanged
    assert len(run.executed) == 2, _why(run)                                     # failed, repaired, ran again and passed
    # APPROVAL-CONSOLIDATION-001 (87980c7): the repair is reviewed inside the ONE complete-change review, after it passed (a per-unit prompt
    # remains only for a size/sensitive trigger: here s6's first candidate exceeds the harness's 100-line threshold)
    assert [sorted(paths) for _unit, paths, _ in run.approvals if paths][-1] == sorted([POM, MAIN, XML])


def _xml_block() -> str:
    start = ANSWER_1.index(f'<<<KRIYA:FILE path="{XML}">>>')
    return ANSWER_1[start:ANSWER_1.index("<<<KRIYA:END_FILE>>>", start) + len("<<<KRIYA:END_FILE>>>")] + "\n"


XML_BEAN_EDIT = ("The context lacks the igniteNode bean MainApp looks up.\n"
                 f'<<<KRIYA:EDIT path="{XML}">>>\n<<<KRIYA:SEARCH>>>\n</beans>\n<<<KRIYA:REPLACE>>>\n'
                 '    <bean id="igniteNode" class="org.apache.ignite.IgniteSpringBean">\n'
                 '        <property name="configuration" ref="ignite.cfg"/>\n    </bean>\n\n</beans>\n<<<KRIYA:END_EDIT>>>\n')
NO_CHANGE_MAIN_WITH_XML = ("The bean MainApp asks for is missing from the Spring context; the fix belongs in applicationContext.xml.\n"
                           f'<<<KRIYA:NO_CHANGE path="{MAIN}">>>\n' + _xml_block())


def test_retries_after_a_no_op_keep_both_facts_never_repeat_a_request_and_converge(tmp_path):
    """The recorded no-op answer (live attempt 2), then the fix in the form the retry offers (MainApp: whole file or no change) with the
    XML's whole file as a sibling - adopted under the operation the XML's own request would carry (the one resolution,
    agent.resolve_requested_operation), so no second request is made. Both requests carry the original runtime failure; the retry also
    carries why the previous answer did not resolve it; no request is sent twice."""
    run = run_live4(tmp_path, [Raw(ANSWER_2), Raw(NO_CHANGE_MAIN_WITH_XML)])
    texts = [r["text"] for r in run.model.recovery_requests()]

    assert run.result.legacy_result["status"] == "success", _why(run)
    assert [r["path"] for r in run.model.recovery_requests()] == [MAIN, MAIN], _why(run)
    assert len(set(texts)) == 2
    assert all("No bean named 'igniteNode' available" in text for text in texts)      # the unresolved runtime failure, in every request
    assert "no_op_edit" in texts[1] and "search == replace" in texts[1], texts[1][-2500:]   # why attempt 1 did not resolve it
    assert BEAN in (run.workspace / XML).read_text(encoding="utf-8")
    assert (run.workspace / MAIN).read_text(encoding="utf-8") == RECORDED_MAIN


def test_an_unchanged_repair_state_is_not_sent_again(tmp_path):
    """Answers that never change anything: once the next request would repeat the previous one byte for byte it is not sent (typed
    REPAIR_REQUEST_UNCHANGED, no model call); the recovery ends without success, with no repeated call and nothing written."""
    run = run_live4(tmp_path, [Raw(ANSWER_2)] * 15)
    texts = [r["text"] for r in run.model.recovery_requests()]

    assert run.result.legacy_result["status"] != "success", _why(run)
    assert texts and len(texts) == len(set(texts)), "a byte-identical repair request was sent twice"
    unchanged = [e for e in run.events if e.kind == "developer.request_unchanged"]
    assert unchanged and all(e.details["dispatched"] is False and e.details["file"] == MAIN for e in unchanged), _why(run)
    assert not (run.workspace / XML).exists() and not (run.workspace / MAIN).exists()   # a failed run applies nothing to the project


# ---------------------------------------------------------------------------------------------- negative controls


def test_required_target_fix_does_not_request_or_rewrite_the_permitted_file(tmp_path):
    """Run-9 holds: a fix that belongs in the required target alone never asks for, or rewrites, the owner's other file."""
    fixed_main = RECORDED_MAIN.replace('(Ignite) context.getBean("igniteNode")', '(Ignite) context.getBean("ignite.cfg")')
    assert fixed_main != RECORDED_MAIN
    run = run_live4(tmp_path, [fixed_main])

    assert run.result.legacy_result["status"] == "success", _why(run)
    assert [r["path"] for r in run.model.recovery_requests()] == [MAIN], _why(run)
    assert (run.workspace / XML).read_text(encoding="utf-8") == RECORDED_XML           # the permitted file: never requested, never rewritten
    assert [sorted(paths) for _unit, paths, _ in run.approvals if paths][-1] == sorted([POM, MAIN, XML])   # one review of the complete change


def test_a_block_outside_the_owners_approved_files_is_refused_typed_and_changes_nothing(tmp_path):
    """pom.xml is s1's: a well-formed block for it in s6's recovery is refused PLAN_SCOPE_REVISION_REQUIRED (not a malformed response), nothing
    of that answer is staged, it does not stop the unit as a plan-scope conflict, and the next answer still repairs."""
    tampered = ANSWER_1.replace(f'<<<KRIYA:FILE path="{XML}">>>', f'<<<KRIYA:FILE path="{POM}">>>')
    assert tampered != ANSWER_1
    run = run_live4(tmp_path, [Raw(tampered), Raw(NO_CHANGE_MAIN_WITH_XML)], [Raw(XML_BEAN_EDIT)])

    assert run.result.legacy_result["status"] == "success", _why(run)
    refused = [e for e in _recovery_failures(run) if PLAN_SCOPE_REVISION_REQUIRED in str(e.message)]
    assert len(refused) == 1 and POM in str(refused[0].message) and "INVALID_EDIT_PROTOCOL" not in str(refused[0].message), _why(run)
    assert (run.workspace / POM).read_text(encoding="utf-8") == "<project/>\n"         # s1's file: never written by s6
    assert [r["path"] for r in run.model.recovery_requests()][:2] == [MAIN, MAIN], _why(run)   # retried, not stopped as a scope conflict
    assert not run.result.legacy_result.get("plan_scope_conflict"), _why(run)


def test_parser_types_out_of_scope_blocks_and_keeps_genuinely_malformed_responses_invalid():
    scope = [XML, MAIN]
    edit = f'<<<KRIYA:EDIT path="{MAIN}">>>\n<<<KRIYA:SEARCH>>>\na\n<<<KRIYA:REPLACE>>>\nb\n<<<KRIYA:END_EDIT>>>\n'
    out_of_scope = edit + f'<<<KRIYA:FILE path="{POM}">>>\n<project/>\n<<<KRIYA:END_FILE>>>\n'
    in_scope_not_offered = edit + f'<<<KRIYA:FILE path="{XML}">>>\n<beans/>\n<<<KRIYA:END_FILE>>>\n'
    assert parse_structured(out_of_scope, MAIN, write_scope=scope).reason_code == PLAN_SCOPE_REVISION_REQUIRED
    assert parse_structured(out_of_scope, MAIN).reason_code == INVALID_EDIT_PROTOCOL                 # no scope known: unchanged
    assert parse_structured(in_scope_not_offered, MAIN, write_scope=scope).reason_code == INVALID_EDIT_PROTOCOL   # approved, not offered here
    malformed = "<<<KRIYA:SEARCH>>>\na\n<<<KRIYA:REPLACE>>>\nb\n<<<KRIYA:END_EDIT>>>\n"
    assert parse_structured(malformed, MAIN, write_scope=scope).reason_code == INVALID_EDIT_PROTOCOL
    assert parse_structured(in_scope_not_offered, MAIN, sibling_paths=[XML], write_scope=scope).siblings     # offered: a sibling


def test_permitted_scope_is_the_persisted_approved_plans_owner_files_or_refused():
    plan = live_plan()
    owner = next(s for s in plan.subtasks if s.id == "s6")
    assert owner_recovery_permitted_scope(owner, plan) == [XML, MAIN]
    drifted = owner.model_copy(update={"planned_files": owner.planned_files[1:]})
    with pytest.raises(ValueError, match="differ from the approved plan"):
        owner_recovery_permitted_scope(drifted, plan)
    stranger = owner.model_copy(update={"id": "s99"})
    with pytest.raises(ValueError, match="not a subtask of the approved plan"):
        owner_recovery_permitted_scope(stranger, plan)


# ---------------------------------------------------------------------------------------------- whole-file authority of a permitted file


def _shown_record_case(tmp_path, *, mandatory: str, optional: str = ""):
    from types import SimpleNamespace

    from kriya.workflow.candidate_transaction import _has_authoritative_full_source
    from kriya.workflow.context_budget import OptionalSection
    from kriya.workflow.generation_service import _record_permitted_sources_shown

    (tmp_path / XML).parent.mkdir(parents=True)
    (tmp_path / XML).write_text(RECORDED_XML, encoding="utf-8")
    ctx = SimpleNamespace(worktree_path=str(tmp_path), workspace_path=str(tmp_path))
    state = SimpleNamespace(known_target_context_items={})
    kwargs = {"optional_files": [XML], "existing_code_context": mandatory,
              "optional_sections": (OptionalSection("graph", optional, ()),) if optional else ()}
    _record_permitted_sources_shown(state, ctx, kwargs)
    return state, ctx, lambda: _has_authoritative_full_source(XML, ctx, state)


def test_a_permitted_file_shown_whole_in_the_mandatory_text_gains_whole_file_authority_bound_to_its_revision(tmp_path):
    state, _ctx, authoritative = _shown_record_case(tmp_path, mandatory="=== context ===\n" + RECORDED_XML + "\n=== end ===\n")
    item = state.known_target_context_items[XML]
    assert (item.tier, item.is_exact, item.member_id) == ("full", True, None)
    assert authoritative()
    (tmp_path / XML).write_text(RECORDED_XML.replace("ignite-server-node", "changed"), encoding="utf-8")
    assert not authoritative()                                 # a later change of the file: the record is stale, a FILE answer is refused


def test_a_permitted_file_not_shown_whole_in_the_mandatory_text_gains_no_whole_file_authority(tmp_path):
    state, _ctx, authoritative = _shown_record_case(tmp_path, mandatory="=== context ===\n" + RECORDED_XML[:200] + "\n",
                                                    optional="\n" + RECORDED_XML + "\n")
    assert XML not in state.known_target_context_items and not authoritative()   # only in a trimmable section, or only in part


def test_a_permitted_file_only_in_an_optional_section_also_present_once_in_the_mandatory_text_is_not_double_counted(tmp_path):
    """The optional section's text is removed from the mandatory text once: a source that is ONLY there never counts."""
    section = "\n" + RECORDED_XML + "\n"
    state, _ctx, authoritative = _shown_record_case(tmp_path, mandatory="=== context ===" + section, optional=section)
    assert XML not in state.known_target_context_items and not authoritative()


# ---------------------------------------------------------------------------------------------- the unresolved failure and the latest feedback


def _package(tmp_path, failure, latest):
    from kriya.workflow.retry_package import build_retry_package
    return build_retry_package(failure=failure, worktree_path=str(tmp_path), all_files=[], target_files=[MAIN], source_context=None,
                               max_chars=4000, latest_feedback=latest)


def test_the_unresolved_failure_and_the_latest_feedback_are_separate_facts_in_the_next_request(tmp_path):
    from kriya.workflow.failure import Failure
    runtime = Failure(type="run_verification", message="No bean named 'igniteNode' available", source="runtime", authority="authoritative")
    no_op = Failure(type="no_op_edit", message="every edit in the response was a no-op (search == replace)", source="developer",
                    authority="advisory")
    rendered = _package(tmp_path, runtime, no_op).render_error()
    first, _, second = rendered.partition("Feedback on your previous response")
    assert "No bean named 'igniteNode' available" in first and "no-op" not in first        # the unresolved failure, as it was
    assert "[no_op_edit]" in second and "still unresolved" in rendered                       # why the last answer did not resolve it
    assert "Feedback on your previous response" not in _package(tmp_path, runtime, None).render_error()
    assert "Feedback on your previous response" not in _package(tmp_path, runtime, runtime).render_error()   # never the same fact twice


def test_feedback_on_the_last_answer_is_recorded_beside_the_unresolved_failure_never_in_its_place():
    from types import SimpleNamespace

    from kriya.workflow.failure import Failure
    from kriya.workflow.retry_strategy import settle_active_failure
    runtime = Failure(type="run_verification", message="No bean named 'igniteNode'", source="runtime", authority="authoritative")
    no_op = Failure(type="no_op_edit", message="no-op", source="developer", authority="advisory")
    unchanged = Failure(type="repair_request_unchanged", message="not sent", source="orchestrator", authority="advisory")
    # GenerationState's fields settle_active_failure writes (refused_repairs: REPAIR-DELIVERY-FEEDBACK-001)
    state = SimpleNamespace(last_failure=None, latest_attempt_feedback=None, refused_repairs=[], attempt_number=2)

    assert settle_active_failure(state, runtime, None) is True
    assert (state.last_failure, state.latest_attempt_feedback) == (runtime, None)
    assert settle_active_failure(state, no_op, runtime) is False
    assert (state.last_failure, state.latest_attempt_feedback) == (runtime, no_op)          # the unresolved failure stays; feedback beside it
    assert [r["type"] for r in state.refused_repairs] == ["no_op_edit"]                       # reported at the terminal, never applied
    settle_active_failure(state, unchanged, runtime)
    assert (state.last_failure, state.latest_attempt_feedback) == (runtime, no_op)          # a request not sent is no new feedback
    settle_active_failure(state, runtime, runtime)
    assert state.latest_attempt_feedback is None                                             # a new active failure clears the old feedback


def test_whole_file_authority_of_a_permitted_file_lives_only_as_long_as_the_request_that_showed_it(tmp_path):
    """Shown in attempt 1, not carried by the next request: the next invocation withdraws the record, so a whole-file answer for the
    permitted file is refused by D1 there. A target's record (any other reason) is never withdrawn."""
    from types import SimpleNamespace

    from kriya.workflow.context_package import make_context_item
    from kriya.workflow.generation_service import _record_permitted_sources_shown

    state, ctx, authoritative = _shown_record_case(tmp_path, mandatory="=== context ===\n" + RECORDED_XML)
    assert authoritative()
    target = make_context_item(path=MAIN, content="x", reason="all_files_written_current_source", source_type="named_in_request",
                               trust_level="repository", tier="full", is_exact=True, revision="r")
    state.known_target_context_items[MAIN] = target
    _record_permitted_sources_shown(state, ctx, {"optional_files": [XML], "existing_code_context": "=== context without the XML ===\n"})
    assert XML not in state.known_target_context_items and not authoritative()
    assert state.known_target_context_items[MAIN] is target
    _record_permitted_sources_shown(state, SimpleNamespace(worktree_path=ctx.worktree_path), {"existing_code_context": RECORDED_XML})
    assert XML not in state.known_target_context_items                  # an invocation with no permitted file never records one


# ---------------------------------------------------------------------------------------------- EO15 bounded explicit-no-change exception
# Owner ruling 2026-12-05 ("BOUNDED RECOVERY EXCEPTION"): MUST_CHANGE stays strict - every required file actually changes - except that a
# required file the final attempt answered EXPLICITLY unchanged is addressed when that same attempt actually changed another file of the
# owner's approved scope. Omission never qualifies; the acknowledgment proves nothing about the defect - verification still decides.

XML_ONLY = _xml_block()                                                     # the fix, with MainApp silently omitted
NO_CHANGE_MAIN_ONLY = ("The code is correct as written.\n" f'<<<KRIYA:NO_CHANGE path="{MAIN}">>>\n')
NO_CHANGE_MAIN_WITH_WRONG_XML = (
    "The fix belongs in applicationContext.xml.\n" f'<<<KRIYA:NO_CHANGE path="{MAIN}">>>\n'
    + _xml_block().replace(BEAN, 'id="someOtherBean"'))                     # a real XML change that does not repair the failure


def _result(files, answered=None, beside=None):
    return {"files": list(files), **({"answered_no_change": {"files": list(answered), "beside": list(beside or [])}} if answered else {})}


@pytest.mark.parametrize("result, accepted", [
    (_result([MAIN]), True),                                                # default: the required file actually changed
    (_result([XML], [MAIN], [XML]), True),                                  # explicit no-change beside a real in-scope change
    (_result([XML]), False),                                                # EO15: omitted (no explicit answer) - rejected
    (_result([], [MAIN], []), False),                                       # no-change only: nothing else changed
    (_result([XML], [MAIN], []), False),                                    # the change was not in the same response
    (_result([POM], [MAIN], [POM]), False),                                 # the change is outside the owner's approved scope
    (_result([], [MAIN], [XML]), False),                                    # claimed beside-change never committed
])
def test_a_required_file_is_addressed_only_by_a_change_or_an_explicit_no_change_beside_a_real_in_scope_change(result, accepted):
    assert owner_recovery_required_files_addressed([MAIN], result, [XML, MAIN]) is accepted


def test_eo15_two_required_files_one_explicit_one_omitted_is_rejected():
    assert owner_recovery_required_files_addressed([MAIN, XML], _result([POM], [MAIN], [POM]), [POM, MAIN, XML]) is False
    assert owner_recovery_required_files_addressed([MAIN, XML], _result([XML], [MAIN], [XML]), [MAIN, XML]) is True


def test_live4_omitting_the_required_target_is_never_accepted(tmp_path):
    run = run_live4(tmp_path, [Raw(XML_ONLY)] * 15)
    assert run.result.legacy_result["status"] != "success", _why(run)
    assert (run.workspace / XML).exists() is False                           # a failed run applies nothing


def test_live4_a_no_change_only_answer_is_never_accepted(tmp_path):
    run = run_live4(tmp_path, [Raw(NO_CHANGE_MAIN_ONLY)] * 15)
    assert run.result.legacy_result["status"] != "success", _why(run)
    assert len(run.executed) == 1, _why(run)                                 # nothing new to verify: s7 never re-ran


def test_live4_an_accepted_explicit_no_change_repair_is_still_failed_by_verification(tmp_path):
    """Admitted (MainApp explicit no-change, the XML actually changed) - so s7 runs again - and the application still fails: no success."""
    run = run_live4(tmp_path, [Raw(NO_CHANGE_MAIN_WITH_WRONG_XML)] + [Raw(NO_CHANGE_MAIN_ONLY)] * 14)
    assert run.result.legacy_result["status"] != "success", _why(run)
    assert len(run.executed) >= 2, _why(run)                                 # admitted for verification, verified again, failed



def test_live4_a_wrong_first_repair_then_the_right_one_converges_in_the_next_cycle(tmp_path):
    """The realistic live shape: cycle 1 admits a real but wrong XML change (MainApp explicitly unchanged), s7 fails again; cycle 2 brings
    the right XML with MainApp still explicitly unchanged - admitted again (never a no-progress refusal), s7 passes."""
    run = run_live4(tmp_path, [Raw(NO_CHANGE_MAIN_WITH_WRONG_XML), Raw(NO_CHANGE_MAIN_WITH_XML)] + [Raw(NO_CHANGE_MAIN_ONLY)] * 13)
    assert run.result.legacy_result["status"] == "success", _why(run)
    assert len(run.executed) == 3, _why(run)                                 # failed, wrong repair verified and failed, right repair passed
    assert BEAN in (run.workspace / XML).read_text(encoding="utf-8")
    assert (run.workspace / MAIN).read_text(encoding="utf-8") == RECORDED_MAIN

# ---------------------------------------------------------------------------------------------- DEVELOPER-PLAN-FILE-INVENTORY-001 (Decision B)

def test_the_real_pom_request_carries_the_plans_files_and_owners_read_only_and_no_other_request_does(tmp_path):
    """Through the real controller: s1's Developer request (pom.xml) names MainApp.java and its owner s6 under the read-only authority;
    s6's requests do not carry the inventory; s1 still writes and is approved for pom.xml only - the fact grants nothing."""
    seen: Dict[str, List[str]] = {"s1": [], "s6": []}

    def capture(unit: str, content: str):
        def source(text: str) -> str:
            seen[unit].append(text)
            return content
        return source

    model = Model([Raw(ANSWER_1)])

    def s6(path: str, planned: str):
        inner = model.answer(path, planned)

        def source(text: str) -> Any:
            seen["s6"].append(text)
            return inner(text)
        return source

    with patch("kriya.tools.lsp.find_jdtls", return_value=None):
        run = harness.run_enforce(
            tmp_path, plan=live_plan(), goal=GOAL, run_verification=True, judge_reply=JUDGE, app_output=APP_OK, on_run=app,
            units={"s1": (POM, capture("s1", "<project/>\n")), "s6": {XML: s6(XML, RECORDED_XML), MAIN: s6(MAIN, RECORDED_MAIN)}},
            base_files={".gitignore": "target/\n"}, execute_kwargs={"knowledge_risk_confirmed": True},
            configure=lambda cfg: setattr(cfg.llm, "context_window", 65536))
    run.model = model

    assert run.result.legacy_result["status"] == "success", _why(run)
    assert seen["s1"] and all("plan_artifacts_of_other_units" in text and f'"file": "{MAIN}"' in text and '"owner": "s6"' in text
                              and "may not write them" in text for text in seen["s1"])
    assert "com.example.MainApp" not in seen["s1"][0]                                         # no identity is made up for it
    assert seen["s6"] and not any("plan_artifacts_of_other_units" in text for text in seen["s6"])
    assert [paths for unit, paths, _ in run.approvals if unit == "s1"] == []                 # APPROVAL-CONSOLIDATION-001: no per-unit review
    assert (run.workspace / POM).read_text(encoding="utf-8") == "<project/>\n"               # s1 wrote pom.xml only - no write authority from the fact
    assert (run.workspace / MAIN).read_text(encoding="utf-8") == RECORDED_MAIN


# ============================================================================================ live 20261212T165714-dc44553a, end-to-end rehearsal
# STATIC-RULE-COMMENT-FALSE-POSITIVE-001 (owner GO 2026-12-12 "fix the latest run failure, rehearse the rest of the run"). The approved plan's
# path to the end: s8 owns src/main/resources/ignite-config.xml (compile only), s9 owns MainApplication.java and carries the plan's only
# application_runtime verification (s2-s7 passed live on their first attempt and are off this path). RECORDED: s8's XML and s9's last
# MainApplication (tests/fixtures/static_rule_comment_20261212), the runtime output of the same app failing on FileSystemConfiguration
# (tests/fixtures/d5_runtime_resource/live_20261212_s8_ignite_url.txt, run 20261212T111718-28348215). SCRIPTED (never reached live): the
# reopened s8's corrected XML and the application's success after it.
LIVE5 = Path(__file__).parent / "fixtures" / "static_rule_comment_20261212"
L5_XML, L5_MAIN = "src/main/resources/ignite-config.xml", "src/main/java/com/example/MainApplication.java"
L5_RECORDED_XML = (LIVE5 / "ignite-config.xml").read_text(encoding="utf-8")
L5_RECORDED_MAIN = (LIVE5 / "MainApplication.java").read_text(encoding="utf-8")
L5_RECORDED_POM = (LIVE5 / "pom.xml").read_text(encoding="utf-8")       # s1's recorded pom: exec:exec launches com.example.MainApplication
L5_RUNTIME = (Path(__file__).parent / "fixtures" / "d5_runtime_resource" / "live_20261212_s8_ignite_url.txt").read_text(encoding="utf-8")
L5_FIXED_XML = re.sub(r'\s*<property name="gridFileSystemConfiguration">.*?</property>', "", L5_RECORDED_XML, flags=re.S)
L5_APP_OK = "[RESULT] PASS\n"
L5_JUDGE = {"should_run": True, "execution_mode": "finite_command", "run_commands": [["mvn", "-q", "compile", "exec:exec"]],  # the live judge's command
            "managed_service": None, "command_source": "goal_explicit", "input_channel": "none",
            "success_criteria": "The output contains [RESULT] PASS", "reasoning": "the goal asks to run it"}


def live5_plan() -> EngineeringPlan:
    compile_ = {"type": "tool", "tool_name": "compile", "verifier_kind": "compile", "description": "compile"}
    return EngineeringPlan.model_validate({
        "plan_id": "live5", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "Java 17"}],
        # the approved plan's own decision, verbatim: direct start, plain IgniteConfiguration, no IgniteSpringBean
        "integration_relationships": [{
            "id": "ignite-java17:spring-xml-startup-mechanism", "kind": "implements", "producer_subtask_ids": ["s8"], "consumer_subtask_ids": ["s9"],
            "relationship_statement": "Selected direct-ignition-start: ignite-config.xml (s8) defines only a plain IgniteConfiguration bean with no "
                                      "IgniteSpringBean, and MainApplication (s9) starts the node once with Ignition.start(ignite-config.xml), uses that "
                                      "single instance for both put and get, and closes it once at the end",
            "alternatives": ["direct-ignition-start", "spring-managed-ignite-bean"], "selected_alternative": "direct-ignition-start"}],
        "acceptance_criteria": [{"id": "ac1", "description": "The application prints [RESULT] PASS when run.", "method": "judgment"}],
        "subtasks": [
            {"id": "s1", "description": "Create the Maven project", "execution_method": "model", "planned_files": [{"path": POM, "action": "create"}],
             "provides": ["maven-project-setup"], "acceptance_criteria_ids": ["ac1"], "relevant_global_invariant_ids": ["gi1"], "verification": [compile_]},
            {"id": "s8", "description": "Create the Ignite Spring XML configuration", "execution_method": "model",
             "planned_files": [{"path": L5_XML, "action": "create"}], "depends_on": ["s1"], "requires": ["maven-project-setup"],
             "provides": ["ignite-config"], "acceptance_criteria_ids": ["ac1"], "relevant_global_invariant_ids": ["gi1"], "verification": [compile_]},
            {"id": "s9", "description": "Implement the main application", "execution_method": "model",
             "planned_files": [{"path": L5_MAIN, "action": "create"}], "depends_on": ["s1", "s8"], "requires": ["maven-project-setup", "ignite-config"],
             "acceptance_criteria_ids": ["ac1"], "relevant_global_invariant_ids": ["gi1"],
             "verification": [{"type": "judgment", "description": "Application runs and prints [RESULT] PASS",
                               "verifier_kind": "application_runtime", "requires_runtime_execution": True}]},
        ]})


def test_live5_the_recorded_s9_candidate_passes_its_gates_and_the_run_completes_after_the_xml_owner_is_reopened(tmp_path):
    requests: List[Dict[str, Any]] = []

    def xml_source(text: str) -> Any:
        # the first request is s8's planned one; any later one is the reopened owner (the runtime-failure reopen does not carry the
        # cross-owner marker), which must SHOW the model the class that could not be loaded - the only evidence it can fix the XML from
        recovery = any(r["path"] == L5_XML for r in requests)
        requests.append({"path": L5_XML, "recovery": recovery, "shows_class": "FileSystemConfiguration" in text and "ClassNotFoundException" in text})
        return L5_FIXED_XML if recovery else L5_RECORDED_XML

    def main_source(text: str) -> Any:
        requests.append({"path": L5_MAIN, "recovery": RECOVERY_MARKER in text})
        return L5_RECORDED_MAIN

    def application(validator, commands):
        """Only Maven is simulated: `mvn compile` leaves target/classes (the main class and the copied resource), then the REAL
        diagnosis reads the POM and that tree, exactly as PolymorphicValidator.run_app_sequence attaches it to a failed run."""
        root = Path(validator.workspace_path)
        classes = root / "target" / "classes"
        (classes / "com" / "example").mkdir(parents=True, exist_ok=True)
        (classes / "com" / "example" / "MainApplication.class").write_bytes(b"\xca\xfe\xba\xbe")
        (classes / "ignite-config.xml").write_text((root / L5_XML).read_text(encoding="utf-8"), encoding="utf-8")
        if "FileSystemConfiguration" not in (root / L5_XML).read_text(encoding="utf-8"):
            return None
        return {"success": False, "returncode": 1, "output": L5_RUNTIME, "timed_out": False,
                "entrypoint_diagnosis": validator.diagnose_runtime_entrypoint(list(commands[-1])),
                "steps": [{"command": list(c), "exit_code": 1, "stdout": L5_RUNTIME, "stderr": "", "timed_out": False} for c in commands]}

    def live_window(cfg):
        cfg.llm.context_window = 65536

    with patch("kriya.tools.lsp.find_jdtls", return_value=None):
        run = harness.run_enforce(
            tmp_path, plan=live5_plan(), goal=GOAL, run_verification=True, judge_reply=L5_JUDGE, app_output=L5_APP_OK, on_run=application,
            units={"s1": (POM, L5_RECORDED_POM), "s8": (L5_XML, xml_source), "s9": (L5_MAIN, main_source)},
            base_files={".gitignore": "target/\n"}, execute_kwargs={"knowledge_risk_confirmed": True}, configure=live_window)
    legacy = run.result.legacy_result
    why = (f"status={legacy.get('status')!r} error={str(legacy.get('error'))[:400]!r} codes={legacy.get('reason_codes')} executed={len(run.executed)} "
           f"requests={[(r['path'].rsplit('/', 1)[-1], r['recovery']) for r in requests]} gates={[o.get('type') for o in run.gate_outcomes]}")
    assert "static_rule_violation" not in [o.get("type") for o in run.gate_outcomes], why      # the comment no longer fails s9
    assert len(run.executed) >= 2, why                                                           # failed once on the class, ran again
    assert [r["shows_class"] for r in requests if r["path"] == L5_XML and r["recovery"]] == [True], why  # reopened once, shown the cause
    assert legacy["status"] == "success", why
    assert (Path(run.workspace) / L5_XML).read_text(encoding="utf-8") == L5_FIXED_XML, why
    assert (Path(run.workspace) / L5_MAIN).read_text(encoding="utf-8") == L5_RECORDED_MAIN, why

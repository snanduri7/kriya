"""Brownfield rehearsal (owner GO 2026-12-14): Kriya fixes the project a FAILED live run left behind.

MEASURED: live run 20261214T054429-1c95b257 (0.0.38) failed and applied nothing. Its staged files (the sealed ``candidate.change`` blobs, byte
for byte: tests/fixtures/brownfield_fix_1c95b257/project) are an application that compiles and fails at startup: ignite-config.xml sets
``gridFileSystemConfiguration`` to ``org.apache.ignite.configuration.FileSystemConfiguration``, a class Apache Ignite 2.18.0 does not have
(the recorded runtime output, runtime_fail.txt: ClassNotFoundException). The owner commits that project in a new desktop folder and asks Kriya
to fix it.

This is the model-free rehearsal of that ONE live run before it is launched: the REAL controller under the desktop's resolved configuration
(the twin rehearsal's ``desktop_configuration``), the REAL Planner parse/build/validation of a brownfield plan (a MODIFY of a tracked file,
``planner_text``), the real Spring XML class check (SPRING-XML-CLASS-RESOLUTION-001) on a model of the dependency set, the recorded
application output of the two live runs (fails with the IGFS bean, passes without it), and the desktop's final approval. Scripted: the model
transport (answers written in the live model's shapes: anchored edits of the existing file), the toolchain gates, the application executor.
"""
import json
import logging
import re
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional

import _enforce_unit_harness as harness
import pytest
from test_spring_xml_class_resolution import class_file
from test_terminal_requirement_acceptance_001 import desktop_configuration
from test_terminal_requirement_acceptance_001 import unexpected_log_records as _unexpected_log_records

from kriya.policy.approval import (
    REQUIREMENT_ACCEPTANCE_HEADER,
    PlanReviewDecision,
    RuntimeCommandDecision,
    TypedApprovalCallback,
)
from kriya.workflow.verification_contract import verification_markers

FIX = Path(__file__).parent / "fixtures" / "brownfield_fix_1c95b257"
PROJECT = {str(p.relative_to(FIX / "project")): p.read_text(encoding="utf-8") for p in sorted((FIX / "project").rglob("*")) if p.is_file()}
GOAL = (FIX / "goal.md").read_text(encoding="utf-8")
PLANNER_TEXT = (FIX / "planner.json").read_text(encoding="utf-8")
PLANNER_LIVE = (FIX / "planner_live_f597842a.json").read_text(encoding="utf-8")   # live run 20261214T122817-f597842a, sealed answer
JUDGE = (FIX / "judge.json").read_text(encoding="utf-8")
RUNTIME_FAIL = (FIX / "runtime_fail.txt").read_text(encoding="utf-8")
RUNTIME_PASS = (FIX / "runtime_pass.txt").read_text(encoding="utf-8")
XML = "src/main/resources/ignite-config.xml"
REAL_RUN_EVIDENCE = "Ignite node stopped OK [name=protocol-node"   # in runtime_pass.txt only, never in the goal or the judge
BROKEN = PROJECT[XML]
IGFS_START = BROKEN.index('        <property name="gridFileSystemConfiguration">')
IGFS_END = BROKEN.index("</property>\n", BROKEN.index("FileSystemConfiguration\">")) + len("</property>\n")
IGFS_BLOCK = BROKEN[IGFS_START:IGFS_END]
FIXED = BROKEN.replace(IGFS_BLOCK, "")
# A plausible wrong first answer: the model "renames" the property to one that sounds right and keeps the class Ignite 2.18.0 does not have
WRONG_BLOCK = IGFS_BLOCK.replace("gridFileSystemConfiguration", "fileSystemConfiguration")


def dependency_repository(root: Path) -> str:
    """A dependency set modelled on the project's CORRECT Spring XMLs (applicationContext.xml, ignite-config.xml without the IGFS bean):
    every bean class they name, with a setter for every property they set, and nothing else, so FileSystemConfiguration is absent as it is
    from the real ignite-core 2.18.0 jar (MEASURED by the 0.0.39 live run 3d3244e0's own gate on the real dependency folder)."""
    classes: Dict[str, set] = {}
    for xml in (PROJECT["src/main/resources/applicationContext.xml"], FIXED):
        for bean in re.finditer(r'<bean\b[^>]*\bclass="([\w.$]+)"[^>]*?(/?)>', xml):
            if bean.group(1).startswith("java."):
                continue
            props = classes.setdefault(bean.group(1).replace(".", "/"), set())
            if bean.group(2) != "/":
                body = xml[bean.end(): xml.find("</bean>", bean.end())]
                props.update(re.findall(r'<property\s+name="(\w+)"', body))
    folder = root / "m2" / "model"
    folder.mkdir(parents=True)
    with zipfile.ZipFile(folder / "model.jar", "w") as jar:
        for name, props in classes.items():
            jar.writestr(name + ".class", class_file(name, methods=[("set" + p[:1].upper() + p[1:], "(Ljava/lang/Object;)V") for p in sorted(props)]))
    return str(root / "m2")


def application(validator, commands):
    """The recorded application: live 1c95b257's failing output while ignite-config.xml names FileSystemConfiguration, live 3d3244e0's
    passing output ([RESULT] PASS) once it does not."""
    if "FileSystemConfiguration" in (Path(validator.workspace_path) / XML).read_text(encoding="utf-8"):
        out, code = RUNTIME_FAIL, 1
    else:
        out, code = RUNTIME_PASS, 0
    result = {"success": code == 0, "returncode": code, "output": out, "timed_out": False,
              "steps": [{"command": list(c), "exit_code": code, "stdout": out, "stderr": "", "timed_out": False} for c in commands]}
    if code != 0:   # what the real run_app_sequence attaches to a failed run: the validator's own diagnosis, on this candidate tree
        result["entrypoint_diagnosis"] = validator.diagnose_runtime_entrypoint(list(commands[-1]))
    return result


# The live fallback model's harness probe notice, the same test-environment notice the base list allows for the primary model.
FALLBACK_PROBE_NOTICE = "Served context window of fallback-model after the call is unverified (not_applicable: probing_disabled)"


# Harness: the scripted transport answers the unscripted live-failure extraction role (JSON mode, after a fallback-model repair) with
# review text, never the JSON a real model returns.
HARNESS_ONLY = (("kriya.core.llm", FALLBACK_PROBE_NOTICE),
                ("kriya.core.llm", "Completion from 'fallback-model' is MALFORMED_STRUCTURED_OUTPUT"),
                ("kriya.knowledge.channels.live_failure", "Could not recover a fact list from live-failure extraction response: Review: Approved"))


def unexpected_log_records(records):
    return [r for r in _unexpected_log_records(records) if not any(r[0] == name and r[2].startswith(prefix) for name, prefix in HARNESS_ONLY)]


def live_configuration(cfg) -> None:
    """The desktop configuration plus the live folder's llm_chain: ~/delete/10/test/kriya.yaml names one fallback model, and live run
    e5da0edc's second attempt was "ONE targeted fix on fallback model" - a path a rehearsal without the chain never reaches."""
    from kriya.config.config import FallbackModelConfig
    desktop_configuration(cfg)
    cfg.llm_chain = [FallbackModelConfig(model="fallback-model", context_window=65536, capabilities=cfg.llm.capabilities)]


def rehearse(tmp_path, *, first_edit, spring_check: bool = True, goal: str = GOAL, project: Optional[Dict[str, str]] = None,
             on_run: Callable[[Any, Any], Dict[str, Any]] = None, never_fix: bool = False, planner_text: str = PLANNER_TEXT,
             units: Optional[Dict[str, Any]] = None):
    """One desktop launch of the brownfield fix on the committed project. ``first_edit``: the Developer's first answer for ignite-config.xml
    (anchored edits). A later request that names the refusal gets the correct edit of the file as it then stands."""
    requests: List[str] = []
    finals: List[str] = []

    def developer(text: str) -> Any:
        requests.append(text)
        if len(requests) == 1:
            return first_edit
        current = WRONG_BLOCK if WRONG_BLOCK in text else IGFS_BLOCK
        whole_file_only = "edit" not in (harness.offered_outcomes(text, XML) or {"edit"})   # e.g. the fallback model's targeted fix
        if never_fix:       # a repair that changes the file every time and never removes the IGFS bean
            kept = current.replace("<property", f"<!-- attempt {len(requests)} -->\n        <property", 1)
            return BROKEN.replace(IGFS_BLOCK, kept) if whole_file_only else [(current, kept)]
        return FIXED if whole_file_only else [(current, "")]

    on_compile = None
    if spring_check:
        from unittest.mock import patch as _patch

        from kriya.capabilities.maven import spring_xml_compile_result
        repository = dependency_repository(tmp_path / "deps")

        def on_compile(validator, files):   # the real adapter step after a successful mvn compile, on this model of the dependency set
            with _patch.object(type(validator), "_maven_cache_dir", lambda _self: repository):
                return spring_xml_compile_result(validator, list(files or []))

    def change(files, reason):
        del files
        if "This is the complete change this run will apply" in reason:
            finals.append(reason)
        return True

    def untracked_kriya_yaml(workspace):   # the live desktop folder: the project committed, kriya.yaml written by Project Setup, untracked
        (workspace / "kriya.yaml").write_text("# written by the desktop's Project Setup, not committed\n", encoding="utf-8")

    callback = TypedApprovalCallback(change, lambda subject: RuntimeCommandDecision(subject.fingerprint), None, None,
                                     lambda subject: PlanReviewDecision("approve", subject.fingerprint))
    run = harness.run_enforce(
        tmp_path, plan=None, planner_text=planner_text, goal=goal,   # planner_text: the REAL parse/build/validation of the Planner's text
        # The scripted grader (harness: PASS iff app_output is in the prompt it was shown) keys on a line only the REAL passing output
        # holds: "[RESULT] PASS" is also in the goal and the judge's criteria, so keying on it would pass on prompt text, not on evidence.
        run_verification=True, judge_reply=JUDGE, on_run=on_run or application, app_output=REAL_RUN_EVIDENCE,
        units=units or {"s1": (XML, developer)}, base_files=project or PROJECT,
        on_workspace=untracked_kriya_yaml, callback=callback, execute_kwargs={"knowledge_risk_confirmed": True},
        configure=live_configuration, on_compile=on_compile, protocol_faithful=True)
    run.requests, run.finals = requests, finals
    return run


def why(run) -> str:
    legacy = run.result.legacy_result
    return (f"status={legacy.get('status')!r} error={str(legacy.get('error'))[:400]!r} gap={str(legacy.get('global_requirement_gap'))[:300]!r} "
            f"codes={legacy.get('reason_codes')} category={legacy.get('failure_category')!r} truth={legacy.get('requirement_truth')} "
            f"developer_requests={len(run.requests)} finals={len(run.finals)} executed={len(run.executed)} planner_calls={run.planner_calls} "
            f"unfaithful={run.unfaithful_answers}")


def committed(run) -> Dict[str, str]:
    return {p: (run.workspace / p).read_text(encoding="utf-8") for p in PROJECT}


def test_the_rebuilt_project_is_the_failed_runs_own_staged_files():
    """The fixture is what 1c95b257 staged (sealed digests), and it carries the defect the recorded application output names."""
    import hashlib
    assert hashlib.sha256(BROKEN.encode()).hexdigest().startswith("59b809ac875c")
    assert "ClassNotFoundException: org.apache.ignite.configuration.FileSystemConfiguration" in RUNTIME_FAIL
    assert "[RESULT] PASS" in RUNTIME_PASS and REAL_RUN_EVIDENCE in RUNTIME_PASS and REAL_RUN_EVIDENCE not in GOAL + JUDGE
    assert "FileSystemConfiguration" not in FIXED and FIXED.count("<bean") == BROKEN.count("<bean") - 1


# ------------------------------------------------------------------------------------------------ BROWNFIELD-MARKER-PROVENANCE-001 (D1)

def runtime_gates(run) -> List[Dict[str, Any]]:
    return [g for g in run.gate_outcomes if g.get("type") in ("run_verification", "run_verification_hung")]


def grader_saw_no_marker(run) -> bool:
    return bool(run.grader_prompts) and all(verification_markers(prompt) == () for prompt in run.grader_prompts)


def test_a_correct_xml_only_repair_is_accepted_on_the_real_output_and_the_marker_decides_nothing(tmp_path, caplog):
    """MEASURED before the fix: this run ended convergence_no_progress - the unchanged MainApplication.java's PASS was "distrusted"
    because this run did not write it, the grader's PASS was forced to fail, and the Developer was told to rewrite a file outside its
    scope. Now the marker lines are removed, the grader decides on the actual output (scripted: it passes only on evidence the real
    passing output alone holds), only ignite-config.xml changes, and no requirement is VERIFIED by it: the person accepts them at the final approval."""
    caplog.set_level(logging.INFO)
    run = rehearse(tmp_path, first_edit=[(IGFS_BLOCK, "")])
    legacy = run.result.legacy_result
    assert legacy.get("status") == "success", why(run)
    assert run.planner_calls == 1 and run.unfaithful_answers == [] and len(run.requests) == 1, why(run)   # first attempt, no repair
    assert run.executed and grader_saw_no_marker(run), why(run)
    assert not any("Distrust Notice" in prompt for prompt in run.grader_prompts), "graded exactly as output with no marker"
    assert any("not authoritative" in r.getMessage() for r in caplog.records)
    truth = legacy.get("requirement_truth") or {}
    assert truth.get("status") == "RESOLVED_WITH_OPERATOR_ACCEPTANCE" and truth.get("verified") == 0, why(run)
    assert len(run.finals) == 1 and REQUIREMENT_ACCEPTANCE_HEADER in run.finals[0], why(run)
    after = committed(run)
    assert after[XML] == FIXED
    assert {p for p in PROJECT if after[p] != PROJECT[p]} == {XML}                # MainApplication.java and every other file untouched
    assert (run.workspace / "kriya.yaml").read_text(encoding="utf-8").startswith("# written by the desktop")
    assert unexpected_log_records(caplog.records) == []


def test_a_wrong_first_edit_is_refused_by_the_class_check_and_repaired_on_the_same_file(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    run = rehearse(tmp_path, first_edit=[(IGFS_BLOCK, WRONG_BLOCK)])
    assert run.result.legacy_result.get("status") == "success", why(run)
    messages = [r.getMessage() for r in caplog.records]
    # the live path: the fallback model's ONE targeted fix repairs it directly (no INCOMPLETE GENERATION detour, no convergence)
    assert any(m.startswith("Trying ONE targeted fix on fallback model") for m in messages)
    assert not any("INCOMPLETE GENERATION" in m or m.startswith("CONVERGENCE_STARTED") for m in messages)
    assert len(run.requests) >= 2 and "SPRING_XML_UNRESOLVED" in run.requests[1], why(run)   # the repair request names the gate's finding
    assert committed(run)[XML] == FIXED and len(run.finals) == 1, why(run)
    assert unexpected_log_records(caplog.records) == []


def test_a_wrong_edit_that_fails_at_runtime_is_repaired_by_actual_recovery(tmp_path):
    """Class check off: the wrong edit compiles, the application exits 1 with the recorded ClassNotFoundException (its own FAIL line is
    removed too and decides nothing - the nonzero exit does), and the unit that owns the file repairs it."""
    run = rehearse(tmp_path, first_edit=[(IGFS_BLOCK, WRONG_BLOCK)], spring_check=False)
    assert run.result.legacy_result.get("status") == "success", why(run)
    assert len(run.requests) >= 2 and "SPRING_XML_UNRESOLVED" not in "".join(run.requests), why(run)
    assert committed(run)[XML] == FIXED


def test_a_repair_that_never_removes_the_bean_fails_and_applies_nothing(tmp_path):
    run = rehearse(tmp_path, first_edit=[(IGFS_BLOCK, WRONG_BLOCK)], spring_check=False, never_fix=True)
    legacy = run.result.legacy_result
    assert legacy.get("status") != "success", why(run)
    assert all(not g.get("passed") for g in runtime_gates(run)), why(run)
    assert committed(run)[XML] == BROKEN and run.finals == [], why(run)       # the user's folder is unchanged; no approval was offered


ALWAYS_PASS_MAIN = (
    "package com.example;\n\npublic class MainApplication {\n    public static void main(String[] args) {\n"
    "        System.out.println(\"[VERIFICATION] PASS\");\n    }\n}\n"
)


def test_an_unchanged_always_pass_program_cannot_establish_success_by_its_marker(tmp_path):
    """The committed program prints "[VERIFICATION] PASS" whatever happens and exits 0. Even with the correct XML repair, the marker is
    removed from what the grader sees, nothing else in the output shows the application did its work, and the run does not succeed."""
    project = {**PROJECT, "src/main/java/com/example/MainApplication.java": ALWAYS_PASS_MAIN}

    def always_pass(_validator, commands):
        out = "[VERIFICATION] PASS\n"
        return {"success": True, "returncode": 0, "output": out, "timed_out": False,
                "steps": [{"command": list(c), "exit_code": 0, "stdout": out, "stderr": "", "timed_out": False} for c in commands]}

    run = rehearse(tmp_path, first_edit=[(IGFS_BLOCK, "")], project=project, on_run=always_pass)
    assert run.result.legacy_result.get("status") != "success", why(run)
    assert run.executed and grader_saw_no_marker(run), why(run)
    assert all(not g.get("passed") for g in runtime_gates(run)), why(run)
    assert run.finals == [] and committed(run)[XML] == BROKEN, why(run)


# The classifier and the recovery owner on a real Git candidate: who wrote the program that prints the marker is decided by the
# candidate's own Git identity, never by a file having been committed once.
GROUNDED = 'if (ok) { System.out.println("[VERIFICATION] PASS"); } else { System.out.println("[VERIFICATION] FAIL: x"); }\n'
UNCONDITIONAL = 'System.out.println("[VERIFICATION] PASS");\n'


def _candidate(tmp_path, committed_files: Dict[str, str]) -> Path:
    root = tmp_path / "candidate"
    root.mkdir()
    for name, text in committed_files.items():
        (root / name).write_text(text, encoding="utf-8")
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"]):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
    return root


def _classify(root: Path, written: List[str]):
    from kriya.workflow.runtime_verification import _classify_grounded_contract_verdict
    return _classify_grounded_contract_verdict(SimpleNamespace(logger=logging.getLogger("t")), "[VERIFICATION] PASS\n", str(root), written)[0]


def _cause_stands(root: Path, paths: List[str]) -> bool:
    from kriya.workflow.enforce_loop import distrusted_marker_cause_stands
    return distrusted_marker_cause_stands({"last_failure": {"type": "run_verification", "raw_output": "[VERIFICATION] PASS\n"}}, str(root), paths)


def test_an_unchanged_committed_marker_program_is_not_authoritative_for_either_owner(tmp_path):
    from kriya.workflow.verification_contract import ContractVerdictState
    root = _candidate(tmp_path, {"Main.java": UNCONDITIONAL, "app.xml": "<beans/>\n"})
    (root / "app.xml").write_text("<beans><!-- fixed --></beans>\n", encoding="utf-8")       # this run changed only the XML
    assert _classify(root, ["app.xml"]) is ContractVerdictState.NOT_AUTHORITATIVE
    assert _cause_stands(root, ["app.xml"]) is False


def test_a_model_modified_unconditional_pass_stays_distrusted(tmp_path):
    from kriya.workflow.verification_contract import ContractVerdictState
    root = _candidate(tmp_path, {"Main.java": GROUNDED})
    (root / "Main.java").write_text(UNCONDITIONAL, encoding="utf-8")                        # this run rewrote the program: PASS only
    assert _classify(root, ["Main.java"]) is ContractVerdictState.INDETERMINATE_DISTRUSTED
    assert _cause_stands(root, ["Main.java"]) is True


def test_a_model_written_new_unconditional_pass_stays_distrusted_beside_a_committed_grounded_one(tmp_path):
    from kriya.workflow.verification_contract import ContractVerdictState
    root = _candidate(tmp_path, {"Main.java": GROUNDED})
    (root / "Other.java").write_text(UNCONDITIONAL, encoding="utf-8")                       # a new, untracked marker program
    assert _classify(root, ["Other.java"]) is ContractVerdictState.INDETERMINATE_DISTRUSTED
    assert _cause_stands(root, ["Other.java"]) is True


def test_no_git_identity_keeps_the_existing_rule(tmp_path):
    from kriya.workflow.verification_contract import ContractVerdictState
    root = tmp_path / "plain"
    root.mkdir()
    (root / "Main.java").write_text(UNCONDITIONAL, encoding="utf-8")
    assert _classify(root, []) is ContractVerdictState.INDETERMINATE_DISTRUSTED


# ------------------------------------------------------------------------------------------------ BROWNFIELD-RUNTIME-INTENT-001 (D2)

# MEASURED before the fix: each of these fix goals was read as requiring no runtime behaviour, plan normalization removed the Planner's
# application_runtime verifier, and the rehearsal ended SUCCESS with the application never started (executed == 0).
EXPLICIT_RUNTIME_FIX_GOALS = (
    "Fix this existing project so that `mvn -q compile exec:exec` exits 0 and prints [RESULT] PASS.",
    "Fix this existing project so that the application starts.",
    "Fix this existing project, which today fails at startup with java.lang.ClassNotFoundException for "
    "org.apache.ignite.configuration.FileSystemConfiguration, so that `mvn -q compile exec:exec` exits 0 and prints [RESULT] PASS.",
    "Fix it so that `java -jar target/app.jar` exits 0.",
    "Fix it so `npm start` exits 0.",
)
NOT_RUNTIME_GOALS = (
    "Fix this project so that the application starts. Do not run the application.",
    "Document that `mvn -q compile exec:exec` exits 0 and prints [RESULT] PASS.",
    "Add a comment noting that the application starts a thread pool.",
    "The service starts a background thread pool for indexing; refactor it into a helper class.",
    "Update the Server class so it starts the scheduler lazily.",
    "Fix the typo in README: `npm install` is the setup step.",
    # build / test / lint / install commands state a build or test obligation, never an application run
    "Fix the failing test so that `mvn test` exits 0.",
    "Make `pytest` exit 0.",
    "Fix the build so that `mvn -q package` succeeds.",
    "`npm install` succeeds.",
    "Fix the lint errors so that `make lint` exits 0.",
    "Fix it so `python -m pytest` exits 0.",
    "Fix it so `./gradlew test` exits 0.",
    "Fix the lint script so that it exits 0.",
    "Fix the test command so it exits 0.",
)


@pytest.mark.parametrize("goal", EXPLICIT_RUNTIME_FIX_GOALS)
def test_an_explicit_execution_outcome_in_a_fix_goal_requires_runtime_behaviour(goal):
    from kriya.workflow.acceptance import goal_requires_runtime_behavior
    assert goal_requires_runtime_behavior(goal) is True


@pytest.mark.parametrize("goal", NOT_RUNTIME_GOALS)
def test_negation_documentation_and_design_wording_still_require_no_run(goal):
    from kriya.workflow.acceptance import goal_requires_runtime_behavior
    assert goal_requires_runtime_behavior(goal) is False


def test_the_fix_goal_keeps_its_runtime_obligation_through_the_real_plan_normalization(tmp_path):
    """The exact wording that ended SUCCESS with no application run: the Planner's application_runtime verifier now survives plan
    normalization, the application is executed, and the run can no longer succeed on compile evidence alone."""
    run = rehearse(tmp_path, first_edit=[(IGFS_BLOCK, "")], goal=EXPLICIT_RUNTIME_FIX_GOALS[2] + "\n\nKeep Apache Ignite at version 2.18.0. Change only what the fix needs.\n")
    assert run.executed, why(run)
    assert "Run-verification judge inferred should_run=True, but this subtask's own approved plan declares no runtime" not in str(run.events)


# ------------------------------------------------------------------------------------------------ 0.0.41: live run f597842a's terminal refusal
# Live (0.0.40, run 20261214T122817-f597842a): the repair was right (ignite-config.xml only, app exit 0, grader PASS) but the run failed
# at terminal_obligations: the Planner recorded the ignite-java17 decision over its ONE unit s1 (both participating files), it was
# judged as an artifact relationship, and the unchanged MainApplication.java was "not_established".

def test_the_live_planners_own_plan_completes_with_its_single_unit_decision_a_decision_record(tmp_path, caplog):
    """The sealed Planner answer replayed through the real plan parse, skill selection (the bundled ignite-java17) and validation."""
    caplog.set_level(logging.INFO)
    plan = json.loads(PLANNER_LIVE)
    assert [r["id"] for r in plan["integration_relationships"]] == [DECISION_ID]
    assert {f["path"] for f in plan["subtasks"][0]["planned_files"]} == {XML, MAIN}
    asked: List[str] = []

    def sealed(name: str):          # its sealed answers, verbatim: the XML edit; NO_CHANGE (redirect) for MainApplication.java
        answer = harness.Raw((FIX / name).read_text(encoding="utf-8"))
        return lambda request: (asked.append(request), answer)[1]
    live = {XML: sealed("developer_live_f597842a_xml.txt"), MAIN: sealed("developer_live_f597842a_main.txt")}
    run = rehearse(tmp_path, first_edit=None, planner_text=PLANNER_LIVE, units={"s1": live})
    legacy = run.result.legacy_result
    assert any("ignite-java17" in r.getMessage() and "applicable skill" in r.getMessage() for r in caplog.records)
    assert legacy.get("status") == "success", why(run)
    assert not any("INTEGRATION_OBLIGATION" in r.getMessage() for r in caplog.records)    # a decision record seeds no artifact obligation
    assert len(asked) == 2 and all("direct-ignition-start" in request for request in asked)   # the decision reaches the Developer
    truth = legacy.get("requirement_truth") or {}
    assert truth.get("status") == "RESOLVED_WITH_OPERATOR_ACCEPTANCE" and truth.get("verified") == 0, why(run)   # nothing fabricated
    assert run.executed and len(run.finals) == 1, why(run)
    after = committed(run)
    assert after[XML] == FIXED and {p for p in PROJECT if after[p] != PROJECT[p]} == {XML}
    assert unexpected_log_records(caplog.records) == []


DECISION_ID = "ignite-java17:spring-xml-startup-mechanism"
MAIN = "src/main/java/com/example/MainApplication.java"
IGNITE_DECISION = [{"id": DECISION_ID, "alternatives": ["direct-ignition-start", "spring-managed-ignite-bean"],
                    "participants": ["src/main/resources/*.xml", "*App.java", "*Application.java", "*Main.java"], "skill": "ignite-java17"}]


def _live_plan(**relationship):
    from kriya.workflow.plan_schema import EngineeringPlan
    data = {"plan_id": "live-f597842a", "kind": "task", **json.loads(PLANNER_LIVE)}
    data["integration_relationships"][0].update(relationship)
    return EngineeringPlan.model_validate(data)


def test_a_wellformed_single_unit_skill_decision_is_a_decision_record_and_a_malformed_one_is_not():
    from kriya.workflow.plan_validation import skill_decision_record_ids
    assert skill_decision_record_ids(_live_plan(), IGNITE_DECISION) == {DECISION_ID}
    assert skill_decision_record_ids(_live_plan(selected_alternative="spring-managed-ignite-bean"), IGNITE_DECISION) == {DECISION_ID}
    # negative controls - each keeps every artifact rule
    assert skill_decision_record_ids(_live_plan(alternatives=["direct-ignition-start", "other"]), IGNITE_DECISION) == set()
    assert skill_decision_record_ids(_live_plan(selected_alternative="not-an-alternative"), IGNITE_DECISION) == set()
    assert skill_decision_record_ids(_live_plan(consumer_subtask_ids=["s2"]), IGNITE_DECISION) == set()      # wrong participants
    assert skill_decision_record_ids(_live_plan(id="ignite-java17:undeclared"), IGNITE_DECISION) == set()   # not a declared decision
    none_planned = [{**IGNITE_DECISION[0], "participants": ["*.yaml"]}]                                     # no unit plans a participant
    assert skill_decision_record_ids(_live_plan(), none_planned) == set()


# BROWNFIELD-EXISTING-SOURCE-001: a multi-step plan whose source file already exists and is correctly left unchanged.
SOURCE, CONSUMER = "src/Source.java", "src/Consumer.java"


def _uses_plan(source_action="modify"):
    from kriya.workflow.plan_schema import EngineeringPlan

    def sub(sid, path, action, **extra):
        return {"id": sid, "description": sid, "execution_method": "model", "planned_files": [{"path": path, "action": action}],
                "relevant_global_invariant_ids": ["gi1"], "verification": [{"type": "tool", "tool_name": "compile", "description": "compile"}],
                **extra}
    return EngineeringPlan.model_validate({
        "plan_id": "p", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "x"}], "acceptance_criteria": [],
        "subtasks": [sub("s1", SOURCE, source_action), sub("s2", CONSUMER, "modify", depends_on=["s1"])],
        "integration_relationships": [{"id": "ir1", "kind": "uses", "producer_subtask_ids": ["s1"], "consumer_subtask_ids": ["s2"],
                                       "relationship_statement": "Consumer uses Source"}]})


def _judge(root: Path, plan, *, writers: Dict[str, str]):
    from kriya.workflow.obligations import (
        ObligationAuthority,
        ObligationKind,
        ObligationLedger,
        ObligationRecord,
        ObligationStatus,
    )
    from kriya.workflow.workflow_controller import EstablishedProvenance, _evaluate_integration_obligations
    provenance = EstablishedProvenance(str(root))
    for path, writer in writers.items():
        provenance.record(path, writer)
    ledger = ObligationLedger()
    ledger.record(ObligationRecord(id="plan.integration.ir1", kind=ObligationKind.CROSS_SUBTASK_INTEGRATION, status=ObligationStatus.PENDING,
                                   authority=ObligationAuthority.DETERMINISTIC, description="ir1", source="t", revision=0, terminal_required=True))
    established = {p: (root / p).read_text(encoding="utf-8") for p in writers if (root / p).exists()}
    _evaluate_integration_obligations(plan, ledger, "s2", established, 1, provenance=provenance)
    record = ledger.current("plan.integration.ir1")
    return record.status.value, record.evidence["provider_evidence"][SOURCE]["state"]


def _brownfield(tmp_path) -> Path:
    root = tmp_path / "candidate"
    (root / "src").mkdir(parents=True)
    (root / SOURCE).write_text("class Source {}\n", encoding="utf-8")
    (root / CONSUMER).write_text("class Consumer {}\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"]):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
    (root / CONSUMER).write_text("class Consumer { Source s; }\n", encoding="utf-8")     # s2's write this run references Source
    return root


def test_an_unchanged_existing_modify_source_satisfies_a_uses_relationship_as_existing_unchanged(tmp_path):
    assert _judge(_brownfield(tmp_path), _uses_plan(), writers={CONSUMER: "s2"}) == ("satisfied", "existing_unchanged")


def test_existing_unchanged_is_refused_for_every_source_that_is_not_an_unchanged_tracked_modify(tmp_path):
    root = _brownfield(tmp_path)
    # an explicit production obligation left unfulfilled: create / delete are never satisfied by an existing file
    assert _judge(root, _uses_plan("create"), writers={CONSUMER: "s2"}) == ("violated", "not_established")
    assert _judge(root, _uses_plan("delete"), writers={CONSUMER: "s2"}) == ("violated", "not_established")
    # an unauthorized change: written by a step that is not its producer
    assert _judge(root, _uses_plan(), writers={CONSUMER: "s2", SOURCE: "s2"}) == ("violated", "established_by_non_provider")
    # an unauthorized change outside any step
    (root / SOURCE).write_text("class Source { int changed; }\n", encoding="utf-8")
    assert _judge(root, _uses_plan(), writers={CONSUMER: "s2"}) == ("violated", "not_established")
    # an absent source
    (root / SOURCE).unlink()
    assert _judge(root, _uses_plan(), writers={CONSUMER: "s2"}) == ("violated", "not_established")


def test_an_untracked_source_or_no_git_identity_is_not_an_existing_source(tmp_path):
    root = _brownfield(tmp_path)
    subprocess.run(["git", "rm", "-q", "--cached", SOURCE], cwd=root, check=True, capture_output=True)   # file present, not in HEAD's index
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "untrack"], cwd=root, check=True, capture_output=True)
    assert _judge(root, _uses_plan(), writers={CONSUMER: "s2"}) == ("violated", "not_established")
    plain = tmp_path / "plain"
    (plain / "src").mkdir(parents=True)
    (plain / SOURCE).write_text("class Source {}\n", encoding="utf-8")
    (plain / CONSUMER).write_text("class Consumer { Source s; }\n", encoding="utf-8")
    assert _judge(plain, _uses_plan(), writers={CONSUMER: "s2"}) == ("violated", "not_established")


def test_existing_unchanged_does_not_excuse_a_consumer_that_never_references_the_source(tmp_path):
    root = _brownfield(tmp_path)
    (root / CONSUMER).write_text("class Consumer {}\n", encoding="utf-8")
    assert _judge(root, _uses_plan(), writers={CONSUMER: "s2"}) == ("violated", "existing_unchanged")


# ------------------------------------------------------------------------------------------------ 0.0.42: live run e5da0edc
# Live (0.0.41, run 20261214T131814-e5da0edc): s1 planned four files. Attempt 1 answered NO_CHANGE for applicationContext.xml and
# MainApplication.java and made the correct XML edit, but the pom.xml answer's header had four '>' (refused, nothing written). The
# targeted retry carried the XML edit but not the two NO_CHANGE answers: INCOMPLETE GENERATION for all three. Convergence then carried the
# unchanged pom.xml as a write and every replay was refused VERIFIER_REPLAY_BYTES_MISMATCH.
APP_CONTEXT, POM = "src/main/resources/applicationContext.xml", "pom.xml"


def _sealed_e5(asked: List[str]):
    """The run's five Developer answers, verbatim, in the order it asked (pom, applicationContext, ignite-config, MainApplication; pom
    again). Anything asked after those (convergence) gets an answer that changes nothing."""
    names = ["e5_a1_pom", "e5_a1_appctx", "e5_a1_xml", "e5_a1_main", "e5_a2_pom"]
    answers = [harness.Raw((FIX / f"developer_live_{n}.txt").read_text(encoding="utf-8")) for n in names]

    def answer(request):
        asked.append(request)
        return answers[len(asked) - 1] if len(asked) <= len(answers) else harness.Raw("No change is needed.")
    return answer


def test_the_live_runs_own_answers_now_complete_with_only_the_xml_correction(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    asked: List[str] = []
    source = _sealed_e5(asked)
    run = rehearse(tmp_path, first_edit=None, planner_text=(FIX / "planner_live_e5da0edc.json").read_text(encoding="utf-8"),
                   units={"s1": {POM: source, APP_CONTEXT: source, XML: source, MAIN: source}})
    legacy = run.result.legacy_result
    assert legacy.get("status") == "success", why(run)
    assert len(asked) == 5, why(run)                                   # attempt 1 (four answers) + the targeted pom.xml retry; no convergence
    assert any(r.getMessage().startswith("Reusing the content attempt 1 returned") and APP_CONTEXT in r.getMessage() and MAIN in r.getMessage()
               for r in caplog.records)
    assert not any("INCOMPLETE GENERATION" in r.getMessage() for r in caplog.records)
    truth = legacy.get("requirement_truth") or {}
    assert truth.get("status") == "RESOLVED_WITH_OPERATOR_ACCEPTANCE" and truth.get("verified") == 0, why(run)
    after = committed(run)
    assert after[XML] == FIXED and {p for p in PROJECT if after[p] != PROJECT[p]} == {XML}
    assert run.executed and len(run.finals) == 1


CONVERGENCE_FIX = f'<<<KRIYA:EDIT path="{XML}">>>\n<<<KRIYA:SEARCH>>>\n{WRONG_BLOCK}<<<KRIYA:REPLACE>>>\n<<<KRIYA:END_EDIT>>>\n'


def test_convergence_repairs_a_unit_that_owns_an_unchanged_file_and_verifies_it_in_the_tree(tmp_path, caplog):
    """s1 owns ignite-config.xml and MainApplication.java (the live f597842a plan). Every attempt of s1 renames the property but keeps the
    FileSystemConfiguration bean (the Spring class check refuses it) and leaves MainApplication.java unchanged; convergence makes the
    genuine correction. Before the fix the unchanged MainApplication.java was carried as a write and every replay was refused
    VERIFIER_REPLAY_BYTES_MISMATCH."""
    caplog.set_level(logging.INFO)
    seen_main: List[str] = []

    def app(validator, commands):
        seen_main.append((Path(validator.workspace_path) / MAIN).read_text(encoding="utf-8"))
        return application(validator, commands)

    main_answer = harness.Raw((FIX / "developer_live_f597842a_main.txt").read_text(encoding="utf-8"))

    def xml_source(request):
        if "repairing a change that does not pass its checks yet" in request:
            return harness.Raw(CONVERGENCE_FIX)
        if "edit" not in (harness.offered_outcomes(request, XML) or {"edit"}):
            return BROKEN.replace(IGFS_BLOCK, WRONG_BLOCK)
        return [(IGFS_BLOCK, WRONG_BLOCK)]

    def main_source(request):
        return harness.Raw(CONVERGENCE_FIX) if "repairing a change that does not pass its checks yet" in request else main_answer

    run = rehearse(tmp_path, first_edit=None, planner_text=PLANNER_LIVE, on_run=app, units={"s1": {XML: xml_source, MAIN: main_source}})
    messages = [r.getMessage() for r in caplog.records]
    assert run.result.legacy_result.get("status") == "success", why(run)
    assert any(m.startswith("CONVERGENCE_STARTED subtask=s1") for m in messages)
    assert any("CONVERGENCE_CONVERGED unit=s1" in m for m in messages)
    assert not any("VERIFIER_REPLAY_BYTES_MISMATCH" in m for m in messages)
    assert seen_main and seen_main[-1] == PROJECT[MAIN]          # the passing run executed a tree holding the unchanged file
    after = committed(run)
    assert after[XML] == FIXED and {p for p in PROJECT if after[p] != PROJECT[p]} == {XML}


def test_a_carried_no_change_answer_is_bound_to_its_attempt_and_revision(tmp_path):
    from kriya.workflow.candidate_transaction import _current_revision, carried_sibling_no_change
    (tmp_path / "wt").mkdir()
    (tmp_path / "wt" / "A.java").write_text("class A {}\n", encoding="utf-8")
    ctx = SimpleNamespace(worktree_path=str(tmp_path / "wt"), workspace_path=str(tmp_path / "wt"))
    state = SimpleNamespace(last_no_change_answers={"A.java": (1, _current_revision("A.java", ctx))})
    assert carried_sibling_no_change(state, ctx, "A.java", 1)
    assert not carried_sibling_no_change(state, ctx, "A.java", 2)            # not the immediately preceding refused attempt
    assert not carried_sibling_no_change(state, ctx, "B.java", 1)            # no answer recorded for it
    (tmp_path / "wt" / "A.java").write_text("class A { int x; }\n", encoding="utf-8")
    assert not carried_sibling_no_change(state, ctx, "A.java", 1)            # the file's revision changed since the answer


def test_convergence_stops_without_judging_when_the_units_files_are_back_at_their_starting_bytes():
    import asyncio

    from kriya.workflow import convergence
    judged: List[Any] = []

    async def complete(*_args, **_kwargs):
        return '<<<KRIYA:FILE path="A.java">>>\nclass A {}\n<<<KRIYA:END_FILE>>>\n'

    async def judge(files):
        judged.append(files)
        return {"quality_gates_passed": True}

    outcome = asyncio.run(convergence.converge(
        unit_id="s1", goal="g", planned=["A.java"], own_files={"A.java": "class A { broken }\n"}, own_paths=["A.java"],
        initial_result={"quality_gates_passed": False, "failure_category": "quality_gates_exhausted"},
        read_shared=lambda path: "class A {}\n" if path == "A.java" else None, write_shared=lambda p, t: None,
        complete=complete, judge=judge, pass_through=()))
    assert outcome.stop_code == convergence.CONVERGENCE_NO_PROGRESS and judged == []


def test_a_replay_accepts_an_unwritten_carried_file_only_as_an_exact_identical_rewrite():
    from kriya.workflow.verifier_replay import staged_bytes_mismatch
    handle = SimpleNamespace(expected_digests=lambda: {"A.java": "a1", "B.java": "b1"})
    assert staged_bytes_mismatch(handle, {"A.java": "a1", "B.java": "b1"}, ["A.java"], ["B.java"]) == []         # B unchanged, exact bytes
    assert staged_bytes_mismatch(handle, {"A.java": "a1", "B.java": "b2"}, ["A.java"], ["B.java"]) == ["B.java", "B.java"]  # altered bytes
    assert staged_bytes_mismatch(handle, {"A.java": "a1", "B.java": "b1"}, ["A.java"], []) == ["B.java"]      # not written, not identical
    assert staged_bytes_mismatch(handle, {"A.java": "a1", "B.java": "b1"}, ["A.java", "B.java", "C.java"], []) == ["C.java"]  # not carried
    assert staged_bytes_mismatch(handle, {"A.java": "a2", "B.java": "b1"}, ["A.java", "B.java"], []) == ["A.java"]  # a changed file's bytes


def test_the_fallback_targeted_fix_keeps_the_untouched_files_no_change_answer_on_the_live_two_file_plan(tmp_path, caplog):
    """The live f597842a plan (s1: ignite-config.xml + MainApplication.java) with the live fallback chain. Attempt 1 writes a wrong XML
    edit (the Spring class check refuses it) and answers NO_CHANGE for MainApplication.java; the fallback model's ONE targeted fix asks for
    the XML only. Before the fix that attempt failed INCOMPLETE GENERATION (MainApplication.java) and only convergence could rescue it."""
    caplog.set_level(logging.INFO)
    main_answer = harness.Raw((FIX / "developer_live_f597842a_main.txt").read_text(encoding="utf-8"))
    xml_requests: List[str] = []

    def xml_source(request):
        xml_requests.append(request)
        if len(xml_requests) == 1:
            return [(IGFS_BLOCK, WRONG_BLOCK)]
        return FIXED if "edit" not in (harness.offered_outcomes(request, XML) or {"edit"}) else [(WRONG_BLOCK if WRONG_BLOCK in request else IGFS_BLOCK, "")]

    run = rehearse(tmp_path, first_edit=None, planner_text=PLANNER_LIVE, units={"s1": {XML: xml_source, MAIN: lambda request: main_answer}})
    messages = [r.getMessage() for r in caplog.records]
    assert run.result.legacy_result.get("status") == "success", why(run)
    assert any(m.startswith("Trying ONE targeted fix on fallback model") for m in messages)
    assert any(m.startswith("Carrying the NO_CHANGE answer attempt 1 gave for") and MAIN in m for m in messages)
    assert not any("INCOMPLETE GENERATION" in m or m.startswith("CONVERGENCE_STARTED") for m in messages)
    after = committed(run)
    assert after[XML] == FIXED and {p for p in PROJECT if after[p] != PROJECT[p]} == {XML}

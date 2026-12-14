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
from test_terminal_requirement_acceptance_001 import desktop_configuration, unexpected_log_records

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


def rehearse(tmp_path, *, first_edit, spring_check: bool = True, goal: str = GOAL, project: Optional[Dict[str, str]] = None,
             on_run: Callable[[Any, Any], Dict[str, Any]] = None, never_fix: bool = False):
    """One desktop launch of the brownfield fix on the committed project. ``first_edit``: the Developer's first answer for ignite-config.xml
    (anchored edits). A later request that names the refusal gets the correct edit of the file as it then stands."""
    requests: List[str] = []
    finals: List[str] = []

    def developer(text: str) -> Any:
        requests.append(text)
        if len(requests) == 1:
            return first_edit
        current = WRONG_BLOCK if WRONG_BLOCK in text else IGFS_BLOCK
        if never_fix:       # a repair that changes the file every time and never removes the IGFS bean
            return [(current, current.replace("<property", f"<!-- attempt {len(requests)} -->\n        <property", 1))]
        return [(current, "")]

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
        tmp_path, plan=None, planner_text=PLANNER_TEXT, goal=goal,   # planner_text: the REAL parse/build/validation of the Planner's text
        # The scripted grader (harness: PASS iff app_output is in the prompt it was shown) keys on a line only the REAL passing output
        # holds: "[RESULT] PASS" is also in the goal and the judge's criteria, so keying on it would pass on prompt text, not on evidence.
        run_verification=True, judge_reply=JUDGE, on_run=on_run or application, app_output=REAL_RUN_EVIDENCE,
        units={"s1": (XML, developer)}, base_files=project or PROJECT,
        on_workspace=untracked_kriya_yaml, callback=callback, execute_kwargs={"knowledge_risk_confirmed": True},
        configure=desktop_configuration, on_compile=on_compile, protocol_faithful=True)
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

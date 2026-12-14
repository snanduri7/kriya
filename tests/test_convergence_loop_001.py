"""CONVERGENCE-LOOP-001 (owner GO 2026-12-12): a unit that does not pass is repaired by ONE convergence loop, never by owner recovery.

MEASURED, live run 20261212T200002-16eb026d (backend 13a2589): s9 (verification-only) failed at runtime on FileSystemConfiguration, correctly
grounded to src/main/resources/ignite-config.xml (owner s6). The owner recovery grouped [s5, s6, s8] as MAY_CHANGE owners, reopened s5 first;
the model answered NO CHANGE (correct) and was refused 8 times; s6 - the file's owner - was never reached and the run stopped.

The contract now (autonomy.repair_mode: convergence): the failure goes, verbatim, to one repair request that may change any file of the units
that already passed or of the failed unit itself; earlier units' files are written to the plan worktree through AuthorizedFileWriter (sensitive
and protected paths still refused); the judge is the failed unit's OWN gates, replayed with no Developer call. Through the REAL controller and
workflow (tests/_enforce_unit_harness.py: only the model transport, the toolchain gates and the application executor are scripted). The
recorded 0.0.35 artifacts (tests/fixtures/static_rule_comment_20261212) and the recorded runtime failure are replayed byte for byte; the repair
answers are SCRIPTED (no live model has answered the new repair request yet).
"""
import asyncio
import logging
import re
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import _enforce_unit_harness as harness
import pytest
from _enforce_unit_harness import Raw

from kriya.core.llm import InferenceDeadlineError
from kriya.core.token_budget import ContextBudgetUnsatisfiableError, plan_dispatch
from kriya.policy.filesystem import AuthorizedFileWriter
from kriya.repository.commit import read_file_revision
from kriya.workflow import convergence
from kriya.workflow.plan_schema import EngineeringPlan

pytestmark = pytest.mark.usefixtures("requirements_closed", "complete_change_approved")

LIVE5 = Path(__file__).parent / "fixtures" / "static_rule_comment_20261212"
POM, XML, MAIN = "pom.xml", "src/main/resources/ignite-config.xml", "src/main/java/com/example/MainApplication.java"
SERVICE = "src/main/java/com/example/CacheService.java"
RECORDED_XML = (LIVE5 / "ignite-config.xml").read_text(encoding="utf-8")
RECORDED_MAIN = (LIVE5 / "MainApplication.java").read_text(encoding="utf-8")
RECORDED_POM = (LIVE5 / "pom.xml").read_text(encoding="utf-8")
RUNTIME = (Path(__file__).parent / "fixtures" / "d5_runtime_resource" / "live_20261212_s8_ignite_url.txt").read_text(encoding="utf-8")
FIXED_XML = re.sub(r'\s*<property name="gridFileSystemConfiguration">.*?</property>', "", RECORDED_XML, flags=re.S)
SERVICE_SRC = "package com.example;\n\npublic final class CacheService {\n    public static final String CACHE = \"demo\";\n}\n"
GOAL = ("Create a Java 17 Maven application that uses Spring XML configuration to start an embedded Apache Ignite node. Run the application "
        "and confirm it prints [RESULT] PASS.")
APP_OK = "[RESULT] PASS\n"
JUDGE = {"should_run": True, "execution_mode": "finite_command", "run_commands": [["mvn", "-q", "compile", "exec:exec"]],
         "managed_service": None, "command_source": "goal_explicit", "input_channel": "none",
         "success_criteria": "The output contains [RESULT] PASS", "reasoning": "the goal asks to run it"}
REPAIR_MARKER = "does not pass its checks yet"

PASS_THROUGH = (InferenceDeadlineError, ContextBudgetUnsatisfiableError)   # what the controller hands the loop (EnforceDeps)


def file_block(path: str, text: str) -> str:
    return f'<<<KRIYA:FILE path="{path}">>>\n{text}<<<KRIYA:END_FILE>>>\n'


def plan_16eb026d() -> EngineeringPlan:
    """The live approved plan's shape on this path: s6 produces ignite-config.xml, s5 and s8 consume it (the relationship that made the
    owner recovery reopen s5 first), s9 is the verification-only runtime unit."""
    compile_ = {"type": "tool", "tool_name": "compile", "verifier_kind": "compile", "description": "compile"}

    def unit(uid, desc, files, deps, requires=(), provides=()):
        return {"id": uid, "description": desc, "execution_method": "model", "planned_files": [{"path": p, "action": "create"} for p in files],
                "depends_on": list(deps), "requires": list(requires), "provides": list(provides), "acceptance_criteria_ids": ["ac1"],
                "relevant_global_invariant_ids": ["gi1"], "verification": [compile_]}

    return EngineeringPlan.model_validate({
        "plan_id": "conv16eb", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "Java 17"}],
        "integration_relationships": [{
            "id": "ignite-java17:spring-xml-startup-mechanism", "kind": "implements", "producer_subtask_ids": ["s6"], "consumer_subtask_ids": ["s8", "s5"],
            "relationship_statement": "Selected direct-ignition-start: ignite-config.xml (s6) defines a plain IgniteConfiguration; CacheService (s5) "
                                      "and MainApplication (s8) use the node started once with Ignition.start(ignite-config.xml)",
            "alternatives": ["direct-ignition-start", "spring-managed-ignite-bean"], "selected_alternative": "direct-ignition-start"}],
        "acceptance_criteria": [{"id": "ac1", "description": "The application prints [RESULT] PASS when run.", "method": "judgment"}],
        "subtasks": [
            unit("s1", "Create the Maven project", [POM], [], provides=["maven-project-setup"]),
            unit("s6", "Create the Ignite Spring XML configuration", [XML], ["s1"], ["maven-project-setup"], ["ignite-config"]),
            unit("s5", "Create the cache service", [SERVICE], ["s6"], ["ignite-config"], ["cache-service"]),
            unit("s8", "Implement the main application", [MAIN], ["s5", "s6"], ["ignite-config", "cache-service"], ["main-application"]),
            {"id": "s9", "description": "Run the main application", "execution_method": "model", "execution_role": "verification",
             "planned_files": [], "depends_on": ["s8"], "requires": ["main-application"], "acceptance_criteria_ids": ["ac1"],
             "relevant_global_invariant_ids": ["gi1"],
             "verification": [{"type": "judgment", "description": "Application runs and prints [RESULT] PASS",
                               "verifier_kind": "application_runtime", "requires_runtime_execution": True}]},
        ]})


def maven_application(fails_while):
    """Only Maven is simulated: `mvn compile` leaves target/classes; the REAL entrypoint diagnosis reads the POM and that tree, exactly as
    PolymorphicValidator.run_app_sequence attaches it to a failed run. The application fails with the recorded output while ``fails_while(root)``."""
    def application(validator, commands):
        root = Path(validator.workspace_path)
        classes = root / "target" / "classes"
        (classes / "com" / "example").mkdir(parents=True, exist_ok=True)
        (classes / "com" / "example" / "MainApplication.class").write_bytes(b"\xca\xfe\xba\xbe")
        if (root / XML).exists():
            (classes / "ignite-config.xml").write_text((root / XML).read_text(encoding="utf-8"), encoding="utf-8")
        if not fails_while(root):
            return None
        return {"success": False, "returncode": 1, "output": RUNTIME, "timed_out": False,
                "entrypoint_diagnosis": validator.diagnose_runtime_entrypoint(list(commands[-1])),
                "steps": [{"command": list(c), "exit_code": 1, "stdout": RUNTIME, "stderr": "", "timed_out": False} for c in commands]}
    return application


def xml_is_broken(root: Path) -> bool:
    return "FileSystemConfiguration" in (root / XML).read_text(encoding="utf-8")


def run_16eb(tmp_path, repair_answers: List[str], *, mode: str = "convergence", planned=None):
    repairs: List[str] = []
    planned_answers = {"s1": RECORDED_POM, "s6": RECORDED_XML, "s5": SERVICE_SRC, "s8": RECORDED_MAIN, **(planned or {})}
    paths = {"s1": POM, "s6": XML, "s5": SERVICE, "s8": MAIN, "s9": XML}

    def source(uid):
        def answer(text: str) -> Any:
            if REPAIR_MARKER in text:
                repairs.append(text)
                assert repair_answers, "an unexpected extra repair request"
                answer_ = repair_answers.pop(0)
                if isinstance(answer_, BaseException):
                    raise answer_                    # the repair request itself fails (a provider/budget error)
                return Raw(answer_)
            return planned_answers.get(uid, "")
        return answer

    def configure(cfg):
        cfg.llm.context_window = 65536
        cfg.autonomy.repair_mode = mode

    with patch("kriya.tools.lsp.find_jdtls", return_value=None):
        run = harness.run_enforce(
            tmp_path, plan=plan_16eb026d(), goal=GOAL, run_verification=True, judge_reply=JUDGE, app_output=APP_OK,
            on_run=maven_application(xml_is_broken), units={uid: (paths[uid], source(uid)) for uid in paths},
            base_files={".gitignore": "target/\n"}, execute_kwargs={"knowledge_risk_confirmed": True}, configure=configure)
    run.repairs = repairs
    return run


def why(run) -> str:
    legacy = run.result.legacy_result
    return (f"status={legacy.get('status')!r} error={str(legacy.get('error'))[:600]!r} codes={legacy.get('reason_codes')} "
            f"executed={len(run.executed)} dev={run.developer_calls} repairs={len(run.repairs)} "
            f"last_unit={ {k: str(v)[:300] for k, v in (legacy.get('subtask_results') or [{}])[-1].items() if v} }")


# ------------------------------------------------------------------------------------------------ the live 16eb026d path, end to end

def test_16eb026d_the_runtime_failure_is_repaired_in_the_producers_file_and_the_run_completes_with_no_owner_reopen(tmp_path):
    authorized: List[str] = []
    real_commit_file = AuthorizedFileWriter.commit_file

    def spy(self, full_path, *args, **kwargs):
        authorized.append(full_path)
        return real_commit_file(self, full_path, *args, **kwargs)

    with patch.object(AuthorizedFileWriter, "commit_file", new=spy):
        run = run_16eb(tmp_path, [file_block(XML, FIXED_XML)])
    legacy = run.result.legacy_result
    # the repair of an earlier unit's file was written through the ONE authorized writer (sensitive + protected paths enforced there)
    assert [p for p in authorized if p.endswith(XML)], why(run)
    assert legacy["status"] == "success", why(run)
    assert len(run.repairs) == 1, why(run)
    first = run.repairs[0]
    assert "FileSystemConfiguration" in first and "ClassNotFoundException" in first, why(run)   # the raw failure reaches the model
    assert f"=== FILE {XML} ===" in first and f"- {SERVICE}" in first, why(run)                  # every earlier unit's file is editable
    # no owner recovery: every planned unit was asked exactly once (s5 is never reopened, s6 never re-generated)
    assert [u for u in run.developer_calls if u in ("s5", "s6", "s8")] == ["s6", "s5", "s8"], why(run)
    assert len(run.executed) == 2, why(run)                                                       # failed once, judged once after the repair
    assert run.executed[0] == run.executed[1], why(run)                                           # the same runtime command judged both trees
    assert run.judge_calls.count("s9") == 1, (run.judge_calls, why(run))                                             # the run command is decided once, never re-asked
    assert (Path(run.workspace) / XML).read_text(encoding="utf-8") == FIXED_XML, why(run)
    assert (Path(run.workspace) / MAIN).read_text(encoding="utf-8") == RECORDED_MAIN, why(run)


def test_16eb026d_negative_control_recovery_mode_still_takes_the_owner_recovery_path(tmp_path):
    """The same run in the default mode never sends a convergence repair request (the mode is the switch, nothing else)."""
    run = run_16eb(tmp_path, [], mode="recovery")
    assert run.repairs == [], why(run)


def test_a_repair_that_returns_the_tree_to_a_state_already_judged_stops_as_no_progress(tmp_path):
    other = FIXED_XML.replace("<beans", "<beans data-x=\"1\"", 1).replace("</beans>", "<!-- FileSystemConfiguration -->\n</beans>")
    third = other.replace("data-x=\"1\"", "data-x=\"2\"")
    # A -> B -> A: the third tree was already judged (a cycle, not a consecutive repeat)
    run = run_16eb(tmp_path, [file_block(XML, other), file_block(XML, third), file_block(XML, other)])
    legacy = run.result.legacy_result
    assert legacy["status"] != "success", why(run)
    assert len(run.repairs) == 3, why(run)
    assert len(run.executed) == 3, why(run)            # the planned run + two judged repairs; the repeated tree is never judged
    last = legacy["subtask_results"][-1]
    assert last["subtask_id"] == "s9" and "(convergence_no_progress)" in str(last.get("error")), why(run)   # typed, never generic
    assert legacy["terminal_cause"]["failure_category"] == "convergence_no_progress", why(run)              # what the desktop reads


def test_a_block_for_a_file_outside_the_plan_is_refused_and_changes_nothing(tmp_path):
    run = run_16eb(tmp_path, [file_block("src/main/resources/application.properties", "x=1\n")] * 2)
    assert run.result.legacy_result["status"] != "success", why(run)
    assert len(run.repairs) == 2, why(run)                                                       # said back once, then stopped
    assert "not a file of the approved plan" in run.repairs[1], why(run)
    assert not (Path(run.workspace) / "src/main/resources/application.properties").exists()
    assert len(run.executed) == 1, why(run)                                                      # nothing changed, nothing judged


# ------------------------------------------------------------------------------------------------ the loop itself (the writer, the stops)

def _converge(tmp_path, answers, *, planned, judge_passes=lambda files: False, own=None, protected=()):
    shared = tmp_path / "plan"
    shared.mkdir(exist_ok=True)
    writer = AuthorizedFileWriter(str(shared), protected_relpaths=protected)
    judged: List[Dict[str, str]] = []

    def read(path):
        full = shared / path
        return full.read_text(encoding="utf-8") if full.is_file() else None

    def write(path, text):
        full = str(shared / path)
        writer.commit_file(full, text, read_file_revision(full))

    async def complete(_system, _user, **_kwargs):
        return answers.pop(0)

    async def judge(files):
        judged.append(dict(files))
        tree = {**{p: read(p) for p in planned}, **files}
        return {"quality_gates_passed": judge_passes(tree), "failure_category": "quality_gates_exhausted",
                "last_failure": {"type": "run_verification", "message": "still failing", "raw_output": f"run {len(judged)}"}}

    initial = {"quality_gates_passed": False, "failure_category": "quality_gates_exhausted",
               "last_failure": {"type": "run_verification", "message": "boom", "raw_output": "Exception in thread main"}}
    outcome = asyncio.run(convergence.converge(
        unit_id="s9", goal="g", planned=planned, own_files=own or {}, own_paths=list(own or {}), initial_result=initial,
        read_shared=read, write_shared=write, complete=complete, judge=judge, pass_through=PASS_THROUGH))
    return outcome, judged, shared


def test_a_sensitive_path_is_refused_at_the_writer_even_when_the_plan_lists_it(tmp_path):
    (tmp_path / "plan").mkdir()
    (tmp_path / "plan" / ".env").write_text("SECRET=1\n")
    outcome, judged, shared = _converge(tmp_path, [file_block(".env", "SECRET=2\n")] * 5, planned=[".env", XML])
    assert (shared / ".env").read_text() == "SECRET=1\n"
    assert judged == []
    assert outcome.stop_code == convergence.CONVERGENCE_NO_PROGRESS
    assert any("write was refused" in r for h in outcome.history for r in h["refusals"])


def test_a_protected_path_is_refused_at_the_writer(tmp_path):
    (tmp_path / "plan").mkdir()
    (tmp_path / "plan" / "src").mkdir()
    (tmp_path / "plan" / "src" / "ExistingTest.java").write_text("class ExistingTest {}\n")
    outcome, judged, shared = _converge(tmp_path, [file_block("src/ExistingTest.java", "class ExistingTest { }\n")] * 5,
                                        planned=["src/ExistingTest.java"], protected=("src/ExistingTest.java",))
    assert (shared / "src" / "ExistingTest.java").read_text() == "class ExistingTest {}\n"
    assert judged == [] and outcome.stop_code == convergence.CONVERGENCE_NO_PROGRESS


def test_the_own_files_are_carried_to_the_judge_and_never_written_to_the_plan_worktree(tmp_path):
    outcome, judged, shared = _converge(
        tmp_path, [file_block(MAIN, "class Main { /* fixed */ }\n")], planned=[MAIN], own={MAIN: "class Main {}\n"},
        judge_passes=lambda tree: "fixed" in (tree.get(MAIN) or ""))
    assert outcome.converged and outcome.stop_code == convergence.CONVERGED
    assert judged == [{MAIN: "class Main { /* fixed */ }\n"}]
    assert not (shared / MAIN).exists()


def test_iterations_are_bounded(tmp_path):
    (tmp_path / "plan" / "src" / "main" / "resources").mkdir(parents=True)
    (tmp_path / "plan" / XML).write_text("<beans/>\n")
    answers = [file_block(XML, f"<beans id=\"{i}\"/>\n") for i in range(10)]
    outcome, judged, _ = _converge(tmp_path, answers, planned=[XML])
    assert outcome.stop_code == convergence.CONVERGENCE_EXHAUSTED
    assert len(judged) == convergence.CONVERGENCE_MAX_ITERATIONS


def test_only_candidate_failures_are_convergible():
    assert convergence.convergible({"quality_gates_passed": False, "failure_category": "plan_scope_revision_required"})
    assert convergence.convergible({"quality_gates_passed": False, "failure_category": "unauthorized_generation_target"})
    for category in ("environment_failure", "containment_setup_failed", "work_ceiling_exhausted", "generation_budget_exhausted",
                     "provider_contract_violation", "verification_tree_mutated", "final_review_refused", None):
        assert not convergence.convergible({"quality_gates_passed": False, "failure_category": category}), category
    assert not convergence.convergible({"quality_gates_passed": True, "failure_category": "quality_gates_exhausted"})


# ------------------------------------------------------------------------------------------------ a second app shape: Spring XML + JDBC

JDBC_XML = "src/main/resources/applicationContext.xml"
DAO = "src/main/java/com/example/PersonDao.java"
APP = "src/main/java/com/example/App.java"
JDBC_POM = RECORDED_POM.replace("MainApplication", "App")
JDBC_CTX = ('<?xml version="1.0" encoding="UTF-8"?>\n<beans xmlns="http://www.springframework.org/schema/beans">\n'
            '  <bean id="dataSource" class="org.h2.jdbcx.JdbcDataSource"><property name="URL" value="jdbc:h2:mem:demo"/></bean>\n'
            '  <bean id="personDao" class="com.example.PersonDao"><constructor-arg ref="dataSource"/></bean>\n</beans>\n')
DAO_BROKEN = ("package com.example;\n\npublic class PersonDao {\n    static final String COUNT = \"SELECT COUNT(*) FROM persons\";\n}\n")
DAO_FIXED = DAO_BROKEN.replace("FROM persons", "FROM person")
APP_BROKEN = ("package com.example;\n\npublic class App {\n    static final String DDL = \"CREATE TABLE person(id INT)\";\n"
              "    public static void main(String[] a) { System.out.println(\"[RESULT] PASS\"); }\n}\n")
APP_FIXED = APP_BROKEN.replace("CREATE TABLE person(id INT)", "CREATE TABLE person(id INT PRIMARY KEY)")
JDBC_ERROR = ('Exception in thread "main" org.springframework.jdbc.BadSqlGrammarException: StatementCallback; bad SQL grammar '
              '[SELECT COUNT(*) FROM persons]; nested exception is org.h2.jdbc.JdbcSQLSyntaxErrorException: Table "PERSONS" not found\n'
              "\tat com.example.PersonDao.count(PersonDao.java:4)\n\tat com.example.App.main(App.java:5)\n")


def jdbc_plan() -> EngineeringPlan:
    compile_ = {"type": "tool", "tool_name": "compile", "verifier_kind": "compile", "description": "compile"}
    return EngineeringPlan.model_validate({
        "plan_id": "convjdbc", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "Java 17"}],
        "acceptance_criteria": [{"id": "ac1", "description": "The application prints [RESULT] PASS when run.", "method": "judgment"}],
        "subtasks": [
            {"id": "s1", "description": "Create the Maven project", "execution_method": "model", "planned_files": [{"path": POM, "action": "create"}],
             "provides": ["maven-project-setup"], "acceptance_criteria_ids": ["ac1"], "relevant_global_invariant_ids": ["gi1"], "verification": [compile_]},
            {"id": "s2", "description": "Spring XML context and the JDBC DAO", "execution_method": "model",
             "planned_files": [{"path": JDBC_XML, "action": "create"}, {"path": DAO, "action": "create"}], "depends_on": ["s1"],
             "requires": ["maven-project-setup"], "provides": ["dao"], "acceptance_criteria_ids": ["ac1"], "relevant_global_invariant_ids": ["gi1"],
             "verification": [compile_]},
            {"id": "s3", "description": "The application: create the schema and print the person count", "execution_method": "model",
             "planned_files": [{"path": APP, "action": "create"}], "depends_on": ["s2"], "requires": ["dao"], "acceptance_criteria_ids": ["ac1"],
             "relevant_global_invariant_ids": ["gi1"],
             "verification": [{"type": "judgment", "description": "Application runs and prints [RESULT] PASS",
                               "verifier_kind": "application_runtime", "requires_runtime_execution": True}]},
        ]})


def test_spring_xml_jdbc_the_repair_changes_the_failed_units_own_file_and_an_earlier_units_file_in_one_answer(tmp_path):
    repairs: List[str] = []

    def app_source(text: str) -> Any:
        if REPAIR_MARKER in text:
            repairs.append(text)
            return Raw("The DAO queries a table the app never creates; the app's schema needs a key.\n"
                       + f'<<<KRIYA:EDIT path="{DAO}">>>\n<<<KRIYA:SEARCH>>>\n    static final String COUNT = "SELECT COUNT(*) FROM persons";\n'
                       + '<<<KRIYA:REPLACE>>>\n    static final String COUNT = "SELECT COUNT(*) FROM person";\n<<<KRIYA:END_EDIT>>>\n'
                       + file_block(APP, APP_FIXED))
        return APP_BROKEN

    def fails(root: Path) -> bool:
        return "FROM persons" in (root / DAO).read_text(encoding="utf-8") or "PRIMARY KEY" not in (root / APP).read_text(encoding="utf-8")

    def application(validator, commands):
        root = Path(validator.workspace_path)
        classes = root / "target" / "classes" / "com" / "example"
        classes.mkdir(parents=True, exist_ok=True)
        (classes / "App.class").write_bytes(b"\xca\xfe\xba\xbe")
        if not fails(root):
            return None
        return {"success": False, "returncode": 1, "output": JDBC_ERROR, "timed_out": False,
                "entrypoint_diagnosis": validator.diagnose_runtime_entrypoint(list(commands[-1])),
                "steps": [{"command": list(c), "exit_code": 1, "stdout": "", "stderr": JDBC_ERROR, "timed_out": False} for c in commands]}

    def configure(cfg):
        cfg.llm.context_window = 65536
        cfg.autonomy.repair_mode = "convergence"

    with patch("kriya.tools.lsp.find_jdtls", return_value=None):
        run = harness.run_enforce(
            tmp_path, plan=jdbc_plan(), goal=("Create a Java 17 Maven application that uses Spring XML configuration and JDBC (H2) to count persons. Run the "
                  "application and confirm it prints [RESULT] PASS."),
            run_verification=True, judge_reply=JUDGE, app_output=APP_OK, on_run=application,
            units={"s1": (POM, JDBC_POM), "s2": {JDBC_XML: JDBC_CTX, DAO: DAO_BROKEN}, "s3": (APP, app_source)},
            base_files={".gitignore": "target/\n"}, execute_kwargs={"knowledge_risk_confirmed": True}, configure=configure)
    run.repairs = repairs
    assert run.result.legacy_result["status"] == "success", why(run)
    assert len(repairs) == 1 and "Table \"PERSONS\" not found" in repairs[0], why(run)
    assert (Path(run.workspace) / DAO).read_text(encoding="utf-8") == DAO_FIXED, why(run)
    assert (Path(run.workspace) / APP).read_text(encoding="utf-8") == APP_FIXED, why(run)
    assert run.developer_calls.count("s2") <= 2, why(run)        # s2's planned files only (XML + DAO): never reopened
    assert run.developer_calls.count("s3") == 2, why(run)        # ONE planned attempt, then ONE repair - no in-unit retries


# ------------------------------------------------------------------------------------------------ heuristic static rules are advice in this mode

def _always_violating(*_args, **_kwargs):
    return "[ignite_method_mixing] heuristic rule fired (forced by the test)"


@pytest.mark.parametrize("mode, blocks", [("convergence", False), ("recovery", True)])
def test_a_heuristic_static_rule_blocks_only_in_recovery_mode(tmp_path, mode, blocks):
    """MEASURED dc44553a: a heuristic rule refused a correct file 9 times. In convergence mode the rule is logged as advice and the build,
    tests and application decide; the default mode keeps it a gate (negative control)."""
    with patch("kriya.workflow.attempt.run_static_checks", new=_always_violating):
        run = run_16eb(tmp_path, [], mode=mode, planned={"s6": FIXED_XML})
    static_refusals = [o for o in run.gate_outcomes if o.get("type") == "static_rule_violation"]
    assert bool(static_refusals) is blocks, why(run)
    assert (run.result.legacy_result["status"] == "success") is (not blocks), why(run)


def test_a_no_change_answer_is_said_back_once_and_a_second_one_stops(tmp_path):
    no_change = f'The file is correct.\n<<<KRIYA:NO_CHANGE path="{XML}">>>\n'
    run = run_16eb(tmp_path, [no_change, no_change])
    assert run.result.legacy_result["status"] != "success", why(run)
    assert len(run.repairs) == 2 and "changed no file" in run.repairs[1], why(run)
    assert len(run.executed) == 1, why(run)


def test_a_no_change_answer_then_the_right_repair_converges(tmp_path):
    no_change = f'The file is correct.\n<<<KRIYA:NO_CHANGE path="{XML}">>>\n'
    run = run_16eb(tmp_path, [no_change, file_block(XML, FIXED_XML)])
    assert run.result.legacy_result["status"] == "success", why(run)


def test_a_failing_repair_request_is_a_typed_stop(tmp_path):
    outcome, judged, _ = _converge_raising(tmp_path, ConnectionError("provider down"))
    assert outcome.stop_code == convergence.CONVERGENCE_MODEL_FAILED and judged == []
    assert outcome.result["failure_category"] == "convergence_model_failed"
    assert "provider down" in outcome.result["environment_failure"]


def test_the_run_deadline_is_never_swallowed_by_the_loop(tmp_path):
    with pytest.raises(InferenceDeadlineError):
        _converge_raising(tmp_path, InferenceDeadlineError("RUN_DEADLINE_EXCEEDED", {}))


def test_a_budget_refusal_of_the_repair_request_is_the_runs_own_stop_through_the_real_controller(tmp_path, caplog):
    """The controller hands the loop its typed-stop errors (EnforceDeps; the loop imports no provider module): a pre-dispatch budget
    refusal of the repair request reaches the controller's own stop instead of becoming a convergence model failure."""
    caplog.set_level(logging.INFO)
    refusal = ContextBudgetUnsatisfiableError(plan_dispatch(messages=[{"role": "user", "content": "x"}], requested_max_tokens=1,
                                                            context_window=None, window_source="unknown"))
    run = run_16eb(tmp_path, [refusal])
    assert len(run.repairs) == 1, why(run)
    assert run.result.legacy_result["status"] != "success", why(run)
    assert not [r for r in caplog.records if "CONVERGENCE_MODEL_FAILED" in r.getMessage()]
    assert run.result.legacy_result.get("failure_category") != "convergence_model_failed", why(run)


def _converge_raising(tmp_path, error):
    (tmp_path / "plan").mkdir()

    async def complete(*_a, **_k):
        raise error

    async def judge(files):
        raise AssertionError("never judged")

    initial = {"quality_gates_passed": False, "failure_category": "quality_gates_exhausted",
               "last_failure": {"type": "run_verification", "message": "boom", "raw_output": "x"}}
    outcome = asyncio.run(convergence.converge(
        unit_id="s9", goal="g", planned=[XML], own_files={}, initial_result=initial, read_shared=lambda p: None,
        write_shared=lambda p, t: None, complete=complete, judge=judge, pass_through=PASS_THROUGH))
    return outcome, [], None


# ------------------------------------------------------------------------------------------------ the final checks: never far/freg in this mode

@pytest.mark.parametrize("mode", ["convergence", "recovery"])
def test_a_final_check_failure_after_every_unit_passed_is_a_typed_stop_in_convergence_mode(tmp_path, mode, caplog):
    import dataclasses

    from kriya.workflow import terminal_gate_service as tgs

    refused = dataclasses.replace(tgs.TERMINAL_GATES_NOT_RUN, ran=True, requirement_gap="ac1 is not verified (forced by the test)")

    async def final_gates(self, request, emit_gate_outcome):
        return refused

    from kriya.workflow import final_authority_repair as far

    entered: List[str] = []
    real_ineligibility = far.ineligibility

    def spy(*args, **kwargs):          # the final-authority repair's first decision: called on every path that enters it
        entered.append("far")
        return real_ineligibility(*args, **kwargs)

    with patch.object(tgs.TerminalGateService, "run", new=final_gates), patch.object(far, "ineligibility", new=spy), \
            caplog.at_level("WARNING"):
        run = run_16eb(tmp_path, [], mode=mode, planned={"s6": FIXED_XML})
    assert run.result.legacy_result["status"] != "success", why(run)
    refused_logged = "CONVERGENCE_FINAL_GATES_REFUSED" in caplog.text
    assert refused_logged is (mode == "convergence"), why(run)
    # the final-authority repair is entered only in recovery mode (negative control: the mode is the switch)
    assert bool(entered) is (mode == "recovery"), why(run)
    assert not (Path(run.workspace) / XML).exists(), why(run)                      # nothing applied without passing final checks
    if mode == "convergence":
        assert run.developer_calls == ["s1", "s6", "s5", "s8"], why(run)        # no owner reopened after the final checks


def test_a_unit_failing_on_its_own_file_makes_one_attempt_and_the_loop_repairs_it(tmp_path):
    """Without the convergence cap the unit would retry in-unit (its own file is in scope) before any repair could see the whole project."""
    repairs: List[str] = []

    def app_source(text: str) -> Any:
        if REPAIR_MARKER in text:
            repairs.append(text)
            return Raw("The schema needs a key.\n" + file_block(APP, APP_FIXED))
        return APP_BROKEN

    def application(validator, commands):
        root = Path(validator.workspace_path)
        classes = root / "target" / "classes" / "com" / "example"
        classes.mkdir(parents=True, exist_ok=True)
        (classes / "App.class").write_bytes(b"\xca\xfe\xba\xbe")
        if "PRIMARY KEY" in (root / APP).read_text(encoding="utf-8"):
            return None
        error = 'Exception in thread "main" java.lang.IllegalStateException: person table has no key\n\tat com.example.App.main(App.java:4)\n'
        return {"success": False, "returncode": 1, "output": error, "timed_out": False,
                "entrypoint_diagnosis": validator.diagnose_runtime_entrypoint(list(commands[-1])),
                "steps": [{"command": list(c), "exit_code": 1, "stdout": "", "stderr": error, "timed_out": False} for c in commands]}

    def configure(cfg):
        cfg.llm.context_window = 65536
        cfg.autonomy.repair_mode = "convergence"

    with patch("kriya.tools.lsp.find_jdtls", return_value=None):
        run = harness.run_enforce(
            tmp_path, plan=jdbc_plan(), goal=("Create a Java 17 Maven application that uses Spring XML configuration and JDBC (H2) to count "
                                              "persons. Run the application and confirm it prints [RESULT] PASS."),
            run_verification=True, judge_reply=JUDGE, app_output=APP_OK, on_run=application,
            units={"s1": (POM, JDBC_POM), "s2": {JDBC_XML: JDBC_CTX, DAO: DAO_FIXED}, "s3": (APP, app_source)},
            base_files={".gitignore": "target/\n"}, execute_kwargs={"knowledge_risk_confirmed": True}, configure=configure)
    run.repairs = repairs
    assert run.result.legacy_result["status"] == "success", why(run)
    assert run.developer_calls.count("s3") == 2 and len(repairs) == 1, why(run)     # ONE planned attempt, then ONE repair
    assert (Path(run.workspace) / APP).read_text(encoding="utf-8") == APP_FIXED, why(run)

import os
import shutil
import subprocess
import sys
import time
from unittest.mock import MagicMock, patch

import pytest
from _validator_runner import ScriptedRunner, fail, ok

from kriya.config import AppConfig
from kriya.tools.validate import (
    PolymorphicValidator,
    effective_command,
    get_pom_dependencies,
    get_pom_own_coordinate,
    get_pom_reactor_modules,
)
from kriya.workflow.acceptance import (
    runtime_application_step_started,
    runtime_verification_infrastructure_reason,
)
from kriya.workflow.failure_grounding import extract_error_source_locations
from kriya.workflow.file_resolution import ground_java_entrypoint_in_no_build_file_projects
from kriya.workflow.validation_baseline import (
    DeltaClassification,
    build_validation_outcome,
    capture_brownfield_baselines,
    classify_baseline_delta,
)
from kriya.workflow.verification_authority import (
    deterministic_sequence_kind,
    deterministic_verification_kind,
)


def _venv_creator(workspace):
    """A scripted answer for the project environment's creation that leaves what a real ``python -m venv`` leaves: the interpreter, at its host path."""
    venv_python = os.path.join(str(workspace), ".kriya", "venv", "bin", "python")

    def create(_cmd, _cwd):
        os.makedirs(os.path.dirname(venv_python), exist_ok=True)
        with open(venv_python, "w", encoding="utf-8") as stream:
            stream.write("#!/bin/sh\n")
        return ok()
    return create


def _maven_writes(*relpaths, stdout="BUILD SUCCESS"):
    """What a real Maven leaves in the tree it ran in - the gate view the contained flow builds in, not the workspace: empty files at the given relative paths."""
    def run(_cmd, cwd):
        for rel in relpaths:
            path = os.path.join(cwd, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb"):
                pass
        return ok(stdout)
    return run


def _missing_binary(name):
    def run(_cmd, _cwd):
        raise FileNotFoundError(2, "No such file or directory", name)
    return run


def _pytest_command(runner):
    """The one pytest invocation of a scripted run (the contained flow creates the project environment before it)."""
    assert runner.roles()[-1] == "pytest", runner.commands
    return runner.commands[-1]


def test_polymorphic_stack_detection(tmp_path):
    # 1. Test Python Detection
    (tmp_path / "requirements.txt").write_text("")
    v1 = PolymorphicValidator(str(tmp_path))
    assert v1.stack == "python"
    
    # 2. Test Java Detection
    (tmp_path / "requirements.txt").unlink()
    (tmp_path / "pom.xml").write_text("<project></project>")
    v2 = PolymorphicValidator(str(tmp_path))
    assert v2.stack == "java"
    
    # 3. Test Ruby Detection
    (tmp_path / "pom.xml").unlink()
    (tmp_path / "Gemfile").write_text("source 'https://rubygems.org'")
    v3 = PolymorphicValidator(str(tmp_path))
    assert v3.stack == "ruby"


def test_explicit_ruby_marker_precedes_residual_standalone_java(tmp_path):
    (tmp_path / "Old.java").write_text("class Old {}")
    (tmp_path / "Gemfile").write_text("source 'https://rubygems.org'")

    assert PolymorphicValidator(str(tmp_path)).stack == "ruby"


def test_standalone_javac_ignores_contextual_files_absent_from_sandbox(tmp_path):
    (tmp_path / "App.java").write_text("class App {}")
    validator = PolymorphicValidator(str(tmp_path))

    with patch.object(validator, "_run_cmd_with_timeout") as run_cmd:
        run_cmd.return_value = {"returncode": 0, "stdout": "", "stderr": ""}
        result = validator.run_compile_check(["App.java", "Earlier.java"])

    assert result["success"] is True
    command = run_cmd.call_args.args[0]
    # S7: the contained flow names the sources workspace-relative (the container sees the tree at its own mount, not at the host path)
    assert "App.java" in command and str(tmp_path / "App.java") not in command
    assert "Earlier.java" not in command and str(tmp_path / "Earlier.java") not in command


def test_polymorphic_stack_detection_unknown_for_unsupported_stack(tmp_path):
    # Regression test: a real JS/TS/Go/Rust/C# project (or any workspace with
    # none of the Java/Python/Ruby markers) used to silently fall back to
    # "python" and get a false-positive "compiled successfully" from a check
    # that matched zero real files. Must be distinguishable as "unknown" now.
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "index.js").write_text("console.log('hi');")
    validator = PolymorphicValidator(str(tmp_path))
    assert validator.stack == "unknown"


def test_unknown_stack_compile_check_is_honest_about_no_validation(tmp_path):
    (tmp_path / "main.go").write_text("package main\n")
    validator = PolymorphicValidator(str(tmp_path))
    res = validator.run_compile_check(["main.go"])
    # success: True so the retry loop doesn't fail forever on a gate that can
    # never run for this stack - but the message must not claim a real check
    # happened, unlike the old blind-Python-default false positive.
    assert res["success"] is True
    assert "not confirmed" in res["output"].lower()


def test_unknown_stack_run_tests_is_honest_about_no_validation(tmp_path):
    (tmp_path / "main.go").write_text("package main\n")
    validator = PolymorphicValidator(str(tmp_path))
    res = validator.run_tests()
    assert res["success"] is True
    assert "not confirmed" in res["output"].lower()


def test_java_compile_enrichment_respects_local_only_without_network(tmp_path):
    (tmp_path / "pom.xml").write_text("<project></project>")
    (tmp_path / "src" / "main" / "java").mkdir(parents=True)
    source = tmp_path / "src" / "main" / "java" / "App.java"
    source.write_text("class App {}")
    cfg = AppConfig()
    cfg.autonomy.egress_policy = "local_only"
    cfg.autonomy.web_lookup_enabled = False
    validator = PolymorphicValidator(str(tmp_path), autonomy_cfg=cfg.autonomy)

    with patch.object(
        validator,
        "_run_cmd_with_timeout",
        return_value={
            "returncode": 1,
            "stdout": "",
            "stderr": "package com.example.proprietary does not exist",
        },
    ), patch("httpx.Client") as http_client:
        result = validator.run_compile_check(["src/main/java/App.java"])

    assert result["success"] is False
    http_client.assert_not_called()


def test_python_compile_check(tmp_path):
    # Written before construction: stack is now detected from real Python
    # markers (a .py file present, among others), not a blind default.
    (tmp_path / "valid.py").write_text("def ok():\n    pass\n")
    validator = PolymorphicValidator(str(tmp_path))

    res1 = validator.run_compile_check(["valid.py"])
    assert res1["success"] is True
    
    # Invalid Python (SyntaxError)
    (tmp_path / "invalid.py").write_text("def bad()\n    pass\n")
    res2 = validator.run_compile_check(["invalid.py"])
    assert res2["success"] is False
    # S7/P-A: contained, the gate returns the raw `py_compile` report; failure_grounding grounds that native shape.
    assert "SyntaxError" in res2["output"]
    assert extract_error_source_locations(res2["output"]) == [("invalid.py", 1)]

def test_run_app_success(tmp_path):
    validator = PolymorphicValidator(str(tmp_path))
    (tmp_path / "app.py").write_text("print('[SUCCESS] it worked')\n")

    res = validator.run_app([sys.executable, "app.py"], timeout=10)

    assert res["success"] is True
    assert res["timed_out"] is False
    assert res["returncode"] == 0
    assert "[SUCCESS] it worked" in res["output"]

def test_run_app_nonzero_exit(tmp_path):
    validator = PolymorphicValidator(str(tmp_path))
    (tmp_path / "app.py").write_text("import sys\nsys.exit(1)\n")

    res = validator.run_app([sys.executable, "app.py"], timeout=10)

    assert res["success"] is False
    assert res["timed_out"] is False
    assert res["returncode"] == 1

def test_run_app_timeout(tmp_path):
    validator = PolymorphicValidator(str(tmp_path))
    (tmp_path / "app.py").write_text("import time\ntime.sleep(10)\n")

    res = validator.run_app([sys.executable, "app.py"], timeout=1)

    assert res["success"] is False
    assert res["timed_out"] is True

def test_run_app_timeout_kills_child_processes_too(tmp_path):
    """Regression test for a real, live-found bug (2026-08-03): the previous
    subprocess.run()-based timeout handling only killed the DIRECT child
    process - if that process itself forks its own child (exactly what
    `mvn exec:exec` does, launching a separate `java` process to actually
    run the app), the grandchild survived the parent's death entirely.
    Confirmed live: an embedded Qpid broker process leaked this way, stayed
    alive for over an hour after its own run timed out, and broke an
    entirely separate, later validation run that happened to need the same
    port. Spawns a real child process that continuously proves it's alive
    (a heartbeat file) and confirms it actually stops - not just gets
    orphaned and keeps running - once the timed-out parent is killed."""
    validator = PolymorphicValidator(str(tmp_path))
    (tmp_path / "parent.py").write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, 'child.py'])\n"
        "time.sleep(10)\n"
    )
    (tmp_path / "child.py").write_text(
        "import time\n"
        "for _ in range(100):\n"
        "    with open('heartbeat.txt', 'a') as f:\n"
        "        f.write('x')\n"
        "    time.sleep(0.1)\n"
    )

    res = validator.run_app([sys.executable, "parent.py"], timeout=1)
    assert res["timed_out"] is True

    heartbeat = tmp_path / "heartbeat.txt"
    time.sleep(0.3)
    size_after_kill = heartbeat.stat().st_size if heartbeat.exists() else 0
    time.sleep(1.0)
    size_later = heartbeat.stat().st_size if heartbeat.exists() else 0
    assert size_after_kill == size_later, "child process kept running after the timed-out parent was killed"


def test_run_app_timeout_does_not_hang_forever_if_sigkill_cannot_reap_the_process():
    """Regression test for a finding from the 2026-08-12 SME review: the
    post-SIGKILL process.communicate() call (to reap the process and collect
    whatever output exists) previously had no timeout of its own - a child
    stuck in an uninterruptible I/O sleep (D-state, real under slow/
    networked storage) can't be reaped even by SIGKILL until that I/O
    completes, so this call could hang indefinitely, defeating the whole
    point of the surrounding timeout. Not reproducible with a real
    subprocess (SIGKILL always succeeds immediately for an ordinary
    process), so this mocks subprocess.Popen directly to simulate a second
    (reap) timeout after the first."""
    validator = PolymorphicValidator("/fake/workspace")

    mock_process = MagicMock()
    mock_process.pid = 12345
    mock_process.communicate.side_effect = [
        subprocess.TimeoutExpired(cmd=["sleep", "999"], timeout=1),
        subprocess.TimeoutExpired(cmd=["sleep", "999"], timeout=10, output="partial stdout", stderr="partial stderr"),
    ]

    with patch("subprocess.Popen", return_value=mock_process), \
         patch("os.killpg"), patch("os.getpgid", return_value=12345):
        res = validator._run_cmd_with_timeout(["sleep", "999"], cwd="/fake/workspace", timeout=1)

    assert res["timeout"] is True
    assert res["stdout"] == "partial stdout"
    assert "REAP TIMEOUT" in res["stderr"]
    assert "partial stderr" in res["stderr"]
    assert mock_process.communicate.call_count == 2

def test_run_app_no_command():
    validator = PolymorphicValidator(".")
    res = validator.run_app([])
    assert res["success"] is False

def test_deterministic_verification_classifier_separates_builds_from_runtime():
    assert deterministic_verification_kind(["mvn", "-e", "-q", "compile"]) == "build"
    assert deterministic_verification_kind(["mvn", "-f", "sub/pom.xml", "verify"]) == "test"
    assert deterministic_verification_kind(["./mvnw", "test"]) == "test"
    assert deterministic_verification_kind(["python", "-m", "pytest", "-q"]) == "test"
    assert deterministic_verification_kind(["pytest", "-q"]) == "test"
    assert deterministic_verification_kind(["python", "-m", "unittest"]) == "test"
    assert deterministic_verification_kind(
        ["python", "-m", "django", "test", "customers.tests"]
    ) == "test"
    assert deterministic_verification_kind(["mvn", "test"]) == "test"
    assert deterministic_verification_kind(["python", "-m", "django", "runserver"]) is None
    assert deterministic_verification_kind(["python", "app.py"]) is None
    assert deterministic_verification_kind(["mvn", "spring-boot:run"]) is None
    assert deterministic_verification_kind(["mvn", "exec:java"]) is None
    assert deterministic_verification_kind(["gradle", "run"]) is None


def test_deterministic_verification_sequence_requires_every_step_to_be_authoritative():
    assert deterministic_sequence_kind([["mvn", "compile"], ["mvn", "test"]]) == "test"
    assert deterministic_sequence_kind([["mvn", "compile"], ["java", "App"]]) is None


def test_run_app_sequence_multi_step_success(tmp_path):
    """Regression test for a real bug caught live: a goal like "add an item, then
    list items" needs TWO sequential invocations to demonstrate correctness - a
    single no-argument invocation can only ever show a help/usage message. Confirms
    state (a written file) persists between steps, since they share workspace_path."""
    validator = PolymorphicValidator(str(tmp_path))
    (tmp_path / "app.py").write_text(
        "import sys, json\n"
        "path = 'state.json'\n"
        "if sys.argv[1] == 'add':\n"
        "    data = json.load(open(path)) if __import__('os').path.exists(path) else []\n"
        "    data.append(sys.argv[2])\n"
        "    json.dump(data, open(path, 'w'))\n"
        "    print(f'Added {sys.argv[2]}')\n"
        "elif sys.argv[1] == 'list':\n"
        "    data = json.load(open(path)) if __import__('os').path.exists(path) else []\n"
        "    for item in data:\n"
        "        print(item)\n"
    )

    res = validator.run_app_sequence(
        [[sys.executable, "app.py", "add", "Task 1"], [sys.executable, "app.py", "list"]],
        timeout=10,
    )
    # Each step carries its execution evidence. S7: every run is contained, where the resource limits are the container's, so a step carries no host rlimit
    # strategy (LINUX-JVM-RLIMIT-AS-001 evidence exists only on the host path).
    # What a contained step carries instead is its egress evidence: no network was granted to the application.
    steps = [dict(step) for step in res["steps"]]
    for step in steps:
        assert step.pop("egress")["capability"] == "denied"
        step["command"] = [os.path.realpath(step["command"][0]), *step["command"][1:]]      # the interpreter is the same file however the launcher spells it
    interpreter = os.path.realpath(sys.executable)
    assert steps == [
        {
            "command": [interpreter, "app.py", "add", "Task 1"],
            "exit_code": 0,
            "stdout": "Added Task 1\n",
            "stderr": "",
            "timed_out": False,
        },
        {
            "command": [interpreter, "app.py", "list"],
            "exit_code": 0,
            "stdout": "Task 1\n",
            "stderr": "",
            "timed_out": False,
        },
    ]

    assert res["success"] is True
    assert res["timed_out"] is False
    assert "Added Task 1" in res["output"]
    assert "Task 1" in res["output"]
    assert "Step 1/2" in res["output"]
    assert "Step 2/2" in res["output"]


def test_packaged_raw_java_runtime_uses_isolated_classes_and_distinguishes_invalid_input(tmp_path):
    if not shutil.which("javac") or not shutil.which("java"):
        pytest.skip("JDK is not available")
    source = tmp_path / "src/main/java/com/example/App.java"
    source.parent.mkdir(parents=True)
    source.write_text(
        "package com.example;\n"
        "public class App {\n"
        "  public static void main(String[] args) {\n"
        "    try { int value = Integer.parseInt(args[0]); "
        "System.out.println(\"RESULT=\" + (value * 2)); }\n"
        "    catch (Exception e) { System.err.println(\"INVALID_INPUT\"); System.exit(2); }\n"
        "  }\n"
        "}\n"
    )
    commands = ground_java_entrypoint_in_no_build_file_projects(
        run_commands=[["java", "App", "21"], ["java", "App", "bad"]],
        command_source="inferred",
        files_written=["src/main/java/com/example/App.java"],
        java_main_classes={"src/main/java/com/example/App.java": "com.example.App"},
        jvm_module_flags=[], build_file_content=None,
    )

    result = PolymorphicValidator(str(tmp_path)).run_app_sequence(commands, timeout=10)

    assert commands == [
        ["javac", "-d", ".kriya/runtime-verification/classes", "src/main/java/com/example/App.java"],
        ["java", "-cp", ".kriya/runtime-verification/classes", "com.example.App", "21"],
        ["java", "-cp", ".kriya/runtime-verification/classes", "com.example.App", "bad"],
    ]
    assert result["steps"][0]["exit_code"] == 0
    assert result["steps"][1]["exit_code"] == 0
    assert "RESULT=42" in result["steps"][1]["stdout"]
    assert result["steps"][2]["exit_code"] == 2
    assert "INVALID_INPUT" in result["steps"][2]["stderr"]
    assert runtime_verification_infrastructure_reason(result) is None
    assert runtime_application_step_started(result) is True


def test_jvm_launch_failure_is_not_valid_invalid_input_evidence():
    result = {
        "success": False, "timed_out": False, "returncode": 1,
        "output": "Error: Could not find or load main class com.example.App",
        "steps": [{
            "command": ["java", "-cp", "missing", "com.example.App", "bad"],
            "exit_code": 1, "stdout": "",
            "stderr": "Could not find or load main class com.example.App",
            "timed_out": False,
        }],
    }
    assert runtime_verification_infrastructure_reason(result) is not None
    assert runtime_application_step_started(result) is False

def test_run_app_sequence_continues_after_step_failure_and_reports_it(tmp_path):
    validator = PolymorphicValidator(str(tmp_path))
    (tmp_path / "app.py").write_text(
        "import sys\n"
        "if sys.argv[1] == 'fail':\n"
        "    sys.exit(1)\n"
        "print('second step ran')\n"
    )

    res = validator.run_app_sequence(
        [[sys.executable, "app.py", "fail"], [sys.executable, "app.py", "ok"]],
        timeout=10,
    )

    # Overall failure (an earlier step failed), but both steps still ran and both
    # are visible in the output as evidence for the grader.
    assert res["success"] is False
    assert "second step ran" in res["output"]
    assert res["returncode"] == 0  # the LAST step's exit code

def test_run_app_sequence_plain_crash_output_feeds_the_real_contract_parser(tmp_path):
    """Deterministic integration check for the attempt.py Finding #1 fix
    (2026-08-15, independent brutal review): no LLM involved at all - this
    exercises the REAL, non-mocked PolymorphicValidator.run_app_sequence()
    against a script that deliberately exits nonzero right after printing a
    "[VERIFICATION] FAIL: <reason>" marker (a plain crash, no hang - the
    exact success=False/timed_out=False shape the buggy branch used to
    special-case into a synthetic "one or more steps failed" message,
    discarding this marker entirely), then feeds the REAL captured output
    through the REAL extract_contract_verdict() (also unmocked) - confirming
    the actual integration boundary attempt.py's fixed branch now relies on,
    not just the branch's own control-flow logic in isolation (already
    covered separately by mocked unit/workflow-level tests)."""
    from kriya.workflow.verification_contract import extract_contract_verdict

    validator = PolymorphicValidator(str(tmp_path))
    (tmp_path / "app.py").write_text(
        "print('decoded=13, original=15')\n"
        "print('[VERIFICATION] FAIL: decoded value did not match original')\n"
        "import sys\n"
        "sys.exit(1)\n"
    )

    res = validator.run_app_sequence([[sys.executable, "app.py"]], timeout=10)

    assert res["success"] is False
    assert res["timed_out"] is False
    assert res["returncode"] == 1

    verdict = extract_contract_verdict(res["output"])
    assert verdict is not None, "the real captured output must carry the marker through intact"
    assert verdict["passed"] is False
    assert "decoded value did not match original" in verdict["reasoning"]

def test_run_app_sequence_stops_on_timeout(tmp_path):
    validator = PolymorphicValidator(str(tmp_path))
    (tmp_path / "app.py").write_text("import time\ntime.sleep(10)\n")
    (tmp_path / "never_reached.txt").write_text("")

    res = validator.run_app_sequence(
        [[sys.executable, "app.py"], [sys.executable, "-c", "print('should not run')"]],
        timeout=1,
    )

    assert res["success"] is False
    assert res["timed_out"] is True
    assert "should not run" not in res["output"]

def test_run_app_sequence_no_commands():
    validator = PolymorphicValidator(".")
    res = validator.run_app_sequence([])
    assert res["success"] is False

def test_run_app_sequence_uses_isolated_venv_interpreter_for_python(tmp_path, monkeypatch):
    """Regression test for a real bug found live (2026-08-07,
    django_healthcheck_gap): run_tests() got an isolated, dependency-
    installed venv, but run_app_sequence() (Runtime Verification) still ran
    via sys.executable directly - a goal needing a real third-party package
    hit the identical ModuleNotFoundError one gate later, after the goal
    finally got far enough to reach Runtime Verification at all. Both gates
    must resolve to the SAME interpreter. (S7: the process seam is the validator's own choke point, and the interpreter is the project
    environment's, spelled as the contained flow spells it: workspace-relative.)"""
    (tmp_path / "requirements.txt").write_text("django==5.2\n")
    (tmp_path / "manage.py").write_text("print('would run django here')\n")

    validator = PolymorphicValidator(str(tmp_path))
    assert validator.stack == "python"

    runner = ScriptedRunner(monkeypatch, _venv_creator(tmp_path), ok("Successfully installed django"), ok("ok"))
    # The caller resolves the EFFECTIVE argv first (``_resolve_run_command``); the validator then only asserts it, it never chooses the interpreter itself.
    effective = effective_command(["python", "manage.py", "runserver", "--help"], str(tmp_path))
    assert effective[0] == ".kriya/venv/bin/python"
    res = validator.run_app_sequence([effective])

    assert res["success"] is True, res["output"]
    assert runner.roles() == ["venv", "pip", "other"], runner.commands  # R3: the scope builds its own venv, never inherits one
    run_cmd = runner.commands[2]
    assert run_cmd[0] == ".kriya/venv/bin/python"
    assert run_cmd[0] != sys.executable
    assert run_cmd[1:] == ["manage.py", "runserver", "--help"]

@pytest.mark.parametrize("launcher", ["python", "python3", sys.executable])
def test_a_bare_interpreter_launcher_is_refused_not_rewritten_after_the_fact(tmp_path, monkeypatch, launcher):
    """RUNTIME-APPROVED-ARGV-VS-EXECUTED-INTERPRETER-001: the validator never chooses an interpreter. An unresolved launcher is a typed refusal and nothing runs - not a silent rewrite to the project environment."""
    (tmp_path / "requirements.txt").write_text("django==5.2\n")
    (tmp_path / "manage.py").write_text("pass\n")
    runner = ScriptedRunner(monkeypatch, _venv_creator(tmp_path), ok("Successfully installed django"), ok("ok"))
    res = PolymorphicValidator(str(tmp_path)).run_app_sequence([[launcher, "manage.py"]])
    assert res["success"] is False and "EFFECTIVE_ARGV_NOT_RESOLVED" in res["output"], res
    assert "other" not in runner.roles(), runner.commands


def test_a_command_naming_the_project_interpreter_runs_exactly_as_given(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("django==5.2\n")
    (tmp_path / "manage.py").write_text("pass\n")
    runner = ScriptedRunner(monkeypatch, _venv_creator(tmp_path), ok("Successfully installed django"), ok("ok"))
    res = PolymorphicValidator(str(tmp_path)).run_app_sequence([[".kriya/venv/bin/python", "manage.py", "--flag"]])
    assert res["success"] is True, res["output"]
    assert runner.commands[-1] == [".kriya/venv/bin/python", "manage.py", "--flag"]            # identity: the same argv, no substitution


def test_run_app_sequence_reports_pip_install_failure_without_running_commands(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("this-package-does-not-exist==999.0\n")
    (tmp_path / "manage.py").write_text("pass\n")

    validator = PolymorphicValidator(str(tmp_path))

    runner = ScriptedRunner(monkeypatch, _venv_creator(tmp_path), fail(stderr="ERROR: No matching distribution found"), strict=True)
    res = validator.run_app_sequence([effective_command(["python", "manage.py", "runserver"], str(tmp_path))])

    assert res["success"] is False
    assert "pip install" in res["output"]
    # Only the failed install call should have been made - the run command
    # must never execute against a dependency environment known to be broken.
    assert runner.roles() == ["venv", "pip"], runner.commands


def test_python_run_tests_resolves_src_layout_imports(tmp_path):
    # Reproduces a real generation failure: a src/ layout project where the
    # generated test imports the module either bare ("from calculator import x",
    # the src-layout convention) or package-qualified ("from src.calculator import
    # x"). Both must resolve regardless of which one the Developer Agent wrote,
    # since that choice is inconsistent across retries/models.
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "__init__.py").write_text("")
    (src_dir / "calculator.py").write_text("def add(a, b):\n    return a + b\n")

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()

    validator = PolymorphicValidator(str(tmp_path))

    (tests_dir / "test_calculator.py").write_text(
        "from calculator import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"
    )
    res_bare = validator.run_tests()
    assert res_bare["success"] is True, res_bare["output"]

    (tests_dir / "test_calculator.py").write_text(
        "from src.calculator import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"
    )
    res_qualified = validator.run_tests()
    assert res_qualified["success"] is True, res_qualified["output"]

def test_python_run_tests_resolves_maven_style_invented_layout(tmp_path):
    """Regression test for a real bug found live (2026-08-07 eval harness,
    python_task_tracker): the Developer Agent invents a Maven/Gradle-style
    src/main/python nesting for pure-Python goals despite an explicit prompt
    instruction against it, and neither of the two existing fallback roots
    (workspace root, workspace/src) reaches a package three levels deep at
    src/main/python/tasks - every attempt failed with ModuleNotFoundError
    regardless of the generated code's actual correctness. Confirmed
    reproducible across 7/7 attempts on two different models before this fix;
    make test collection robust to the specific nesting shape actually
    observed instead of continuing to rely on prompting alone."""
    src_main_python = tmp_path / "src" / "main" / "python"
    tasks_dir = src_main_python / "tasks"
    tasks_dir.mkdir(parents=True)
    (tasks_dir / "store.py").write_text(
        "class TaskStore:\n    def __init__(self):\n        self.tasks = []\n"
    )
    tests_dir = src_main_python / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_store.py").write_text(
        "from tasks.store import TaskStore\n\n"
        "def test_store_constructs():\n    assert TaskStore().tasks == []\n"
    )

    validator = PolymorphicValidator(str(tmp_path))
    res = validator.run_tests()
    assert res["success"] is True, res["output"]

def test_python_run_tests_installs_requirements_into_isolated_venv_before_pytest(tmp_path, monkeypatch):
    """Regression test for a real bug found live (2026-08-07 eval harness,
    django_healthcheck_gap): a goal needing a real third-party package (e.g.
    Django) failed every attempt with ModuleNotFoundError, since
    PolymorphicValidator ran tests via sys.executable - Kriya's OWN
    interpreter, which only has whatever Kriya itself depends on installed -
    with no per-project dependency install step, unlike Ruby's `bundle
    install` fix. A requirements.txt with real content must get installed
    into an ISOLATED project-local venv (not sys.executable directly, which
    would risk breaking Kriya's own environment) before pytest runs, and
    pytest itself must then run under THAT venv's interpreter. (S7: the process seam is the
    validator's choke point; the command is the contained one, so the venv and the requirements file are workspace-relative.)"""
    (tmp_path / "requirements.txt").write_text("django==5.2\n")
    (tmp_path / "app.py").write_text("import django\n")

    validator = PolymorphicValidator(str(tmp_path))
    assert validator.stack == "python"

    runner = ScriptedRunner(monkeypatch, _venv_creator(tmp_path), ok("Successfully installed django"), ok("1 passed"), strict=True)
    res = validator.run_tests()

    assert res["success"] is True, res["output"]
    assert runner.roles() == ["venv", "pip", "pytest"], runner.commands  # R3: the scope builds its own venv, never inherits one
    _create_cmd, install_cmd, pytest_cmd = runner.commands
    assert install_cmd == [".kriya/venv/bin/python", "-m", "pip", "install", "-q", "-r", "requirements.txt", "pytest"]
    # pytest itself must run under the VENV's interpreter, not sys.executable -
    # installing into an isolated venv is pointless if the test run doesn't
    # actually use it.
    assert pytest_cmd[0] == ".kriya/venv/bin/python"
    assert pytest_cmd[0] != sys.executable

def test_python_run_tests_reports_pip_install_failure_without_running_pytest(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("this-package-does-not-exist==999.0\n")
    (tmp_path / "app.py").write_text("pass\n")

    validator = PolymorphicValidator(str(tmp_path))

    runner = ScriptedRunner(monkeypatch, _venv_creator(tmp_path), fail(stderr="ERROR: No matching distribution found for this-package-does-not-exist==999.0"), strict=True)
    res = validator.run_tests()

    assert res["success"] is False
    assert "pip install" in res["output"]
    assert "this-package-does-not-exist" in res["output"]
    # Only the failed install call should have been made - pytest must never
    # run against a dependency environment known to be broken.
    assert runner.roles() == ["venv", "pip"], runner.commands


def test_python_run_tests_creates_venv_from_scratch_when_not_already_present(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("requests==2.31.0\n")
    (tmp_path / "app.py").write_text("import requests\n")
    venv_python_path = str(tmp_path / ".kriya" / "venv" / "bin" / "python")

    def create_venv(_cmd, _cwd):
        # Real venv creation would produce this file - simulate that side
        # effect so PolymorphicValidator's own os.path.exists check (its
        # actual success signal, not just the mocked returncode) passes.
        os.makedirs(os.path.dirname(venv_python_path), exist_ok=True)
        with open(venv_python_path, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n")
        return ok()

    validator = PolymorphicValidator(str(tmp_path))
    assert not os.path.exists(venv_python_path)

    runner = ScriptedRunner(monkeypatch, create_venv, ok("Successfully installed requests"), ok("1 passed"), strict=True)
    res = validator.run_tests()

    assert res["success"] is True, res["output"]
    assert runner.roles() == ["venv", "pip", "pytest"], runner.commands
    assert runner.commands[0][1:] == ["-m", "venv", ".kriya/venv"]


def test_python_run_tests_without_requirements_creates_the_project_environment_with_pytest_only(tmp_path, monkeypatch):
    """The contained counterpart of the two host-only 'skips venv' tests (census class H, deleted in S8): every run is contained, so even a stdlib-only project gets its
    project environment - but the install carries no requirements file, only pytest."""
    (tmp_path / "app.py").write_text("pass\n")
    (tmp_path / "test_app.py").write_text("def test_ok():\n    assert True\n")
    venv_python_path = str(tmp_path / ".kriya" / "venv" / "bin" / "python")

    def create_venv(_cmd, _cwd):
        os.makedirs(os.path.dirname(venv_python_path), exist_ok=True)
        with open(venv_python_path, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n")
        return ok()

    runner = ScriptedRunner(monkeypatch, create_venv, ok(), ok("1 passed"), strict=True)
    res = PolymorphicValidator(str(tmp_path)).run_tests()

    assert res["success"] is True, res["output"]
    assert runner.roles() == ["venv", "pip", "pytest"], runner.commands
    assert runner.commands[1] == [".kriya/venv/bin/python", "-m", "pip", "install", "-q", "pytest"]


def test_java_ruby_compile_invocation(tmp_path, monkeypatch):
    # Test Java compile invocation mocks
    (tmp_path / "pom.xml").write_text("<project></project>")
    (tmp_path / "UserService.java").write_text("class UserService {}")

    validator = PolymorphicValidator(str(tmp_path))
    assert validator.stack == "java"

    runner = ScriptedRunner(monkeypatch, _maven_writes("target/classes/UserService.class"))
    res = validator.run_compile_check(["UserService.java"])
    assert runner.calls
    assert res["success"] is True

    # Test Ruby compile invocation mocks
    (tmp_path / "pom.xml").unlink()
    (tmp_path / "Gemfile").write_text("")
    (tmp_path / "test.rb").write_text("puts 123")

    validator_rb = PolymorphicValidator(str(tmp_path))
    assert validator_rb.stack == "ruby"

    res_rb = validator_rb.run_compile_check(["test.rb"])
    assert res_rb["success"] is True


def test_ruby_run_tests_installs_gems_before_rspec(tmp_path, monkeypatch):
    """Regression test for a real bug found live (eval harness batch
    20260804-115621): a fresh sandbox never has gems installed, so `bundle exec
    rspec` fails with 'bundler: command not found: rspec' regardless of whether
    the generated Ruby code is correct - confirmed live burning a full 6-attempt
    retry budget on code that was already right. `bundle install` must run first
    whenever a real Gemfile is present."""
    (tmp_path / "Gemfile").write_text("source 'https://rubygems.org'\ngem 'rspec'\n")
    (tmp_path / "spec").mkdir()
    (tmp_path / "spec" / "example_spec.rb").write_text("RSpec.describe 'x' do; end\n")

    validator = PolymorphicValidator(str(tmp_path))
    assert validator.stack == "ruby"

    runner = ScriptedRunner(monkeypatch, ok("Bundle complete."), ok("1 example, 0 failures"), strict=True)
    res = validator.run_tests()

    assert res["success"] is True, res["output"]
    assert len(runner.commands) == 2
    first_cmd, second_cmd = runner.commands
    assert first_cmd == ["bundle", "install", "--path", "vendor/bundle"]
    assert second_cmd[:3] == ["bundle", "exec", "rspec"]


def test_java_run_tests_converts_test_file_path_to_class_name_for_maven(tmp_path, monkeypatch):
    """Regression test for a real bug found live (2026-08-07,
    kriya-protocol-parser-app): extract_target_test() returns a raw file
    path (e.g. "src/test/java/com/example/ProtocolTest.java"), and that
    used to be passed straight into Maven's -Dtest= verbatim - which
    expects a class name, not a path, and matches nothing. Confirmed live:
    "No tests matching pattern ... were executed!" burned the entire retry
    budget on a Kriya-side invocation bug the generated code had no way to
    fix, since the model's own test file was correct the whole time."""
    (tmp_path / "pom.xml").write_text("<project></project>")
    validator = PolymorphicValidator(str(tmp_path))
    assert validator.stack == "java"

    runner = ScriptedRunner(monkeypatch, ok("Tests run: 1"), strict=True)
    res = validator.run_tests(target_test="src/test/java/com/example/ProtocolTest.java")

    assert res["success"] is True
    cmd = runner.commands[0]
    assert "-Dtest=ProtocolTest" in cmd
    assert not any("src/test/java" in arg for arg in cmd)

def test_java_run_tests_converts_test_file_path_to_class_name_for_gradle(tmp_path, monkeypatch):
    (tmp_path / "build.gradle").write_text("")
    validator = PolymorphicValidator(str(tmp_path))
    assert validator.stack == "java"

    runner = ScriptedRunner(monkeypatch, ok("BUILD SUCCESSFUL"), strict=True)
    res = validator.run_tests(target_test="src/test/java/com/example/ProtocolTest.java")

    assert res["success"] is True
    assert runner.commands[0][-2:] == ["--tests", "ProtocolTest"]

def test_java_run_tests_no_target_test_omits_dtest_flag(tmp_path, monkeypatch):
    (tmp_path / "pom.xml").write_text("<project></project>")
    validator = PolymorphicValidator(str(tmp_path))

    runner = ScriptedRunner(monkeypatch, ok("Tests run: 3"), strict=True)
    res = validator.run_tests()

    assert res["success"] is True
    # S7: Maven runs offline against the contained dependency cache; no target means no ``-Dtest`` selector at all.
    assert runner.commands[0] == ["mvn", "-Dspotless.action=check", "-B", "-o", "-Dmaven.repo.local=/kriya/cache/m2", "test"]   # MAVEN-GATE-FORMATTER-APPLY-MODE-001


# ---------------------------------------------------------------------------
# VAL-001 G1-R3: multi-target selection (ordered sequence -> separate argv
# entries, never a shell-joined string)
# ---------------------------------------------------------------------------

def test_python_run_tests_multi_target_uses_separate_argv_entries_never_joined_string(tmp_path, monkeypatch):
    """G1-R3 PREPARE regression: a multi-target request must reach pytest as separate argv entries, never as one joined string, which pytest would treat as a single (nonexistent)
    path. The empirical confirmation against a real Graphify worktree: 0 collected, "file or directory not found" for the joined-string form."""
    (tmp_path / "app.py").write_text("pass\n")
    validator = PolymorphicValidator(str(tmp_path))
    assert validator.stack == "python"

    runner = ScriptedRunner(monkeypatch, _venv_creator(tmp_path), ok(), ok("2 passed"), strict=True)
    validator.run_tests(target_test=("tests/a.py", "tests/b.py"))

    cmd = _pytest_command(runner)
    assert cmd[-2:] == ["tests/a.py", "tests/b.py"], (
        f"expected the two targets as separate trailing argv entries, got {cmd}"
    )
    assert "tests/a.py tests/b.py" not in cmd, "must never be joined into one string"
    assert not any(" " in arg and "tests/a.py" in arg and "tests/b.py" in arg for arg in cmd)


def test_python_run_tests_multi_target_list_form_equivalent_to_tuple(tmp_path, monkeypatch):
    """A plain list (the shape a YAML-loaded config field actually produces)
    behaves identically to a tuple - both are just "an ordered sequence of
    strings" to run_tests()."""
    (tmp_path / "app.py").write_text("pass\n")
    validator = PolymorphicValidator(str(tmp_path))

    runner = ScriptedRunner(monkeypatch, _venv_creator(tmp_path), ok(), ok("2 passed"), strict=True)
    validator.run_tests(target_test=["tests/a.py", "tests/b.py"])

    assert _pytest_command(runner)[-2:] == ["tests/a.py", "tests/b.py"]


def test_python_run_tests_single_string_target_unchanged_single_argv_entry(tmp_path, monkeypatch):
    """Existing single-target behavior remains compatible: a bare string
    still produces exactly one trailing argv entry, identical to before
    multi-target support existed."""
    (tmp_path / "app.py").write_text("pass\n")
    validator = PolymorphicValidator(str(tmp_path))

    runner = ScriptedRunner(monkeypatch, _venv_creator(tmp_path), ok(), ok("1 passed"), strict=True)
    validator.run_tests(target_test="tests/a.py")

    cmd = _pytest_command(runner)
    assert cmd[-1] == "tests/a.py"
    assert cmd.count("tests/a.py") == 1


def test_python_run_tests_multi_target_real_execution_selects_exactly_both_files(tmp_path):
    """End-to-end, unmocked proof (mirrors this file's own existing
    src-layout tests, which run real pytest rather than mocking Popen):
    two real test files, selected together via a tuple, both actually run -
    reproduces the exact 38+38=76 shape G1-R3 PREPARE calibrated against
    the real Graphify worktree, at a scale that doesn't depend on any
    specific real file's content."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_a.py").write_text(
        "def test_one():\n    assert 1 + 1 == 2\n\ndef test_two():\n    assert 2 + 2 == 4\n"
    )
    (tests_dir / "test_b.py").write_text(
        "def test_three():\n    assert 3 + 3 == 6\n"
    )
    (tests_dir / "test_unselected.py").write_text(
        "def test_never_runs():\n    assert False\n"
    )
    validator = PolymorphicValidator(str(tmp_path))

    res = validator.run_tests(target_test=("tests/test_a.py", "tests/test_b.py"))

    assert res["success"] is True, res["output"]
    assert "3 passed" in res["output"], res["output"]
    assert "test_never_runs" not in res["output"]


def test_java_run_tests_multi_target_honors_only_first_target(tmp_path, monkeypatch):
    """Disclosed, minimal-scope limitation: multi-target selection is a
    Python-stack (pytest) concept today - Java honors only the first target,
    unchanged single-target behavior for the (so far only real) case of one
    string being passed. Never crashes on a multi-element input."""
    (tmp_path / "pom.xml").write_text("<project></project>")
    validator = PolymorphicValidator(str(tmp_path))

    runner = ScriptedRunner(monkeypatch, ok("Tests run: 1"), strict=True)
    res = validator.run_tests(target_test=(
        "src/test/java/com/example/ProtocolTest.java",
        "src/test/java/com/example/OtherTest.java",
    ))

    assert res["success"] is True
    cmd = runner.commands[0]
    assert "-Dtest=ProtocolTest" in cmd
    assert not any("OtherTest" in arg for arg in cmd)


def test_ruby_run_tests_multi_target_extends_argv(tmp_path, monkeypatch):
    """rspec accepts multiple positional path args natively - same
    structural argv-extend treatment as the Python branch, not limited to
    the first target the way Java's -Dtest=/--tests single-class-name
    convention is."""
    (tmp_path / "Rakefile").write_text("")
    validator = PolymorphicValidator(str(tmp_path))
    assert validator.stack == "ruby"

    runner = ScriptedRunner(monkeypatch, ok("2 examples, 0 failures"), strict=True)
    res = validator.run_tests(target_test=["spec/a_spec.rb", "spec/b_spec.rb"])

    assert res["success"] is True
    assert runner.commands[0][-2:] == ["spec/a_spec.rb", "spec/b_spec.rb"]


def test_ruby_run_tests_reports_bundle_install_failure_without_running_rspec(tmp_path, monkeypatch):
    (tmp_path / "Gemfile").write_text("source 'https://rubygems.org'\ngem 'rspec'\n")

    validator = PolymorphicValidator(str(tmp_path))

    runner = ScriptedRunner(monkeypatch, fail(stderr="Could not find gem 'rspec'."), strict=True)
    res = validator.run_tests()

    assert res["success"] is False
    assert "bundle install" in res["output"]
    # Only the failed `bundle install` call should have been made - rspec must
    # never run against a gem environment that's known to be broken.
    assert len(runner.commands) == 1


def test_ruby_run_tests_skips_bundle_install_without_a_gemfile(tmp_path, monkeypatch):
    # Stack detection also accepts a bare Rakefile/*.gemspec with no Gemfile -
    # `bundle install` has nothing to act on in that case and must be skipped,
    # not attempted and failed.
    (tmp_path / "Rakefile").write_text("")

    validator = PolymorphicValidator(str(tmp_path))
    assert validator.stack == "ruby"

    runner = ScriptedRunner(monkeypatch, ok("0 examples, 0 failures"), strict=True)
    res = validator.run_tests()

    assert res["success"] is True, res["output"]
    assert len(runner.commands) == 1
    assert runner.commands[0][:3] == ["bundle", "exec", "rspec"]


def test_resolve_maven_classpath_runs_nothing_and_degrades_to_none_under_the_mandatory_containment(tmp_path, monkeypatch):
    """The contained counterpart of the host-only test above (census class H, deleted in S8): ``-Dmdep.outputFile`` needs a path outside the workspace mount, which a container
    cannot write, so the lookup is not wired onto the contained path - an optional recovery-tool lookup honestly returns nothing and starts no process (documented
    SEC-001-P6 Stage 2 degrade; with containment mandatory it is now the only behaviour)."""
    (tmp_path / "pom.xml").write_text("<project></project>")
    validator = PolymorphicValidator(str(tmp_path))
    runner = ScriptedRunner(monkeypatch, strict=True)
    assert validator.resolve_maven_classpath() is None
    assert not runner.calls


def test_resolve_maven_classpath_returns_none_without_pom(tmp_path):
    validator = PolymorphicValidator(str(tmp_path))
    assert validator.resolve_maven_classpath() is None


def test_resolve_maven_classpath_returns_none_on_resolution_failure(tmp_path):
    (tmp_path / "pom.xml").write_text("<project></project>")
    validator = PolymorphicValidator(str(tmp_path))
    with patch.object(
        validator, "_run_cmd_with_timeout",
        return_value={"returncode": 1, "stdout": "", "stderr": "unresolvable dependency"},
    ):
        assert validator.resolve_maven_classpath() is None


def _jar(path, entries):
    import zipfile
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name in entries:
            archive.writestr(name, b"\xca\xfe\xba\xbe")
    return path


def _listing(*rows):
    return "\nThe following files have been resolved:\n" + "".join(f"   {row}\n" for row in rows)


def _qpid_cache(tmp_path):
    """The layout run 20261217T174424-80297255 resolved (entry names of the real jars; bytes are placeholders - only ZIP names are read)."""
    cache = tmp_path / "m2"
    _jar(cache / "org/apache/qpid/qpid-broker-core/9.2.1/qpid-broker-core-9.2.1.jar",
         ["META-INF/MANIFEST.MF", "org/apache/qpid/server/SystemLauncher.class", "org/apache/qpid/server/SystemLauncher$1.class",
          "org/apache/qpid/server/model/Broker.class", "module-info.class"])
    _jar(cache / "org/apache/ignite/ignite-core/2.18.0/ignite-core-2.18.0.jar",
         ["org/apache/ignite/Ignition.class", "org/apache/ignite/configuration/IgniteConfiguration.class"])
    _jar(cache / "org/junit/jupiter/junit-jupiter-api/5.10.0/junit-jupiter-api-5.10.0.jar", ["org/junit/jupiter/api/Test.class"])
    listing = _listing(
        "org.apache.qpid:qpid-broker-core:jar:9.2.1:compile:/kriya/cache/m2/org/apache/qpid/qpid-broker-core/9.2.1/qpid-broker-core-9.2.1.jar"
        " -- module qpid.broker.core (auto)",
        "org.apache.ignite:ignite-core:jar:2.18.0:compile:/kriya/cache/m2/org/apache/ignite/ignite-core/2.18.0/ignite-core-2.18.0.jar",
        "org.junit.jupiter:junit-jupiter-api:jar:5.10.0:test:/kriya/cache/m2/org/junit/jupiter/junit-jupiter-api/5.10.0/junit-jupiter-api-5.10.0.jar",
    )
    return cache, listing


def _index(tmp_path, listing=None, cache=None):
    from kriya.tools.classpath_index import build_class_index
    default_cache, default_listing = _qpid_cache(tmp_path)
    return build_class_index([listing if listing is not None else default_listing], cache_dir=str(cache or default_cache),
                             container_root="/kriya/cache/m2", bound_descriptors={"pom.xml": "d"})


def test_adaptive_dependency_api_the_wrong_package_finds_the_real_class(tmp_path):
    """ADAPTIVE-DEPENDENCY-API-001 (live run 80297255 s8): the guessed org.apache.qpid.broker.SystemLauncher answers with the one real class."""
    from kriya.tools.classpath_index import describe_class_lookup
    index = _index(tmp_path)
    assert not index.incomplete and len(index.artifacts) == 3
    text = describe_class_lookup(index, "org.apache.qpid.broker.SystemLauncher")
    assert "is NOT on" in text and "org.apache.qpid.server.SystemLauncher (org.apache.qpid:qpid-broker-core:9.2.1, scope compile)" in text
    found = describe_class_lookup(index, "org.apache.qpid.server.SystemLauncher")
    assert found.startswith("'org.apache.qpid.server.SystemLauncher' IS on") and "qpid-broker-core:9.2.1 (scope compile)" in found
    assert "SystemLauncher$1" not in str(index.classes) and "module-info" not in str(index.classes)    # nested / module entries are not classes to import


def test_adaptive_dependency_api_missing_and_ambiguous_names_are_never_resolved_by_guess(tmp_path):
    from kriya.tools.classpath_index import describe_class_lookup
    cache, listing = _qpid_cache(tmp_path)
    _jar(cache / "com/other/broker/1.0/broker-1.0.jar", ["com/other/server/SystemLauncher.class"])
    listing += "   com.other:broker:jar:1.0:compile:/kriya/cache/m2/com/other/broker/1.0/broker-1.0.jar\n"
    index = _index(tmp_path, listing, cache)
    ambiguous = describe_class_lookup(index, "org.apache.qpid.broker.SystemLauncher")
    assert "2 classes named SystemLauncher" in ambiguous and "does not choose" in ambiguous
    assert "com.other.server.SystemLauncher" in ambiguous and "org.apache.qpid.server.SystemLauncher" in ambiguous
    missing = describe_class_lookup(index, "com.example.NoSuchThing")
    assert "no class named NoSuchThing is" in missing and "INCOMPLETE" not in missing


def test_adaptive_dependency_api_malformed_oversized_and_escaping_archives_fail_safe(tmp_path, monkeypatch):
    """A bad archive is skipped and NAMED; the index then never claims a class is absent."""
    import kriya.tools.classpath_index as ci
    cache, listing = _qpid_cache(tmp_path)
    bad = cache / "x/bad/1/bad-1.jar"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"not a zip at all")
    listing += "   x:bad:jar:1:compile:/kriya/cache/m2/x/bad/1/bad-1.jar\n"
    listing += "   x:escape:jar:1:compile:/kriya/cache/m2/../../../etc/passwd.jar\n"
    listing += "   garbage line that is not a coordinate\n"
    index = _index(tmp_path, listing, cache)
    reasons = " | ".join(index.incomplete)
    assert "x:bad:1: not a readable jar (BadZipFile)" in reasons and "x:escape:1: its jar is not in this build's dependency layer" in reasons
    assert "listing line(s) not understood" in reasons
    assert "org.apache.qpid.server.SystemLauncher" in index.classes                     # the good jars are still indexed
    assert "INCOMPLETE" in ci.describe_class_lookup(index, "com.example.NoSuchThing")   # absence is no longer claimed
    unresolved = "[ERROR] /kriya/workspace/A.java:[9,9] cannot find symbol\n  symbol:   class Brokerz\n"
    assert ci.compile_classpath_note(index, unresolved, str(tmp_path)) == ""              # nor in the compile note
    monkeypatch.setattr(ci, "MAX_JAR_BYTES", 10)
    monkeypatch.setattr(ci, "MAX_ENTRIES_PER_JAR", 1)
    capped = _index(tmp_path / "capped")
    assert not capped.classes and all("over the 10 limit" in r for r in capped.incomplete)
    monkeypatch.setattr(ci, "MAX_JAR_BYTES", 256 * 1024 * 1024)
    capped = _index(tmp_path / "entries")
    assert any("archive entries over the 1 limit" in r for r in capped.incomplete)


def test_adaptive_dependency_api_compile_note_is_grounded_by_the_index_and_the_source_line(tmp_path):
    from kriya.tools.classpath_index import compile_classpath_note
    index = _index(tmp_path)
    work = tmp_path / "wt"
    (work / "src/main/java/com/example").mkdir(parents=True)
    (work / "src/main/java/com/example/MainApplication.java").write_text(
        "package com.example;\n\nimport org.apache.qpid.broker.SystemLauncher;\nimport org.junit.jupiter.api.Test;\n")
    output = ("[ERROR] /kriya/workspace/src/main/java/com/example/MainApplication.java:[3,30] package org.apache.qpid.broker does not exist\n"
              "[ERROR] /kriya/workspace/src/main/java/com/example/MainApplication.java:[4,32] package org.junit.jupiter.api does not exist\n"
              "[ERROR] /kriya/workspace/src/main/java/com/example/MainApplication.java:[57,13] cannot find symbol\n"
              "  symbol:   variable SystemLauncher\n"
              "[ERROR] /kriya/workspace/src/main/java/com/example/MainApplication.java:[90,9] cannot find symbol\n"
              "  symbol:   class Brokerz\n"
              "[ERROR] /kriya/workspace/src/main/java/com/example/MainApplication.java:[130,43] incompatible types: java.lang.Object cannot be "
              "converted to com.example.Protocol\n")
    note = compile_classpath_note(index, output, str(work))
    assert "- SystemLauncher: on this build's classpath as org.apache.qpid.server.SystemLauncher" in note
    assert "- Test: only in TEST scope" in note and "not visible to MainApplication.java under src/main" in note
    assert "- Brokerz: no class of that name is on this build's resolved classpath" in note
    assert note.count("SystemLauncher:") == 1 and "Protocol" not in note                 # one line per name; other errors untouched
    assert compile_classpath_note(index, output.replace("/kriya/workspace/", "/elsewhere/"), str(work)).count("- SystemLauncher:") == 1  # cannot-find still grounds


def test_adaptive_dependency_api_the_validator_answers_only_while_the_build_files_are_unchanged(tmp_path, monkeypatch):
    """The index of the last indexed check is bound to the build-descriptor bytes it ran on; a changed POM drops it (no stale answer)."""
    from kriya.tools.classpath_index import build_descriptor_digests
    (tmp_path / "pom.xml").write_text("<project/>")
    validator = PolymorphicValidator(str(tmp_path))
    assert validator.inspect_external_class("org.apache.qpid.server.SystemLauncher") is None          # no indexed check yet
    index = _index(tmp_path / "x")
    index.bound_descriptors = build_descriptor_digests(str(tmp_path))
    validator.dependency_class_index = index
    assert "IS on" in validator.inspect_external_class("org.apache.qpid.server.SystemLauncher")
    (tmp_path / "pom.xml").write_text("<project><!-- changed --></project>")
    assert validator.inspect_external_class("org.apache.qpid.server.SystemLauncher") is None
    assert validator.dependency_class_index is None
    validator.dependency_class_index = index
    validator.reset_dependency_class_index()
    assert validator.dependency_class_index is None


def test_adaptive_dependency_api_the_check_lists_dependencies_in_the_same_invocation_and_indexes_inside_the_gate(tmp_path, monkeypatch):
    """The indexed check adds the pinned dependency:list goals after clean and before the build, and indexes before the gate scope closes; the
    plain compile gate is unchanged. The listing a failed build never wrote leaves NO index (never the previous one)."""
    from kriya.tools.classpath_index import MAVEN_DEPENDENCY_LIST_GOALS
    (tmp_path / "pom.xml").write_text("<project/>")
    (tmp_path / "src/main/java").mkdir(parents=True)
    (tmp_path / "src/main/java/A.java").write_text("class A {}")
    validator = PolymorphicValidator(str(tmp_path))
    seen = []

    def fake_mvn(goals, cwd, **_kw):
        seen.append((list(goals), validator._gate_caches is not None))
        return {"returncode": 1, "stdout": "[ERROR] boom", "stderr": ""}

    indexed = []
    monkeypatch.setattr(validator, "_run_maven_cmd", fake_mvn)
    monkeypatch.setattr(validator, "index_dependency_classpath", lambda root: indexed.append((root, validator._gate_caches is not None)))
    validator.dependency_class_index = object()
    validator.run_compile_check(["src/main/java/A.java"], index_classpath=True)
    validator.run_compile_check(["src/main/java/A.java"])
    assert seen[0][0][:1 + len(MAVEN_DEPENDENCY_LIST_GOALS)] == ["clean", *MAVEN_DEPENDENCY_LIST_GOALS] and seen[0][0][1 + len(MAVEN_DEPENDENCY_LIST_GOALS)] == "compile"
    assert seen[1][0][:2] == ["clean", "compile"] and not any("dependency-plugin" in g for g in seen[1][0])
    assert len(indexed) == 1 and indexed[0][1] is True                       # indexed once, while the scope (and its layer) was still open
    assert validator.dependency_class_index is None                           # the stale object was dropped before the build ran


def test_java_compile_check_enables_rawtypes_unchecked_lint_flags(tmp_path, monkeypatch):
    """javac's default one-line "uses unchecked or unsafe operations" summary
    carries no file:line location at all - useless for pointing a retry at the
    actual mistake. showWarnings + compilerArgument are standard, portable
    maven-compiler-plugin CLI properties that turn on full -Xlint:rawtypes,
    unchecked diagnostics with real locations, no target pom.xml cooperation
    needed. Confirmed live as directly relevant: a raw-type cache access
    mistake (`ignite.cache(name)` used without generics) causes a later
    "incompatible types" hard error - the rawtypes warning names the exact
    same root cause precisely, for free, once these flags are on."""
    (tmp_path / "pom.xml").write_text("<project></project>")
    (tmp_path / "App.java").write_text("class App {}")

    validator = PolymorphicValidator(str(tmp_path))

    runner = ScriptedRunner(monkeypatch, _maven_writes("target/classes/App.class"))
    res = validator.run_compile_check(["App.java"])

    assert res["success"] is True
    compile_cmds = [cmd for cmd in runner.commands if "compile" in cmd]
    assert compile_cmds, runner.commands
    assert "-Dmaven.compiler.showWarnings=true" in compile_cmds[-1]
    assert "-Dmaven.compiler.compilerArgument=-Xlint:rawtypes,unchecked" in compile_cmds[-1]

def test_java_compile_check_catches_maven_false_positive_when_nothing_actually_compiled(tmp_path, monkeypatch):
    """Regression test for a real live incident, 2026-08-22
    (ignite_qpid_protocol milestone 3/4): Maven's default sourceDirectory
    (src/main/java) covered none of this project's actual .java files (they
    lived at the workspace root), so `mvn clean compile` found zero source
    files and reported success anyway - "nothing to compile" isn't a build
    error to Maven. target/classes stayed empty, and the real failure only
    surfaced downstream, at RUNTIME, as a confusing "Could not find or load
    main class". Confirms run_compile_check no longer trusts returncode 0
    unconditionally when it knows about real .java files but finds no
    compiled output for any of them."""
    (tmp_path / "pom.xml").write_text("<project></project>")
    (tmp_path / "App.java").write_text("class App {}")
    # Deliberately no target/classes directory at all - the real incident's
    # exact condition (Maven never actually compiled anything).

    validator = PolymorphicValidator(str(tmp_path))
    ScriptedRunner(monkeypatch, ok("BUILD SUCCESS"))
    res = validator.run_compile_check(["App.java"])

    assert res["success"] is False
    assert "zero .class files" in res["output"]
    assert "sourceDirectory" in res["output"]

def test_java_compile_check_trusts_maven_success_when_something_really_compiled(tmp_path, monkeypatch):
    """Sibling of the false-positive regression above: a real compile that
    actually produced .class output must still be trusted as success -
    this check should only catch the "nothing was ever compiled" case."""
    (tmp_path / "pom.xml").write_text("<project></project>")
    (tmp_path / "App.java").write_text("class App {}")

    validator = PolymorphicValidator(str(tmp_path))
    ScriptedRunner(monkeypatch, _maven_writes("target/classes/App.class"))
    res = validator.run_compile_check(["App.java"])

    assert res["success"] is True


# --- Maven multi-module reactor compile-check (P7 production-validation, 2026-09-07) -----
# Live incident: a genuine Maven reactor (root pom.xml packaging=pom,
# <modules>core, repository, api</modules>) had Maven correctly report BUILD
# SUCCESS while the single-module check above rejected every one of 16
# attempts identically - it always looked for <workspace>/target/classes,
# which a pom-packaged aggregator root never produces (each module compiles
# into its OWN <module>/target/classes). Bounded audit of the rest of this
# file's Java/Maven path (run_tests, run_pom_validate, resolve_maven_
# classpath, _has_any_java_file, stack detection) found no other root-
# relative single-module assumption - this was the only one.

_REACTOR_POM = """<project>
  <packaging>pom</packaging>
  <modules>
    <module>core</module>
    <module>repository</module>
    <module>api</module>
  </modules>
</project>"""


def test_get_pom_reactor_modules_parses_real_declared_modules(tmp_path):
    (tmp_path / "pom.xml").write_text(_REACTOR_POM)
    assert get_pom_reactor_modules(str(tmp_path / "pom.xml")) == ["core", "repository", "api"]


def test_get_pom_reactor_modules_empty_for_genuinely_single_module_pom(tmp_path):
    """The exact minimal pom.xml the sibling single-module tests above
    already use - ties this fix's own "single-module is completely
    unaffected" claim directly to the pre-existing regression coverage."""
    (tmp_path / "pom.xml").write_text("<project></project>")
    assert get_pom_reactor_modules(str(tmp_path / "pom.xml")) == []


def test_reactor_compile_check_succeeds_when_owning_modules_have_real_classes(tmp_path, monkeypatch):
    """(1) The exact P7 reproduction shape: root pom.xml declares a real
    reactor; both candidate .java files' owning modules (core, repository)
    have real .class output in their OWN target/classes; the aggregator
    root's own target/classes never exists at all (packaging=pom - a real
    Maven aggregator produces nothing there) - must succeed."""
    (tmp_path / "pom.xml").write_text(_REACTOR_POM)
    assert not (tmp_path / "target").exists()  # (7) aggregator root has none - still valid

    validator = PolymorphicValidator(str(tmp_path))
    ScriptedRunner(monkeypatch, _maven_writes("core/target/classes/UserService.class", "repository/target/classes/UserServiceImpl.class"))
    res = validator.run_compile_check([
        "core/src/main/java/com/narendra/app/core/ports/UserService.java",
        "repository/src/main/java/com/narendra/app/serviceImpl/UserServiceImpl.java",
    ])

    assert res["success"] is True


def test_reactor_compile_check_fails_when_owning_module_produced_no_classes(tmp_path, monkeypatch):
    """(3) Maven reports success, but the module that actually owns the
    candidate .java file produced zero .class files - the real live
    failure this fix exists to correctly diagnose (rather than falsely
    accept OR falsely reject) - must fail, and name the real module."""
    (tmp_path / "pom.xml").write_text(_REACTOR_POM)
    # repository/target/classes deliberately does not exist at all.

    validator = PolymorphicValidator(str(tmp_path))
    ScriptedRunner(monkeypatch, ok("BUILD SUCCESS"))
    res = validator.run_compile_check([
        "repository/src/main/java/com/narendra/app/serviceImpl/UserServiceImpl.java",
    ])

    assert res["success"] is False
    assert "repository" in res["output"]
    assert "target/classes" in res["output"]


def test_reactor_compile_check_scans_every_owning_module_not_just_the_first(tmp_path, monkeypatch):
    """Candidates span TWO reactor modules (the real P7 shape - it modifies
    Java in both core and repository): core produced real output,
    repository did not. Must not stop after finding the first owning
    module's bytecode - the loop has to keep checking every distinct
    owning module and report exactly the one that's actually missing, not
    just whichever it happens to see first, and not the one that's fine."""
    (tmp_path / "core" / "target" / "classes").mkdir(parents=True)
    (tmp_path / "core" / "target" / "classes" / "A.class").write_bytes(b"")
    # repository/target/classes deliberately does not exist.

    validator = PolymorphicValidator(str(tmp_path))
    missing = validator._java_reactor_modules_missing_compiled_output(
        [
            "core/src/main/java/com/narendra/app/core/A.java",
            "repository/src/main/java/com/narendra/app/serviceImpl/B.java",
        ],
        ["core", "repository", "api"],
    )

    assert missing == ["repository"]

    (tmp_path / "pom.xml").write_text(_REACTOR_POM)
    ScriptedRunner(monkeypatch, _maven_writes("core/target/classes/A.class"))     # the contained build runs in the gate view: it is where the classes appear
    res = validator.run_compile_check([
        "core/src/main/java/com/narendra/app/core/A.java",
        "repository/src/main/java/com/narendra/app/serviceImpl/B.java",
    ])
    assert res["success"] is False
    assert "repository" in res["output"]


def test_reactor_compile_check_stale_unrelated_module_classes_do_not_grant_false_success(tmp_path, monkeypatch):
    """(4) core has real, stale .class output; repository (the module that
    actually owns the ONLY candidate file) has none - the fix must not be
    satisfiable by ANY declared module having classes, only the module(s)
    that genuinely own a candidate in this change set."""
    (tmp_path / "pom.xml").write_text(_REACTOR_POM)
    # repository/target/classes deliberately does not exist.

    validator = PolymorphicValidator(str(tmp_path))
    ScriptedRunner(monkeypatch, _maven_writes("core/target/classes/Unrelated.class"))   # core's output exists in the view the build ran in; repository's does not
    res = validator.run_compile_check([
        "repository/src/main/java/com/narendra/app/serviceImpl/UserServiceImpl.java",
    ])

    assert res["success"] is False
    assert "repository" in res["output"]


def test_reactor_compile_check_does_not_require_every_module_to_produce_classes(tmp_path, monkeypatch):
    """(2)/(7) A module (api) that owns NO candidate file in this change
    set must never be required to have compiled output - api has no
    target/classes at all here, and is correctly never mentioned, because
    only core (which owns the one real candidate) is checked."""
    (tmp_path / "pom.xml").write_text(_REACTOR_POM)
    # repository/ and api/ have no target/classes at all, and own no candidate.

    validator = PolymorphicValidator(str(tmp_path))
    ScriptedRunner(monkeypatch, _maven_writes("core/target/classes/Foo.class"))
    res = validator.run_compile_check(["core/src/main/java/com/narendra/app/core/Foo.java"])

    assert res["success"] is True


def test_reactor_compile_check_maven_failure_still_fails(tmp_path, monkeypatch):
    """(5) A genuine Maven compile failure (non-zero exit) must still be a
    failure for a reactor exactly as it already is for a single-module
    project - the reactor-awareness only changes how a returncode==0
    result is double-checked, never bypasses a real Maven-reported error."""
    (tmp_path / "pom.xml").write_text(_REACTOR_POM)

    validator = PolymorphicValidator(str(tmp_path))
    ScriptedRunner(monkeypatch, fail(stderr="COMPILATION ERROR"))
    res = validator.run_compile_check([
        "repository/src/main/java/com/narendra/app/serviceImpl/UserServiceImpl.java",
    ])

    assert res["success"] is False
    assert "COMPILATION ERROR" in res["output"]



# --- MAVEN-COMPILE-GATE-SCOPE-001 (owner GO 2026-11-21): the compile gate builds the modules that own the change -----------------------------------------
# MEASURED in Brownfield B1 run 20261121T063131-85d8552d (attempt 10, sealed gate output): the whole-reactor `mvn clean compile` built the candidate's module
# and its neighbours, then failed in an untouched module that cannot build below `package`; the gate had no verdict and the run stopped. The scripted Maven
# below answers exactly that way unless it is asked for the owning module only.
_SCOPED_REACTOR_POM = """<project><modelVersion>4.0.0</modelVersion><groupId>g</groupId><artifactId>root</artifactId><version>1</version>
  <packaging>pom</packaging>
  <modules><module>util</module><module>impl</module><module>transport-jdk</module></modules>
</project>"""
_MDEP_98 = ("[INFO] --- dependency:3.11.0:unpack-dependencies (java8) @ transport-jdk ---\n[INFO] BUILD FAILURE\n"
            "[ERROR] Failed to execute goal org.apache.maven.plugins:maven-dependency-plugin:3.11.0:unpack-dependencies (java8) on project transport-jdk: "
            "Artifact has not been packaged yet. When used on reactor artifact, unpack should be executed after packaging: see MDEP-98. -> [Help 1]\n"
            "[ERROR]   mvn <args> -rf :transport-jdk")
_UTIL_SOURCE = "util/src/main/java/org/x/Parser.java"


def _scoped_reactor(root, *extra_poms):
    (root / "pom.xml").write_text(_SCOPED_REACTOR_POM)
    for module in ("util", "impl", "transport-jdk", *extra_poms):
        (root / module).mkdir(parents=True, exist_ok=True)
        (root / module / "pom.xml").write_text(f"<project><modelVersion>4.0.0</modelVersion><artifactId>{module.replace('/', '-')}</artifactId></project>")
    return PolymorphicValidator(str(root))


def _reactor_maven(compile_error=False):
    """A Maven that builds what it is asked for: a `-pl` selection builds those modules (writing their classes, or printing a located compiler error),
    the whole reactor fails in transport-jdk the way run 3's did. Every other process call (probes) succeeds."""
    def run(cmd, cwd):
        if "mvn" not in [os.path.basename(part) for part in cmd]:
            return ok()
        if "-pl" not in cmd:
            return fail(stdout=_MDEP_98)
        if compile_error:
            return fail(stdout=f"[ERROR] COMPILATION ERROR :\n[ERROR] /kriya/workspace/{_UTIL_SOURCE}:[3,17] cannot find symbol\n[INFO] BUILD FAILURE")
        for module in cmd[cmd.index("-pl") + 1].split(","):
            path = os.path.join(cwd, module, "target", "classes", "org", "x", "Parser.class")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "wb").close()
        return ok("BUILD SUCCESS")
    return run


def _maven_commands(runner):
    return [cmd for cmd in runner.commands if "mvn" in [os.path.basename(part) for part in cmd]]


def test_compile_gate_builds_only_the_owning_module_so_an_untouched_unbuildable_module_cannot_stop_it(tmp_path, monkeypatch):
    validator = _scoped_reactor(tmp_path)
    runner = ScriptedRunner(monkeypatch, *([_reactor_maven()] * 8))
    res = validator.run_compile_check([_UTIL_SOURCE])
    commands = _maven_commands(runner)
    assert commands, "Maven itself must have been asked to compile"
    built = commands[-1]
    assert built[built.index("-pl") + 1] == "util" and "-am" in built and "clean" in built and "compile" in built
    assert res["success"] is True and "environment_reason_code" not in res
    assert "-pl util -am" in res["output"] and "no other reactor module was compiled by this gate" in res["output"]


def test_compile_gate_scoped_to_the_owning_module_still_convicts_a_real_compile_error_there(tmp_path, monkeypatch):
    validator = _scoped_reactor(tmp_path)
    runner = ScriptedRunner(monkeypatch, *([_reactor_maven(compile_error=True)] * 8))
    res = validator.run_compile_check([_UTIL_SOURCE])
    assert "-pl" in _maven_commands(runner)[-1]
    assert res["success"] is False and "environment_reason_code" not in res and res["output"].startswith("Maven compilation failed:")
    assert "cannot find symbol" in res["output"]


@pytest.mark.parametrize("changed, extra_poms, reason", [
    (["util/pom.xml"], (), "a build file changed"),
    (["src/main/java/Root.java"], (), "root project"),
    (["util/sub/src/main/java/X.java"], ("util/sub",), "does not declare as a module"),
], ids=["pom-changed", "root-project-file", "nested-undeclared-module"])
def test_compile_gate_keeps_the_whole_reactor_and_says_so_when_ownership_is_not_proven(tmp_path, monkeypatch, changed, extra_poms, reason):
    validator = _scoped_reactor(tmp_path, *extra_poms)
    runner = ScriptedRunner(monkeypatch, *([_reactor_maven()] * 8))
    res = validator.run_compile_check(changed)
    assert all("-pl" not in cmd for cmd in _maven_commands(runner)), "unproven ownership must never select modules"
    assert res["success"] is False and res.get("environment_reason_code")   # the whole reactor still fails in transport-jdk: no verdict, never a pass
    assert "the whole reactor (the owning modules were not resolved:" in res["output"] and reason in res["output"]


def test_runtime_prerequisite_compile_keeps_the_whole_project_build(tmp_path, monkeypatch):
    """The D3 runtime prerequisite asks for the whole build (with or without a run deadline) and must rebuild every module an entrypoint may come from:
    it is never scoped. The flag does not outlive the call: the next ordinary gate is scoped again."""
    validator = _scoped_reactor(tmp_path)
    runner = ScriptedRunner(monkeypatch, *([_reactor_maven()] * 16))
    validator.run_compile_check([_UTIL_SOURCE], whole_build=True)
    validator.run_compile_check([_UTIL_SOURCE], deadline=time.time() + 600, whole_build=True)
    assert _maven_commands(runner) and all("-pl" not in cmd for cmd in _maven_commands(runner))
    assert validator.compile_whole_build is False
    assert validator.run_compile_check([_UTIL_SOURCE])["success"] is True and "-pl" in _maven_commands(runner)[-1]


def test_maven_compile_selection_resolves_only_declared_plain_modules(tmp_path):
    # imported here, not at module level: the helper is new (MAVEN-COMPILE-GATE-SCOPE-001), so a first-red run on the old revision fails only this test
    from kriya.tools.validate import maven_compile_selection

    _scoped_reactor(tmp_path)
    assert maven_compile_selection(str(tmp_path), ["impl/src/main/java/A.java", _UTIL_SOURCE, "util/src/main/resources/x.properties"]) == (("impl", "util"), None)
    single = tmp_path / "single"
    single.mkdir()
    (single / "pom.xml").write_text("<project></project>")
    assert maven_compile_selection(str(single), ["src/main/java/A.java"]) == ((), None)
    (tmp_path / "pom.xml").write_text(_SCOPED_REACTOR_POM.replace("<module>impl</module>", "<module>!impl</module>"))
    modules, reason = maven_compile_selection(str(tmp_path), [_UTIL_SOURCE])
    assert modules == () and "not a plain relative path" in reason
    (tmp_path / "pom.xml").write_text(_SCOPED_REACTOR_POM)
    for path in ("/abs/Elsewhere.java", "util/../impl/A.java", "./util/A.java"):
        modules, reason = maven_compile_selection(str(tmp_path), [_UTIL_SOURCE, path])
        assert modules == () and "not a plain workspace-relative path" in reason, path



# --- MAVEN-REGRESSION-FAE-001 (owner GO 2026-11-21): the full-regression comparison runs `mvn test -fae`, baseline and candidate alike ------------------
# MEASURED (B1 runs 2 and 3): the whole-reactor `mvn test` stopped at the first module with a failing test (transport-apache, a test that needs the
# network) and skipped every later module, PRE and POST - so a candidate that broke a later module's compilation could not be seen by the comparison.
# The scripted Maven below models a two-module reactor: mod-a has one unrelated failing test (in PRE and POST); mod-b comes after it and depends on nothing.
_FAE_REACTOR_POM = """<project><modelVersion>4.0.0</modelVersion><groupId>g</groupId><artifactId>root</artifactId><version>1</version>
  <packaging>pom</packaging><modules><module>mod-a</module><module>mod-b</module></modules></project>"""
_A_RESULTS = ("[INFO] --- surefire:3.5.2:test (default-test) @ mod-a ---\n[INFO] Results:\n[INFO] \n[ERROR] Failures: \n"
              "[ERROR]   ATest.network:12 UnknownHost repo.example.org\n[INFO] \n[ERROR] Tests run: 3, Failures: 1, Errors: 0, Skipped: 0\n")
_B_RESULTS = "[INFO] --- surefire:3.5.2:test (default-test) @ mod-b ---\n[INFO] Results:\n[INFO] \n[INFO] Tests run: 4, Failures: 0, Errors: 0, Skipped: 0\n"
_B_LOCATED_ERROR = ("[ERROR] COMPILATION ERROR : \n[ERROR] /kriya/workspace/mod-b/src/main/java/b/B.java:[3,9] cannot find symbol\n"
                    "[ERROR] Failed to execute goal org.apache.maven.plugins:maven-compiler-plugin:3.13.0:compile (default-compile) on project mod-b\n")
_B_UNLOCATED_ERROR = ("[ERROR] Failed to execute goal org.apache.maven.plugins:maven-compiler-plugin:3.13.0:compile (default-compile) on project mod-b: "
                      "Fatal error compiling\n")


def _fae_maven(b_state):
    """`b_state`: what mod-b does when Maven reaches it - "passes", "located" (a candidate compile error with a file and line) or "unlocated"."""
    calls = []

    def run(_validator, goals, cwd, timeout=300, **_kwargs):
        calls.append(list(goals))
        if "test" not in goals:          # the failed-run phase diagnostics (`compile`, `test-compile`): not what this proof judges
            return {"returncode": 0, "stdout": "BUILD SUCCESS", "stderr": ""}
        if "-fae" not in goals:          # the old command: Maven stops at mod-a and never builds mod-b
            out = _A_RESULTS + "[INFO] mod-b .............................................. SKIPPED\n[INFO] BUILD FAILURE\n"
        else:                            # fail at end: mod-b does not depend on mod-a, so Maven still builds and tests it
            out = _A_RESULTS + {"passes": _B_RESULTS, "located": _B_LOCATED_ERROR, "unlocated": _B_UNLOCATED_ERROR}[b_state] + "[INFO] BUILD FAILURE\n"
        return {"returncode": 1, "stdout": out, "stderr": ""}
    return run, calls


def _fae_workspace(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / "pom.xml").write_text(_FAE_REACTOR_POM)
    for module in ("mod-a", "mod-b"):
        (root / module).mkdir(exist_ok=True)
        (root / module / "pom.xml").write_text(f"<project><modelVersion>4.0.0</modelVersion><artifactId>{module}</artifactId></project>")
    return PolymorphicValidator(str(root))


def _regression_delta(tmp_path, b_state, *, regression_comparison=True):
    """PRE through the real baseline capture (`capture_brownfield_baselines`, policy required), POST through the real validator, judged by the
    real comparison authority (`classify_baseline_delta`). Returns (delta, Maven goal lists PRE, POST)."""
    pre_run, pre_calls = _fae_maven("passes")
    validator = _fae_workspace(tmp_path / "pre")
    with patch.object(PolymorphicValidator, "_run_maven_cmd", new=pre_run):
        capture = capture_brownfield_baselines(
            run_id="pre", target_test=None, full_regression_policy="required", compute_revision=lambda: "rev",
            run_validator=lambda target: validator.run_tests(regression_comparison=regression_comparison) if target is None else None)
    assert capture.full_regression.status == "captured" and capture.hard_stop_reason is None
    post_run, post_calls = _fae_maven(b_state)
    candidate = _fae_workspace(tmp_path / "post")
    with patch.object(PolymorphicValidator, "_run_maven_cmd", new=post_run):
        post = build_validation_outcome(candidate.run_tests(regression_comparison=regression_comparison))
    return classify_baseline_delta(capture.full_regression, post), pre_calls, post_calls


def test_regression_comparison_runs_fail_at_end_and_a_new_compile_error_in_a_later_module_blocks(tmp_path):
    delta, pre_calls, post_calls = _regression_delta(tmp_path, "located")
    assert ["test", "-fae"] in pre_calls and ["test", "-fae"] in post_calls, "baseline and candidate run the same fail-at-end command"
    assert delta.blocking, "a candidate that breaks mod-b must not pass the regression comparison"
    assert delta.level1.classification is DeltaClassification.CHANGED_FAILURE and "aggregate_count_drop" in delta.blocking_reasons


def test_regression_comparison_an_unchanged_candidate_is_no_new_regression(tmp_path):
    delta, _pre, _post = _regression_delta(tmp_path, "passes")
    assert not delta.blocking and delta.level1.classification is DeltaClassification.PRE_EXISTING_FAILURE


def test_regression_comparison_an_unlocated_compile_failure_in_a_later_module_still_blocks(tmp_path):
    delta, _pre, _post = _regression_delta(tmp_path, "unlocated")
    assert delta.blocking and delta.level1.classification is DeltaClassification.CHANGED_FAILURE


def test_without_fail_at_end_the_broken_later_module_is_invisible_to_the_comparison(tmp_path):
    """The gap this closes, as a control: the old command never builds mod-b, so the same broken candidate compares as pre-existing."""
    delta, pre_calls, post_calls = _regression_delta(tmp_path, "located", regression_comparison=False)
    assert all("-fae" not in goals for goals in pre_calls + post_calls)
    assert not delta.blocking and delta.level1.classification is DeltaClassification.PRE_EXISTING_FAILURE


def test_targeted_module_and_ordinary_suite_runs_never_get_fail_at_end(tmp_path):
    validator = _fae_workspace(tmp_path)
    run, calls = _fae_maven("passes")
    with patch.object(PolymorphicValidator, "_run_maven_cmd", new=run):
        validator.run_tests()
        validator.run_tests("mod-b/src/test/java/b/BTest.java", regression_comparison=True)
        validator.run_tests("mod-b/src/test/java/b/BTest.java", module="mod-b", regression_comparison=True)
    test_runs = [goals for goals in calls if "test" in goals]
    assert test_runs[0] == ["test"] and len(test_runs) == 3 and all("-fae" not in goals for goals in test_runs)


def test_other_build_systems_ignore_the_regression_comparison(tmp_path):
    """Gradle has no regression-comparison form: the same whole-suite call as always (the Python/pip path never reads the keyword)."""
    from kriya.capabilities import GRADLE

    (tmp_path / "build.gradle").write_text("plugins { id 'java' }\n")
    source = tmp_path / "src" / "main" / "java" / "App.java"
    source.parent.mkdir(parents=True)
    source.write_text("class App {}\n")
    seen = []
    with patch.object(type(GRADLE), "run_tests", new=lambda self, v, test_class, **kw: seen.append((test_class, kw)) or {"success": True, "output": ""}):
        validator = PolymorphicValidator(str(tmp_path))
        assert validator.stack == "java"
        validator.run_tests(regression_comparison=True)
    assert seen == [(None, {})]


def test_a_baseline_recorded_under_the_earlier_command_identity_is_refused_and_captured_again():
    from kriya.workflow.validation_baseline import (
        COMMAND_IDENTITY_CHANGED,
        FULL_REGRESSION_COMMAND_IDENTITY,
        TARGETED_COMMAND_IDENTITY,
        ValidationInvocation,
        capture_brownfield_baselines,
        capture_validation_baseline,
    )

    old = capture_validation_baseline(
        workspace_revision="rev", run_id="earlier", raw_result={"success": True, "output": "[INFO] BUILD SUCCESS"},
        invocation=ValidationInvocation(command_identity=TARGETED_COMMAND_IDENTITY, selection_identity="full_suite")).to_dict()
    calls = []

    def run_validator(target):
        calls.append(target)
        return {"success": True, "output": "[INFO] BUILD SUCCESS"}

    for source, kwargs in (("resume", {"resume_baseline_full_regression": old}), ("prior_full_suite", {"prior_full_regression": old})):
        result = capture_brownfield_baselines(run_id="now", target_test=None, full_regression_policy="required", run_validator=run_validator,
                                              compute_revision=lambda: "rev", **kwargs)
        assert result.full_regression_source == "captured" and result.reuse_rejections == (f"{COMMAND_IDENTITY_CHANGED}:{source}",)
        assert result.full_regression.invocation.command_identity == FULL_REGRESSION_COMMAND_IDENTITY
    assert calls == [None, None]
    reused = capture_brownfield_baselines(run_id="now", target_test=None, full_regression_policy="required", run_validator=run_validator,
                                          compute_revision=lambda: "rev", resume_baseline_full_regression=result.full_regression.to_dict())
    assert reused.full_regression_source == "resume" and reused.reuse_rejections == () and calls == [None, None]


def test_the_suites_judged_against_the_baseline_ask_for_the_regression_comparison():
    """The candidate, verification-only and terminal suites run the regression-comparison command exactly when a captured full-regression
    baseline judges them; the full-suite baseline capture always does (the call sites)."""
    import ast
    import asyncio
    from types import SimpleNamespace

    from kriya.workflow import gate_orchestrator
    from kriya.workflow.verification_coordinator import VerificationCoordinator, VerificationRequest

    class Suite:
        def __init__(self):
            self.calls = []

        def run_tests(self, **kwargs):
            self.calls.append(kwargs)
            return {"success": True, "output": "ok"}

    captured = SimpleNamespace(validation_baseline_full_regression=SimpleNamespace(status="captured", outcome=object()))
    indeterminate = SimpleNamespace(validation_baseline_full_regression=SimpleNamespace(status="baseline_indeterminate", outcome=None))
    none = SimpleNamespace(validation_baseline_full_regression=None)
    suite = Suite()
    for state in (captured, indeterminate, none):
        gate_orchestrator._run_judged_suite(state, suite)
    assert suite.calls == [{"regression_comparison": True}, {}, {}]
    for flag in (True, False):
        suite = Suite()
        asyncio.run(VerificationCoordinator(suite, record_gate_outcome=lambda outcome: None, run_runtime_verification=lambda: None,
                                            regression_comparison=flag).verify(VerificationRequest(
            required_verification=[{"type": "tool", "tool_name": "test", "description": "test"}], known_files=[], attempt_number=1)))
        assert suite.calls == ([{"regression_comparison": True}] if flag else [{}])
    tree = ast.parse(open(os.path.join(os.path.dirname(gate_orchestrator.__file__), "development_loop.py"), encoding="utf-8").read())
    flagged = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "run_tests"
               and any(k.arg == "regression_comparison" and isinstance(k.value, ast.Constant) and k.value.value is True for k in node.keywords)]
    assert len(flagged) == 2, "the baseline capture and the terminal regression (when a baseline was captured) run the regression comparison"


def test_java_compile_check_reports_missing_mvn_without_javac_fallback(tmp_path, monkeypatch):
    # Regression test: previously a missing 'mvn' binary was silently logged at
    # debug level and execution fell through to the raw javac fallback below -
    # for any project with real Maven dependencies (e.g. Ignite/Qpid), this
    # produces a misleading "cannot find symbol" error that looks exactly like
    # a code/import bug, sending the retry loop hunting for something that was
    # never there. Confirmed the real failure shape via golden-use-case
    # validation testing.
    (tmp_path / "pom.xml").write_text("<project></project>")
    (tmp_path / "UserService.java").write_text("class UserService {}")

    validator = PolymorphicValidator(str(tmp_path))
    assert validator.stack == "java"

    runner = ScriptedRunner(monkeypatch, _missing_binary("mvn"))
    res = validator.run_compile_check(["UserService.java"])

    assert res["success"] is False
    assert "Failed to invoke mvn compile" in res["output"]
    assert "No such file or directory" in res["output"]
    # Must not silently fall through to a javac (or gradle) fallback attempt.
    assert len(runner.commands) == 1


def test_run_pom_validate_catches_wrong_root_element(tmp_path, monkeypatch):
    """Regression test for a real live incident, 2026-08-16 (ignite_qpid_person,
    run b-6): a generated pom.xml with root element <plugin> instead of
    <project> is perfectly well-formed XML - find_structural_corruption()'s
    own check passes it cleanly - and was only ever caught by paying for the
    full compile gate's dependency resolution + javac invocation, after every
    other file in the batch had already been written for nothing. Confirmed
    directly against a real `mvn validate` invocation (not just this mocked
    unit test) before writing this: real Maven's own error text is exactly
    "Expected root element 'project' but found 'plugin'"."""
    (tmp_path / "pom.xml").write_text(
        '<?xml version="1.0"?>\n<plugin xmlns="http://maven.apache.org/POM/4.0.0">'
        "<modelVersion>4.0.0</modelVersion></plugin>\n"
    )
    validator = PolymorphicValidator(str(tmp_path))

    runner = ScriptedRunner(monkeypatch, fail(stdout="[ERROR] Malformed POM ...: Expected root element 'project' but found 'plugin'"), strict=True)
    res = validator.run_pom_validate()

    assert res["success"] is False
    assert "Expected root element 'project' but found 'plugin'" in res["output"]
    assert runner.commands[0][0] == "mvn" and runner.commands[0][-1] == "validate", runner.commands
    assert "-o" in runner.commands[0]          # S7: offline against the contained dependency cache

def test_run_pom_validate_passes_a_valid_pom(tmp_path, monkeypatch):
    (tmp_path / "pom.xml").write_text(
        '<?xml version="1.0"?>\n<project xmlns="http://maven.apache.org/POM/4.0.0">'
        "<modelVersion>4.0.0</modelVersion></project>\n"
    )
    validator = PolymorphicValidator(str(tmp_path))

    ScriptedRunner(monkeypatch, ok(), strict=True)
    res = validator.run_pom_validate()

    assert res["success"] is True

def test_run_pom_validate_noop_when_no_pom_exists(tmp_path, monkeypatch):
    # Safe to call unconditionally - never invokes a subprocess if there's
    # genuinely nothing to validate.
    validator = PolymorphicValidator(str(tmp_path))
    runner = ScriptedRunner(monkeypatch, strict=True)
    res = validator.run_pom_validate()
    assert res["success"] is True
    assert not runner.calls

def test_run_pom_validate_reports_missing_mvn_honestly(tmp_path, monkeypatch):
    # Same reasoning as test_java_compile_check_reports_missing_mvn_without_
    # javac_fallback above - a missing 'mvn' binary is a toolchain problem,
    # must be returned as a real failure, not silently treated as "valid."
    (tmp_path / "pom.xml").write_text("<project></project>")
    validator = PolymorphicValidator(str(tmp_path))

    ScriptedRunner(monkeypatch, _missing_binary("mvn"))
    res = validator.run_pom_validate()

    assert res["success"] is False
    assert "Failed to invoke mvn validate" in res["output"]


def test_check_java_toolchain_detects_mismatch(monkeypatch):
    from kriya.tools.validate import check_java_toolchain

    def fake_run(cmd, **kwargs):
        res = MagicMock()
        if cmd[0] == "java":
            res.stdout, res.stderr = "", 'openjdk version "17.0.10" 2024-01-16\n'
        else:
            res.stdout = "Apache Maven 3.9.16\nJava version: 26.0.1, vendor: Homebrew\n"
            res.stderr = ""
        return res

    monkeypatch.setattr("kriya.tools.validate.shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr("kriya.tools.validate.subprocess.run", fake_run)

    result = check_java_toolchain()
    assert result == {
        "java_found": True, "java_version": "17",
        "mvn_found": True, "mvn_java_version": "26",
        "mismatch": True,
    }


def test_check_java_toolchain_no_mismatch_when_versions_match(monkeypatch):
    from kriya.tools.validate import check_java_toolchain

    def fake_run(cmd, **kwargs):
        res = MagicMock()
        if cmd[0] == "java":
            res.stdout, res.stderr = "", 'openjdk version "17.0.10" 2024-01-16\n'
        else:
            res.stdout = "Apache Maven 3.9.16\nJava version: 17.0.10, vendor: Eclipse Adoptium\n"
            res.stderr = ""
        return res

    monkeypatch.setattr("kriya.tools.validate.shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr("kriya.tools.validate.subprocess.run", fake_run)

    result = check_java_toolchain()
    assert result["mismatch"] is False


def test_check_java_toolchain_neither_found(monkeypatch):
    from kriya.tools.validate import check_java_toolchain

    monkeypatch.setattr("kriya.tools.validate.shutil.which", lambda name: None)
    result = check_java_toolchain()
    assert result == {
        "java_found": False, "java_version": None,
        "mvn_found": False, "mvn_java_version": None,
        "mismatch": False,
    }


def test_get_pom_dependencies_is_module_level_and_reusable(tmp_path):
    """Promoted from a PolymorphicValidator method to a module-level function so
    callers that need it without constructing a validator (the Developer retry
    loop's pre-generation dependency checklist) can reuse the exact same
    parsing logic, not a re-implementation."""
    pom = tmp_path / "pom.xml"
    pom.write_text("""<?xml version="1.0" encoding="UTF-8"?>
<project>
    <dependencies>
        <dependency>
            <groupId>org.apache.ignite</groupId>
            <artifactId>ignite-core</artifactId>
            <version>2.18.0</version>
        </dependency>
    </dependencies>
</project>""")
    assert get_pom_dependencies(str(pom)) == ["org.apache.ignite:ignite-core"]

def test_get_pom_dependencies_missing_file_returns_empty():
    assert get_pom_dependencies("/nonexistent/pom.xml") == []

def test_get_pom_own_coordinate_reads_top_level_groupid_artifactid(tmp_path):
    """Must read the PROJECT'S OWN top-level <groupId>/<artifactId> (direct
    children of <project>), not a <dependency>'s - confirmed distinct via a pom
    that has both, to catch a regression that accidentally matched the wrong
    element."""
    pom = tmp_path / "pom.xml"
    pom.write_text("""<?xml version="1.0" encoding="UTF-8"?>
<project>
    <groupId>com.example</groupId>
    <artifactId>ignite-qpid-integration</artifactId>
    <version>1.0-SNAPSHOT</version>
    <dependencies>
        <dependency>
            <groupId>org.apache.ignite</groupId>
            <artifactId>ignite-core</artifactId>
            <version>2.18.0</version>
        </dependency>
    </dependencies>
</project>""")
    assert get_pom_own_coordinate(str(pom)) == "com.example:ignite-qpid-integration"

def test_get_pom_own_coordinate_missing_file_returns_none():
    assert get_pom_own_coordinate("/nonexistent/pom.xml") is None

def test_java_dependency_regression(tmp_path):
    orig_dir = tmp_path / "orig"
    new_dir = tmp_path / "new"
    orig_dir.mkdir()
    new_dir.mkdir()

    orig_pom_content = """<?xml version="1.0" encoding="UTF-8"?>
<project>
    <dependencies>
        <dependency>
            <groupId>org.apache.qpid</groupId>
            <artifactId>qpid-jms-client</artifactId>
            <version>1.9.0</version>
        </dependency>
        <dependency>
            <groupId>org.apache.ignite</groupId>
            <artifactId>ignite-core</artifactId>
            <version>2.18.0</version>
        </dependency>
    </dependencies>
</project>"""
    (orig_dir / "pom.xml").write_text(orig_pom_content)

    # 1. Test case: dependency missing in new pom.xml
    new_pom_missing = """<?xml version="1.0" encoding="UTF-8"?>
<project>
    <dependencies>
        <dependency>
            <groupId>org.apache.ignite</groupId>
            <artifactId>ignite-core</artifactId>
            <version>2.18.0</version>
        </dependency>
    </dependencies>
</project>"""
    (new_dir / "pom.xml").write_text(new_pom_missing)

    validator = PolymorphicValidator(str(new_dir), original_workspace_path=str(orig_dir))
    res = validator.run_compile_check(["pom.xml"])
    assert res["success"] is False
    assert "Dependency regression: The following dependencies were removed from pom.xml: org.apache.qpid:qpid-jms-client" in res["output"]

    # 2. Test case: all dependencies preserved
    new_pom_preserved = """<?xml version="1.0" encoding="UTF-8"?>
<project>
    <dependencies>
        <dependency>
            <groupId>org.apache.qpid</groupId>
            <artifactId>qpid-jms-client</artifactId>
            <version>1.9.0</version>
        </dependency>
        <dependency>
            <groupId>org.apache.ignite</groupId>
            <artifactId>ignite-core</artifactId>
            <version>2.18.0</version>
        </dependency>
        <dependency>
            <groupId>org.apache.activemq</groupId>
            <artifactId>artemis-server</artifactId>
            <version>2.31.2</version>
        </dependency>
    </dependencies>
</project>"""
    (new_dir / "pom.xml").write_text(new_pom_preserved)

    # F9: this half used to patch ``subprocess.Popen`` (a host-era seam: Maven runs contained now). The mock made the Maven step raise inside the contained
    # launch, the broad ``except`` swallowed it into "Maven did not decide", and the javac no-source success ("No Java files to compile.") made the assertion pass
    # WITHOUT Maven ever having compiled anything - it passed on the very defect F9 closed. Now Maven answers through its documented seam and only a Maven that
    # ran and exited 0 is a pass.
    seen = []

    def maven_ran_and_passed(_validator, goals, cwd, **_kwargs):
        seen.append(list(goals))
        return {"returncode": 0, "stdout": "BUILD SUCCESS", "stderr": ""}

    with patch.object(PolymorphicValidator, "_run_maven_cmd", new=maven_ran_and_passed):
        res_ok = validator.run_compile_check(["pom.xml"])
    assert res_ok["success"] is True and res_ok["output"] == "Maven compilation succeeded."
    assert seen and seen[0][:2] == ["clean", "compile"], "Maven itself must have been asked to compile"


def test_run_app_sequence_multi_package_test_file_target_hits_module_not_found(tmp_path):
    """Deterministic reproducer for a real live-evidence incident (VER-005/
    RECV-002 E4 campaign, 2026-09-13, see docs/assurance/
    KRIYA_VER005_RECV002_LIVE_EVIDENCE.md, run_id 20260913T230532-ea0f24f7):
    a correct, real multi-package Python candidate (real sibling top-level
    packages, no CLI/service entrypoint) failed terminal verification twice
    live, on two different goals, because RunVerifierAgent's own judgment
    (contrary to its own system prompt's explicit "do NOT return ... a test
    command as proof of observable runtime behavior" instruction) selected a
    test file as the runtime-verification target, and Kriya's execution
    layer then ran it via a bare `python <relative-path>` subprocess - which
    only puts the script's OWN containing directory on sys.path[0], never
    the process cwd/repository root, so any test file importing a sibling
    top-level package fails with ModuleNotFoundError regardless of whether
    that package's own content is correct.

    This test exercises the REAL, non-mocked PolymorphicValidator.
    run_app_sequence() (no model involved - the judge's own selection isn't
    deterministically reproducible; what's pinned here is that WHEN this
    exact command shape occurs against a real multi-package layout, it (a)
    genuinely reproduces the failure and (b) is still correctly classified
    as a verifier-infrastructure failure, not an application-logic defect -
    exactly as observed live, so a real correct candidate is never
    misattributed to the Developer.

    VER-005 implementation (2026-09-13): prevention of this exact incident
    now lives UPSTREAM of run_app_sequence() - see kriya/workflow/
    file_resolution.py::ground_python_runtime_target() and kriya/workflow/
    attempt.py's own two call sites, which deterministically reject a
    test-shaped verifier target before it ever reaches here (proven in
    tests/test_ver005_python_runtime_target_grounding.py). This test is kept
    UNCHANGED and still passes - it documents that IF this exact bad command
    is ever handed to run_app_sequence() directly (e.g. a future bypass of
    the upstream grounding), the underlying OS-level failure mode and its
    correct infrastructure classification are still exactly as described
    above; it is no longer the only thing standing between a bad target and
    a spurious candidate failure."""
    (tmp_path / "validation").mkdir()
    (tmp_path / "validation" / "__init__.py").write_text("")
    (tmp_path / "validation" / "email_rules.py").write_text(
        "def is_valid_email(email):\n"
        "    return bool(email) and '@' in email\n"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "__init__.py").write_text("")
    (tmp_path / "tests" / "test_email_rules.py").write_text(
        "from validation.email_rules import is_valid_email\n"
        "\n"
        "def test_valid_email():\n"
        "    assert is_valid_email('user@example.com')\n"
    )

    validator = PolymorphicValidator(str(tmp_path))
    result = validator.run_app_sequence(
        [effective_command([sys.executable, "tests/test_email_rules.py"], str(tmp_path))], timeout=10
    )

    assert result["success"] is False
    assert "ModuleNotFoundError" in result["output"]
    assert "No module named" in result["output"]
    assert "validation" in result["output"]

    reason = runtime_verification_infrastructure_reason(result)
    assert reason is not None, (
        "a sibling-package ModuleNotFoundError from a direct-script-executed "
        "test file must classify as verifier infrastructure, not application "
        "logic - misclassifying this would wrongly attribute a real "
        "verifier-invocation defect to the Developer's own candidate code"
    )
    assert runtime_application_step_started(result) is False

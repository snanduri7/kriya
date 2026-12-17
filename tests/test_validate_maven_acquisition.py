"""SEC-001 live-validation follow-up (2026-09-11): deterministic coverage
for `PolymorphicValidator._run_maven_cmd`'s bounded acquisition/offline
retry state machine - kriya/tools/validate.py. Complements the real-Docker
integration coverage in tests/test_validate_oci.py (which proves the fix
actually resolves lifecycle plugins offline) with fast, mocked tests that
pin the EXACT call sequence/bounding, since that's easier to verify
precisely without a real Maven Central round-trip for every case.

No Docker required - `_run_cmd_with_timeout` is mocked directly."""
from unittest.mock import patch

import pytest
from _dependency_scope import hold_dependency_scope

from kriya.config.config import AutonomyConfig
from kriya.tools.containment import NetworkAuthority
from kriya.tools.containment_oci import MAVEN_CACHE_MOUNT
from kriya.tools.dependency_execution import MAVEN_GATE_VERIFICATION_PROPERTIES
from kriya.tools.validate import PolymorphicValidator

GATE_MODE, = MAVEN_GATE_VERIFICATION_PROPERTIES   # MAVEN-GATE-FORMATTER-APPLY-MODE-001: every validator Maven command carries it
_ZERO_TEST = ["-Dtest=*#kriyaAcquisitionNoSuchMethod", "-Dsurefire.failIfNoSpecifiedTests=false", "-DfailIfNoTests=false"]


def _acquisition_argv(goals):
    return ["mvn", GATE_MODE, "-B", f"-Dmaven.repo.local={MAVEN_CACHE_MOUNT}", *goals]

_MISSING_DEP_STDERR = (
    "[ERROR] Failed to execute goal: Could not resolve dependencies\n"
    "[ERROR] dependency: org.junit.jupiter:junit-jupiter:jar:5.10.2 (test)\n"
    "[ERROR] \tCannot access central (https://repo.maven.apache.org/maven2) in offline mode "
    "and the artifact org.junit.jupiter:junit-jupiter:jar:5.10.2 has not been downloaded from it before.\n"
)
_DIFFERENT_MISSING_DEP_STDERR = (
    "[ERROR] Failed to execute goal: Could not resolve dependencies\n"
    "[ERROR] dependency: org.apache.maven.plugins:maven-surefire-plugin:jar:3.2.5 (test)\n"
    "[ERROR] \tCannot access central (https://repo.maven.apache.org/maven2) in offline mode "
    "and the artifact org.apache.maven.plugins:maven-surefire-plugin:jar:3.2.5 has not been downloaded from it before.\n"
)
_ORDINARY_FAILURE_STDERR = "[ERROR] COMPILATION ERROR :\n[ERROR] cannot find symbol\n"


def _contained_validator(tmp_path) -> PolymorphicValidator:
    (tmp_path / "pom.xml").write_text("<project></project>")
    return hold_dependency_scope(PolymorphicValidator(
        str(tmp_path), autonomy_cfg=AutonomyConfig(contained_execution_required=True, containment_backend="oci"),
    ))


def test_run_maven_cmd_offline_success_never_acquires(tmp_path):
    """A cache that's already warm (or a goal needing nothing new) must
    succeed on the first offline attempt with NO acquisition call at
    all - proves ordinary/already-satisfied dependency resolution stays
    cheap and never unnecessarily re-acquires."""
    validator = _contained_validator(tmp_path)
    with patch.object(
        validator, "_run_cmd_with_timeout", return_value={"returncode": 0, "stdout": "BUILD SUCCESS", "stderr": ""},
    ) as mock_run:
        result = validator._run_maven_cmd(["validate"], cwd=str(tmp_path), timeout=120)

    assert result["returncode"] == 0
    assert mock_run.call_count == 1
    assert mock_run.call_args.kwargs["network"] == NetworkAuthority.DENIED


def test_run_maven_cmd_ordinary_failure_never_triggers_acquisition(tmp_path):
    """A genuine code-level failure (not a missing-dependency signature)
    must return immediately - no acquisition call, no retry. Acquisition
    is reserved for a real MISSING_DEPENDENCY classification only."""
    validator = _contained_validator(tmp_path)
    with patch.object(
        validator, "_run_cmd_with_timeout",
        return_value={"returncode": 1, "stdout": "", "stderr": _ORDINARY_FAILURE_STDERR},
    ) as mock_run:
        result = validator._run_maven_cmd(["compile"], cwd=str(tmp_path), timeout=120)

    assert result["returncode"] == 1
    assert mock_run.call_count == 1


def test_run_maven_cmd_bounded_reacquisition_then_offline_success(tmp_path):
    """First offline attempt misses a dependency -> exactly ONE
    acquisition (network=DEPENDENCY_REGISTRY_ONLY - SEC-006, registry-
    scoped rather than unrestricted - the SAME goals) -> exactly one
    more offline attempt (network=DENIED), which succeeds. Exactly 3
    calls total, never more."""
    validator = _contained_validator(tmp_path)
    responses = [
        {"returncode": 1, "stdout": "", "stderr": _MISSING_DEP_STDERR},  # first offline
        {"returncode": 0, "stdout": "BUILD SUCCESS (acquisition)", "stderr": ""},  # acquisition
        {"returncode": 0, "stdout": "BUILD SUCCESS", "stderr": ""},  # second offline
    ]
    with patch.object(validator, "_run_cmd_with_timeout", side_effect=responses) as mock_run:
        result = validator._run_maven_cmd(["test"], cwd=str(tmp_path), timeout=120)

    assert result["returncode"] == 0
    assert result["stdout"] == "BUILD SUCCESS"  # the OFFLINE retry's result, not the acquisition's
    assert mock_run.call_count == 3
    networks_used = [c.kwargs["network"] for c in mock_run.call_args_list]
    assert networks_used == [
        NetworkAuthority.DENIED, NetworkAuthority.DEPENDENCY_REGISTRY_ONLY, NetworkAuthority.DENIED,
    ]
    # Same real lifecycle for acquisition as for the authoritative attempts - never a static plugin list. A supported Surefire `test`
    # command acquires with the zero-test selector (MAVEN-TEST-ACQUISITION-NO-TESTS-001); both offline attempts run the exact goals.
    offline_argv = ["mvn", GATE_MODE, "-B", "-o", f"-Dmaven.repo.local={MAVEN_CACHE_MOUNT}", "test"]
    assert [c.args[0] for c in mock_run.call_args_list] == [offline_argv, _acquisition_argv(["test", *_ZERO_TEST]), offline_argv]


def test_run_maven_cmd_acquisition_result_never_returned_as_pass(tmp_path):
    """The acquisition call (network=DEPENDENCY_REGISTRY_ONLY) reporting
    success must NEVER be mistaken for Quality Gate PASS evidence - only
    a SUBSEQUENT
    offline (network=DENIED) attempt's own result is ever returned. Here
    the acquisition step (with network) would "pass", but the real
    offline retry afterward still fails - the function must return the
    OFFLINE failure, not the acquisition's success."""
    validator = _contained_validator(tmp_path)
    responses = [
        {"returncode": 1, "stdout": "", "stderr": _MISSING_DEP_STDERR},  # first offline: miss
        {"returncode": 0, "stdout": "BUILD SUCCESS (acquisition only)", "stderr": ""},  # acquisition: "passes"
        {"returncode": 1, "stdout": "", "stderr": _ORDINARY_FAILURE_STDERR},  # offline retry: a REAL code failure
    ]
    with patch.object(validator, "_run_cmd_with_timeout", side_effect=responses) as mock_run:
        result = validator._run_maven_cmd(["test"], cwd=str(tmp_path), timeout=120)

    assert result["returncode"] == 1
    assert "BUILD SUCCESS (acquisition only)" not in result["stdout"]
    assert mock_run.call_count == 3


def test_run_maven_cmd_repeated_identical_missing_artifact_terminates_deterministically(tmp_path):
    """Offline still reports the SAME missing artifact after the one
    bounded reacquisition - must terminate deterministically (a
    distinguishing MAVEN_ACQUISITION_INCOMPLETE marker on the returned
    result) rather than looping - exactly 3 calls, never a third
    acquisition."""
    validator = _contained_validator(tmp_path)
    responses = [
        {"returncode": 1, "stdout": "", "stderr": _MISSING_DEP_STDERR},  # first offline
        {"returncode": 0, "stdout": "BUILD SUCCESS (acquisition)", "stderr": ""},  # acquisition (ineffective)
        {"returncode": 1, "stdout": "", "stderr": _MISSING_DEP_STDERR},  # second offline: SAME artifact again
    ]
    with patch.object(validator, "_run_cmd_with_timeout", side_effect=responses) as mock_run:
        result = validator._run_maven_cmd(["test"], cwd=str(tmp_path), timeout=120)

    assert result["returncode"] == 1
    assert mock_run.call_count == 3  # no third acquisition, no loop
    assert "MAVEN_ACQUISITION_INCOMPLETE:" in result["stderr"]
    # GRADLE-ACQUISITION-EVIDENCE-001 (Maven too): the acquisition's own record, under its own key, never as output
    evidence = result["acquisition_evidence"]
    assert evidence["invoked"] is True and evidence["returncode"] == 0 and evidence["stdout_tail"] == "BUILD SUCCESS (acquisition)"
    assert evidence["argv"][:3] == ["mvn", GATE_MODE, "-B"] and "-o" not in evidence["argv"] and "acquisition" not in result["stdout"]


def test_run_maven_cmd_different_missing_artifact_after_reacquisition_not_flagged_incomplete(tmp_path):
    """If the SECOND offline attempt names a DIFFERENT missing artifact
    than the first, that's still an ordinary (if unlucky) missing-
    dependency result, not "repeated identical evidence" - no
    MAVEN_ACQUISITION_INCOMPLETE marker, and still exactly 3 calls (this
    method's own bound is "at most one acquisition per call", not "keep
    acquiring until nothing is missing"). Pinned on a SAME-GOALS acquisition (``compile``): after a test command's zero-test acquisition
    any residual miss is acquisition-incomplete (MAVEN-TEST-ACQUISITION-NO-TESTS-001, tested below)."""
    validator = _contained_validator(tmp_path)
    responses = [
        {"returncode": 1, "stdout": "", "stderr": _MISSING_DEP_STDERR},
        {"returncode": 0, "stdout": "BUILD SUCCESS (acquisition)", "stderr": ""},
        {"returncode": 1, "stdout": "", "stderr": _DIFFERENT_MISSING_DEP_STDERR},
    ]
    with patch.object(validator, "_run_cmd_with_timeout", side_effect=responses) as mock_run:
        result = validator._run_maven_cmd(["compile"], cwd=str(tmp_path), timeout=120)

    assert result["returncode"] == 1
    assert mock_run.call_count == 3
    assert "MAVEN_ACQUISITION_INCOMPLETE:" not in result["stderr"]


# --- B1-RUN4-MAVEN-TEST-ACQUISITION-INCOMPLETE-001 -----------------------------------------------------------------------------------
# The sealed B1 run 4 evidence (~/kriya-brownfield/b1/run4, s2 terminal regression, gate.result 473): `mvn test -fae` failed offline from an
# empty layer, its one bounded acquisition TIMED OUT (302 s against the 300 s bound), and the offline retry still could not resolve four
# reactor modules. The retry's lines below are Maven's own, copied from that output; the s1 regression (gate.result 175) resolved everything.
_RUN4_S2_RETRY_STDOUT = (
    "[INFO] Maven Artifact Resolver Transport Wagon ............ FAILURE [  0.005 s]\n"
    "[ERROR] Failed to execute goal on project maven-resolver-transport-minio: Could not resolve dependencies for project "
    "org.apache.maven.resolver:maven-resolver-transport-minio:jar:2.0.27-SNAPSHOT\n"
    "[ERROR] \tCannot access central (https://repo.maven.apache.org/maven2) in offline mode and the artifact io.minio:minio:jar:9.0.4 "
    "has not been downloaded from it before.\n"
    "[ERROR] Failed to execute goal on project maven-resolver-transport-wagon: Could not resolve dependencies for project "
    "org.apache.maven.resolver:maven-resolver-transport-wagon:jar:2.0.27-SNAPSHOT\n"
    "[ERROR] \tCannot access central (https://repo.maven.apache.org/maven2) in offline mode and the artifact "
    "org.apache.maven.wagon:wagon-provider-api:jar:3.5.3 has not been downloaded from it before.\n"
)
_RUN4_S1_RETRY_STDOUT = (   # pre-existing test errors only, every module resolved (the PRE_EXISTING_FAILURE run)
    "[INFO] Maven Artifact Resolver Transport Wagon ............ SUCCESS [  1.473 s]\n"
    "[ERROR] Failed to execute goal org.apache.maven.plugins:maven-surefire-plugin:3.6.0:test (default-test) on project "
    "maven-resolver-transport-apache: \n"
    "[ERROR] See /kriya/workspace/maven-resolver-transport-apache/target/surefire-reports for the individual test results.\n"
)
_ACQUISITION_TIMED_OUT = {"returncode": -9, "stdout": "", "stderr": "", "timeout": True}
_ACQUISITION_EXITED_1 = {"returncode": 1, "stdout": "", "stderr": "", "timeout": False}


def _acquire_then_retry(tmp_path, acquisition, retry_stdout, goals=("test", "-fae")):
    validator = _contained_validator(tmp_path)
    responses = [{"returncode": 1, "stdout": "", "stderr": _MISSING_DEP_STDERR, "timeout": False}, dict(acquisition),
                 {"returncode": 1, "stdout": retry_stdout, "stderr": "", "timeout": False}]
    with patch.object(validator, "_run_cmd_with_timeout", side_effect=responses) as mock_run:
        result = validator._run_maven_cmd(list(goals), cwd=str(tmp_path), timeout=300)
    assert mock_run.call_count == 3   # one offline run, ONE acquisition, one offline retry - never a third
    return validator, result


def test_run4_s2_a_timed_out_acquisition_whose_retry_still_lacks_dependencies_is_acquisition_incomplete(tmp_path):
    """Run 4 s2: the retry names other coordinates than the empty-layer first run (by construction), so the signature comparison never
    fired and the unmarked result reached the regression comparator. A cut-short acquisition is the acquisition gap it is."""
    _, result = _acquire_then_retry(tmp_path, _ACQUISITION_TIMED_OUT, _RUN4_S2_RETRY_STDOUT)
    assert result["acquisition_incomplete"] is True
    assert result["stderr"].startswith("MAVEN_ACQUISITION_INCOMPLETE:") and "timed out" in result["stderr"]
    assert result["acquisition_evidence"]["timeout"] is True and "io.minio:minio:jar:9.0.4" in result["stdout"]


def test_run4_s1_a_complete_retry_with_pre_existing_test_failures_is_never_acquisition_incomplete_even_after_a_timeout(tmp_path):
    """Negative control: the retry resolved every module and only tests failed - a verdict the comparator owns, even if the acquisition
    before it timed out (nothing is missing any more)."""
    for acquisition in (_ACQUISITION_TIMED_OUT, _ACQUISITION_EXITED_1):
        _, result = _acquire_then_retry(tmp_path, acquisition, _RUN4_S1_RETRY_STDOUT)
        assert "acquisition_incomplete" not in result and "MAVEN_ACQUISITION_INCOMPLETE:" not in result["stderr"]


def test_a_completed_acquisition_followed_by_a_different_missing_coordinate_keeps_the_existing_rule(tmp_path):
    """The timeout rule does not widen the completed SAME-GOALS acquisition case (the coordinate comparison still decides there). A test
    command's acquisition is now the zero-test one (MAVEN-TEST-ACQUISITION-NO-TESTS-001, its own rule below), so the existing rule is pinned on
    a command that keeps the same-goals acquisition."""
    _, result = _acquire_then_retry(tmp_path, _ACQUISITION_EXITED_1, _RUN4_S2_RETRY_STDOUT, goals=["compile"])
    assert "acquisition_incomplete" not in result


def test_run4_the_maven_test_gate_types_an_incomplete_acquisition_and_the_environment_stop_owns_it(tmp_path):
    """The Maven test adapter carries the validator's typed fact as MAVEN_TEST_ACQUISITION_INCOMPLETE, and the gate's existing environment
    stop raises it as verification_infrastructure_failure - before any regression comparison. The s1 shape stays an ordinary failed
    run (no code): the comparator keeps its authority over it, and a genuine new candidate failure still reaches it."""
    from kriya.capabilities import MAVEN
    from kriya.tools.dependency_execution import MAVEN_TEST_ACQUISITION_INCOMPLETE, MAVEN_VALIDATE_NO_VERDICT_CODES
    from kriya.workflow import gate_orchestrator
    from kriya.workflow.failure import QualityGateFailure

    validator = _contained_validator(tmp_path)
    incomplete = validator._acquisition_incomplete({"returncode": 1, "stdout": _RUN4_S2_RETRY_STDOUT, "stderr": "", "timeout": False},
                                                   ["test", "-fae"], "timed out")
    complete_failed = {"returncode": 1, "stdout": _RUN4_S1_RETRY_STDOUT, "stderr": "", "timeout": False}
    with patch.object(PolymorphicValidator, "_run_maven_cmd", return_value=incomplete):
        s2 = MAVEN.run_tests(validator, None, regression_comparison=True)
    with patch.object(PolymorphicValidator, "_run_maven_cmd", return_value=complete_failed):
        s1 = MAVEN.run_tests(validator, None, regression_comparison=True)
    assert s2["success"] is False and s2["environment_reason_code"] == MAVEN_TEST_ACQUISITION_INCOMPLETE
    assert MAVEN_TEST_ACQUISITION_INCOMPLETE in MAVEN_VALIDATE_NO_VERDICT_CODES   # worded "returned no trustworthy verdict"
    assert s1["success"] is False and "environment_reason_code" not in s1

    class _State:   # the two members the environment stop reads / writes
        attempt_number = 6
        outcomes: list = []

        def record_gate_outcome(self, outcome):
            self.outcomes.append(outcome)
    with pytest.raises(QualityGateFailure) as stopped:
        gate_orchestrator._stop_on_environment_gate_result(_State(), s2, "regression_test")
    assert stopped.value.failure.type == "verification_infrastructure_failure"
    assert stopped.value.failure.diagnostics["reason_code"] == MAVEN_TEST_ACQUISITION_INCOMPLETE
    assert gate_orchestrator._stop_on_environment_gate_result(_State(), s1, "regression_test") is None


# ---- MAVEN-TEST-ACQUISITION-NO-TESTS-001: the acquisition of a supported Surefire test command runs no test; the offline runs are untouched ----

def _three_calls(tmp_path, goals, retry=None):
    """first offline (missing dependency) -> ONE acquisition -> offline retry; returns the three argvs/networks and the result."""
    validator = _contained_validator(tmp_path)
    responses = [{"returncode": 1, "stdout": "", "stderr": _MISSING_DEP_STDERR, "timeout": False},
                 {"returncode": 0, "stdout": "[INFO] Tests run: 0, Failures: 0, Errors: 0, Skipped: 0", "stderr": "", "timeout": False},
                 retry or {"returncode": 0, "stdout": "BUILD SUCCESS", "stderr": "", "timeout": False}]
    with patch.object(validator, "_run_cmd_with_timeout", side_effect=responses) as mock_run:
        result = validator._run_maven_cmd(list(goals), cwd=str(tmp_path), timeout=300)
    assert mock_run.call_count == 3
    calls = mock_run.call_args_list
    assert [c.kwargs["network"] for c in calls] == [NetworkAuthority.DENIED, NetworkAuthority.DEPENDENCY_REGISTRY_ONLY, NetworkAuthority.DENIED]
    assert [c.kwargs.get("acquisition", False) for c in calls] == [False, True, False]
    assert len({c.kwargs["dependency_cache_path"] for c in calls}) == 1   # one scope's layer for all three
    assert all(c.kwargs["timeout"] == 300 for c in calls)
    return [c.args[0] for c in calls], result



@pytest.mark.parametrize("goals, acquired", [
    # the full-reactor regression comparison (MavenBuildAdapter.run_tests(regression_comparison=True))
    (["test", "-fae"], ["test", "-fae", *_ZERO_TEST]),
    # module-scoped: the adapter's own switches are replaced by the selector's, -pl/-am kept in order
    (["test", "-pl", "core", "-am", "-Dsurefire.failIfNoSpecifiedTests=false", "-DfailIfNoTests=false"],
     ["test", "-pl", "core", "-am", *_ZERO_TEST]),
    # targeted: the caller's -Dtest is replaced in the acquisition only
    (["test", "-Dtest=com.acme.FooTest"], ["test", *_ZERO_TEST]),
    (["test", "-pl", "core", "-am", "-Dsurefire.failIfNoSpecifiedTests=false", "-DfailIfNoTests=false", "-Dtest=FooTest#bar"],
     ["test", "-pl", "core", "-am", *_ZERO_TEST]),
    # an unrelated property is a meaningful caller argument: kept
    (["test", "-fae", "-Dmaven.compiler.release=17"], ["test", "-fae", "-Dmaven.compiler.release=17", *_ZERO_TEST]),
])
def test_a_surefire_test_command_acquires_with_the_zero_test_selector_and_the_offline_runs_keep_the_exact_goals(tmp_path, goals, acquired):
    argvs, result = _three_calls(tmp_path, goals)
    offline = ["mvn", GATE_MODE, "-B", "-o", f"-Dmaven.repo.local={MAVEN_CACHE_MOUNT}", *goals]
    assert argvs[0] == offline and argvs[2] == offline          # the caller's selection, byte for byte; no synthetic selector leaks
    assert argvs[1] == _acquisition_argv(acquired)
    assert result["stdout"] == "BUILD SUCCESS"                   # the offline retry's verdict, never the acquisition's
    assert result["acquisition_evidence"]["argv"] == argvs[1]    # the evidence names the acquisition that actually ran


@pytest.mark.parametrize("goals", [
    ["compile"], ["test-compile"], ["compile", "-pl", "core", "-am"],
    ["verify"], ["integration-test"], ["package"], ["install", "-DskipTests"],  # Failsafe / packaging lifecycles are not Surefire-only
    ["test", "verify"], ["clean", "test"],                       # a second phase: not inferred compatible
    ["surefire:test"], ["org.apache.maven.plugins:maven-surefire-plugin:3.6.0:test"],
    ["test", "-Pci"], ["test", "-o"], ["test", "-pl"], ["test", "-pl", "-am"], ["test", "-Dtest"],
    ["-Dfoo=test", "compile"],                                   # the word in an argument is not the phase
])
def test_every_other_maven_command_keeps_the_same_goals_acquisition(tmp_path, goals):
    argvs, _result = _three_calls(tmp_path, goals)
    assert argvs[1] == _acquisition_argv(goals)
    assert argvs[0] == argvs[2] == ["mvn", GATE_MODE, "-B", "-o", f"-Dmaven.repo.local={MAVEN_CACHE_MOUNT}", *goals]


def test_a_provider_the_zero_test_acquisition_did_not_fetch_stays_a_typed_acquisition_gap_never_a_verdict(tmp_path):
    """Unsupported provider behaviour: the acquisition exits 0 having run no test, but Surefire's provider was never resolved, so the offline
    retry still lacks the SAME coordinate. That is MAVEN_ACQUISITION_INCOMPLETE (no verdict), never a pass and never a candidate failure."""
    provider_missing = (
        "[ERROR] Failed to execute goal org.apache.maven.plugins:maven-surefire-plugin:3.6.0:test: Unable to generate classpath\n"
        "[ERROR] Cannot access central (https://repo.maven.apache.org/maven2) in offline mode and the artifact "
        "org.apache.maven.surefire:surefire-junit-platform:jar:3.6.0 has not been downloaded from it before.\n")
    validator = _contained_validator(tmp_path)
    responses = [{"returncode": 1, "stdout": "", "stderr": provider_missing, "timeout": False},
                 {"returncode": 0, "stdout": "[INFO] Tests run: 0", "stderr": "", "timeout": False},
                 {"returncode": 1, "stdout": "", "stderr": provider_missing, "timeout": False}]
    with patch.object(validator, "_run_cmd_with_timeout", side_effect=responses) as mock_run:
        result = validator._run_maven_cmd(["test", "-fae"], cwd=str(tmp_path), timeout=300)
    assert mock_run.call_args_list[1].args[0] == _acquisition_argv(["test", "-fae", *_ZERO_TEST])
    assert result["returncode"] == 1 and result["acquisition_incomplete"] is True
    assert result["stderr"].startswith("MAVEN_ACQUISITION_INCOMPLETE:")


def test_the_maven_test_adapter_targeted_module_command_reaches_the_offline_run_unchanged(tmp_path):
    """Through the real adapter: MavenBuildAdapter.run_tests builds the goals; the acquisition gets the selector, the authoritative offline
    retry runs the adapter's own -Dtest selection and module switches."""
    from kriya.capabilities import MAVEN

    validator = _contained_validator(tmp_path)
    responses = [{"returncode": 1, "stdout": "", "stderr": _MISSING_DEP_STDERR, "timeout": False},
                 {"returncode": 0, "stdout": "", "stderr": "", "timeout": False},
                 {"returncode": 0, "stdout": "BUILD SUCCESS", "stderr": "", "timeout": False}]
    with patch.object(validator, "_run_cmd_with_timeout", side_effect=responses) as mock_run:
        result = MAVEN.run_tests(validator, "com.acme.FooTest", module="core")
    goals = ["test", "-pl", "core", "-am", "-Dsurefire.failIfNoSpecifiedTests=false", "-DfailIfNoTests=false", "-Dtest=com.acme.FooTest"]
    argvs = [c.args[0] for c in mock_run.call_args_list]
    assert argvs[2] == ["mvn", GATE_MODE, "-B", "-o", f"-Dmaven.repo.local={MAVEN_CACHE_MOUNT}", *goals]
    assert argvs[1] == _acquisition_argv(["test", "-pl", "core", "-am", *_ZERO_TEST])
    assert result["success"] is True


def test_a_retry_still_missing_another_coordinate_after_the_zero_test_acquisition_is_acquisition_incomplete(tmp_path):
    """The realistic unsupported-provider case: the empty-layer first run fails on an early lifecycle artifact, the zero-test acquisition
    completes, and the retry lacks a DIFFERENT coordinate (the Surefire provider). The same-goals coordinate rule would return it unmarked to
    the regression comparator; after the zero-test acquisition it is the typed acquisition gap."""
    provider_missing = (
        "[ERROR] Failed to execute goal org.apache.maven.plugins:maven-surefire-plugin:3.6.0:test: Unable to generate classpath\n"
        "[ERROR] Cannot access central (https://repo.maven.apache.org/maven2) in offline mode and the artifact "
        "org.apache.maven.surefire:surefire-junit-platform:jar:3.6.0 has not been downloaded from it before.\n")
    validator = _contained_validator(tmp_path)
    responses = [{"returncode": 1, "stdout": "", "stderr": _DIFFERENT_MISSING_DEP_STDERR, "timeout": False},
                 {"returncode": 0, "stdout": "[INFO] Tests run: 0", "stderr": "", "timeout": False},
                 {"returncode": 1, "stdout": "", "stderr": provider_missing, "timeout": False}]
    with patch.object(validator, "_run_cmd_with_timeout", side_effect=responses) as mock_run:
        result = validator._run_maven_cmd(["test", "-fae"], cwd=str(tmp_path), timeout=300)
    assert mock_run.call_args_list[1].args[0] == _acquisition_argv(["test", "-fae", *_ZERO_TEST])
    assert result["returncode"] == 1 and result["acquisition_incomplete"] is True
    assert result["stderr"].startswith("MAVEN_ACQUISITION_INCOMPLETE:") and "zero-test" in result["stderr"]


def test_a_zero_test_acquisition_whose_retry_runs_and_fails_tests_is_never_acquisition_incomplete(tmp_path):
    """Negative control for the rule above: the retry resolved everything and only tests failed (the Run 4 s1 shape) - an ordinary failed
    run the comparator owns."""
    _, result = _acquire_then_retry(tmp_path, _ACQUISITION_EXITED_1, _RUN4_S1_RETRY_STDOUT)
    assert "acquisition_incomplete" not in result and "MAVEN_ACQUISITION_INCOMPLETE:" not in result["stderr"]


# --- ADAPTIVE-DEPENDENCY-CLOSURE-001: definitive absence from Maven Resolver's own records (shapes MEASURED, real contained acquisition, 2026-12-17) -------------
import os  # noqa: E402 - kept with the section it serves
import time  # noqa: E402

from kriya.tools.dependency_execution import (  # noqa: E402
    ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES,
    maven_absence_ancestry,
    maven_absence_verdict,
    snapshot_maven_resolver_records,
)

_JE_OFFLINE = (
    "[ERROR] Failed to execute goal on project spring-ignite-qpid: Could not resolve dependencies for project com.example:spring-ignite-qpid:jar:1.0-SNAPSHOT\n"
    "[ERROR] dependency: com.sleepycat:je:jar:7.4.5 (runtime)\n"
    "[ERROR] \tCannot access central (https://repo.maven.apache.org/maven2) in offline mode and the artifact com.sleepycat:je:jar:7.4.5 has not been "
    "downloaded from it before.\n")
_CENTRAL = "https\\://repo.maven.apache.org/maven2/"
_APPROVED = ["repo.maven.apache.org"]
_COMPLETED = {"invoked": True, "timeout": False, "returncode": 1}


def _record(cache, name, body):
    directory = os.path.join(cache, "com", "sleepycat", "je", "7.4.5")
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, name), "w", encoding="utf-8") as handle:
        handle.write("#NOTE: This is a Maven Resolver internal implementation file, its format can be changed without prior notice.\n" + body)


def _not_found(stamp_ms):   # case A, measured: an empty error per repository asked
    return f"{_CENTRAL}.lastUpdated={stamp_ms}\n{_CENTRAL}.error=\n"


def _snapshot_around(cache, write):
    start = time.time()
    write()
    return snapshot_maven_resolver_records(cache, window_start=start, window_end=time.time())


def test_a_fresh_not_found_record_of_the_named_coordinate_is_definitive_absence(tmp_path):
    cache = str(tmp_path)
    now = int(time.time() * 1000)
    snapshot = _snapshot_around(cache, lambda: (_record(cache, "je-7.4.5.pom.lastUpdated", _not_found(now)),
                                                _record(cache, "je-7.4.5.jar.lastUpdated", _not_found(now))))
    verdict = maven_absence_verdict(snapshot, _COMPLETED, _JE_OFFLINE, approved_hosts=_APPROVED)
    assert verdict["verdict"] == ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES
    assert verdict["coordinate"] == "com.sleepycat:je:jar:7.4.5" and verdict["repositories"] == ["https://repo.maven.apache.org/maven2"]


@pytest.mark.parametrize("case, acquisition, body, approved, output, reason", [
    # case B, measured: a repository outside the registry policy answered 403 through the proxy
    ("transfer", _COMPLETED, f"{_CENTRAL}.lastUpdated={{now}}\n{_CENTRAL}.error=\n"
     "https\\://download.oracle.com/maven/.lastUpdated={now}\nhttps\\://download.oracle.com/maven/.error=Could not transfer artifact com.sleepycat\\:je\\:pom\\:7.4.5 "
     "from/to oracle.releases (https\\://download.oracle.com/maven)\\: status code\\: 403, reason phrase\\: Forbidden (403)\n",
     _APPROVED + ["download.oracle.com"], _JE_OFFLINE, "TRANSFER_ERROR"),
    ("unapproved", _COMPLETED, "https\\://repo.example.org/m2/.lastUpdated={now}\nhttps\\://repo.example.org/m2/.error=\n", _APPROVED, _JE_OFFLINE,
     "UNAPPROVED_REPOSITORY"),
    ("timed-out", {"invoked": True, "timeout": True, "returncode": -1}, f"{_CENTRAL}.lastUpdated={{now}}\n{_CENTRAL}.error=\n", _APPROVED, _JE_OFFLINE,
     "ACQUISITION_NOT_COMPLETED"),
    ("not-invoked", {"invoked": False}, f"{_CENTRAL}.lastUpdated={{now}}\n{_CENTRAL}.error=\n", _APPROVED, _JE_OFFLINE, "ACQUISITION_NOT_COMPLETED"),
    ("other-coordinate", _COMPLETED, f"{_CENTRAL}.lastUpdated={{now}}\n{_CENTRAL}.error=\n", _APPROVED, _MISSING_DEP_STDERR, "NO_FRESH_RECORD"),
    ("unnamed", _COMPLETED, f"{_CENTRAL}.lastUpdated={{now}}\n{_CENTRAL}.error=\n", _APPROVED, "[ERROR] BUILD FAILURE\n", "UNCONFIRMED_COORDINATE"),
    ("embedded-stamp-stale", _COMPLETED, f"{_CENTRAL}.lastUpdated=1000\n{_CENTRAL}.error=\n", _APPROVED, _JE_OFFLINE, "STALE_RECORD"),
])
def test_anything_short_of_a_fresh_approved_not_found_keeps_the_environment_stop(tmp_path, case, acquisition, body, approved, output, reason):
    cache = str(tmp_path)
    now = int(time.time() * 1000)
    snapshot = _snapshot_around(cache, lambda: _record(cache, "je-7.4.5.jar.lastUpdated", body.format(now=now)))
    verdict = maven_absence_verdict(snapshot, acquisition, output, approved_hosts=approved)
    assert verdict == {"verdict": "INCONCLUSIVE", "reason": reason, "detail": verdict["detail"]}, case


def test_a_record_already_in_the_layer_before_the_acquisition_never_establishes_absence(tmp_path):
    """Case D, measured: Maven trusted a planted not-found record and never asked; its mtime precedes the acquisition window."""
    cache = str(tmp_path)
    _record(cache, "je-7.4.5.pom.lastUpdated", _not_found(int(time.time() * 1000)))
    time.sleep(1.2)
    now = int(time.time() * 1000)
    snapshot = _snapshot_around(cache, lambda: _record(cache, "je-7.4.5.jar.lastUpdated", _not_found(now)))
    assert maven_absence_verdict(snapshot, _COMPLETED, _JE_OFFLINE, approved_hosts=_APPROVED)["reason"] == "STALE_RECORD"


def test_model_text_that_maven_cannot_be_trusted_to_have_written_never_confirms_a_coordinate(tmp_path):
    cache = str(tmp_path)
    now = int(time.time() * 1000)
    snapshot = _snapshot_around(cache, lambda: _record(cache, "je-7.4.5.jar.lastUpdated", _not_found(now)))
    verdict = maven_absence_verdict(snapshot, _COMPLETED, _JE_OFFLINE, approved_hosts=_APPROVED, model_text_untrustworthy="packaging holds a line break")
    assert verdict["reason"] == "MODEL_TEXT_UNTRUSTWORTHY"


def _cached_pom(cache, group, artifact, version, dependencies):
    directory = os.path.join(cache, *group.split("."), artifact, version)
    os.makedirs(directory, exist_ok=True)
    deps = "".join(f"<dependency><groupId>{g}</groupId><artifactId>{a}</artifactId>{extra}</dependency>" for g, a, extra in dependencies)
    with open(os.path.join(directory, f"{artifact}-{version}.pom"), "w", encoding="utf-8") as handle:
        handle.write(f"<project xmlns='http://maven.apache.org/POM/4.0.0'><dependencies>{deps}</dependencies></project>")


def test_the_ancestry_is_reported_only_when_the_cached_poms_prove_one_chain(tmp_path):
    cache, project = str(tmp_path / "m2"), tmp_path / "pom.xml"
    project.write_text("<project><dependencies><dependency><groupId>org.apache.qpid</groupId><artifactId>qpid-broker</artifactId></dependency>"
                       "<dependency><groupId>org.apache.ignite</groupId><artifactId>ignite-core</artifactId></dependency></dependencies></project>")
    _cached_pom(cache, "org.apache.qpid", "qpid-broker", "9.2.1", [("org.apache.qpid", "qpid-bdbstore", "<scope>runtime</scope>")])
    _cached_pom(cache, "org.apache.qpid", "qpid-bdbstore", "9.2.1", [("com.sleepycat", "je", ""), ("org.junit", "junit", "<scope>test</scope>")])
    _cached_pom(cache, "org.apache.ignite", "ignite-core", "2.18.0", [])
    assert maven_absence_ancestry(cache, str(project), "com.sleepycat:je:7.4.5") == [
        "org.apache.qpid:qpid-broker:9.2.1", "org.apache.qpid:qpid-bdbstore:9.2.1", "com.sleepycat:je:7.4.5"]
    # a second shortest chain: not proven which one
    _cached_pom(cache, "org.apache.ignite", "ignite-core", "2.18.0", [("org.apache.qpid", "qpid-bdbstore", "")])
    assert maven_absence_ancestry(cache, str(project), "com.sleepycat:je:7.4.5") is None
    # an intermediate cached in two versions: not proven
    _cached_pom(cache, "org.apache.ignite", "ignite-core", "2.18.0", [])
    _cached_pom(cache, "org.apache.qpid", "qpid-bdbstore", "9.2.0", [("com.sleepycat", "je", "")])
    assert maven_absence_ancestry(cache, str(project), "com.sleepycat:je:7.4.5") is None


def _absence_runner(validator, *, plant_before: bool):
    """Offline runs name je both times; the registry-scoped acquisition writes the measured not-found records into the scope's real layer
    (``plant_before``: the record is already in the layer before the acquisition starts - the stale case)."""
    cache = validator._maven_cache_dir()  # pylint: disable=protected-access
    if plant_before:
        _record(cache, "je-7.4.5.jar.lastUpdated", _not_found(int(time.time() * 1000)))
        time.sleep(1.2)

    def run(argv, **kwargs):
        if kwargs.get("network") == NetworkAuthority.DEPENDENCY_REGISTRY_ONLY:
            if not plant_before:
                _record(cache, "je-7.4.5.jar.lastUpdated", _not_found(int(time.time() * 1000)))
            return {"returncode": 1, "stdout": "[ERROR] Could not find artifact com.sleepycat:je:jar:7.4.5 in central", "stderr": ""}
        return {"returncode": 1, "stdout": "", "stderr": _JE_OFFLINE}
    return run


@pytest.mark.parametrize("goals", [["test"], ["clean", "compile"]])
def test_the_acquisition_owner_attaches_the_verdict_beside_the_unchanged_no_verdict_marker(tmp_path, goals):
    validator = _contained_validator(tmp_path)
    with patch.object(validator, "_run_cmd_with_timeout", side_effect=_absence_runner(validator, plant_before=False)):
        result = validator._run_maven_cmd(goals, cwd=str(tmp_path), timeout=120)
    assert result["acquisition_incomplete"] is True                        # every existing consumer still sees the no-verdict fact
    assert result["dependency_absence"]["verdict"] == ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES
    assert result["dependency_absence"]["coordinate"] == "com.sleepycat:je:jar:7.4.5"
    assert validator._validation_result(False, "", result)["dependency_absence"] == result["dependency_absence"]   # transported to the gate result


def test_the_acquisition_owner_draws_no_verdict_from_a_record_that_predates_its_acquisition(tmp_path):
    validator = _contained_validator(tmp_path)
    with patch.object(validator, "_run_cmd_with_timeout", side_effect=_absence_runner(validator, plant_before=True)):
        result = validator._run_maven_cmd(["test"], cwd=str(tmp_path), timeout=120)
    assert result["acquisition_incomplete"] is True and "dependency_absence" not in result


def test_a_coordinate_of_the_projects_own_reactor_is_never_absent_from_a_registry(tmp_path):
    validator = _contained_validator(tmp_path)
    (tmp_path / "pom.xml").write_text("<project><groupId>com.sleepycat</groupId><artifactId>je</artifactId><version>7.4.5</version></project>")
    with patch.object(validator, "_run_cmd_with_timeout", side_effect=_absence_runner(validator, plant_before=False)):
        result = validator._run_maven_cmd(["test"], cwd=str(tmp_path), timeout=120)
    assert result["acquisition_incomplete"] is True and "dependency_absence" not in result


def test_the_compile_check_resolves_the_test_scope_only_when_asked(tmp_path):
    validator = _contained_validator(tmp_path)
    seen = []
    with patch.object(validator, "_run_maven_cmd", side_effect=lambda goals, **k: seen.append(goals) or {"returncode": 1, "stdout": "", "stderr": "x"}):
        validator.run_compile_check(["pom.xml"])
        validator.run_compile_check(["pom.xml"], resolve_test_scope=True)
        validator.run_compile_check(["pom.xml"])
    assert [goals[1] for goals in seen] == ["compile", "test-compile", "compile"]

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

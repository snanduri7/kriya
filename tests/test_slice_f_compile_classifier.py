"""Slice F (COMPILE-GATE-CONVICTION-WITHOUT-VERDICT-001; owner decisions 2026-10-28): source compilation is convicted only from positive, trustworthy, LOCATED compiler evidence.

MEASURED at 7839c0e (``WAVE2_SLICEF_CHARACTERIZATION_2026-10-28/matrix.py``, the real PolymorphicValidator and adapter chain with only the process seams injected): a Maven or
Gradle that ran, failed and left no located source diagnostic - a timeout, a signal (host rc -9, contained rc 137), an invalid operator settings file, a resolution /
acquisition / transfer failure, an empty or bare-summary failure - was returned as an ordinary ``Maven compilation failed`` with no ``environment_reason_code`` (16 of 24
cases), so ``gate_orchestrator`` handed the Developer a repair request for source no compiler had judged.

Real Maven 3.9.16 output is recorded in ``tests/fixtures/maven_compile/recorded_maven_compile.json``; the measurement showed that the final OFFLINE messages for a bad
coordinate and for a legitimate dependency that is merely absent from the cache are IDENTICAL, so ambiguous dependency / plugin resolution is a no-verdict and project
ownership is never inferred from free text. Gradle output below is the canonical javac form built by hand (no Gradle on the characterization host); the real contained Gradle run is
the confirmation. W2-16 (the POM-validation classifier) is separate and unchanged: ``classify_maven_validate_failure`` is pinned below."""
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from kriya.config import AppConfig
from kriya.tools import dependency_execution as de
from kriya.tools.dependency_execution import (
    COMPILE_NO_VERDICT_CODES,
    GRADLE_COMPILE_NO_DIAGNOSTICS,
    GRADLE_COMPILE_RESOLUTION_UNVERIFIED,
    GRADLE_COMPILE_TERMINATED,
    GRADLE_COMPILE_TIMED_OUT,
    MAVEN_COMPILE_NO_DIAGNOSTICS,
    MAVEN_COMPILE_OPERATOR_CONFIG_INVALID,
    MAVEN_COMPILE_RESOLUTION_UNVERIFIED,
    MAVEN_COMPILE_TERMINATED,
    MAVEN_COMPILE_TIMED_OUT,
    MAVEN_VALIDATE_NO_VERDICT_CODES,
    classify_compile_failure,
    classify_maven_validate_failure,
)
from kriya.tools.validate import PolymorphicValidator

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "maven_compile" / "recorded_maven_compile.json").read_text(encoding="utf-8"))
LOCATED_MAVEN = "[ERROR] /ws/src/main/java/App.java:[1,24] incompatible types: java.lang.String cannot be converted to int"
LOCATED_GRADLE = "/ws/src/main/java/App.java:1: error: incompatible types: String cannot be converted to int"
MAVEN_SUMMARY = ("[ERROR] COMPILATION ERROR : \n[INFO] BUILD FAILURE\n[ERROR] Failed to execute goal org.apache.maven.plugins:maven-compiler-plugin:3.11.0:compile "
                 "(default-compile) on project a: Compilation failure")
GRADLE_SUMMARY = "FAILURE: Build failed with an exception.\n* What went wrong:\nExecution failed for task ':compileJava'.\n> Compilation failed; see the compiler error output for details."
GRADLE_RESOLVE = ("FAILURE: Build failed with an exception.\n* What went wrong:\nCould not resolve all files for configuration ':compileClasspath'.\n"
                  "> Could not resolve org.foo:bar:9.9.\n  > No cached version of org.foo:bar:9.9 available for offline mode.")


def _maven(output, rc=1, timed_out=False):
    return classify_compile_failure("maven", rc, timed_out, output)


def _gradle(output, rc=1, timed_out=False):
    return classify_compile_failure("gradle", rc, timed_out, output)


# -- real recorded Maven output ---------------------------------------------------------------------------------------------------------
def test_real_maven_located_compiler_error_is_a_source_failure():
    assert _maven(RECORDED["compile_error_located"]["output"]) is None
    assert _maven(RECORDED["contained_compile_error_located"]["output"]) is None          # the real OCI run: `[ERROR] /kriya/workspace/...App.java:[2,53] ...`


RECORDED_GRADLE = json.loads((Path(__file__).parent / "fixtures" / "gradle_compile" / "recorded_gradle_compile.json").read_text(encoding="utf-8"))


def test_real_contained_gradle_output_is_classified_by_the_same_rules():
    """Real Gradle 8 output from the contained confirmation: the located form is `/kriya/workspace/<path>.java:<line>: error: ...` (an absolute path), and a dependency the
    offline run cannot find - with the acquisition-incomplete marker Kriya prepends - is the ambiguous-resolution no-verdict."""
    located = RECORDED_GRADLE["compile_error_located"]
    assert "/kriya/workspace/src/main/java/demo/App.java:2: error: incompatible types" in located["output"] and _gradle(located["output"], located["returncode"]) is None
    unresolved = RECORDED_GRADLE["bad_dependency_offline_after_acquisition"]
    assert "GRADLE_ACQUISITION_INCOMPLETE:" in unresolved["output"] and _gradle(unresolved["output"], unresolved["returncode"]) == GRADLE_COMPILE_RESOLUTION_UNVERIFIED


RESOLUTION_CASES = [name for name in RECORDED if name not in ("_provenance", "compile_error_located", "contained_compile_error_located")]


@pytest.mark.parametrize("name", RESOLUTION_CASES)
def test_every_real_maven_resolution_acquisition_or_transfer_failure_is_a_no_verdict(name):
    assert _maven(RECORDED[name]["output"], RECORDED[name]["returncode"]) == MAVEN_COMPILE_RESOLUTION_UNVERIFIED


def test_a_bad_coordinate_and_a_legitimate_but_uncached_dependency_get_the_same_safe_class():
    """The final offline messages differ only in the coordinate: ownership is not inferable from text, so both are the same no-verdict until an authoritative classifier exists."""
    bad = RECORDED["bad_dependency_offline_fresh_cache"]["output"]
    real = RECORDED["real_dependency_uncached_offline"]["output"]
    assert "org.zzbad:nothing" in bad and "com.google.guava:guava" in real and "in offline mode" in bad and "in offline mode" in real
    assert _maven(bad) == _maven(real) == MAVEN_COMPILE_RESOLUTION_UNVERIFIED


# -- the located-evidence rule ----------------------------------------------------------------------------------------------------------
def test_a_generic_summary_alone_never_convicts_the_source():
    assert _maven(MAVEN_SUMMARY) == MAVEN_COMPILE_NO_DIAGNOSTICS
    assert _gradle(GRADLE_SUMMARY) == GRADLE_COMPILE_NO_DIAGNOSTICS


def test_a_summary_supports_located_evidence_but_does_not_replace_it():
    assert _maven(f"{LOCATED_MAVEN}\n{MAVEN_SUMMARY}") is None
    assert _gradle(f"{LOCATED_GRADLE}\n1 error\n{GRADLE_SUMMARY}") is None


@pytest.mark.parametrize("text", ["", "   \n", "[INFO] Scanning for projects...\n[INFO] BUILD FAILURE", "Killed"])
def test_empty_or_non_diagnostic_non_zero_output_is_a_no_verdict(text):
    assert _maven(text) == MAVEN_COMPILE_NO_DIAGNOSTICS
    assert _gradle(text) == GRADLE_COMPILE_NO_DIAGNOSTICS


@pytest.mark.parametrize("line", [
    "[WARNING] /ws/App.java:[3,5] [rawtypes] found raw type: List",          # warning level: neither a conviction ...
    "      [ERROR] /ws/App.java:[1,24] incompatible types",                  # not at the start of a build-output line (an echo)
    "/ws/App.java:[1,24] incompatible types",                                 # no Maven prefix
    "[ERROR] App.java: incompatible types",                                   # no location
    "[ERROR] /ws/App.txt:[1,24] incompatible types",                          # not a Java source
    "[ERROR]  /ws/App.java:[1,24] incompatible types",                        # a space after the prefix: a continuation line of another message
])
def test_maven_text_that_is_not_an_anchored_located_error_does_not_convict(line):
    assert _maven(line) == MAVEN_COMPILE_NO_DIAGNOSTICS


@pytest.mark.parametrize("line", [
    "  /ws/App.java:1: error: incompatible types",                            # indented: a javac-echoed source line or a quotation
    "//ws/App.java:1: error: incompatible types",                             # a `//` comment line javac echoes from the candidate
    "/ws/App.java:1: warning: [rawtypes] found raw type",                     # a warning
    "App.java:1: error: incompatible types",                                  # not an absolute path
    "> /ws/App.java:1: error: incompatible types",                            # a failure-report quotation
    "/ws/App.txt:1: error: incompatible types",
])
def test_gradle_text_that_is_not_an_anchored_located_error_does_not_convict(line):
    assert _gradle(line) == GRADLE_COMPILE_NO_DIAGNOSTICS


def test_candidate_echoed_resolution_words_outside_error_lines_do_not_suppress_a_located_conviction():
    """Warning-level transfer / metadata noise, and resolution-looking words in a non-error line, never suppress trustworthy compiler evidence (owner rule 2)."""
    noise = ("[WARNING] Could not transfer metadata org.foo:bar/maven-metadata.xml from/to central (https://repo.maven.apache.org/maven2): Connect timed out\n"
             "[WARNING] The POM for org.foo:bar:jar:1 is missing, no dependency information available\n"
             "[INFO] Could not resolve nothing here\n")
    assert _maven(f"{noise}{LOCATED_MAVEN}\n{MAVEN_SUMMARY}") is None


def test_a_located_diagnostic_whose_own_message_quotes_resolution_words_still_convicts():
    quoted = "[ERROR] /ws/src/main/java/App.java:[7,9] cannot find symbol: class CouldNotResolve (Could not resolve dependencies is only a message)"
    assert _maven(quoted) is None


def test_error_level_resolution_failure_is_a_no_verdict_even_beside_a_located_line():
    """Maven resolves before it compiles, so the two never coexist in real output; the rule if they ever did is fail-closed."""
    assert _maven(f"{LOCATED_MAVEN}\n[ERROR] Could not transfer artifact org.foo:bar:pom:1 from/to central (https://x): Connect timed out") == MAVEN_COMPILE_RESOLUTION_UNVERIFIED


def test_the_acquisition_incomplete_marker_is_a_no_verdict():
    assert _maven("MAVEN_ACQUISITION_INCOMPLETE: offline execution for goals ['clean', 'compile'] reports a missing dependency") == MAVEN_COMPILE_RESOLUTION_UNVERIFIED
    assert _gradle("GRADLE_ACQUISITION_INCOMPLETE: offline execution for tasks ['compileJava'] reports a missing dependency") == GRADLE_COMPILE_RESOLUTION_UNVERIFIED


def test_invalid_operator_settings_are_a_no_verdict():
    text = "[ERROR] 1 problem was encountered while building the effective settings\n[FATAL] Non-parseable settings /root/.m2/settings.xml: Duplicated tag: 'servers' @ line 2, column 54"
    assert _maven(text) == MAVEN_COMPILE_OPERATOR_CONFIG_INVALID


@pytest.mark.parametrize("output", [GRADLE_RESOLVE, "Could not GET 'https://repo.maven.apache.org/x.pom'. Received status code 503",
                                    "> Could not HEAD 'https://x'. Connect timed out", "java.net.UnknownHostException: services.gradle.org",
                                    "Plugin [id: 'org.foo.plugin', version: '9.9'] was not found in any of the following sources:"])
def test_gradle_resolution_acquisition_and_transfer_failures_are_a_no_verdict(output):
    assert _gradle(output) == GRADLE_COMPILE_RESOLUTION_UNVERIFIED


def test_gradle_javac_warnings_beside_a_located_error_still_convict():
    assert _gradle(f"/ws/App.java:3: warning: [rawtypes] found raw type: List\n{LOCATED_GRADLE}\n1 error\n1 warning") is None


# -- the exit-status rules -----------------------------------------------------------------------------------------------------------
def test_a_timeout_and_a_host_signal_are_no_verdicts_whatever_the_output_says():
    assert _maven(LOCATED_MAVEN, rc=-1, timed_out=True) == MAVEN_COMPILE_TIMED_OUT
    assert _gradle(LOCATED_GRADLE, rc=-1, timed_out=True) == GRADLE_COMPILE_TIMED_OUT
    assert _maven(LOCATED_MAVEN, rc=-9) == MAVEN_COMPILE_TERMINATED
    assert _gradle(LOCATED_GRADLE, rc=-9) == GRADLE_COMPILE_TERMINATED


@pytest.mark.parametrize("rc", [129, 130, 134, 137, 139, 143, 159])
def test_a_contained_signal_style_exit_with_no_located_diagnostic_is_terminated(rc):
    assert _maven("[INFO] Scanning...", rc=rc) == MAVEN_COMPILE_TERMINATED
    assert _gradle("> Task :compileJava", rc=rc) == GRADLE_COMPILE_TERMINATED
    assert _maven("", rc=rc) == MAVEN_COMPILE_TERMINATED


def test_a_contained_signal_style_exit_after_a_located_diagnostic_still_convicts_what_javac_judged():
    assert _maven(LOCATED_MAVEN, rc=137) is None and _gradle(LOCATED_GRADLE, rc=137) is None


@pytest.mark.parametrize("rc", [1, 2, 127, 128, 160, 255])
def test_an_ordinary_non_zero_exit_with_no_diagnostic_is_not_called_a_signal(rc):
    assert _maven("[INFO] x", rc=rc) == MAVEN_COMPILE_NO_DIAGNOSTICS


# -- the vocabulary and the W2-16 boundary ---------------------------------------------------------------------------------------------
def test_the_compile_codes_are_compile_specific_and_worded_as_no_verdict_by_the_gate():
    assert COMPILE_NO_VERDICT_CODES <= MAVEN_VALIDATE_NO_VERDICT_CODES
    assert all("_COMPILE_" in code for code in COMPILE_NO_VERDICT_CODES) and len(COMPILE_NO_VERDICT_CODES) == 13   # 10 Maven/Gradle (incl. MAVEN_COMPILE_MODEL_TEXT_CONTAMINATED, Step-3 residuals) + the 3 raw-javac twins (COMPILE-GATE-RAW-JAVAC-CONVICTION-WITHOUT-VERDICT-001)
    validate_names = {value for name, value in vars(de).items() if name.startswith("MAVEN_VALIDATE_") and isinstance(value, str)
                      and name != "MAVEN_VALIDATE_NO_VERDICT_CODES"}
    assert not (COMPILE_NO_VERDICT_CODES & validate_names)     # no validation-specific code name is reused


def test_the_pom_validation_classifier_is_unchanged():
    """W2-16 is separate: Slice F did not touch classify_maven_validate_failure (a 137 with no output stays NO_DIAGNOSTICS there, a `< 0` status stays TERMINATED)."""
    assert classify_maven_validate_failure(137, False, "") == de.MAVEN_VALIDATE_NO_DIAGNOSTICS
    assert classify_maven_validate_failure(-9, False, "") == de.MAVEN_VALIDATE_TERMINATED
    assert classify_maven_validate_failure(-1, True, "") == de.MAVEN_VALIDATE_TIMED_OUT


# -- the real adapter chain ----------------------------------------------------------------------------------------------------------
POM = "<project><modelVersion>4.0.0</modelVersion><groupId>g</groupId><artifactId>a</artifactId><version>1</version></project>"
CHANGED = ["src/main/java/App.java"]


def _validator(root, build):
    root.mkdir(parents=True, exist_ok=True)
    (root / ("pom.xml" if build == "maven" else "build.gradle")).write_text(POM if build == "maven" else "plugins { id 'java' }\n")
    source = root / "src" / "main" / "java" / "App.java"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text('class App { int x = "not an int"; }')
    return PolymorphicValidator(str(root), autonomy_cfg=AppConfig().autonomy)


def _run(rc, out="", err="", **extra):
    return {"returncode": rc, "stdout": out, "stderr": err, "timeout": False, **extra}


# (label, tool result, expected code or None for a source failure)
MAVEN_MATRIX = [
    ("M1 located compiler error", _run(1, LOCATED_MAVEN + "\n" + MAVEN_SUMMARY), None),
    ("M1r real recorded located error", _run(1, RECORDED["compile_error_located"]["output"]), None),
    ("M2 timeout", _run(-1, "[INFO] Compiling", "", timeout=True), MAVEN_COMPILE_TIMED_OUT),
    ("M3 host signal", _run(-9, "[INFO] Scanning"), MAVEN_COMPILE_TERMINATED),
    ("M3b contained rc 137", _run(137, "[INFO] Scanning", "Killed"), MAVEN_COMPILE_TERMINATED),
    ("M4 offline resolution", _run(1, RECORDED["bad_dependency_offline_fresh_cache"]["output"]), MAVEN_COMPILE_RESOLUTION_UNVERIFIED),
    ("M4b acquisition marker", _run(1, "", "MAVEN_ACQUISITION_INCOMPLETE: offline execution still lacks a dependency\n[ERROR] x"), MAVEN_COMPILE_RESOLUTION_UNVERIFIED),
    ("M5 transfer failure", _run(1, RECORDED["registry_unreachable_transfer_failure"]["output"]), MAVEN_COMPILE_RESOLUTION_UNVERIFIED),
    ("M5b bad plugin", _run(1, RECORDED["bad_plugin_version_registry_not_found"]["output"]), MAVEN_COMPILE_RESOLUTION_UNVERIFIED),
    ("M5c uncached legitimate dependency", _run(1, RECORDED["real_dependency_uncached_offline"]["output"]), MAVEN_COMPILE_RESOLUTION_UNVERIFIED),
    ("M7 empty non-zero", _run(1), MAVEN_COMPILE_NO_DIAGNOSTICS),
    ("M7b non-diagnostic non-zero", _run(1, "[INFO] BUILD FAILURE"), MAVEN_COMPILE_NO_DIAGNOSTICS),
    ("M9 invalid operator settings", _run(1, "[ERROR] 1 problem was encountered while building the effective settings\n[FATAL] Non-parseable settings /x/settings.xml: Duplicated tag"),
     MAVEN_COMPILE_OPERATOR_CONFIG_INVALID),
    ("M10 warning noise + located error", _run(1, "[WARNING] Could not transfer metadata g:a/maven-metadata.xml from/to central: Connect timed out\n" + LOCATED_MAVEN), None),
]
GRADLE_MATRIX = [
    ("G1 located compiler error", _run(1, LOCATED_GRADLE + "\n1 error\n" + GRADLE_SUMMARY), None),
    ("G2 timeout", _run(-1, "> Task :compileJava", "", timeout=True), GRADLE_COMPILE_TIMED_OUT),
    ("G3 host signal", _run(-9, "> Task :compileJava"), GRADLE_COMPILE_TERMINATED),
    ("G3b contained rc 137", _run(137, "", "Killed"), GRADLE_COMPILE_TERMINATED),
    ("G4 offline resolution", _run(1, GRADLE_RESOLVE), GRADLE_COMPILE_RESOLUTION_UNVERIFIED),
    ("G5 transfer failure", _run(1, "", "> Could not GET 'https://repo.maven.apache.org/x.pom'. Connect timed out"), GRADLE_COMPILE_RESOLUTION_UNVERIFIED),
    ("G7 empty non-zero", _run(1), GRADLE_COMPILE_NO_DIAGNOSTICS),
    ("G7b bare summary", _run(1, GRADLE_SUMMARY), GRADLE_COMPILE_NO_DIAGNOSTICS),
    ("G10 javac warning + located error", _run(1, "/ws/App.java:3: warning: [rawtypes] found raw type\n" + LOCATED_GRADLE), None),
]


def _javac_sentinel(calls):
    def seam(_validator_self, cmd, cwd=None, **_kwargs):
        calls.append(list(cmd))
        return {"returncode": 1, "stdout": "", "stderr": "/ws/App.java:1: error: javac fallback consulted"}
    return seam


@pytest.mark.parametrize("label,result,code", MAVEN_MATRIX, ids=[m[0] for m in MAVEN_MATRIX])
def test_maven_adapter_matrix(tmp_path, label, result, code):
    calls = []
    validator = _validator(tmp_path, "maven")
    with patch.object(PolymorphicValidator, "_run_maven_cmd", return_value=dict(result)), \
            patch.object(PolymorphicValidator, "_run_cmd_with_timeout", new=_javac_sentinel(calls)):
        got = validator.run_compile_check(CHANGED)
    assert calls == []                                    # the downstream javac fallback is never consulted after Maven answered
    assert got["success"] is False
    if code is None:
        assert "environment_reason_code" not in got and got["output"].startswith("Maven compilation failed:")
    else:
        assert got["environment_reason_code"] == code
        assert "no trustworthy compilation verdict" in got["output"] and "Maven compilation failed" not in got["output"]
        assert got["returncode"] == result["returncode"]


@pytest.mark.parametrize("label,result,code", GRADLE_MATRIX, ids=[m[0] for m in GRADLE_MATRIX])
def test_gradle_adapter_matrix_through_the_real_gradle_runner(tmp_path, label, result, code, monkeypatch):
    monkeypatch.setenv("KRIYA_STATE_DIR", str(tmp_path / "state"))
    calls = []
    validator = _validator(tmp_path / "ws", "gradle")

    def seam(_self, cmd, cwd=None, **_kwargs):
        calls.append(list(cmd))
        return dict(result)
    with patch.object(PolymorphicValidator, "_run_cmd_with_timeout", new=seam):
        got = validator.run_compile_check(CHANGED)
    assert calls and all("javac" not in call[0] for call in calls)
    assert got["success"] is False
    if code is None:
        assert "environment_reason_code" not in got and got["output"].startswith("Gradle compilation failed:")
    else:
        assert got["environment_reason_code"] == code
        assert "no trustworthy compilation verdict" in got["output"] and "Gradle compilation failed" not in got["output"]


def test_the_acquisition_evidence_and_the_exit_status_travel_with_a_no_verdict(tmp_path):
    evidence = {"argv": ["mvn", "-B", "clean", "compile"], "invoked": True, "returncode": 1, "timeout": False,
                "stdout_tail": "", "stderr_tail": "[ERROR] Could not find artifact org.zzbad:nothing:jar:9.9.9 in central (https://repo.maven.apache.org/maven2)"}
    validator = _validator(tmp_path, "maven")
    with patch.object(PolymorphicValidator, "_run_maven_cmd",
                      return_value=_run(1, RECORDED["bad_dependency_offline_fresh_cache"]["output"], acquisition_evidence=evidence)):
        got = validator.run_compile_check(CHANGED)
    assert got["environment_reason_code"] == MAVEN_COMPILE_RESOLUTION_UNVERIFIED and got["acquisition_evidence"] == evidence and got["returncode"] == 1
    validator = _validator(tmp_path / "timed", "maven")
    with patch.object(PolymorphicValidator, "_run_maven_cmd", return_value=_run(-1, "[INFO] Compiling", "", timeout=True)):
        timed = validator.run_compile_check(CHANGED)
    assert timed["timed_out"] is True and "acquisition_evidence" not in timed


def test_a_source_failure_keeps_its_enrichment_and_execution_evidence_path(tmp_path):
    validator = _validator(tmp_path, "maven")
    with patch.object(PolymorphicValidator, "_run_maven_cmd", return_value=_run(1, LOCATED_MAVEN, toolchain_identity={"image": "maven:3.9"})):
        got = validator.run_compile_check(CHANGED)
    assert got["success"] is False and "environment_reason_code" not in got and "acquisition_evidence" not in got
    assert got.get("toolchain_identity") == {"image": "maven:3.9"} and LOCATED_MAVEN in got["output"]


def test_f9_protections_are_intact(tmp_path):
    """A Maven that never started, an OSError and an uninterpretable result stay typed no-verdicts; a successful Maven stays a PASS; a PASS is never produced by the new rules."""
    from kriya.tools.dependency_execution import MAVEN_COMPILE_INDETERMINATE, MAVEN_INVOCATION_FAILED

    for name, kwargs, code in (("never-started", dict(return_value=_run(127, "", "exec failed", target_started=False)), MAVEN_INVOCATION_FAILED),
                               ("oserror", dict(side_effect=FileNotFoundError("mvn")), MAVEN_INVOCATION_FAILED),
                               ("uninterpretable", dict(return_value={"stdout": ""}), MAVEN_COMPILE_INDETERMINATE)):
        validator = _validator(tmp_path / name, "maven")
        with patch.object(PolymorphicValidator, "_run_maven_cmd", **kwargs):
            got = validator.run_compile_check(["pom.xml"])
        assert got["success"] is False and got["environment_reason_code"] == code, name
    validator = _validator(tmp_path / "ok", "maven")
    classes = tmp_path / "ok" / "target" / "classes"
    classes.mkdir(parents=True)
    (classes / "App.class").write_bytes(b"\xca\xfe\xba\xbe")
    with patch.object(PolymorphicValidator, "_run_maven_cmd", return_value=_run(0, "[INFO] BUILD SUCCESS")):
        assert validator.run_compile_check(CHANGED)["success"] is True
    assert os.path.exists(classes / "App.class")


# -- MAVEN-SPOTLESS-CHECK-ATTRIBUTION-001 (owner GO 2026-11-20): Brownfield B1 run 2 ----------------------------------------------------------------
# MEASURED (run 20261120T211853-8ccffd1d at 5850b21): Spotless 3.10.2 `check` rejected the one file the candidate wrote; the output has no `File.java:[l,c]` line, so the
# gate reported MAVEN_COMPILE_NO_DIAGNOSTICS (infrastructure, terminal) and the Developer never saw the formatter's diagnostics. The recorded output below is that run's.
SPOTLESS = json.loads((Path(__file__).parent / "fixtures" / "maven_compile" / "b1_run2_spotless_check.json").read_text(encoding="utf-8"))
SPOTLESS_OUT = SPOTLESS["output"]
UTIL = "maven-resolver-util"
SPOTLESS_PATH = SPOTLESS["module_path"]
SPOTLESS_FILE = f"{UTIL}/{SPOTLESS_PATH}"
OTHER_FILE = f"{UTIL}/src/main/java/org/eclipse/aether/util/Other.java"
GOAL_LINE = ("[ERROR] Failed to execute goal com.diffplug.spotless:spotless-maven-plugin:3.10.2:check (default) on project maven-resolver-util: "
             "The following files had format violations:")
PATH_LINE = f"[ERROR]     {SPOTLESS_PATH}"
END_LINE = "[ERROR] Run 'mvn spotless:apply' to fix these violations."


def _module_pom(artifact_id, modules=()):
    listed = "".join(f"<module>{name}</module>" for name in modules)
    return (f"<project xmlns=\"http://maven.apache.org/POM/4.0.0\"><modelVersion>4.0.0</modelVersion><groupId>g</groupId><artifactId>{artifact_id}</artifactId>"
            f"<version>1</version>{'<packaging>pom</packaging><modules>' + listed + '</modules>' if modules else ''}</project>")


def _reactor(root, sources, modules=(UTIL, "maven-resolver-api")):
    """A two-module reactor (``<module directory>`` named after its artifactId unless given as ``directory=artifactId``) holding ``sources``."""
    root.mkdir(parents=True, exist_ok=True)
    directories = [entry.split("=")[0] for entry in modules]
    (root / "pom.xml").write_text(_module_pom("maven-resolver", directories), encoding="utf-8")
    for entry in modules:
        directory, _, artifact_id = entry.partition("=")
        (root / directory).mkdir(exist_ok=True)
        (root / directory / "pom.xml").write_text(_module_pom(artifact_id or directory), encoding="utf-8")
    for rel, text in sources.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


def _trees(tmp_path, *, baseline=None, candidate=None, modules=(UTIL, "maven-resolver-api")):
    base = _reactor(tmp_path / "base", {SPOTLESS_FILE: "class Old {}\n", OTHER_FILE: "class Other {}\n"} if baseline is None else baseline, modules)
    cand = _reactor(tmp_path / "cand", {SPOTLESS_FILE: "class New\n{\n}\n", OTHER_FILE: "class Other {}\n"} if candidate is None else candidate, modules)
    return base, cand


def _context(base, cand, files=(SPOTLESS_FILE,), written=(SPOTLESS_FILE,)):
    return de.MavenCandidateContext(str(cand), str(base) if base is not None else None, tuple(files), tuple(written) if written is not None else None)


def _spotless_gate(base, cand, output=SPOTLESS_OUT, *, files=(SPOTLESS_FILE,), written=(SPOTLESS_FILE,), raw_written=None, rc=1):
    """The real validator and Maven adapter; only the ``mvn`` process seam answers (with the recorded output). ``written``: the authorized-writer set the candidate
    gate hands its validator (None: a validator no candidate gate prepared)."""
    calls = []
    validator = PolymorphicValidator(str(cand), original_workspace_path=str(base) if base is not None else None, autonomy_cfg=AppConfig().autonomy)
    if written is not None:
        validator.candidate_write_paths = frozenset(written)
    if raw_written is not None:
        validator.candidate_write_paths = raw_written               # not the frozenset the gate hands over: never read as provenance
    with patch.object(PolymorphicValidator, "_run_maven_cmd", return_value=_run(rc, output)), \
            patch.object(PolymorphicValidator, "_run_cmd_with_timeout", new=_javac_sentinel(calls)):
        got = validator.run_compile_check(list(files))
    assert calls == []
    return got


def _replaced(old, new, text=SPOTLESS_OUT):
    assert text.count(old) == 1, old                       # the mutation is applied exactly once, never vacuously
    return text.replace(old, new)


def test_the_recorded_b1_run2_output_is_the_measured_block():
    import hashlib
    assert hashlib.sha256(SPOTLESS_OUT.encode("utf-8")).hexdigest() == SPOTLESS["output_sha256"]
    lines = SPOTLESS_OUT.split("\n")
    assert lines.count(GOAL_LINE) == 1 and lines.count(PATH_LINE) == 1 and lines.count(END_LINE) == 1
    assert not de._MAVEN_LOCATED_SOURCE_ERROR_RE.search(SPOTLESS_OUT)                       # noqa: SLF001 - why the old classifier had no located evidence
    assert de.maven_spotless_check_rejection(SPOTLESS_OUT) == de.MavenFormatterRejection(UTIL, (SPOTLESS_PATH,))


@pytest.mark.parametrize("baseline_has_the_file", [True, False], ids=["modified", "new_file"])
def test_b1_run2_candidate_owned_spotless_rejection_is_a_repairable_candidate_failure(tmp_path, baseline_has_the_file):
    """FIRST RED at 5850b21: this exact output through the real adapter gave environment_reason_code MAVEN_COMPILE_NO_DIAGNOSTICS."""
    base, cand = _trees(tmp_path, baseline=None if baseline_has_the_file else {OTHER_FILE: "class Other {}\n"})
    got = _spotless_gate(base, cand)
    assert got["success"] is False                                                           # the failed build stays a failure: never a PASS
    assert "environment_reason_code" not in got                                              # ... and is not an infrastructure stop
    assert got["output"].startswith("Maven compilation failed:")
    for evidence in (GOAL_LINE, PATH_LINE, "[ERROR]         -import·java.util.ArrayList;", END_LINE):
        assert evidence in got["output"]                                                     # the formatter's diagnostics reach the repair request intact


def test_without_candidate_context_the_same_output_stays_a_no_verdict(tmp_path):
    base, cand = _trees(tmp_path)
    assert _maven(SPOTLESS_OUT) == MAVEN_COMPILE_NO_DIAGNOSTICS
    assert classify_compile_failure("maven", 1, False, SPOTLESS_OUT, candidate_context=_context(base, cand)) is None       # the positive twin of every control below
    assert classify_compile_failure("gradle", 1, False, SPOTLESS_OUT, candidate_context=_context(base, cand)) == GRADLE_COMPILE_NO_DIAGNOSTICS
    assert classify_compile_failure("maven", 1, False, SPOTLESS_OUT, candidate_context=_context(base, cand, written=None)) == MAVEN_COMPILE_NO_DIAGNOSTICS
    assert classify_compile_failure("maven", 1, False, SPOTLESS_OUT, candidate_context=_context(base, cand, written=())) == MAVEN_COMPILE_NO_DIAGNOSTICS
    assert PolymorphicValidator(str(cand), autonomy_cfg=AppConfig().autonomy).candidate_write_paths is None      # no validator carries provenance unless a candidate gate set it


def _same_bytes(tmp_path):
    return _trees(tmp_path, candidate={SPOTLESS_FILE: "class Old {}\n", OTHER_FILE: "class Other {}\n"}) + ({},)


def _not_in_gate_files(tmp_path):
    return _trees(tmp_path) + ({"files": (OTHER_FILE,)},)


def _differs_from_baseline_but_is_not_a_current_candidate_write(tmp_path):
    return _trees(tmp_path) + ({"written": (OTHER_FILE,)},)          # e.g. an external edit, or Kriya's own correction: the bytes differ, the provenance does not name it


def _written_by_a_prior_unit_only(tmp_path):
    return _trees(tmp_path) + ({"written": ()},)                    # this unit wrote nothing: an earlier unit's difference is never this candidate's


def _missing_provenance(tmp_path):
    return _trees(tmp_path) + ({"written": None},)


def _provenance_of_the_wrong_type(tmp_path):
    return _trees(tmp_path) + ({"written": None, "raw_written": [SPOTLESS_FILE]},)


def _no_baseline(tmp_path):
    return (None, _trees(tmp_path)[1], {})


def _baseline_is_the_built_tree(tmp_path):
    cand = _trees(tmp_path)[1]
    return (cand, cand, {})


def _ambiguous_module(tmp_path):
    return _trees(tmp_path, modules=(UTIL, "maven-resolver-api", f"copy={UTIL}")) + ({},)


def _unknown_module(tmp_path):
    return _trees(tmp_path, modules=(f"{UTIL}=some-other-artifact", "maven-resolver-api")) + ({},)


def _symlinked_file(tmp_path):
    base, cand = _trees(tmp_path)
    (cand / SPOTLESS_FILE).unlink()
    os.symlink(str(cand / OTHER_FILE), str(cand / SPOTLESS_FILE))
    return base, cand, {}


def _missing_file(tmp_path):
    base, cand = _trees(tmp_path)
    (cand / SPOTLESS_FILE).unlink()
    return base, cand, {}


def _malformed_module_pom(tmp_path):
    base, cand = _trees(tmp_path)
    (cand / "maven-resolver-api" / "pom.xml").write_text("<project><artifactId>x</artifactId>", encoding="utf-8")
    return base, cand, {}


TREE_CONTROLS = {
    "non_candidate_path_same_bytes_as_baseline": (_same_bytes, MAVEN_COMPILE_NO_DIAGNOSTICS),
    "path_not_in_the_gate_file_list": (_not_in_gate_files, MAVEN_COMPILE_NO_DIAGNOSTICS),
    "differs_from_baseline_but_is_not_a_current_candidate_write": (_differs_from_baseline_but_is_not_a_current_candidate_write, MAVEN_COMPILE_NO_DIAGNOSTICS),
    "written_by_a_prior_unit_only": (_written_by_a_prior_unit_only, MAVEN_COMPILE_NO_DIAGNOSTICS),
    "missing_provenance": (_missing_provenance, MAVEN_COMPILE_NO_DIAGNOSTICS),
    "provenance_of_the_wrong_type": (_provenance_of_the_wrong_type, MAVEN_COMPILE_NO_DIAGNOSTICS),
    "no_baseline_tree": (_no_baseline, MAVEN_COMPILE_NO_DIAGNOSTICS),
    "baseline_is_the_built_tree": (_baseline_is_the_built_tree, MAVEN_COMPILE_NO_DIAGNOSTICS),
    "ambiguous_module_two_declare_the_artifact": (_ambiguous_module, MAVEN_COMPILE_NO_DIAGNOSTICS),
    "unknown_module": (_unknown_module, MAVEN_COMPILE_NO_DIAGNOSTICS),
    "symlinked_candidate_file": (_symlinked_file, MAVEN_COMPILE_NO_DIAGNOSTICS),
    "named_file_does_not_exist": (_missing_file, MAVEN_COMPILE_NO_DIAGNOSTICS),
    # a POM that is not well-formed makes ALL of Maven's text unattributable (the existing model-text guard, which answers before this case is reached)
    "reactor_pom_not_well_formed": (_malformed_module_pom, de.MAVEN_COMPILE_MODEL_TEXT_CONTAMINATED),
}


@pytest.mark.parametrize("name", sorted(TREE_CONTROLS))
def test_a_spotless_rejection_the_filesystem_does_not_attribute_to_the_candidate_stays_a_no_verdict(tmp_path, name):
    build, code = TREE_CONTROLS[name]
    base, cand, options = build(tmp_path)
    got = _spotless_gate(base, cand, **options)
    assert got["success"] is False and got["environment_reason_code"] == code
    assert "Maven compilation failed" not in got["output"]


TEXT_CONTROLS = {
    "apply_mode": lambda: _replaced(":check (default) on project", ":apply (default) on project"),
    "another_plugin": lambda: _replaced("com.diffplug.spotless:spotless-maven-plugin:3.10.2:check", "org.apache.rat:apache-rat-plugin:0.16.1:check"),
    "missing_failed_goal_evidence": lambda: _replaced(GOAL_LINE + "\n", ""),
    "failed_goal_line_not_at_line_start": lambda: _replaced(GOAL_LINE, "[INFO] " + GOAL_LINE),
    "two_failed_goals": lambda: _replaced(GOAL_LINE, "[ERROR] Failed to execute goal org.example:other-plugin:1:run (x) on project maven-resolver-util: boom\n" + GOAL_LINE),
    "path_traversal": lambda: _replaced(PATH_LINE, f"[ERROR]     ../{SPOTLESS_FILE}"),
    "path_traversal_inside": lambda: _replaced(PATH_LINE, f"[ERROR]     src/../{SPOTLESS_PATH}"),
    "absolute_path": lambda: _replaced(PATH_LINE, f"[ERROR]     /{SPOTLESS_PATH}"),
    "second_named_file_not_candidate_owned": lambda: _replaced(PATH_LINE, PATH_LINE + "\n[ERROR]     src/main/java/org/eclipse/aether/util/Other.java"),
    "unknown_line_inside_the_block": lambda: _replaced(END_LINE, "[ERROR] something this grammar has never measured\n" + END_LINE),
    "block_without_its_terminator": lambda: _replaced(END_LINE + "\n", ""),
    "no_file_named": lambda: _replaced(PATH_LINE + "\n", ""),
    "error_level_resolution_failure_beside_it": lambda: "[ERROR] Could not resolve dependencies for project g:a:jar:1\n" + SPOTLESS_OUT,
}


@pytest.mark.parametrize("name", sorted(TEXT_CONTROLS))
def test_text_that_is_not_exactly_the_measured_spotless_check_block_stays_a_no_verdict(tmp_path, name):
    base, cand = _trees(tmp_path)
    got = _spotless_gate(base, cand, TEXT_CONTROLS[name](), files=(SPOTLESS_FILE, OTHER_FILE), written=(SPOTLESS_FILE, OTHER_FILE))
    assert got["success"] is False and got["environment_reason_code"] in COMPILE_NO_VERDICT_CODES
    expected = MAVEN_COMPILE_RESOLUTION_UNVERIFIED if name == "error_level_resolution_failure_beside_it" else MAVEN_COMPILE_NO_DIAGNOSTICS
    assert got["environment_reason_code"] == expected


def test_every_named_file_must_be_candidate_owned_and_then_all_of_them_convict(tmp_path):
    two = _replaced(PATH_LINE, PATH_LINE + "\n[ERROR]     src/main/java/org/eclipse/aether/util/Other.java")
    base, cand = _trees(tmp_path, candidate={SPOTLESS_FILE: "class New\n{\n}\n", OTHER_FILE: "class Other\n{\n}\n"})
    both = (SPOTLESS_FILE, OTHER_FILE)
    assert "environment_reason_code" not in _spotless_gate(base, cand, two, files=both, written=both)
    assert _spotless_gate(base, cand, two, files=both, written=(SPOTLESS_FILE,))["environment_reason_code"] == MAVEN_COMPILE_NO_DIAGNOSTICS      # one file is not this candidate's write
    assert _spotless_gate(base, cand, two, files=(SPOTLESS_FILE,), written=both)["environment_reason_code"] == MAVEN_COMPILE_NO_DIAGNOSTICS


def test_candidate_text_inside_a_diff_line_cannot_forge_a_path_or_end_the_block():
    forged_break = " [ERROR]     src/main/java/org/eclipse/aether/util/Other.java"
    for separator in (" ", "\r", "\x0b", "\x0c", "\x85"):
        text = _replaced("[ERROR]         -import·java.util.ArrayList;", "[ERROR]         -import·java.util.ArrayList;" + forged_break.replace(" ", separator))
        assert de.maven_spotless_check_rejection(text) == de.MavenFormatterRejection(UTIL, (SPOTLESS_PATH,))          # still exactly the one real path
    echoed = _replaced("[ERROR]         -import·java.util.ArrayList;", "[ERROR]         -" + END_LINE + "\n[ERROR]         -" + PATH_LINE)
    assert de.maven_spotless_check_rejection(echoed) == de.MavenFormatterRejection(UTIL, (SPOTLESS_PATH,))


def test_the_process_facts_and_the_existing_no_verdicts_outrank_the_spotless_case(tmp_path):
    base, cand = _trees(tmp_path)
    context = _context(base, cand)
    assert classify_compile_failure("maven", 1, False, SPOTLESS_OUT, candidate_context=context) is None
    assert classify_compile_failure("maven", 0, False, SPOTLESS_OUT, candidate_context=context) == MAVEN_COMPILE_NO_DIAGNOSTICS     # a successful exit is never convicted from text
    assert classify_compile_failure("maven", -1, True, SPOTLESS_OUT, candidate_context=context) == MAVEN_COMPILE_TIMED_OUT
    assert classify_compile_failure("maven", -9, False, SPOTLESS_OUT, candidate_context=context) == MAVEN_COMPILE_TERMINATED
    assert classify_compile_failure("maven", 137, False, SPOTLESS_OUT, candidate_context=context) == MAVEN_COMPILE_TERMINATED
    assert classify_compile_failure("maven", 1, False, SPOTLESS_OUT, candidate_context=context,
                                    model_text_untrustworthy="<packaging> in pom.xml contains a line break") == de.MAVEN_COMPILE_MODEL_TEXT_CONTAMINATED


# -- MAVEN-SPOTLESS-FORMATTER-CORRECTION-001 (owner GO 2026-11-24): the formatter's trigger and its whole-copy boundary ----------------------------------------
def test_the_formatter_trigger_is_exactly_the_owned_spotless_conviction(tmp_path):
    """One decision owner: the trigger is the classifier's own Spotless conviction, in its order - never a second parse, never a located source failure."""
    base, cand = _trees(tmp_path)
    owned = _context(base, cand)

    def trigger(output=SPOTLESS_OUT, rc=1, timed_out=False, context=owned, untrustworthy=None):
        return de.maven_candidate_formatter_rejection(rc, timed_out, output, model_text_untrustworthy=untrustworthy, candidate_context=context)

    assert trigger() == de.MavenFormatterRejection(UTIL, (SPOTLESS_PATH,))
    assert trigger(context=_context(base, cand, written=())) is None                              # not this work unit's file
    assert trigger(context=None) is None                                                          # no candidate gate: no provenance
    assert trigger(LOCATED_MAVEN + "\n" + SPOTLESS_OUT) is None                                    # a located diagnostic is the Developer's
    assert trigger(rc=0) is None and trigger(rc=-1, timed_out=True) is None and trigger(rc=137) is None
    assert trigger(untrustworthy="<packaging> in pom.xml contains a line break") is None
    assert trigger(_replaced(GOAL_LINE, GOAL_LINE.replace(":check (default)", ":apply (default)"))) is None                      # not the measured check block


def _formatter_tree(root):
    """A reactor copy as the formatter sees it: two modules, two candidate files and one repository file."""
    tree = _reactor(root, {SPOTLESS_FILE: "class New\n{\n}\n", OTHER_FILE: "class Other {}\n",
                           "maven-resolver-api/src/main/java/Api.java": "interface Api {}\n"})
    return tree, de.tree_file_identities(str(tree))


@pytest.mark.parametrize("name, act, violation", [
    ("a_file_outside_the_authorized_set", lambda t: (t / "maven-resolver-api/src/main/java/Api.java").write_text("interface Api { }\n"),
     "changed maven-resolver-api/src/main/java/Api.java"),
    ("a_deletion", lambda t: (t / OTHER_FILE).unlink(), f"deleted {OTHER_FILE}"),
    ("a_creation_outside_a_build_directory", lambda t: (t / f"{UTIL}/Extra.java").write_text("class Extra {}\n"), f"created {UTIL}/Extra.java"),
    ("a_mode_change_of_an_authorized_file", lambda t: os.chmod(t / SPOTLESS_FILE, 0o755), f"mode or kind changed {SPOTLESS_FILE}"),
    ("a_link_in_a_build_directory", lambda t: os.symlink("/etc/hosts", t / UTIL / "target" / "x"),
     f"created {UTIL}/target/x"),
])
def test_the_formatter_copy_admits_only_byte_changes_of_authorized_files(tmp_path, name, act, violation):
    """The whole copy is the boundary, never the plugin's own file scoping: the authorized change alone is staged-able; every other difference refuses."""
    tree, before = _formatter_tree(tmp_path / "copy")
    (tree / SPOTLESS_FILE).write_text("class New {}\n")
    (tree / UTIL / "target").mkdir(exist_ok=True)
    (tree / UTIL / "target" / "spotless-index").write_text("index\n")                                 # the formatter's own index, in a reactor build directory
    roots = de.maven_module_build_dirs(str(tree))
    assert f"{UTIL}{os.sep}target" in roots and f"maven-resolver-api{os.sep}target" in roots
    authorized = (SPOTLESS_FILE, OTHER_FILE)
    assert de.formatter_tree_changes(before, de.tree_file_identities(str(tree)), authorized, roots) == ((SPOTLESS_FILE,), ())
    act(tree)
    changed, violations = de.formatter_tree_changes(before, de.tree_file_identities(str(tree)), authorized, roots)
    assert violation in violations, name


def test_an_underivable_reactor_admits_no_creation_at_all(tmp_path):
    tree, before = _formatter_tree(tmp_path / "copy")
    (tree / UTIL / "pom.xml").write_text("<project", encoding="utf-8")                               # malformed: the reactor cannot be derived
    before = de.tree_file_identities(str(tree))
    (tree / UTIL / "target").mkdir()
    (tree / UTIL / "target" / "spotless-index").write_text("index\n")
    assert de.maven_module_build_dirs(str(tree)) == ()
    assert de.formatter_tree_changes(before, de.tree_file_identities(str(tree)), (SPOTLESS_FILE,), ())[1] == (f"created {UTIL}/target/spotless-index",)


def test_every_formatter_outcome_is_one_closed_code():
    assert de.MAVEN_FORMATTER_REASON_CODES == {
        de.MAVEN_FORMATTER_APPLIED, de.MAVEN_FORMATTER_NO_CHANGE, de.MAVEN_FORMATTER_UNBOUND, de.MAVEN_FORMATTER_COPY_UNPROVEN,
        de.MAVEN_FORMATTER_OFFLINE_UNAVAILABLE, de.MAVEN_FORMATTER_RUN_FAILED, de.MAVEN_FORMATTER_UNAUTHORIZED_CHANGE, de.MAVEN_FORMATTER_STAGING_REFUSED}
    assert not de.MAVEN_FORMATTER_REASON_CODES & COMPILE_NO_VERDICT_CODES                            # a formatter outcome is never a compile verdict


# -- MAVEN-CHECKSTYLE-PARSE-NO-DIAGNOSTICS-001 (owner ruling 2026-12-04 s8, item 3): Brownfield B2 ---------------------------------------------------------------
# MEASURED (maven-resolver ef1d769, maven-checkstyle-plugin 3.6.0, offline, JDK 21, Kriya's gate view): checkstyle-check runs in process-sources BEFORE javac, so a
# candidate syntax error fails the build on checkstyle's parser with no `File.java:[l,c]` line; before the fix the gate stopped MAVEN_COMPILE_NO_DIAGNOSTICS.
CHECKSTYLE = json.loads((Path(__file__).parent / "fixtures" / "maven_compile" / "b2_s8_checkstyle_parse.json").read_text(encoding="utf-8"))
API = "maven-resolver-api"
CS_PATH = CHECKSTYLE["module_path"]
CS_FILE = f"{API}/{CS_PATH}"


def _cs_output(root, text=None):
    """The recorded output with its measured view root replaced by ``root`` (the tree Maven built: a gate tree, or the container's workspace mount)."""
    text = CHECKSTYLE["output"] if text is None else text
    assert text.count(CHECKSTYLE["view_root"]) == 2                 # the two path occurrences of the one failed-goal line, replaced exactly
    return text.replace(CHECKSTYLE["view_root"], str(root))


def _cs_trees(tmp_path, *, candidate_text="public class RepositoryException BROKEN extends Exception {}\n"):
    return _trees(tmp_path, baseline={CS_FILE: "public class RepositoryException extends Exception {}\n", OTHER_FILE: "class Other {}\n"},
                  candidate={CS_FILE: candidate_text, OTHER_FILE: "class Other {}\n"})


def test_the_recorded_b2_checkstyle_output_is_the_measured_parse_failure():
    import hashlib
    out = CHECKSTYLE["output"]
    assert hashlib.sha256(out.encode("utf-8")).hexdigest() == CHECKSTYLE["output_sha256"]
    assert not de._MAVEN_LOCATED_SOURCE_ERROR_RE.search(out)                                  # noqa: SLF001 - why the gate had no located evidence
    assert _maven(out) == MAVEN_COMPILE_NO_DIAGNOSTICS                                          # the pre-fix verdict, still the verdict without provenance
    assert de.maven_checkstyle_parse_failure(out) == de.MavenCheckstyleParseFailure(
        API, f"{CHECKSTYLE['view_root']}/{API}/{CS_PATH}", 25, 33)


@pytest.mark.parametrize("built_root", ["gate_tree", "container_mount"])
def test_a_candidate_syntax_error_reported_by_checkstyle_is_a_repairable_candidate_failure(tmp_path, built_root):
    """FIRST RED at c37aaf4 (MAVEN_COMPILE_NO_DIAGNOSTICS through the real adapter). Contained, checkstyle prints the container's workspace mount."""
    base, cand = _cs_trees(tmp_path)
    output = _cs_output(cand if built_root == "gate_tree" else de.CONTAINER_WORKSPACE_MOUNT)
    context = _context(base, cand, files=(CS_FILE,), written=(CS_FILE,))
    assert classify_compile_failure("maven", 1, False, output, candidate_context=context) is None
    assert de.maven_candidate_formatter_rejection(1, False, output, model_text_untrustworthy=None, candidate_context=context) is None   # never the formatter's
    got = _spotless_gate(base, cand, output, files=(CS_FILE,), written=(CS_FILE,))
    assert got["success"] is False and "environment_reason_code" not in got                     # a failure the Developer repairs, not an infrastructure stop
    assert got["output"].startswith("Maven compilation failed:")
    assert "25:33: mismatched input 'BROKEN' expecting '{'" in got["output"]                    # the parser's located message reaches the repair request


def _cs_not_written(tmp_path):
    base, cand = _cs_trees(tmp_path)
    return base, cand, _cs_output(cand), _context(base, cand, files=(CS_FILE, OTHER_FILE), written=(OTHER_FILE,))


def _cs_project_owned_file(tmp_path):
    base, cand = _cs_trees(tmp_path)              # the candidate wrote CS_FILE; checkstyle names a file the project owns and the candidate never wrote
    out = _cs_output(cand).replace(f"{API}/{CS_PATH}", OTHER_FILE).replace(f"project {API}:", f"project {UTIL}:")
    assert out.count(OTHER_FILE) == 2
    return base, cand, out, _context(base, cand, files=(CS_FILE, OTHER_FILE), written=(CS_FILE,))


def _cs_same_bytes(tmp_path):
    base, cand = _cs_trees(tmp_path, candidate_text="public class RepositoryException extends Exception {}\n")
    return base, cand, _cs_output(cand), _context(base, cand, files=(CS_FILE,), written=(CS_FILE,))


def _cs_outside_the_built_tree(tmp_path):
    base, cand = _cs_trees(tmp_path)
    return base, cand, _cs_output(tmp_path / "elsewhere"), _context(base, cand, files=(CS_FILE,), written=(CS_FILE,))


def _cs_wrong_module(tmp_path):
    base, cand = _cs_trees(tmp_path)
    return base, cand, _cs_output(cand).replace(f"project {API}:", f"project {UTIL}:"), _context(base, cand, files=(CS_FILE,), written=(CS_FILE,))


def _cs_two_paths(tmp_path):
    base, cand = _cs_trees(tmp_path)
    out = _cs_output(cand)
    second = out.index(str(cand), out.index(str(cand)) + 1)        # the processed file is the candidate's; the PARSER names another one
    return base, cand, out[:second] + str(cand) + "/x" + out[second + len(str(cand)):], _context(base, cand, files=(CS_FILE,), written=(CS_FILE,))


def _cs_second_failed_goal(tmp_path):
    base, cand = _cs_trees(tmp_path)
    return (base, cand, _cs_output(cand) + "\n[ERROR] Failed to execute goal org.apache.rat:apache-rat-plugin:0.18:check (rat-check) on project x: boom\n",
            _context(base, cand, files=(CS_FILE,), written=(CS_FILE,)))


def _cs_no_provenance(tmp_path):
    base, cand = _cs_trees(tmp_path)
    return base, cand, _cs_output(cand), _context(base, cand, files=(CS_FILE,), written=None)


@pytest.mark.parametrize("name, build", [
    ("not_written_by_this_unit", _cs_not_written), ("project_owned_file", _cs_project_owned_file), ("same_bytes_as_baseline", _cs_same_bytes),
    ("path_outside_the_built_tree", _cs_outside_the_built_tree), ("named_project_is_not_the_files_module", _cs_wrong_module),
    ("the_two_paths_differ", _cs_two_paths), ("a_second_failed_goal", _cs_second_failed_goal), ("no_provenance", _cs_no_provenance),
])
def test_a_checkstyle_parse_failure_not_provably_the_candidates_stays_a_no_verdict(tmp_path, name, build):
    base, cand, output, context = build(tmp_path)
    assert classify_compile_failure("maven", 1, False, output, candidate_context=context) == MAVEN_COMPILE_NO_DIAGNOSTICS, name


def test_the_checkstyle_case_keeps_every_earlier_decision_and_javac_evidence(tmp_path):
    base, cand = _cs_trees(tmp_path)
    output, context = _cs_output(cand), _context(base, cand, files=(CS_FILE,), written=(CS_FILE,))
    assert classify_compile_failure("gradle", 1, False, output, candidate_context=context) == GRADLE_COMPILE_NO_DIAGNOSTICS
    assert classify_compile_failure("maven", 1, True, output, candidate_context=context) == MAVEN_COMPILE_TIMED_OUT
    assert classify_compile_failure("maven", 137, False, output, candidate_context=context) == MAVEN_COMPILE_TERMINATED
    assert classify_compile_failure("maven", 0, False, output, candidate_context=context) == MAVEN_COMPILE_NO_DIAGNOSTICS   # no positive exit, no conviction
    assert classify_compile_failure("maven", 1, False, output, model_text_untrustworthy="x", candidate_context=context) == de.MAVEN_COMPILE_MODEL_TEXT_CONTAMINATED
    for javac in (LOCATED_MAVEN, RECORDED["compile_error_located"]["output"]):               # javac's own located diagnostics: unchanged, with or without context
        assert _maven(javac) is None and classify_compile_failure("maven", 1, False, javac, candidate_context=context) is None


def test_the_checkstyle_parse_location_grounds_the_repair():
    from kriya.workflow.failure_grounding import extract_error_source_locations
    assert extract_error_source_locations(CHECKSTYLE["output"]) == [("RepositoryException.java", 25)]


# -- MAVEN-GATE-FORMATTER-APPLY-MODE-001 (owner ruling 2026-12-04 s8, item 2): every validator Maven command verifies formatting, never rewrites --------------------
def test_the_gate_verification_property_is_added_once_and_only_to_maven():
    assert de.MAVEN_GATE_VERIFICATION_PROPERTIES == ("-Dspotless.action=check",)
    assert de.maven_verification_argv(["mvn", "-B", "compile"]) == ["mvn", "-Dspotless.action=check", "-B", "compile"]
    once = de.maven_verification_argv(["mvn", "-B", "compile"])
    assert de.maven_verification_argv(once) == once                                             # idempotent
    for other in (["gradle", "build"], ["java", "-jar", "x.jar"], ["./mvnw", "compile"], []):
        assert de.maven_verification_argv(other) == other


def test_every_validator_maven_spawn_carries_the_verification_property(tmp_path):
    """The offline attempt, the acquisition and the spawn point itself (the idempotent backstop for any other construction site)."""
    validator = _validator(tmp_path / "ws", "maven")
    seen = []

    def spawn(_self, cmd, cwd=None, **kwargs):
        seen.append((list(cmd), kwargs.get("network")))
        offline = "-o" in cmd
        first = offline and len(seen) == 1
        return {"returncode": 1 if first else 0, "timeout": False, "stderr": "",
                "stdout": RECORDED["real_dependency_uncached_offline"]["output"] if first else "[INFO] BUILD SUCCESS"}

    validator.dependency_seed_allowed = False
    with patch.object(PolymorphicValidator, "_run_cmd_with_timeout", new=spawn), validator.verification_session("gate_mode_argv"):
        validator._run_maven_cmd(["compile"], cwd=str(tmp_path / "ws"))
    assert len(seen) == 3, seen                                                                  # offline, the one acquisition, the offline retry
    assert all(argv[:2] == ["mvn", "-Dspotless.action=check"] for argv, _ in seen), seen

    captured = []
    with patch.object(PolymorphicValidator, "guard_command_against_view", side_effect=lambda cmd, cwd: captured.append(list(cmd)) or (_ for _ in ()).throw(RuntimeError("stop"))):
        with pytest.raises(RuntimeError, match="stop"):
            validator._run_cmd_with_timeout(["mvn", "-B", "validate"], cwd=str(tmp_path / "ws"))
    assert captured == [["mvn", "-Dspotless.action=check", "-B", "validate"]]


def test_b1_check_mode_and_the_desktop_launch_now_meet_the_same_spotless_verdict():
    """MEASURED (s8): the [ERROR] block of a CI=true build (B1's launch) and of a no-CI build with the property (the desktop launch now) are byte-identical once the
    view directory is normalized, and both name the candidate file - the formatter correction's one trigger."""
    rec = json.loads((Path(__file__).parent / "fixtures" / "maven_compile" / "b2_s8_spotless_ci_vs_property.json").read_text(encoding="utf-8"))
    assert rec["ci_true_errors"] == rec["property_no_ci_errors"]
    expected = de.MavenFormatterRejection(API, (CS_PATH,))
    assert de.maven_spotless_check_rejection(rec["ci_true_errors"]) == expected == de.maven_spotless_check_rejection(rec["property_no_ci_errors"])

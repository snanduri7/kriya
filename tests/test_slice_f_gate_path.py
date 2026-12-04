"""Slice F: what the compile gate's verdict does downstream, at the real ``gate_orchestrator`` path.

A compile result with a typed ``environment_reason_code`` (a no-verdict) is caught by ``_stop_on_environment_gate_result`` BEFORE the Developer-repair branch: the run stops as
``verification_infrastructure_failure``, the self-correction loop is never entered, the Developer is not asked again and no retry attempt is spent. A genuine located source
failure (no code) continues through the existing Developer correction path. Two real paths are driven:

* the legacy engine pipeline with the REAL ``PolymorphicValidator`` and Maven adapter, only the ``mvn`` process seam (``_run_maven_cmd``) scripted - so the adapter's classification,
  the gate and the controller's verdict are all production code;
* ``_run_executing_candidate_gates`` with the self-correction loop ENABLED and the loop seam recorded, so "never entered" is observed, not inferred.
"""
import sys
from pathlib import Path
from typing import Any, List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "state_machine"))
import _kernel_golden as kg  # noqa: E402  # pylint: disable=wrong-import-position
import test_gate_orchestrator as tg  # noqa: E402  # pylint: disable=wrong-import-position

from kriya.tools.dependency_execution import (  # noqa: E402
    COMPILE_NO_VERDICT_CODES,
    MAVEN_COMPILE_NO_DIAGNOSTICS,
    MAVEN_COMPILE_OPERATOR_CONFIG_INVALID,
    MAVEN_COMPILE_RESOLUTION_UNVERIFIED,
    MAVEN_COMPILE_TERMINATED,
    MAVEN_COMPILE_TIMED_OUT,
)

LOCATED = {"returncode": 1, "timeout": False, "stderr": "",
           "stdout": f"[ERROR] COMPILATION ERROR :\n[ERROR] {tg.APP}:[5,73] cannot find symbol\n[INFO] BUILD FAILURE\n"}
OFFLINE_RESOLUTION = {"returncode": 1, "timeout": False, "stderr": "", "stdout": (
    "[ERROR] Failed to execute goal on project a: Could not resolve dependencies for project g:a:jar:1\n[ERROR] dependency: org.zzbad:nothing:jar:9.9.9 (compile)\n"
    "[ERROR] \tCannot access central (https://repo.maven.apache.org/maven2) in offline mode and the artifact org.zzbad:nothing:jar:9.9.9 has not been downloaded from it before.\n")}

NO_VERDICTS = {
    "timeout": ({"returncode": -1, "stdout": "[INFO] Compiling", "stderr": "", "timeout": True}, MAVEN_COMPILE_TIMED_OUT),
    "contained_rc_137": ({"returncode": 137, "stdout": "", "stderr": "", "timeout": False}, MAVEN_COMPILE_TERMINATED),
    "host_signal": ({"returncode": -9, "stdout": "[INFO] Scanning", "stderr": "", "timeout": False}, MAVEN_COMPILE_TERMINATED),
    "offline_resolution_failure": (OFFLINE_RESOLUTION, MAVEN_COMPILE_RESOLUTION_UNVERIFIED),
    "empty_non_zero": ({"returncode": 1, "stdout": "", "stderr": "", "timeout": False}, MAVEN_COMPILE_NO_DIAGNOSTICS),
    "bare_summary": ({"returncode": 1, "stderr": "", "timeout": False, "stdout": "[ERROR] COMPILATION ERROR : \n[ERROR] Failed to execute goal ...: Compilation failure\n"},
                     MAVEN_COMPILE_NO_DIAGNOSTICS),
    "invalid_operator_settings": ({"returncode": 1, "stderr": "", "timeout": False, "stdout": "[ERROR] 1 problem was encountered while building the effective settings\n"
                                   "[FATAL] Non-parseable settings /root/.m2/settings.xml: Duplicated tag: 'servers' @ line 2\n"}, MAVEN_COMPILE_OPERATOR_CONFIG_INVALID),
}


class _Scripted(tg._MavenOracle):
    """The default Maven oracle, except that the n-th ``clean``/``compile`` answers from ``results`` (None: the oracle's own answer)."""

    def __init__(self, *results: Any):
        super().__init__()
        self.results: List[Any] = list(results)

    def __call__(self, validator, goals, cwd, *args, **kwargs):
        default = super().__call__(validator, goals, cwd, *args, **kwargs)
        if goals and goals[0] in ("clean", "compile") and self.results:
            answer = self.results.pop(0)
            return dict(answer) if answer is not None else default
        return default


def _engine(tmp_path, monkeypatch, oracle, *, autonomous=True, approval=None):
    for key, value in kg.GIT_ENV.items():
        monkeypatch.setenv(key, value)
    tmp_path.mkdir(exist_ok=True)
    run = tg._jvm_run(tmp_path, autonomous=autonomous, target="pom.xml", oracle=oracle, approval=approval)
    return run, (getattr(run["outcome"].result, "legacy_result", None) or {})


@pytest.mark.parametrize("autonomous", [True, False], ids=["immediate", "deferred"])
@pytest.mark.parametrize("name", sorted(NO_VERDICTS))
def test_a_no_verdict_stops_the_run_and_never_asks_the_developer_for_a_repair(tmp_path, monkeypatch, name, autonomous):
    answer, code = NO_VERDICTS[name]
    run, legacy = _engine(tmp_path / name, monkeypatch, _Scripted(answer, answer, answer), autonomous=autonomous)
    assert code in COMPILE_NO_VERDICT_CODES
    assert legacy["quality_gates_passed"] is False                                    # never a PASS
    assert legacy["failure_category"] == "environment_failure"                          # not a source/compile failure
    assert legacy["environment_failure"].startswith("VERIFICATION_INFRASTRUCTURE_FAILURE") and f"({code})" in legacy["environment_failure"]
    assert "COMPILATION FAILURE" not in str(legacy["environment_failure"])
    assert legacy["last_failure"]["type"] == "verification_infrastructure_failure"
    assert run["developer_calls"] == 1                                                  # the Developer was not asked again: no source repair, no retry
    assert [call["goals"][0] for call in run["maven"]].count("clean") == 1               # the compile gate ran once; no retry attempt was spent


def test_a_located_source_error_continues_through_the_developer_correction(tmp_path, monkeypatch):
    run, legacy = _engine(tmp_path / "located", monkeypatch, _Scripted(LOCATED, None))
    assert run["developer_calls"] > 1                                                   # the existing correction path re-asked the Developer (a no-verdict leaves exactly 1)
    assert [call["goals"][0] for call in run["maven"]].count("clean") == 2
    assert legacy["quality_gates_passed"] is True and legacy.get("environment_failure") in (None, "")


# -- the gate itself, with the self-correction loop enabled and recorded ------------------------------------------------------------------------
def _gate(tmp_path, compile_answer):
    script = tg._Script(stack="java", compile=[compile_answer])
    return tg.run_gates(tmp_path, tg._executing, script=script, cfg=tg._self_correcting())


@pytest.mark.parametrize("name", sorted(NO_VERDICTS))
def test_the_self_correction_loop_is_never_entered_for_a_no_verdict(tmp_path, name):
    _answer, code = NO_VERDICTS[name]
    result = _gate(tmp_path, {"success": False, "environment_reason_code": code, "output": f"Maven returned no trustworthy compilation verdict ({code})"})
    assert result["outcome"]["raised"] == "QualityGateFailure" and result["outcome"]["type"] == "verification_infrastructure_failure"
    assert result["outcome"]["diagnostics"]["reason_code"] == code and result["outcome"]["diagnostics"]["gate"] == "compile"
    assert not [seam for seam in result["seams"] if seam["seam"] == "run_self_correction_loop"]      # the Developer-repair loop was not entered
    assert [outcome["type"] for outcome in result["gate_outcomes"]] == ["verification_infrastructure_failure"]


def test_a_source_failure_still_enters_the_self_correction_loop(tmp_path):
    result = _gate(tmp_path, {"success": False, "output": f"Maven compilation failed:\n[ERROR] {tg.APP}:[5,73] cannot find symbol"})
    assert [seam["seam"] for seam in result["seams"]].count("run_self_correction_loop") == 1
    assert result["outcome"]["raised"] == "QualityGateFailure" and result["outcome"]["type"] != "verification_infrastructure_failure"


# -- MAVEN-SPOTLESS-CHECK-ATTRIBUTION-001: the candidate gate hands its authorized-writer set to the classifier ------------------------------------
def _spotless_rejection(path: str) -> dict:
    """The Spotless ``check`` block measured in Brownfield B1 run 2 (tests/fixtures/maven_compile/b1_run2_spotless_check.json), naming ``path`` of this one-module project."""
    return {"returncode": 1, "timeout": False, "stderr": "", "stdout": (
        "[INFO] BUILD FAILURE\n"
        "[ERROR] Failed to execute goal com.diffplug.spotless:spotless-maven-plugin:3.10.2:check (default) on project app: The following files had format violations:\n"
        f"[ERROR]     {path}\n[ERROR]         @@ -3,3 +3,3 @@\n[ERROR]         -public·class·App\n[ERROR]         +public·class·App·{{\n"
        "[ERROR] Run 'mvn spotless:apply' to fix these violations.\n[ERROR] -> [Help 1]\n")}


def _app_run(tmp_path, monkeypatch, oracle):
    for key, value in kg.GIT_ENV.items():
        monkeypatch.setenv(key, value)
    run = tg._jvm_run(tmp_path, autonomous=True, target=tg.APP, oracle=oracle)
    return run, (getattr(run["outcome"].result, "legacy_result", None) or {})


def test_a_spotless_rejection_of_a_file_this_candidate_wrote_reaches_the_developer_through_the_real_gate(tmp_path, monkeypatch):
    """FIRST RED at 5850b21 (stopped as MAVEN_COMPILE_NO_DIAGNOSTICS with one Developer call). The provenance is the gate's own ``state.all_files_written``: nothing in
    this test tells the validator what the candidate wrote."""
    run, legacy = _app_run(tmp_path, monkeypatch, _Scripted(_spotless_rejection(tg.APP), None))
    assert run["developer_calls"] > 1                                                   # the Developer was asked to repair (a no-verdict leaves exactly 1)
    assert [call["goals"][0] for call in run["maven"]].count("clean") >= 2               # ... and the repaired candidate was built again
    assert legacy.get("failure_category") != "environment_failure" and legacy.get("environment_failure") in (None, "")


def test_a_spotless_rejection_of_a_file_this_candidate_did_not_write_stays_an_infrastructure_stop(tmp_path, monkeypatch):
    run, legacy = _app_run(tmp_path, monkeypatch, _Scripted(*[_spotless_rejection(tg.APP_TEST)] * 3))
    assert run["developer_calls"] == 1
    assert legacy["quality_gates_passed"] is False and legacy["failure_category"] == "environment_failure"
    assert f"({MAVEN_COMPILE_NO_DIAGNOSTICS})" in legacy["environment_failure"]


# -- MAVEN-CHECKSTYLE-PARSE-NO-DIAGNOSTICS-001 (owner ruling 2026-12-04 s8): checkstyle's parse failure of the candidate's own file reaches the Developer ------------
def _checkstyle_parse_failure(cwd: str, path: str) -> dict:
    """The line measured on B2 (tests/fixtures/maven_compile/b2_s8_checkstyle_parse.json) for ``path`` of this one-module project, printed under ``cwd``: the
    tree Maven built (the gate's own view)."""
    return {"returncode": 1, "timeout": False, "stderr": "", "stdout": (
        "[INFO] --- checkstyle:3.6.0:check (checkstyle-check) @ app ---\n[INFO] BUILD FAILURE\n"
        "[ERROR] Failed to execute goal org.apache.maven.plugins:maven-checkstyle-plugin:3.6.0:check (checkstyle-check) on project app: Failed during checkstyle "
        f"configuration: Exception was thrown while processing {cwd}/{path}: IllegalStateException occurred while parsing file {cwd}/{path}. 3:17: "
        "mismatched input 'BROKEN' expecting '{': InputMismatchException -> [Help 1]\n[ERROR] \n")}


class _CheckstyleScripted(tg._MavenOracle):
    """The default oracle, except that the first ``n`` ``clean``/``compile`` calls answer with checkstyle's parse failure of ``path`` under the gate's own cwd."""

    def __init__(self, path: str, n: int):
        super().__init__()
        self.path, self.remaining = path, n

    def __call__(self, validator, goals, cwd, *args, **kwargs):
        default = super().__call__(validator, goals, cwd, *args, **kwargs)
        if goals and goals[0] in ("clean", "compile") and self.remaining:
            self.remaining -= 1
            return _checkstyle_parse_failure(str(cwd), self.path)
        return default


def test_a_checkstyle_parse_failure_of_a_file_this_candidate_wrote_reaches_the_developer_through_the_real_gate(tmp_path, monkeypatch):
    """FIRST RED at c37aaf4 (stopped as MAVEN_COMPILE_NO_DIAGNOSTICS with one Developer call)."""
    run, legacy = _app_run(tmp_path, monkeypatch, _CheckstyleScripted(tg.APP, 1))
    assert run["developer_calls"] > 1                                                   # the Developer was asked to repair (a no-verdict leaves exactly 1)
    assert [call["goals"][0] for call in run["maven"]].count("clean") >= 2               # ... and the repaired candidate was built again
    assert legacy.get("failure_category") != "environment_failure" and legacy.get("environment_failure") in (None, "")
    assert legacy["quality_gates_passed"] is True


def test_a_checkstyle_parse_failure_of_a_file_this_candidate_did_not_write_stays_an_infrastructure_stop(tmp_path, monkeypatch):
    run, legacy = _app_run(tmp_path, monkeypatch, _CheckstyleScripted(tg.APP_TEST, 3))
    assert run["developer_calls"] == 1
    assert legacy["quality_gates_passed"] is False and legacy["failure_category"] == "environment_failure"
    assert f"({MAVEN_COMPILE_NO_DIAGNOSTICS})" in legacy["environment_failure"]


# -- MAVEN-SPOTLESS-FORMATTER-CORRECTION-001 (owner GO 2026-11-24): the project's own formatter as a deterministic candidate transformation -------------------
# The candidate is pom.xml (``_engine``): its only defect is formatting - Spotless's ``sortPom`` step rejects it - so the formatted candidate is what passes and
# what is delivered. The ``mvn`` process seam stands in for Maven: the gate's ``spotless:apply`` reaches it with the formatter's OWN copy as cwd.
POM_FORMATTED = tg.POM_NAMED.replace("<version>1.0</version>\n  <name>app</name>", "<version>1.0</version>\n\n  <name>app</name>")
POM_REJECTION = {"returncode": 1, "timeout": False, "stderr": "", "stdout": (
    "[INFO] BUILD FAILURE\n"
    "[ERROR] Failed to execute goal com.diffplug.spotless:spotless-maven-plugin:3.10.2:check (default) on project app: The following files had format violations:\n"
    "[ERROR]     pom.xml\n[ERROR]         @@ -5,3 +5,4 @@\n[ERROR]         +\n[ERROR] Run 'mvn spotless:apply' to fix these violations.\n[ERROR] -> [Help 1]\n")}


class _Formatting(_Scripted):
    """``spotless:apply`` formats pom.xml in the copy it runs in, writes the formatter's own index into the build directory and - for the negative control -
    also changes ``also_touch``, a file the candidate did not write. Every compile records the pom.xml it built."""

    def __init__(self, *results: Any, also_touch: Any = None):
        super().__init__(*results)
        self.also_touch = also_touch
        self.formatter_runs: List[Any] = []
        self.compiled_poms: List[str] = []
        self.compile_caches: List[str] = []

    def __call__(self, validator, goals, cwd, *args, **kwargs):
        if goals and goals[0] == "spotless:apply":
            self.formatter_runs.append({"goals": list(goals), "cwd": cwd, "offline_only": kwargs.get("offline_only"),
                                        "workspace_path": kwargs.get("workspace_path"), "view": validator.workspace_path})
            (Path(cwd) / "pom.xml").write_text(POM_FORMATTED)
            (Path(cwd) / "target").mkdir(exist_ok=True)
            (Path(cwd) / "target" / "spotless-index").write_text("index\n")
            if self.also_touch:
                (Path(cwd) / self.also_touch).write_text("// reformatted\n")
            return {"returncode": 0, "stdout": "[INFO] BUILD SUCCESS\n", "stderr": "", "timed_out": False}
        if goals and goals[0] in ("clean", "compile"):
            self.compiled_poms.append((Path(cwd) / "pom.xml").read_text())
            self.compile_caches.append(validator._maven_cache_dir())
        return super().__call__(validator, goals, cwd, *args, **kwargs)


def _events(run, kind):
    import json
    import sqlite3

    from kriya.core.state_paths import trace_db_path

    conn = sqlite3.connect(trace_db_path(run["outcome"].cfg))
    try:
        rows = [row[0] for row in conn.execute("SELECT run_events FROM runs ORDER BY timestamp, rowid")]
    finally:
        conn.close()
    return [event for row in rows for event in json.loads(row or "[]") if event.get("kind") == kind]


def test_a_formatting_rejection_is_corrected_by_the_project_formatter_and_the_formatted_candidate_is_what_passes(tmp_path, monkeypatch):
    oracle = _Formatting(POM_REJECTION, None)
    run, legacy = _engine(tmp_path / "formatted", monkeypatch, oracle)
    [formatter] = oracle.formatter_runs                                                    # once, offline, in its own copy - never the view or the worktree
    assert formatter["offline_only"] is True and formatter["workspace_path"] == formatter["cwd"] != formatter["view"]
    assert oracle.compiled_poms == [tg.POM_NAMED, POM_FORMATTED]                            # the next gate built exactly the formatter's bytes
    # FORMATTED-RECOMPILE-SCOPE-001: the formatted re-run is part of the same compile verification - same dependency layer, no new acquisition
    assert len(oracle.compile_caches) == 2 and oracle.compile_caches[0] == oracle.compile_caches[1]
    [event] = [e for e in _events(run, "candidate.deterministic_transformation") if e["details"].get("transformation") == "spotless_apply"]
    from kriya.workflow.file_integrity import raw_digest
    assert event["details"]["paths"] == ["pom.xml"] and event["details"]["reason_code"] == "MAVEN_FORMATTER_APPLIED"
    assert event["details"]["after_sha256"] == {"pom.xml": raw_digest(POM_FORMATTED.encode())}
    assert event["details"]["before_sha256"] == {"pom.xml": raw_digest(tg.POM_NAMED.encode())}
    assert run["developer_calls"] == 1                                                     # no repair round trip was spent on formatting
    assert legacy["quality_gates_passed"] is True
    assert (Path(run["outcome"].workspace) / "pom.xml").read_text() == POM_FORMATTED       # ... and the formatted candidate is what was delivered


def test_a_formatter_that_changes_a_file_the_candidate_did_not_write_is_refused_before_anything_is_staged(tmp_path, monkeypatch):
    """Negative control: the whole copy is the boundary. One unauthorized change refuses the run's output entirely; the rejection stays the ordinary repairable
    failure, and the same candidate revision is never formatted again."""
    oracle = _Formatting(POM_REJECTION, None, also_touch=tg.APP)
    run, _legacy = _engine(tmp_path / "refused", monkeypatch, oracle)
    assert len(oracle.formatter_runs) == 1
    assert POM_FORMATTED not in oracle.compiled_poms                                         # no gate ever saw the formatter's bytes
    assert not [e for e in _events(run, "candidate.deterministic_transformation") if e["details"].get("transformation") == "spotless_apply"]
    [refused] = _events(run, "candidate.formatter_refused")
    assert refused["details"]["reason_code"] == "MAVEN_FORMATTER_UNAUTHORIZED_CHANGE"
    assert f"changed {tg.APP}" in refused["details"]["violations"]
    assert (Path(run["outcome"].workspace) / "pom.xml").read_text() != POM_FORMATTED
    assert (Path(run["outcome"].workspace) / tg.APP).read_text() == tg.APP_BASE              # the file it touched in its copy never reached the candidate


# -- held execution (owner ruling 2026-11-24, option a): the formatter's output is carried to a NEW review, never staged behind the approval ------------------
def _approvals(*answers):
    from unittest.mock import MagicMock
    return MagicMock(side_effect=list(answers))


def test_under_held_execution_the_formatted_candidate_is_reviewed_again_without_a_developer_call(tmp_path, monkeypatch):
    """Human-in-the-loop with an approver: the person approves the candidate, its compile meets the Spotless rejection, the formatter runs on a copy and
    its output becomes the NEXT attempt's candidate - staged without a Developer request, shown again with its provenance, approved, and then
    verified as exactly those bytes. The approved bytes themselves never change."""
    oracle, approval = _Formatting(POM_REJECTION, None), _approvals(True, True)
    run, legacy = _engine(tmp_path / "held", monkeypatch, oracle, autonomous=False, approval=approval)
    assert len(oracle.formatter_runs) == 1
    assert oracle.compiled_poms == [tg.POM_NAMED, POM_FORMATTED]          # attempt 1 built what was approved; attempt 2 built the reviewed formatted bytes
    assert run["developer_calls"] == 1                                    # the formatting was never sent back to the Developer
    assert approval.call_count == 2                                       # the formatted candidate needed its own approval
    first_reason, second_reason = approval.call_args_list[0].args[1], approval.call_args_list[1].args[1]
    assert "Candidate provenance" not in first_reason
    assert "Candidate provenance: the project's own formatter (spotless:apply" in second_reason and "pom.xml" in second_reason
    [carried] = _events(run, "candidate.formatter_output_carried")
    [staged] = _events(run, "candidate.formatter_carried")
    assert carried["attempt"] == 1 and staged["attempt"] == 2 and staged["details"]["formatted_paths"] == ["pom.xml"]
    assert carried["details"]["candidate_revision_after"] == staged["details"]["candidate_revision_after"]
    assert not [e for e in _events(run, "candidate.deterministic_transformation") if e["details"].get("transformation") == "spotless_apply"]
    assert legacy["quality_gates_passed"] is True
    assert (Path(run["outcome"].workspace) / "pom.xml").read_text() == POM_FORMATTED


def test_a_rejected_formatted_candidate_applies_nothing_and_never_falls_back_to_the_earlier_approval(tmp_path, monkeypatch):
    oracle, approval = _Formatting(POM_REJECTION, None), _approvals(True, False)
    run, legacy = _engine(tmp_path / "rejected", monkeypatch, oracle, autonomous=False, approval=approval)
    assert approval.call_count == 2 and len(oracle.formatter_runs) == 1
    assert oracle.compiled_poms == [tg.POM_NAMED]                          # the rejected formatted bytes were never built
    pom = (Path(run["outcome"].workspace) / "pom.xml").read_text()
    assert pom == tg.POM                                                   # neither the formatter's output nor the earlier approved candidate was applied
    assert legacy.get("quality_gates_passed") is not True


def test_the_formatted_candidate_is_never_formatted_again(tmp_path, monkeypatch):
    """No automatic formatting/review loop: the formatted revision still fails the check, so the formatter (bound to one run per revision it produced)
    does not run again; the next repair is the ordinary one."""
    oracle, approval = _Formatting(POM_REJECTION, POM_REJECTION, None), _approvals(True, True, True, True, True)
    run, _legacy = _engine(tmp_path / "once", monkeypatch, oracle, autonomous=False, approval=approval)
    assert len(oracle.formatter_runs) == 1
    assert len(_events(run, "candidate.formatter_output_carried")) == 1
    assert run["developer_calls"] >= 2                                     # the second rejection went to the ordinary Developer repair


def test_under_held_execution_an_unauthorized_formatter_change_is_refused_before_review(tmp_path, monkeypatch):
    oracle, approval = _Formatting(POM_REJECTION, None, also_touch=tg.APP), _approvals(True, True, True, True)
    run, _legacy = _engine(tmp_path / "held_refused", monkeypatch, oracle, autonomous=False, approval=approval)
    assert len(oracle.formatter_runs) == 1 and POM_FORMATTED not in oracle.compiled_poms
    assert _events(run, "candidate.formatter_output_carried") == [] and _events(run, "candidate.formatter_carried") == []
    [refused] = _events(run, "candidate.formatter_refused")
    assert refused["details"]["reason_code"] == "MAVEN_FORMATTER_UNAUTHORIZED_CHANGE"
    assert all("Candidate provenance" not in call.args[1] for call in approval.call_args_list)


def test_a_replayed_verifier_is_never_formatted():
    """Rework of dab9230: a replayed verifier's bytes must stay the carried ones, so neither staging nor carrying is permitted on such an attempt."""
    from types import SimpleNamespace

    from kriya.policy.filesystem import WriteScopeMode
    from kriya.workflow.gate_orchestrator import _formatter_correction_permitted

    state = SimpleNamespace(run_events=[], candidate_digests={"a": "sha256:1"})
    ctx = SimpleNamespace(verifier_repair=None, write_scope_mode=WriteScopeMode.ALLOWLIST, carried_candidate=None, post_source_review_guard=None)
    assert _formatter_correction_permitted(state, ctx) is True
    assert _formatter_correction_permitted(state, SimpleNamespace(**{**vars(ctx), "carried_candidate": object()})) is False
    assert _formatter_correction_permitted(state, SimpleNamespace(**{**vars(ctx), "post_source_review_guard": lambda: True})) is True

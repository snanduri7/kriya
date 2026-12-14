"""TERMINAL-REQUIREMENT-ACCEPTANCE-001 (owner GO 2026-12-13): requirements no machine evidence can close go to the person at the final approval.

MEASURED, live run 20261213T070109-a692488f (Kriya 0.0.36, c755179, desktop, runtime_profile: production): every unit passed, the convergence
loop repaired s8 in one round (ignite-config.xml), the application ran and printed [VERIFICATION] PASS - and the run FAILED at the terminal
requirement gate: REQUIREMENTS_UNRESOLVED, 24 of 24 requirements "unverified". TRACED: the production preset seals
requirement_unverified_policy=run_unverified (kriya/config/resolution.py); a plain goal has no sealed authority and the candidate's own tests never
close a requirement, so no plain goal could ever end success. The earlier rehearsal (tests/test_convergence_loop_001.py) used the default
"record" policy and the ``requirements_closed`` fixture, so it never met this gate.

The contract now: when the ONLY final gap is requirements that are UNVERIFIED / UNKNOWN / PENDING (no counter-evidence, no model "missing"), a
desktop launch puts them to the person in the one final approval (commit_service.approve_terminal_mutation, always asked); an approval records
HUMAN_ACCEPTED for each, bound to its words and to the final candidate (requirements.record_terminal_acceptance); the policy is re-run and the
change is committed. Reported "accepted by you", never "verified". Declining applies nothing.

The rehearsal: the REAL controller (tests/_enforce_unit_harness.py: only the model transport, the toolchain gates and the application executor
are scripted) under the desktop's resolved configuration (production preset + the packaged qualified profile's autonomy section), with the
run's own goal, approved plan, every recorded model answer byte for byte (tests/fixtures/terminal_acceptance_a692488f: the Developer answers of
s1-s8, the judge of s8 and s9, the convergence repair) and the recorded application output (failing before the repair, passing after).
"""
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import _enforce_unit_harness as harness
import pytest
import yaml
from _enforce_unit_harness import Raw

from kriya.config.resolution import runtime_profile_preset_fields
from kriya.policy.approval import (
    REQUIREMENT_ACCEPTANCE_HEADER,
    PlanReviewDecision,
    RuntimeCommandDecision,
    TypedApprovalCallback,
    requirement_acceptance_section,
    split_requirement_acceptance,
)
from kriya.workflow.obligations import ObligationLedger
from kriya.workflow.plan_schema import EngineeringPlan
from kriya.workflow.requirements import (
    RequirementOutcome,
    derive_requirements,
    record_requirement_closure,
    record_requirement_verdicts,
    record_terminal_acceptance,
    requirement_outcomes,
    seed_requirement_obligations,
    terminal_acceptance_offer,
)

FIX = Path(__file__).parent / "fixtures" / "terminal_acceptance_a692488f"
GOAL = (FIX / "goal.md").read_text(encoding="utf-8")
PLAN = json.loads((FIX / "plan.json").read_text(encoding="utf-8"))
ANSWERS: Dict[str, str] = json.loads((FIX / "responses.json").read_text(encoding="utf-8"))
RUNTIME_FAIL = (FIX / "runtime_fail.txt").read_text(encoding="utf-8")
RUNTIME_PASS = (FIX / "runtime_pass.txt").read_text(encoding="utf-8")
XML = "src/main/resources/ignite-config.xml"
REPAIR_MARKER = "does not pass its checks yet"
QUALIFIED_PROFILE = Path(__file__).parent.parent / "kriya" / "config" / "qualified_local_profile.yaml"
SKILLS = Path(__file__).parent.parent / "skills"
# The production preset fields the harness cannot honour: it has no container runtime (its application executor and toolchain gates are the
# scripted seam itself), so a contained-execution requirement would refuse the scripted gates. Every other preset field is applied as resolved.
NOT_REHEARSED = {("autonomy", "containment_backend"), ("autonomy", "contained_execution_required"), ("autonomy", "mcp_contained_execution_required")}


def desktop_configuration(cfg) -> None:
    """The configuration a desktop launch resolves: the packaged qualified profile's autonomy section, then the production preset."""
    autonomy = yaml.safe_load(QUALIFIED_PROFILE.read_text(encoding="utf-8"))["autonomy"]
    for key, value in autonomy.items():
        if (("autonomy", key) not in NOT_REHEARSED) and hasattr(cfg.autonomy, key):
            setattr(cfg.autonomy, key, value)
    for (section, key), value in runtime_profile_preset_fields("production").items():
        if (section, key) not in NOT_REHEARSED:
            setattr(getattr(cfg, section), key, value)
    cfg.llm.context_window = 65536
    # paths.skills / skills.load_global stay at the desktop's defaults: like the live run, the skills come from Kriya's own (shipped) library
    cfg.autonomy.spec_compliance_enabled = False   # the live folder's kriya.yaml (and the profile) have the model verifier off


def application(validator, commands):
    """The recorded application: it fails with the live output while ignite-config.xml still configures FileSystemConfiguration (the class
    the live repair removed) and prints the live passing output afterwards."""
    root = Path(validator.workspace_path)
    if "FileSystemConfiguration" not in (root / XML).read_text(encoding="utf-8"):
        return {"success": True, "returncode": 0, "output": RUNTIME_PASS, "timed_out": False,
                "steps": [{"command": list(c), "exit_code": 0, "stdout": RUNTIME_PASS, "stderr": "", "timed_out": False} for c in commands]}
    return {"success": False, "returncode": 1, "output": RUNTIME_FAIL, "timed_out": False,
            "steps": [{"command": list(c), "exit_code": 1, "stdout": RUNTIME_FAIL, "stderr": "", "timed_out": False} for c in commands]}


def cli_configuration(cfg) -> None:
    """The CLI comparison run: the same settings, with the skills folder named explicitly (no launch acknowledges the skill library's
    knowledge resolution for a plain CLI run; the stop this test pins is the requirement gap, not a knowledge gap)."""
    desktop_configuration(cfg)
    cfg.paths.skills = str(SKILLS)


def _without_filesystem_property(xml_answer: str) -> str:
    start = xml_answer.index('<property name="gridFileSystemConfiguration">')
    start = xml_answer.rindex("\n", 0, start) + 1
    end = xml_answer.index("</property>", start) + len("</property>\n")
    return xml_answer[:start] + xml_answer[end:]


def spring_build_repository(root: Path) -> str:
    """A dependency set modelled on the run's CORRECT Spring XMLs (s5's applicationContext.xml, s6's ignite-config.xml without the IGFS
    property): every bean class they name, with a setter for every property they set - and nothing else, so FileSystemConfiguration (absent
    from ignite-core 2.18.0, MEASURED by hand against the real jar) is absent here too."""
    import re
    import zipfile

    from test_spring_xml_class_resolution import class_file

    classes: Dict[str, set] = {}
    for xml in (ANSWERS["s5"], _without_filesystem_property(ANSWERS["s6"])):
        for bean in re.finditer(r'<bean\b[^>]*\bclass="([\w.$]+)"[^>]*?(/?)>', xml):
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


def rehearse(tmp_path, *, desktop: bool, final_answer: bool = True, spring_check: bool = False, repair_answer: Optional[str] = None):
    """The live path of a692488f. ``desktop``: the launch's typed callback (plan review + runtime-command review ports, as kriya/cli.py builds
    it inside an open launch); otherwise a plain callback (CLI). ``final_answer``: the person's answer to the complete change."""
    repairs: List[str] = []
    own_repairs: List[str] = []
    finals: List[str] = []
    on_compile = None
    if spring_check:
        from unittest.mock import patch as _patch

        from kriya.capabilities.maven import spring_xml_compile_result
        repository = spring_build_repository(tmp_path / "deps")

        def on_compile(validator, files):   # the real adapter step after a successful mvn compile, on this model of the dependency set
            with _patch.object(type(validator), "_maven_cache_dir", lambda _self: repository):
                return spring_xml_compile_result(validator, list(files or []))

    def source(uid):
        def answer(text: str) -> Any:
            if uid == "s6" and spring_check and "SPRING_XML_UNRESOLVED" in text:
                own_repairs.append(uid)          # s6's OWN repair, told exactly which class and property the build lacks
                return Raw(_without_filesystem_property(ANSWERS["s6"]))
            if REPAIR_MARKER in text:
                repairs.append(uid)
                return Raw(repair_answer if repair_answer is not None else ANSWERS["repair_s8"])
            return Raw(ANSWERS[uid])
        return answer

    def change(files, reason):
        del files
        if "This is the complete change this run will apply" not in reason:
            return True                       # an earlier review of a unit's own change: the person approves it
        finals.append(reason)
        return final_answer

    callback = (TypedApprovalCallback(change, lambda subject: RuntimeCommandDecision(subject.fingerprint), None, None,
                                      lambda subject: PlanReviewDecision("approve", subject.fingerprint)) if desktop else change)
    units: Dict[str, Any] = {}
    for st in PLAN["subtasks"]:
        paths = [f["path"] for f in st["planned_files"]]
        if not paths:
            units[st["id"]] = (XML, source(st["id"]))
        elif len(paths) == 1:
            units[st["id"]] = (paths[0], source(st["id"]))
        else:
            units[st["id"]] = {p: source(st["id"]) for p in paths}
    judges = {"s8": ANSWERS["judge_s8"], "s9": ANSWERS["judge_s9"]}
    run = harness.run_enforce(
        tmp_path, plan=EngineeringPlan.model_validate(PLAN), goal=GOAL, run_verification=True, judge_reply=lambda uid: judges.get(uid),
        on_run=application, units=units, base_files={"kriya.yaml": "# the live folder held only its kriya.yaml\n"}, callback=callback,
        execute_kwargs={"knowledge_risk_confirmed": True}, configure=desktop_configuration if desktop else cli_configuration,
        on_compile=on_compile)
    run.repairs, run.finals, run.own_repairs = repairs, finals, own_repairs
    return run


def why(run) -> str:
    legacy = run.result.legacy_result
    return (f"status={legacy.get('status')!r} error={str(legacy.get('error'))[:300]!r} gap={str(legacy.get('global_requirement_gap'))[:200]!r} "
            f"codes={legacy.get('reason_codes')} category={legacy.get('failure_category')!r} "
            f"truth={legacy.get('requirement_truth')} repairs={run.repairs} finals={len(run.finals)} executed={len(run.executed)}")


def delivered(run) -> Dict[str, str]:
    return {p: (run.workspace / p).read_text(encoding="utf-8") for st in PLAN["subtasks"] for p in (f["path"] for f in st["planned_files"])
            if (run.workspace / p).exists()}


# ------------------------------------------------------------------------------------------------ the live a692488f path, end to end

def test_cli_run_keeps_the_live_stop_requirements_unresolved_and_nothing_is_applied(tmp_path):
    """The pre-fix symptom, reproduced under the desktop's configuration: units pass, s8 converges in one repair, the application passes, and
    the final requirement gate refuses (REQUIREMENTS_UNRESOLVED, nothing verified). A run with no desktop person (CLI) is offered nothing."""
    run = rehearse(tmp_path, desktop=False)
    legacy = run.result.legacy_result
    assert legacy.get("status") != "success", why(run)
    assert str(legacy.get("global_requirement_gap") or "").startswith("REQUIREMENTS_UNRESOLVED"), why(run)
    assert run.repairs == ["s8"], why(run)
    assert not any(REQUIREMENT_ACCEPTANCE_HEADER in reason for reason in run.finals), why(run)
    assert delivered(run) == {}, "nothing may be applied to the folder"


# What a SUCCESSFUL desktop run may say at WARNING: (logger, message prefix). Every entry is a genuine signal a person may want (an attempt
# failed and was repaired), or is labelled as the test harness's own. Anything else at WARNING, and anything at ERROR, fails the rehearsal:
# live run 20261213T193543-86235690 succeeded with three ERROR lines and two misleading warnings that this rehearsal printed too.
SUCCESS_RUN_WARNINGS = (
    ("kriya.workflow.banners", ""),                                                   # an attempt's gates failed (repaired afterwards)
    ("kriya.workflow.retry_strategy", "RECOVERY_GENERATION_TARGET_REJECTED"),         # a repair named a file outside the unit's scope
    ("kriya.workflow.recovery_coordinator", "Quality Gates stopped early - grounded repair requires file(s) outside"),
    ("kriya.workflow.recovery_coordinator", "Quality Gates stopped - all applicable retry budgets are exhausted"),   # a unit's attempts ended; repaired after
    ("kriya.core.llm", "Served context window of dev-model after the call is unverified (not_applicable: probing_disabled)"),  # harness: probe off
    ("kriya.workflow.self_correction", "Self-correction tool loop failed"),           # harness: the scripted model has no tool-calling route
)


def unexpected_log_records(records):
    return [(r.name, r.levelname, r.getMessage()[:200]) for r in records if r.name.startswith("kriya") and (
        r.levelno >= logging.ERROR
        or (r.levelno == logging.WARNING and not any(r.name == name and r.getMessage().startswith(prefix) for name, prefix in SUCCESS_RUN_WARNINGS)))]


def test_desktop_run_puts_the_requirements_to_the_person_and_commits_the_app_on_approval(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    run = rehearse(tmp_path, desktop=True)
    assert unexpected_log_records(caplog.records) == []
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("Not recording") and "shipped skill library" in m for m in messages), "the live skill path (shipped library) ran"
    assert any(m.startswith("LSP grounding is off for this run") for m in messages), "the live jdtls path (containment policy) ran"
    legacy = run.result.legacy_result
    assert legacy.get("status") == "success", why(run)
    assert run.repairs == ["s8"], why(run)
    accepting = [reason for reason in run.finals if REQUIREMENT_ACCEPTANCE_HEADER in reason]
    assert len(accepting) == 1, why(run)
    _head, listed = split_requirement_acceptance(accepting[0])
    truth = legacy.get("requirement_truth") or {}
    assert truth.get("status") == "RESOLVED_WITH_OPERATOR_ACCEPTANCE", why(run)
    assert truth.get("verified") == 0 and truth.get("accepted") == truth.get("total") == len(listed) > 0, why(run)
    files = delivered(run)
    assert set(files) == {f["path"] for st in PLAN["subtasks"] for f in st["planned_files"]}, sorted(files)
    assert "FileSystemConfiguration" not in files[XML], "the repaired configuration is what was committed"
    # The desktop reads the sealed run record, never the in-memory result: it must say the same.
    records = [json.loads(p.read_text(encoding="utf-8")) for p in (run.workspace / ".kriya" / "control" / "runs").glob("*.json")]
    sealed = [r for r in records if r.get("terminal_status")]
    assert len(sealed) == 1, [(r.get("run_id"), r.get("terminal_status")) for r in records]
    assert sealed[0]["terminal_status"] == "SUCCESS", (sealed[0]["terminal_status"], sealed[0].get("requirement_truth"))
    assert (sealed[0].get("requirement_truth") or {}).get("status") == "RESOLVED_WITH_OPERATOR_ACCEPTANCE", sealed[0].get("requirement_truth")


def test_desktop_decline_applies_nothing(tmp_path):
    run = rehearse(tmp_path, desktop=True, final_answer=False)
    legacy = run.result.legacy_result
    assert legacy.get("status") != "success", why(run)
    assert any(REQUIREMENT_ACCEPTANCE_HEADER in reason for reason in run.finals), why(run)
    assert delivered(run) == {}


# ------------------------------------------------------------------------------------------------ the decision rules (ledger level)

def _ledger(goal="Build the app. It must print OK."):
    requirements = derive_requirements(goal)
    ledger = ObligationLedger()
    seed_requirement_obligations(ledger, requirements)
    record_requirement_verdicts(ledger, requirements, {r.id: (RequirementOutcome.UNVERIFIED, "no verifier", "MODEL_VERIFIER_DISABLED")
                                                       for r in requirements.requirements},
                                revision=1, evidence_fingerprint="cand-1", source="test")
    return requirements, ledger


def _blocking(ledger, requirements):
    outcomes = requirement_outcomes(ledger, requirements)
    return [(r, outcomes[r.id]) for r in requirements.requirements if outcomes[r.id] is not RequirementOutcome.HUMAN_ACCEPTED]


def test_acceptance_binds_to_the_candidate_and_the_words():
    requirements, ledger = _ledger()
    offer = terminal_acceptance_offer(ledger, _blocking(ledger, requirements))
    assert offer and len(offer) == len(requirements.requirements)
    record_terminal_acceptance(ledger, requirements, [r.id for r in offer], approval_id="a1", subject_digest="d1", revision="terminal")
    assert set(requirement_outcomes(ledger, requirements).values()) == {RequirementOutcome.HUMAN_ACCEPTED}
    # A later candidate (a new verdict anchored to another evidence id): the acceptance was for the earlier bytes and binds nothing.
    record_requirement_verdicts(ledger, requirements, {r.id: (RequirementOutcome.UNVERIFIED, "no verifier", "MODEL_VERIFIER_DISABLED")
                                                       for r in requirements.requirements},
                                revision=2, evidence_fingerprint="cand-2", source="test")
    assert set(requirement_outcomes(ledger, requirements).values()) == {RequirementOutcome.UNVERIFIED}
    # Other words for the same id: the acceptance was for the words the person read.
    requirements_b, ledger_b = _ledger()
    record_terminal_acceptance(ledger_b, requirements_b, [requirements_b.requirements[-1].id], approval_id="a1", subject_digest="d1",
                               revision="terminal")
    changed = derive_requirements("Build the app. It must print NOT OK.")
    assert requirement_outcomes(ledger_b, changed)[changed.requirements[-1].id] is not RequirementOutcome.HUMAN_ACCEPTED


def test_counter_evidence_is_never_offered_and_never_accepted():
    requirements, ledger = _ledger()
    first = requirements.requirements[0]
    record_requirement_closure(ledger, requirements, first.id, evidence_id="cand-1", method="mutation_scope", detail={},
                               source="test", revision=1, violated=True)
    assert terminal_acceptance_offer(ledger, _blocking(ledger, requirements)) == ()   # all-or-nothing: one violated, nothing offered
    record_terminal_acceptance(ledger, requirements, [first.id], approval_id="a1", subject_digest="d1", revision="terminal")
    assert requirement_outcomes(ledger, requirements)[first.id] is RequirementOutcome.VIOLATED


def test_a_model_reported_missing_is_never_offered():
    requirements, ledger = _ledger()
    first = requirements.requirements[0]
    record_requirement_verdicts(ledger, requirements, {first.id: (RequirementOutcome.VIOLATED, "the verifier says missing", "MODEL_MISSING")},
                                revision=1, evidence_fingerprint="cand-1", source="test")
    assert terminal_acceptance_offer(ledger, _blocking(ledger, requirements)) == ()


def test_the_review_shows_the_requirement_list_apart_from_why():
    reason = "Human-in-the-loop review policy\nThis is the complete change." + requirement_acceptance_section(
        [{"id": "REQ-2", "text": "Build and RUN it."}, {"id": "REQ-3", "text": "Exit 0."}])
    head, listed = split_requirement_acceptance(reason)
    assert listed == ["REQ-2: Build and RUN it.", "REQ-3: Exit 0."]
    assert REQUIREMENT_ACCEPTANCE_HEADER not in head and head.startswith("Human-in-the-loop")


@pytest.mark.asyncio
async def test_the_final_approval_always_asks_and_never_reuses_a_covering_approval(tmp_path, monkeypatch):
    """With requirements to accept, a person is asked even when policy would need no approval (guardrails mode) and even when an earlier
    approval covers the exact bytes; without them the earlier behaviour holds (no ask)."""
    from kriya.workflow import commit_service

    class Covering:
        def covering(self, digest, root):
            raise AssertionError("a covering approval must not be consulted when requirements are put to the person")

    monkeypatch.setattr(commit_service, "plan_terminal_writes", lambda *a, **k: ["w"])
    monkeypatch.setattr(commit_service, "bind_candidate", lambda writes, root: type("B", (), {"digest": "d1"})())
    monkeypatch.setattr(commit_service, "batch_diffs", lambda writes, root: [{"filepath": "App.java", "content": "+x\n"}])
    asked: List[str] = []

    def person(files, reason):
        asked.append(reason)
        return True

    autonomy = type("A", (), {"mode": "guardrails", "sensitive_paths": [], "risk_threshold_lines": 10_000})()
    common = dict(plan=None, candidate_root=str(tmp_path), workspace_path=str(tmp_path), original_plan_revisions={}, run_id="r",
                  autonomy=autonomy, process_profile_requires_review=False, callback=person)
    approval, stop = await commit_service.approve_terminal_mutation(**common, ledger=Covering(),
                                                                    requirements_to_accept=[{"id": "REQ-2", "text": "Run it."}])
    assert stop is None and approval.required and approval.outcome.approved
    assert len(asked) == 1 and "REQ-2: Run it." in asked[0]
    approval, stop = await commit_service.approve_terminal_mutation(**common, ledger=None)
    assert stop is None and not approval.required and len(asked) == 1


# ------------------------------------------------------------------------------------------------ the controller's own guards

def _report(**gaps):
    from kriya.workflow.terminal_gate_service import TerminalGateReport

    return TerminalGateReport(ran=True, requirement_gap="REQUIREMENTS_UNRESOLVED: REQ-2 (unverified): Run it.",
                              acceptable_requirements=({"id": "REQ-2", "text": "Run it."},), **gaps)


def _desktop():
    return {"approval_callback": TypedApprovalCallback(lambda f, r: True, lambda s: None, None, None, lambda s: None)}


def test_the_offer_needs_a_desktop_person_an_isolated_candidate_and_no_other_gap():
    from kriya.workflow.enforce_loop import terminal_requirement_acceptance_offer as offer

    assert offer(_report(), _desktop(), mr_mode=None, isolated=True) == ({"id": "REQ-2", "text": "Run it."},)
    assert offer(_report(), {"approval_callback": lambda f, r: True}, mr_mode=None, isolated=True) == ()   # CLI / --yes: no person
    assert offer(_report(), _desktop(), mr_mode=None, isolated=False) == ()
    assert offer(_report(), _desktop(), mr_mode="apply", isolated=True) == ()
    assert offer(_report(static_analysis_gap="a finding"), _desktop(), mr_mode=None, isolated=True) == ()
    assert offer(_report(artifact_error="registry"), _desktop(), mr_mode=None, isolated=True) == ()


def test_nothing_is_recorded_without_a_persons_approval_and_the_policy_decides_again():
    from types import SimpleNamespace

    from kriya.policy.approval import ApprovalOutcome, MutationApproval
    from kriya.workflow.enforce_loop import _accept_requirements_at_final_approval as accept

    requirements, ledger = _ledger()
    items = [{"id": r.id, "text": r.text} for r in requirements.requirements]
    logs = SimpleNamespace(info=lambda *a, **k: None, error=lambda *a, **k: None)
    still_blocking = SimpleNamespace(logger=logs, blocking_requirements=lambda *a, **k: [(requirements.requirements[0], RequirementOutcome.UNVERIFIED)])
    clear = SimpleNamespace(logger=logs, blocking_requirements=lambda *a, **k: [])
    not_asked = MutationApproval(subject_digest="d1", root="/w", run_id="r", required=False)
    asked = MutationApproval(subject_digest="d1", root="/w", run_id="r", required=True, outcome=ApprovalOutcome.approve(), approval_id="a1")
    kwargs = dict(obligation_ledger=ledger, requirement_set=requirements, autonomy=None, verification_contract=None)
    report = _report()
    assert accept(clear, report, not_asked, items, **kwargs) == (report, False)
    assert set(requirement_outcomes(ledger, requirements).values()) == {RequirementOutcome.UNVERIFIED}   # nothing recorded
    assert accept(still_blocking, report, asked, items, **kwargs) == (report, False)
    accepted, proceed = accept(clear, report, asked, items, **kwargs)
    assert proceed and accepted.requirement_gap is None and accepted.commit_eligible


def test_a_verifier_finding_means_nothing_is_offered():
    from kriya.workflow.terminal_gate_service import acceptable_requirements_for

    requirements, ledger = _ledger()
    blocking = _blocking(ledger, requirements)
    assert [item["id"] for item in acceptable_requirements_for(ledger, blocking, [])] == [r.id for r in requirements.requirements]
    assert acceptable_requirements_for(ledger, blocking, ["REQ-2: the verifier found it missing"]) == []


# ------------------------------------------------------------------------------------------------ SPRING-XML-CLASS-RESOLUTION-001, end to end

def test_the_unit_that_writes_the_bad_xml_repairs_it_itself_and_the_application_passes_first_time(tmp_path, caplog):
    """Live runs a692488f / 86235690 / 1c95b257: s6's ignite-config.xml named FileSystemConfiguration, s6 passed, s8's application failed
    and s8 could not edit s6's file (a convergence round from s8, or - 1c95b257 - a failed run). With the class check in the compile gate, s6
    is refused at its own compile with the exact class and property and repaired on its own file (s6's convergence round), s8's application
    passes on its first attempt, and the desktop run reaches the final approval and commits. The log stays clean."""
    caplog.set_level(logging.INFO)
    run = rehearse(tmp_path, desktop=True, spring_check=True)
    legacy = run.result.legacy_result
    assert legacy.get("status") == "success", why(run)
    assert run.own_repairs == ["s6"], why(run)              # the repair happened AT s6, on s6's own file (its convergence round) ...
    assert run.repairs == [], why(run)                      # ... so s8 never needed one
    started = [r.getMessage() for r in caplog.records if r.getMessage().startswith("CONVERGENCE_STARTED")]
    assert len(started) == 1 and started[0].startswith("CONVERGENCE_STARTED subtask=s6 "), started
    assert not [r for r in caplog.records if "RECOVERY_GENERATION_TARGET_REJECTED" in r.getMessage() or "stopped early" in r.getMessage()]
    assert any("Attempt 1: PASSED [subtask=s8 role=planned]" in r.getMessage() for r in caplog.records), "s8 passed on its first attempt"
    assert len(run.finals) == 1 and REQUIREMENT_ACCEPTANCE_HEADER in run.finals[0], why(run)
    committed = (run.workspace / XML).read_text(encoding="utf-8")
    assert "FileSystemConfiguration" not in committed and 'class="org.apache.ignite.configuration.IgniteConfiguration"' in committed
    assert any("SPRING_XML_UNRESOLVED" in r.getMessage() for r in caplog.records), "the refusal was the gate's, in the log"
    assert unexpected_log_records(caplog.records) == []


def test_the_live_malformed_convergence_answer_now_repairs_the_run(tmp_path, caplog):
    """Live run 20261214T054429-1c95b257 failed CONVERGENCE_NO_PROGRESS: s8's convergence answers (sealed call 44 replayed here VERBATIM)
    carried the right fix as their final draft, after four-'>' headers and a first draft, and the strict protocol refused them whole. The
    same answer now converges s8 in one iteration and the desktop run commits (CONVERGENCE-ANSWER-DRAFTS-001)."""
    caplog.set_level(logging.INFO)
    live = (Path(__file__).parent / "fixtures" / "convergence_drafts_1c95b257" / "answer_call44.txt").read_text(encoding="utf-8")
    run = rehearse(tmp_path, desktop=True, repair_answer=live)
    assert run.result.legacy_result.get("status") == "success", why(run)
    assert run.repairs == ["s8"], why(run)
    assert any(r.getMessage() == "CONVERGENCE_CONVERGED unit=s8 iterations=1" for r in caplog.records)
    committed = (run.workspace / XML).read_text(encoding="utf-8")
    assert "FileSystemConfiguration" not in committed and "jobWorkDirectory" not in committed   # the final draft, never the first
    assert unexpected_log_records(caplog.records) == []

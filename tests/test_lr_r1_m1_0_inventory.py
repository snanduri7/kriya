"""LR-R1-M1.0: executable probes behind the Attempt Evidence Recorder design.

Each probe pins a fact the recorder's identity attribution relies on
(handover/LR_R1_M1_ATTEMPT_EVIDENCE_RECORDER_DESIGN.md §5.1, §6.5, §11, R6/R7):

- a scope ContextVar set by the caller is visible inside every thread
  hand-off the evidence-emitting packages use, and inside a validator gate;
- nested mutating-run boundaries reuse the active RunContext;
- every top-level mutating run, a resume included, gets a fresh run id;
- no evidence-emitting module hands work to a thread that does not copy the
  caller's context (structural, permanent).
"""
import ast
import asyncio
import contextvars
import os
import subprocess
import threading
from pathlib import Path

from kriya.control.run_coordinator import begin_mutating_run, current_run_context
from kriya.tools.validate import PolymorphicValidator, _verification_gate

ROOT = Path(__file__).resolve().parents[1]

_PROBE: contextvars.ContextVar = contextvars.ContextVar("m1_probe", default=None)

# Evidence-emitting code (design §5): a hand-off here must carry the caller's
# context, which asyncio.to_thread does and run_in_executor/ThreadPoolExecutor/
# a bare Thread do not.
_EVIDENCE_EMITTING = (
    "kriya/workflow", "kriya/agents", "kriya/core/llm.py", "kriya/tools/validate.py",
    "kriya/core/attempt_evidence",
)
# Classified non-copying hand-offs (path -> reason). Empty at 61a867f.
_CLASSIFIED_NON_COPYING: dict = {}


def _git_workspace(path: Path) -> str:
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    (path / "tracked.txt").write_text("v1\n")
    subprocess.run(["git", "add", "tracked.txt"], cwd=path, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"], cwd=path,
                   check=True)
    return str(path)


def test_context_reaches_asyncio_to_thread_work():
    """Every hand-off in the evidence-emitting packages is asyncio.to_thread:
    the worker sees the caller's scope."""
    async def probe():
        _PROBE.set("scope-1")
        return await asyncio.to_thread(lambda: (_PROBE.get(), threading.get_ident()))

    seen, worker = asyncio.run(probe())
    assert seen == "scope-1"
    assert worker != threading.get_ident()


def test_validator_gate_runs_on_the_calling_thread_with_its_context(tmp_path):
    """A `_verification_gate` method runs synchronously on the caller's thread,
    so a scope set by the attempt is the scope its gate sees - directly or
    inside a to_thread hand-off (requirement-closure validators)."""
    class ProbeValidator(PolymorphicValidator):
        @_verification_gate("probe")
        def probe_gate(self):
            return {"scope": _PROBE.get(), "thread": threading.get_ident(), "gate": self._gate}

    validator = ProbeValidator(str(tmp_path))
    _PROBE.set("attempt-7")
    direct = validator.probe_gate()
    assert direct == {"scope": "attempt-7", "thread": threading.get_ident(), "gate": "probe"}

    async def handed_off():
        return await asyncio.to_thread(validator.probe_gate)

    threaded = asyncio.run(handed_off())
    assert threaded["scope"] == "attempt-7"
    assert threaded["gate"] == "probe"


def test_nested_mutating_run_reuses_the_active_context(tmp_path):
    workspace = _git_workspace(tmp_path)
    with begin_mutating_run(workspace) as outer:
        with begin_mutating_run(workspace) as inner:
            assert inner is outer
            assert current_run_context() is outer
        assert current_run_context() is outer and outer.active
    assert current_run_context() is None


def test_every_top_level_run_gets_a_fresh_run_id(tmp_path):
    """Resume included: no production caller passes run_id (structural below),
    so a resumed run is a new run whose link is RunRecord.resume_decision."""
    workspace = _git_workspace(tmp_path)
    with begin_mutating_run(workspace) as first:
        pass
    with begin_mutating_run(workspace) as second:
        pass
    assert first.run_id != second.run_id
    assert first.run_id and second.run_id


def test_no_production_caller_chooses_a_run_id():
    callers = []
    for path in (ROOT / "kriya").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) \
                    == "begin_mutating_run":
                callers.append(path.relative_to(ROOT).as_posix())
                assert not any(k.arg == "run_id" for k in node.keywords), path
    assert sorted(set(callers)) == ["kriya/cli.py", "kriya/control/run_coordinator.py"]


def _non_copying_handoffs(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", None))
            if name in ("run_in_executor", "ThreadPoolExecutor", "ProcessPoolExecutor", "Thread"):
                yield name, node.lineno


def test_evidence_emitting_code_never_drops_the_callers_context():
    """R6: a new run_in_executor/executor/Thread in an evidence-emitting module
    must be classified here (and pass the scope explicitly) before it lands."""
    found = {}
    for prefix in _EVIDENCE_EMITTING:
        target = ROOT / prefix
        files = [target] if target.is_file() else sorted(target.rglob("*.py")) if target.exists() else []
        for path in files:
            for name, line in _non_copying_handoffs(path):
                found[f"{path.relative_to(ROOT).as_posix()}:{line}"] = name
    assert set(found) == set(_CLASSIFIED_NON_COPYING), found


def test_non_copying_handoff_detector_catches_a_planted_site(tmp_path):
    """Negative control for the structural test above."""
    planted = tmp_path / "planted.py"
    planted.write_text("import asyncio\nasync def f(loop):\n    await loop.run_in_executor(None, print)\n")
    assert list(_non_copying_handoffs(planted)) == [("run_in_executor", 3)]


def test_inventory_counts_the_design_relies_on():
    """Pins the M1.0 inventory (design §5.2, notes §1/§4) so a drift is seen."""
    appends = {}
    # E4: the pre-apply static-analysis and semantic-safety gates moved to stage_apply.py (2 record sites, count-neutral);
    # E5: the Developer loop moved to development_loop.py (9 record sites, count-neutral); E8: the candidate gates moved
    # to gate_orchestrator.py (count-neutral); E9: the runtime verification moved to runtime_verification.py (count-neutral);
    # E10: the per-file candidate staging moved to candidate_transaction.py (11 record sites, count-neutral)
    for rel in ("kriya/workflow/attempt.py", "kriya/workflow/workflow.py", "kriya/workflow/retry_strategy.py",
                "kriya/workflow/stage_apply.py", "kriya/workflow/development_loop.py", "kriya/workflow/gate_orchestrator.py",
                "kriya/workflow/runtime_verification.py", "kriya/workflow/candidate_transaction.py"):
        appends[rel] = (ROOT / rel).read_text(encoding="utf-8").count("state.gate_outcomes.append(")
    # M1.3b converted all 85; the tripwire (test_lr_r1_m1_mirroring.py) keeps it at 0.
    assert sum(appends.values()) == 0, appends
    records = sum((ROOT / rel).read_text(encoding="utf-8").count("state.record_gate_outcome(") for rel in appends)
    # 85 at M1.3b; FS-1A added three (the test-delta verdict and its two failures); GR-R1B removed two (the
    # model-only goal_spec_compliance and spec_compliance_indeterminate failures, now advisory);
    # GRADLE-WRAPPER-CONTAINMENT-001 added one (attempt._stop_on_environment_gate_result: the typed
    # verification_infrastructure_failure for a gate whose tool could not start); ENFORCE-IDENTICAL-WRITE-COMPLETION-001
    # (second repair cycle) added two typed stops: the direct goal's NO_CHANGE_UNVERIFIED (workflow.py, after the gates)
    # and the reopened owner's VERIFICATION_RETRY_NO_CHANGE_POSSIBLE refusal (workflow.py no-change settlement);
    # BACKEND-READINESS-V2 added one (attempt._reject_exception_masking: the typed unsafe_exception_masking stop) and one
    # (workflow._run_semantic_safety_gate: the same typed stop on the final direct batch); slot 3 added one
    # (attempt._run_contract_feedback_gate: the typed, retriable deterministic_contract_violation); Demo V2 added one
    # (attempt._managed_service_blocked_without_approval_subject: the typed MANAGED_SERVICE_APPROVAL_UNSUPPORTED stop) and,
    # with the direct-plan correctness closure, a net one: two new typed stops (attempt._raise_if_required_runtime_verification_declined,
    # REQUIRED_RUNTIME_VERIFICATION_DECLINED; attempt.assert_candidate_unchanged_since_source_review, CANDIDATE_CHANGED_AFTER_SOURCE_REVIEW)
    # and the rest of the movement is the extraction of the executing gates out of run_attempt (_run_executing_candidate_gates,
    # _run_pom_validation_gate, _approve_and_execute_runtime_verification) - every site still records through state.record_gate_outcome.
    # D2 rebuild S4.1: one more typed stop (runtime_verification: a managed-service command naming the shared worktree is refused
    # MANAGED_SERVICE_CONTRACT_INVALID, as a verification_infrastructure_failure, before the service runs).
    # Gate F (Wave 6): one more typed stop (stage_apply.run_artifact_registry_gate: the milestone's candidate artifact-registry
    # derivation failed before the commit, ARTIFACT_REGISTRY_CANDIDATE_DERIVATION_FAILED, a deterministic quality-gate stop).
    # 0a188e9 (effective-argv authority): one more typed stop (runtime_verification._assert_effective_argv: EFFECTIVE_ARGV_NOT_RESOLVED / EFFECTIVE_ARGV_INTERPRETER_MISMATCH,
    # a verification_infrastructure_failure, nothing executed).
    # ENFORCE-OWNER-RECOVERY-DEPENDENT-VERIFIER-REGENERATED-001 (2026-11-12): one more typed stop (attempt._require_the_staged_candidate_is_the_carried_one:
    # VERIFIER_REPLAY_BYTES_MISMATCH, a verifier_replay_refused failure before any gate, nothing executed).
    # ENFORCE-VERIFIER-REPLAY-TEST-DEFECT-NEVER-REPAIRED-001 (2026-11-13) adds NO site: its pre-apply refusal (verifier_repair_refused) is recorded by the retry
    # strategy's existing fallback for a failure its raise site did not record; a site of its own was proven redundant and removed.
    # VERIFIER-SEMANTIC-AUTHORITY-001 (9323129, WS3-C slice 2): one more typed stop (development_loop.settle_generated_verifiers: the pass seams' needs-review stop
    # or the failure that starts a verifier's one regeneration). That commit did not update this pin; MEASURED 2026-11-15: 99 on main (3eded93) as well.
    # S6 (7370d76, owner ruling 17): the three sites that recorded a graded application-check failure became the one exit
    # runtime_verification._fail_graded_runtime_check (which records only for a REQUIRED check): 99 -> 97. MEASURED 2026-11-18: 99 at 63c04ba, 97 at 7370d76.
    # 2026-12-18 (LR-R1-M1-INVENTORY-PIN-STALE-001 re-measured, per-commit site delta on the eight files): 97 -> 102, each an intended
    # typed record of its own fix, none updated this pin: ccefcf5 +1 (gate_orchestrator: Java entrypoint identity), 0e430dc +1 and 52e0ad7 -1
    # (candidate_transaction: AGENTIC-CORE D3 self-correction binding, then RETRY-CONTINUITY-001), d8ccd06 +1 (development_loop:
    # EARLY-REQUIREMENT-ACCEPTANCE-001), 87980c7 +1 (development_loop: VERIFIER-AS-DEVELOPMENT-ARTIFACT-001), 2156132 +1 (attempt: the adaptive
    # conversation, M1 Checkpoint A), fe67ef3 +1 (gate_orchestrator: ADAPTIVE-DEPENDENCY-CLOSURE-001).
    assert records == 102, records
    assert os.path.exists(ROOT / "kriya/workflow/context_budget.py")

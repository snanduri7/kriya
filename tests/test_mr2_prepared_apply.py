"""MR-2 step C: durable prepare-without-apply and model-free, exact-set-approved apply (kriya/workflow/mr_prepare.py, kriya/config/mr_approval.py).

Every run goes through the REAL WorkflowController and enforce loop (tests/_enforce_unit_harness.py: only the model transport and the toolchain gates are
scripted). A prepare run and its apply run are two separate controller executions sharing nothing but the workspace's durable state, the Kriya-owned
approval store (conftest isolates KRIYA_AUTHORITY_HOME per test) - the "process exit" boundary. The apply run's scripted Developer RAISES, and every model
transport call is recorded: the proof asserts there were none at all and the Planner was never asked.

The prepare runs use autonomy ``guardrails`` with a two-file change: no approval trigger fires, so an ordinary run would COMMIT. Prepare must not.
"""
import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from _enforce_unit_harness import PASSING, Run, run_enforce

from kriya.config import mr_approval
from kriya.control.persistence import accepted_candidate_path, load_apply_outcome, load_prepared_candidate
from kriya.workflow import mr_prepare
from kriya.workflow.plan_schema import EngineeringPlan

A, B = "shop/a.py", "shop/b.py"
SOURCES = {A: "def a():\n    return 1\n", B: "def b():\n    return 2\n"}
GOAL = "Write a and b"
FAILING = {"success": False, "output": "shop/test_b.py F\nE   AssertionError\n1 failed in 0.01s"}


def _plan(description: str = "write") -> EngineeringPlan:
    def unit(sid: str, path: str, **more: Any) -> Dict[str, Any]:
        return {"id": sid, "description": f"{description} {path}", "execution_method": "model", "planned_files": [{"path": path, "action": "create"}],
                "relevant_global_invariant_ids": ["gi1"], "verification": [{"type": "tool", "tool_name": "test", "description": "test"}], **more}
    return EngineeringPlan.model_validate({
        "plan_id": "p", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "x"}], "acceptance_criteria": [],
        "subtasks": [unit("s1", A, provides=["a"]), unit("s2", B, depends_on=["s1"], requires=["a"])]})


def _never(*_a: Any) -> str:
    raise AssertionError("the Developer was asked during an apply")


def _prepare(root: Path, *, preflight: bool = True) -> Run:
    """prepare (VERIFIED) and, by default, the model-free preflight that promotes the record to READY_TO_APPLY (R3)."""
    root.mkdir(parents=True, exist_ok=True)
    run = run_enforce(root, plan=_plan(), goal=GOAL, mode="guardrails", units={"s1": (A, SOURCES[A]), "s2": (B, SOURCES[B])},
                      base_files={"shop/__init__.py": "", "README.md": "base\n"}, execute_kwargs={"mr_mode": "prepare"})
    if preflight:
        checked = _preflight(root, run)
        assert _legacy(checked)["status"] == "ready_to_apply", (_legacy(checked).get("reason_codes"), _legacy(checked).get("error"))
    return run


def _preflight(root: Path, prepared: Run, *, plan: Optional[EngineeringPlan] = None, parse_result: Any = None) -> Run:
    return run_enforce(root, plan=plan or _plan(), goal=GOAL, mode="guardrails", units={"s1": (A, _never), "s2": (B, _never)},
                       existing_workspace=prepared.workspace, parse_result=parse_result, execute_kwargs={"mr_mode": "preflight"})


def _apply(root: Path, prepared: Run, set_digest: Optional[str], *, plan: Optional[EngineeringPlan] = None, goal: str = GOAL,
           on_tests: Any = None, parse_result: Any = None) -> Run:
    return run_enforce(root, plan=plan or _plan(), goal=goal, mode="guardrails", units={"s1": (A, _never), "s2": (B, _never)},
                       existing_workspace=prepared.workspace, on_tests=on_tests, parse_result=parse_result,
                       execute_kwargs={"mr_mode": "apply", "mr_set_digest": set_digest or "0" * 64})


def _member(run: Run) -> Dict[str, Any]:
    return mr_prepare.prepared_member(str(run.workspace), load_prepared_candidate)


def _approve_and_begin(*runs: Run) -> str:
    """The person approves the complete set (``grant_set_approval`` is what ``kriya mr approve`` calls after the typed confirmation), and the
    coordinator validates the complete set before the first apply."""
    members = [_member(run) for run in runs]
    digest = mr_approval.grant_set_approval(members)
    mr_approval.begin_set_application(digest, members)
    return digest


def _legacy(run: Run) -> Dict[str, Any]:
    return run.result.legacy_result


def _tracked_changes(workspace: Path) -> List[str]:
    out = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=workspace, capture_output=True, text=True, check=True).stdout
    return [line for line in out.splitlines() if ".kriya/" not in line]


def _assert_refused_nothing_applied(run: Run, reason: str) -> None:
    legacy = _legacy(run)
    assert legacy["status"] == "mr_refused" and legacy["reason_codes"] == [reason], (legacy.get("status"), legacy.get("reason_codes"), legacy.get("error"))
    assert not (run.workspace / A).exists() and not (run.workspace / B).exists(), "a refused apply writes nothing"
    assert run.developer_calls == [] and run.planner_calls == 0


# ----------------------------------------------------------------------------------------------------------- the focused durable proof


def test_prepare_never_applies_then_a_new_process_applies_the_exact_candidate_model_free_after_exact_set_approval(tmp_path):
    prepared = _prepare(tmp_path / "a", preflight=False)
    legacy = _legacy(prepared)
    assert legacy["status"] == "ready_to_apply", (legacy.get("status"), legacy.get("reason_codes"), legacy.get("error"))
    assert load_prepared_candidate(str(prepared.workspace))["state"] == "VERIFIED", "verified, not yet shown to reproduce model-free"
    # prepare: every gate ran, the record is durable, and the target is untouched although no approval trigger fired
    assert _tracked_changes(prepared.workspace) == [] and prepared.approvals == []
    # ... and the canonical mutation path was never even entered (not merely refused by the commit seam's own approval rule)
    assert "workspace_commit_failure" not in legacy and "commit_evidence" not in legacy, legacy.get("workspace_commit_failure")
    # R3: the model-free preflight re-admits the frozen artifact first-pass and checks replay eligibility - no unit, no gate, no model
    checked = _preflight(tmp_path / "a", prepared)
    assert _legacy(checked)["status"] == "ready_to_apply", (_legacy(checked).get("reason_codes"), _legacy(checked).get("error"))
    assert checked.planner_calls == 0 and checked.model_calls == [] and checked.developer_calls == [] and checked.builds == []
    record = load_prepared_candidate(str(prepared.workspace))
    assert record["state"] == "READY_TO_APPLY" and sorted(record["accepted_units"]) == ["s1", "s2"]
    assert record["planning_artifact"]["plan_text"] == "structured plan" and record["planning_artifact"]["repair_attempts"] == 0
    assert legacy["mr_prepare"]["subject_digest"] == record["subject_digest"]
    prepare_tests = len([kind for kind, _ in prepared.builds if kind == "tests"])

    digest = _approve_and_begin(prepared)
    applied = _apply(tmp_path / "a", prepared, digest)
    legacy = _legacy(applied)
    assert legacy.get("mr_apply", {}).get("state") == "APPLIED", (legacy.get("status"), legacy.get("reason_codes"), legacy.get("error"))
    # model-free: no Planner request, no Developer request, no model transport call of any kind
    assert applied.planner_calls == 0 and applied.developer_calls == [] and applied.model_calls == []
    assert legacy["mr_apply"]["refused_model_calls"] == [], "not even attempted: the replay reused each unit's prepared review"
    # the frozen artifact entered at the Planner boundary and reproduced the admitted plan; the units were REPLAYED and judged again
    assert applied.planner_texts == ["structured plan"]
    assert legacy["resume_decision"]["reason"] == "ACCEPTED_CANDIDATE_REPLAY"
    assert len([kind for kind, _ in applied.builds if kind == "tests"]) >= min(prepare_tests, 2), "the gates ran fresh in the apply run"
    for path, source in SOURCES.items():
        assert (applied.workspace / path).read_text() == source
    assert mr_approval.load_journal(digest)["global_state"] == "APPLIED"
    assert load_apply_outcome(str(applied.workspace))["state"] == "APPLIED"


# ----------------------------------------------------------------------------------------------------------- negative controls


def test_a_changed_candidate_byte_is_not_reproducible(tmp_path):
    prepared = _prepare(tmp_path / "a")
    digest = _approve_and_begin(prepared)
    path = Path(accepted_candidate_path(str(prepared.workspace)))
    document = json.loads(path.read_text())
    document["units"]["s1"]["files"][0]["content"] = SOURCES[A].replace("1", "7")
    path.write_text(json.dumps(document))
    _assert_refused_nothing_applied(_apply(tmp_path / "a", prepared, digest), mr_prepare.PREPARED_CANDIDATE_NOT_REPRODUCIBLE)


def test_a_moved_base_is_refused_before_planning(tmp_path):
    prepared = _prepare(tmp_path / "a")
    digest = _approve_and_begin(prepared)
    (prepared.workspace / "README.md").write_text("changed upstream\n")
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "drift"], cwd=prepared.workspace, check=True)
    _assert_refused_nothing_applied(_apply(tmp_path / "a", prepared, digest), mr_prepare.PREPARED_BASE_CHANGED)


def test_a_changed_goal_is_a_changed_authority(tmp_path):
    prepared = _prepare(tmp_path / "a")
    digest = _approve_and_begin(prepared)
    _assert_refused_nothing_applied(_apply(tmp_path / "a", prepared, digest, goal="Write a and b differently"), mr_prepare.PREPARED_AUTHORITY_CHANGED)


def test_a_frozen_artifact_that_yields_another_plan_never_becomes_ready(tmp_path):
    prepared = _prepare(tmp_path / "a", preflight=False)
    _assert_refused_nothing_applied(_preflight(tmp_path / "a", prepared, plan=_plan(description="author")), mr_prepare.PREPARED_PLAN_NOT_REPRODUCIBLE)
    assert load_prepared_candidate(str(prepared.workspace))["state"] == "VERIFIED"


def test_a_frozen_artifact_that_needs_repair_first_pass_never_becomes_ready_and_the_planner_is_not_asked(tmp_path):
    prepared = _prepare(tmp_path / "a", preflight=False)
    _assert_refused_nothing_applied(_preflight(tmp_path / "a", prepared, parse_result=(None, "not json")), mr_prepare.PREPARED_PLAN_NOT_REPRODUCIBLE)
    with pytest.raises(mr_prepare.PreparedApplyRefused):      # not READY: it cannot even be offered for approval
        _member(prepared)


def test_a_replay_needs_no_invocation_allowance_even_when_prepare_used_the_whole_ceiling(tmp_path):
    from kriya.control.persistence import work_ledger_path
    from kriya.control.work_ledger import UNIT_INVOCATION_CEILING
    prepared = _prepare(tmp_path / "a")
    digest = _approve_and_begin(prepared)
    path = Path(work_ledger_path(str(prepared.workspace)))
    ledger = json.loads(path.read_text())
    ledger["unit_invocations"] = {"s1": UNIT_INVOCATION_CEILING, "s2": UNIT_INVOCATION_CEILING}   # prepare's recoveries used every invocation
    path.write_text(json.dumps(ledger))
    applied = _apply(tmp_path / "a", prepared, digest)
    assert _legacy(applied).get("mr_apply", {}).get("state") == "APPLIED", (_legacy(applied).get("reason_codes"), _legacy(applied).get("error"))
    assert json.loads(path.read_text())["unit_invocations"] == {"s1": UNIT_INVOCATION_CEILING, "s2": UNIT_INVOCATION_CEILING}


def test_a_replay_the_fresh_gates_refuse_is_never_regenerated(tmp_path):
    prepared = _prepare(tmp_path / "a")
    digest = _approve_and_begin(prepared)
    def tests_now_fail(validator: Any) -> Dict[str, Any]:
        return FAILING if (Path(validator.workspace_path) / B).exists() else PASSING
    refused = _apply(tmp_path / "a", prepared, digest, on_tests=tests_now_fail)
    _assert_refused_nothing_applied(refused, mr_prepare.PREPARED_CANDIDATE_NOT_REPRODUCIBLE)
    # the failure path's attribution triage TRIED to ask a model: refused at the client, never sent
    assert refused.model_calls == [] and _legacy(refused)["mr_apply"]["refused_model_calls"], _legacy(refused)["mr_apply"]
    assert mr_approval.load_journal(digest)["global_state"] == "FAILED"


def test_a_missing_or_unvalidated_approval_applies_nothing(tmp_path):
    prepared = _prepare(tmp_path / "a")
    with pytest.raises(mr_approval.MRApprovalRefused) as missing:
        mr_approval.begin_set_application(mr_approval.set_digest_of([_member(prepared)]), [_member(prepared)])
    assert missing.value.reason_code == mr_approval.MR_APPROVAL_MISSING
    granted_not_begun = mr_approval.grant_set_approval([_member(prepared)])
    _assert_refused_nothing_applied(_apply(tmp_path / "a", prepared, granted_not_begun), mr_approval.MR_JOURNAL_NOT_VALIDATED)


def test_a_forged_or_mismatched_approval_refuses(tmp_path):
    prepared = _prepare(tmp_path / "a")
    member = _member(prepared)
    digest = mr_approval.grant_set_approval([member])
    stored = Path(mr_approval.store_directory()) / f"{digest}.json"
    forged = json.loads(stored.read_text())
    forged["set"]["members"][0]["subject_digest"] = "f" * 64          # edited without its digests: integrity fails
    stored.write_text(json.dumps(forged))
    with pytest.raises(mr_approval.MRApprovalRefused) as invalid:
        mr_approval.begin_set_application(digest, [member])
    assert invalid.value.reason_code == mr_approval.MR_APPROVAL_INVALID
    # a genuine approval of ANOTHER subject never covers this candidate
    other = mr_approval.grant_set_approval([{**member, "subject_digest": "e" * 64}])
    with pytest.raises(mr_approval.MRApprovalRefused) as mismatch:
        mr_approval.begin_set_application(other, [member])
    assert mismatch.value.reason_code == mr_approval.MR_APPROVAL_SET_MISMATCH


def test_an_approval_of_a_and_b_cannot_authorize_a_alone_when_b_is_stale_before_the_first_apply(tmp_path):
    first, second = _prepare(tmp_path / "a"), _prepare(tmp_path / "b")
    members = [_member(first), _member(second)]
    digest = mr_approval.grant_set_approval(members)
    (second.workspace / "README.md").write_text("b moved\n")
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "drift"], cwd=second.workspace, check=True)
    stale_b = {**members[1], "base_commit": mr_prepare.load_valid_prepared(str(second.workspace), load_prepared_candidate)["base_commit"] + "x"}
    with pytest.raises(mr_approval.MRApprovalRefused) as stale:
        mr_approval.begin_set_application(digest, [members[0], stale_b])
    assert stale.value.reason_code == mr_approval.MR_APPROVAL_SET_MISMATCH
    with pytest.raises(mr_approval.MRApprovalRefused) as subset:          # set substitution: A alone is not the approved set
        mr_approval.begin_set_application(digest, [members[0]])
    assert subset.value.reason_code == mr_approval.MR_APPROVAL_SET_MISMATCH
    _assert_refused_nothing_applied(_apply(tmp_path / "a", first, digest), mr_approval.MR_JOURNAL_NOT_VALIDATED)


def test_a_applied_then_b_failed_is_recovery_required_never_success(tmp_path):
    first, second = _prepare(tmp_path / "a"), _prepare(tmp_path / "b")
    digest = _approve_and_begin(first, second)
    out_of_order = _apply(tmp_path / "b", second, digest)
    _assert_refused_nothing_applied(out_of_order, mr_approval.MR_APPLY_OUT_OF_ORDER)
    assert mr_approval.load_journal(digest)["global_state"] == "VALIDATED", "a refused out-of-order apply never rewrites the journal"
    applied_a = _apply(tmp_path / "a", first, digest)
    assert _legacy(applied_a)["mr_apply"]["state"] == "APPLIED", _legacy(applied_a).get("reason_codes")
    # the coordinator revalidates the complete set: A counts through its journal entry, B as it stands
    assert load_prepared_candidate(str(first.workspace))["state"] == "APPLIED"
    mr_approval.begin_set_application(digest, [{"root": str(first.workspace.resolve())}, _member(second)])
    def b_gates_fail(validator: Any) -> Dict[str, Any]:
        return FAILING if (Path(validator.workspace_path) / B).exists() else PASSING
    failed_b = _apply(tmp_path / "b", second, digest, on_tests=b_gates_fail)
    assert not (second.workspace / B).exists()
    journal = mr_approval.load_journal(digest)
    assert [(Path(m["root"]).parent.name, m["state"]) for m in journal["members"]] == [("a", "APPLIED"), ("b", "FAILED")]
    assert journal["global_state"] == "RECOVERY_REQUIRED"
    assert _legacy(failed_b)["mr_apply"]["global_state"] == "RECOVERY_REQUIRED" and _legacy(failed_b)["status"] != "success"
    assert (first.workspace / A).read_text() == SOURCES[A], "nothing rolls A back"


def _referencing(name: str, *, defined_in: str) -> List[str]:
    root = Path(__file__).resolve().parents[1] / "kriya"
    return sorted(str(path.relative_to(root)) for path in root.rglob("*.py")
                  if name in path.read_text(encoding="utf-8") and str(path.relative_to(root)) != defined_in)


def test_only_the_interactive_approve_command_reaches_the_approval_writer():
    # the writer is called only by the APPLICATION approve service, and that service's grant only by `kriya mr approve`
    assert _referencing("grant_set_approval", defined_in="config/mr_approval.py") == ["application/mr_approval_service.py"]
    assert _referencing("approve_confirmed_set", defined_in="application/mr_approval_service.py") == ["cli.py"]


# ----------------------------------------------------------------------------------------------------------- follow-up controls (own-bug fixes)


def test_a_member_re_prepared_after_validation_is_not_covered_by_its_unchanged_subject(tmp_path):
    """The same bytes on a moved base keep the same subject digest (it binds only the changed files and their bases); the approval binds the
    whole member, so the re-prepared repository is NOT what was approved."""
    prepared = _prepare(tmp_path / "a")
    approved_member = _member(prepared)
    digest = _approve_and_begin(prepared)
    (prepared.workspace / "README.md").write_text("moved after approval\n")
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "drift"], cwd=prepared.workspace, check=True)
    re_prepared = run_enforce(tmp_path / "a", plan=_plan(), goal=GOAL, mode="guardrails", units={"s1": (A, SOURCES[A]), "s2": (B, SOURCES[B])},
                              existing_workspace=prepared.workspace, execute_kwargs={"mr_mode": "prepare"})
    assert _legacy(re_prepared)["status"] == "ready_to_apply", _legacy(re_prepared).get("reason_codes")
    assert _legacy(_preflight(tmp_path / "a", re_prepared))["status"] == "ready_to_apply"
    now = _member(re_prepared)
    assert now["subject_digest"] == approved_member["subject_digest"] and now["base_commit"] != approved_member["base_commit"]
    _assert_refused_nothing_applied(_apply(tmp_path / "a", re_prepared, digest), mr_approval.MR_APPROVAL_SET_MISMATCH)


def test_a_model_judged_gate_refuses_prepare_before_anything_runs(tmp_path):
    (tmp_path / "a").mkdir()
    run = run_enforce(tmp_path / "a", plan=_plan(), goal=GOAL, mode="guardrails", units={"s1": (A, SOURCES[A]), "s2": (B, SOURCES[B])},
                      run_verification=True, execute_kwargs={"mr_mode": "prepare"})
    legacy = _legacy(run)
    assert legacy["status"] == "mr_refused" and legacy["reason_codes"] == [mr_prepare.MR_MODEL_BACKED_GATE_ENABLED], legacy.get("error")
    assert run.developer_calls == [] and _tracked_changes(run.workspace) == []


def test_mr_mode_outside_the_enforce_path_is_refused_before_anything_runs(tmp_path):
    import asyncio

    from _strict_doubles import strict_config, strict_engine

    from kriya.workflow.workflow_controller import WorkflowController
    engine = strict_engine(strict_config())
    result = asyncio.run(WorkflowController(engine).execute("Write a", str(tmp_path), migration_mode="legacy", mr_mode="prepare"))
    assert result.legacy_result["status"] == "mr_refused"
    assert result.legacy_result["reason_codes"] == [mr_prepare.MR_MODE_REQUIRES_ENFORCE]
    assert not engine.engineering_triage.classify.called, "refused before triage"


def test_the_approve_service_records_nothing_without_the_exact_typed_confirmation_and_the_cli_is_interactive_only(tmp_path):
    from click.testing import CliRunner

    from kriya.application.mr_approval_service import SetNotApprovable, approval_request, approve_confirmed_set
    from kriya.cli import main
    prepared = _prepare(tmp_path / "a")
    request = approval_request([str(prepared.workspace)])
    assert "+def a():" in request.diffs[0][1], "the person sees the prepared change"
    assert [(unit, review) for _root, unit, review in request.reviews] == [("s1", "Review: Approved"), ("s2", "Review: Approved")]
    store = Path(mr_approval.store_directory())
    with pytest.raises(SetNotApprovable):
        approve_confirmed_set(request, request.set_digest[:11])
    assert not (store / f"{request.set_digest}.json").exists(), "a wrong confirmation records nothing"
    assert approve_confirmed_set(request, request.set_digest[:12]) == request.set_digest
    assert mr_approval.load_set_approval(request.set_digest)["set_digest"] == request.set_digest
    result = CliRunner().invoke(main, ["mr", "approve", str(prepared.workspace)])
    assert result.exit_code == 2 and "interactive only" in result.output, result.output

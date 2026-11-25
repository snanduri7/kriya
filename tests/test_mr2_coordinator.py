"""MR-2 steps E/F: the non-writing coordinator of a two-repository change (kriya/application/mr_coordinator.py), proven end to end.

Each repository runs the REAL WorkflowController enforce path (tests/_enforce_unit_harness.py: model transport and toolchain gates scripted) in
prepare / preflight / apply. The builder is deterministic: its "jar" is the exact overlay it was handed. B's scripted test gate reads the artifact
bound for its contained build (MR-2 step D's binding) and passes ONLY when that artifact carries A's candidate bytes - the integrated proof that B
was verified against A's exact candidate (the container-level read-only consumption itself was MEASURED in step D).
"""
import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

import pytest
from _enforce_unit_harness import PASSING, run_enforce

from kriya.application import mr_coordinator as mc
from kriya.config import mr_approval
from kriya.tools.protected_artifacts import load_protected_artifacts
from kriya.workflow.plan_schema import EngineeringPlan

GOAL = "Add helper() to liba and use it from libb"
A_FILE, B_FILE = "liba/helper.py", "libb/use.py"
A_SOURCE = "def helper():\n    return 'from-a-candidate'\n"
B_SOURCE = "from liba.helper import helper\n\ndef use():\n    return helper()\n"
FAILING = {"success": False, "output": "libb/test_use.py F\nE   AssertionError\n1 failed in 0.01s"}


def _plan(path: str) -> EngineeringPlan:
    return EngineeringPlan.model_validate({
        "plan_id": "p", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "x"}], "acceptance_criteria": [],
        "subtasks": [{"id": "s1", "description": f"write {path}", "execution_method": "model", "planned_files": [{"path": path, "action": "create"}],
                      "relevant_global_invariant_ids": ["gi1"], "verification": [{"type": "tool", "tool_name": "test", "description": "test"}]}]})


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _repo(root: Path, package: str) -> Tuple[Path, str]:
    root.mkdir(parents=True)
    (root / package).mkdir()
    (root / package / "__init__.py").write_text("")
    (root / "README.md").write_text("base\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    return root, _git(root, "rev-parse", "HEAD")


class Builder:
    def __init__(self) -> None:
        self.builds = []

    def build(self, *, root: str, base_commit: str, overlay: Mapping[str, str], publication: Any, out_dir: str) -> Tuple[str, str]:
        self.builds.append((root, base_commit, dict(overlay)))
        jar, pom = os.path.join(out_dir, "a.jar"), os.path.join(out_dir, "a.pom")
        Path(jar).write_text(json.dumps(dict(overlay), sort_keys=True))
        Path(pom).write_text(f"<project>{publication.group_id}:{publication.artifact_id}:{publication.version}</project>")
        return jar, pom


class Runner:
    """Each repository's existing workflow (the real controller), run off the coordinator's event loop."""

    def __init__(self, tmp: Path, roots: Dict[str, Path]) -> None:
        self.tmp, self.roots = tmp, roots
        self.b_tests: Any = None          # override B's test gate (a failure injection)
        self.b_saw_a: list = []
        self.on_apply: Dict[str, Any] = {}
        self.calls: list = []

    def _b_tests(self, validator: Any) -> Dict[str, Any]:
        if self.b_tests is not None:
            return self.b_tests(validator)
        artifacts = load_protected_artifacts(str(self.roots["b"]))
        jar = Path(artifacts[0].store, f"{artifacts[0].artifact_id}-{artifacts[0].version}.jar").read_text() if artifacts else ""
        self.b_saw_a.append("from-a-candidate" in jar)
        return PASSING if "from-a-candidate" in jar else FAILING

    async def run(self, root: str, goal: str, *, mr_mode: str, mr_set_digest: Optional[str] = None) -> Dict[str, Any]:
        name = "a" if Path(root) == self.roots["a"].resolve() else "b"
        self.calls.append((name, mr_mode))
        hook = self.on_apply.get(name) if mr_mode == "apply" else None
        if hook is not None and hook.get("before"):
            return hook["before"]()
        path, source = (A_FILE, A_SOURCE) if name == "a" else (B_FILE, B_SOURCE)
        kwargs = {"mr_mode": mr_mode, **({"mr_set_digest": mr_set_digest} if mr_set_digest else {})}
        run = await asyncio.to_thread(
            run_enforce, self.tmp / name, plan=_plan(path), goal=goal, mode="guardrails", units={"s1": (path, source)},
            existing_workspace=self.roots[name], execute_kwargs=kwargs,
            on_tests=None if name == "a" else self._b_tests)
        if hook is not None and hook.get("after"):
            hook["after"]()
        return run.result.legacy_result


@pytest.fixture
def change(tmp_path):
    a_root, a_base = _repo(tmp_path / "repos" / "liba", "liba")
    b_root, b_base = _repo(tmp_path / "repos" / "libb", "libb")
    manifest = mc.parse_manifest({
        "schema": mc.MANIFEST_SCHEMA, "goal": GOAL, "repositories": [
            {"name": "liba", "root": str(a_root), "base_commit": a_base, "write_paths": ["liba"],
             "publishes": {"group_id": "org.example", "artifact_id": "liba", "version": "1.0-SNAPSHOT"}},
            {"name": "libb", "root": str(b_root), "base_commit": b_base, "write_paths": ["libb"], "depends_on": "liba"}]})
    runner, builder = Runner(tmp_path, {"a": a_root, "b": b_root}), Builder()
    return mc.MRCoordinator(manifest, runner, builder), runner, builder, a_root, b_root


def _clean(root: Path) -> bool:
    return [line for line in _git(root, "status", "--porcelain", "--untracked-files=all").splitlines() if ".kriya/" not in line] == []


def _approve(state: Dict[str, Any], coordinator: mc.MRCoordinator) -> str:
    members = [state["repositories"][spec.name]["member"] for spec in coordinator.manifest.ordered]
    return mr_approval.grant_set_approval(members)      # what `kriya mr approve` records after the person's typed confirmation


def test_b_is_verified_against_a_exact_candidate_and_one_approval_applies_both_in_order(change):
    coordinator, runner, builder, a_root, b_root = change
    state = asyncio.run(coordinator.prepare())
    assert state["global_state"] == mc.READY_FOR_APPROVAL, state["events"][-1]
    # promotion built A's declared base overlaid with EXACTLY A's candidate bytes; B's gate saw them through its binding
    assert builder.builds == [(str(a_root.resolve()), coordinator.manifest.upstream.base_commit, {A_FILE: A_SOURCE})]
    assert runner.b_saw_a and all(runner.b_saw_a)
    assert state["promotion"]["source"]["subject_digest"] == state["repositories"]["liba"]["member"]["subject_digest"]
    # preparing wrote nothing to either repository's sources (and nothing of one repository into the other)
    assert _clean(a_root) and _clean(b_root) and not (b_root / A_FILE).exists() and not (a_root / B_FILE).exists()
    digest = _approve(state, coordinator)
    assert digest == state["set_digest"]
    final = asyncio.run(coordinator.apply(digest))
    assert final["global_state"] == mc.APPLIED, final["events"][-3:]
    assert (a_root / A_FILE).read_text() == A_SOURCE and (b_root / B_FILE).read_text() == B_SOURCE
    assert not (a_root / B_FILE).exists() and not (b_root / A_FILE).exists(), "no cross-repository write"
    assert [call for call in runner.calls if call[1] == "apply"] == [("a", "apply"), ("b", "apply")]


def test_b_failing_before_any_apply_leaves_a_unapplied(change):
    coordinator, runner, _builder, a_root, _b_root = change
    runner.b_tests = lambda _validator: FAILING
    with pytest.raises(mc.MRCoordinatorRefused) as refused:
        asyncio.run(coordinator.prepare())
    assert refused.value.reason_code == mc.MR_REPOSITORY_NOT_READY
    assert coordinator.state()["global_state"] == mc.FAILED and not (a_root / A_FILE).exists()


def test_a_substituted_artifact_is_refused_before_any_repository_is_applied(change):
    coordinator, _runner, _builder, a_root, b_root = change
    state = asyncio.run(coordinator.prepare())
    digest = _approve(state, coordinator)
    store = Path(state["promotion"]["artifact"]["store"])
    (store / "liba-1.0-SNAPSHOT.jar").write_text(json.dumps({A_FILE: "def helper():\n    return 'substituted'\n"}))
    with pytest.raises(mc.MRCoordinatorRefused) as refused:
        asyncio.run(coordinator.apply(digest))
    assert refused.value.reason_code == mc.MR_ARTIFACT_SUBSTITUTED
    assert not (a_root / A_FILE).exists() and not (b_root / B_FILE).exists()


def test_a_stale_approval_is_refused_before_any_repository_is_applied(change):
    coordinator, runner, _builder, a_root, b_root = change
    state = asyncio.run(coordinator.prepare())
    digest = _approve(state, coordinator)
    (b_root / "README.md").write_text("b moved after approval\n")
    _git(b_root, "commit", "-qam", "drift")
    asyncio.run(runner.run(str(b_root), GOAL, mr_mode="prepare"))
    asyncio.run(runner.run(str(b_root), GOAL, mr_mode="preflight"))
    with pytest.raises(mr_approval.MRApprovalRefused) as refused:
        asyncio.run(coordinator.apply(digest))
    assert refused.value.reason_code == mr_approval.MR_APPROVAL_SET_MISMATCH
    assert not (a_root / A_FILE).exists() and not (b_root / B_FILE).exists()


def test_a_applied_then_b_failed_is_recovery_required(change):
    coordinator, runner, _builder, a_root, b_root = change
    state = asyncio.run(coordinator.prepare())
    digest = _approve(state, coordinator)
    runner.b_tests = lambda _validator: FAILING           # B's fresh apply-time gates now fail
    final = asyncio.run(coordinator.apply(digest))
    assert final["global_state"] == mc.RECOVERY_REQUIRED
    assert final["repositories"]["liba"]["state"] == "APPLIED" and final["repositories"]["libb"]["state"] == "FAILED"
    assert (a_root / A_FILE).read_text() == A_SOURCE and not (b_root / B_FILE).exists(), "A is kept, nothing is rolled back"


def test_an_apply_interrupted_after_its_commit_is_reconciled_applied_from_the_commit_evidence(change):
    coordinator, runner, _builder, a_root, b_root = change
    state = asyncio.run(coordinator.prepare())
    digest = _approve(state, coordinator)

    def lose_the_report() -> None:      # the process died after the canonical commit, before its outcome reached the journal
        path = Path(mr_approval.store_directory()) / f"{digest}.journal.json"
        journal = json.loads(path.read_text())
        journal["members"][0]["state"], journal["global_state"] = "APPLYING", "APPLYING"
        path.write_text(json.dumps(journal))
    runner.on_apply["a"] = {"after": lose_the_report}
    final = asyncio.run(coordinator.apply(digest))
    assert final["global_state"] == mc.APPLIED, final["events"][-4:]
    assert any(e["event"] == "apply_reconciled" and e["outcome"] == "APPLIED" for e in final["events"])
    assert (a_root / A_FILE).read_text() == A_SOURCE and (b_root / B_FILE).read_text() == B_SOURCE


def test_an_apply_interrupted_before_its_commit_is_reconciled_unchanged_and_nothing_follows(change):
    coordinator, runner, _builder, a_root, b_root = change
    state = asyncio.run(coordinator.prepare())
    digest = _approve(state, coordinator)

    def died_after_authorization() -> Dict[str, Any]:       # authorized (APPLYING), then the process died before the commit began
        record = mr_approval.load_set_approval(digest)["set"]["members"][0]
        mr_approval.authorize_member_apply(digest, member=record, run_id="died-before-commit")
        raise_after = {"status": "interrupted"}
        return raise_after
    runner.on_apply["a"] = {"before": died_after_authorization}
    final = asyncio.run(coordinator.apply(digest))
    assert final["repositories"]["liba"]["state"] == "FAILED" and final["global_state"] == mc.FAILED
    assert not (a_root / A_FILE).exists() and not (b_root / B_FILE).exists()
    assert ("b", "apply") not in runner.calls, "a failed upstream stops the sequence"


# ----------------------------------------------------------------------------------------------------------- the live path's seams


def test_an_mr_run_through_the_cli_dispatcher_is_refused_off_the_enforce_path_and_never_reaches_the_direct_pipeline(tmp_path):
    from _strict_doubles import strict_config, strict_engine

    from kriya.cli import _dispatch_generation
    cfg = strict_config()
    assert cfg.workflow_controller.enabled is False
    engine = strict_engine(cfg)
    result = asyncio.run(_dispatch_generation(engine, cfg, goal=GOAL, workspace_path=str(tmp_path), mr_mode="prepare"))
    assert result["status"] == "mr_refused" and result["reason_codes"] == ["MR_MODE_REQUIRES_ENFORCE"]
    assert not engine.run_generation_workflow.called


def test_the_real_runner_runs_exactly_the_operators_generate_in_the_repository_and_reads_its_json_result(tmp_path):
    fake = tmp_path / "kriya"
    fake.write_text("#!/usr/bin/env python3\nimport json, os, sys\nprint('log noise {not json')\n"
                    "print(json.dumps({'status': 'ready_to_apply', 'argv': sys.argv[1:], 'cwd': os.getcwd()}, indent=2))\n")
    fake.chmod(0o755)
    repo = tmp_path / "repo"
    repo.mkdir()
    runner = mc.CliRepositoryRunner(str(fake), configs={str(repo): "/etc/kriya-a.yaml"}, extra_args={str(repo): ["--requirements", "/r.json"]})
    result = asyncio.run(runner.run(str(repo), GOAL, mr_mode="apply", mr_set_digest="d" * 64))
    assert result["status"] == "ready_to_apply" and os.path.realpath(result["cwd"]) == os.path.realpath(repo)
    assert result["argv"] == ["--config", "/etc/kriya-a.yaml", "generate", "--mr-mode", "apply", "--mr-set-digest", "d" * 64, "--json",
                              "--requirements", "/r.json", GOAL]
    silent = tmp_path / "silent"
    silent.write_text("#!/usr/bin/env python3\nimport sys\nsys.stderr.write('boom')\nsys.exit(3)\n")
    silent.chmod(0o755)
    failed = asyncio.run(mc.CliRepositoryRunner(str(silent)).run(str(repo), GOAL, mr_mode="prepare"))
    assert failed["status"] == "runner_error" and failed["reason_codes"] == ["MR_RUNNER_NO_RESULT"] and "boom" in failed["error"]

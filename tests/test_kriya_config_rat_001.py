"""KRIYA-CONFIG-RAT-INDETERMINATE-001 (owner ruling 2026-12-04): Kriya's untracked operator configuration (the canonical root ``kriya.yaml``) is control-plane
state, never part of a tree a project build executes on.

MEASURED (B2 live-4, run 20261204T095427-9ce88a92): the workspace's untracked ``kriya.yaml`` was synced into the run's sandbox, carried into the compile gate's view,
and Apache RAT (maven-resolver ef1d769, UNAPPROVED limit [0,0]) failed the root module on it -> MAVEN_COMPILE_NO_DIAGNOSTICS -> stop_environment. Real-RAT proof of the
same Kriya code: ~/kriya-brownfield/b2-desktop/evidence (KRIYA-CONFIG-RAT-001 proof log). These tests pin the membership decision at every site that builds an
execution tree: the gate view (with and without a tree binding), the sandbox sync, the scoped snapshot sandbox and ``copy_bound_tree``; and that nothing project-owned
(a tracked ``kriya.yaml``, a candidate-written one, ``kriya.yml``, a nested or a symlinked one, any other untracked file) is hidden.
"""
from __future__ import annotations

import os
import subprocess

import pytest

from kriya.repository.bound_tree import (
    copy_bound_tree,
    execution_tree_paths,
    execution_untracked,
    is_kriya_operator_config,
)
from kriya.tools.gate_view import build_gate_view
from kriya.workflow.file_integrity import VerificationTreeBinding
from kriya.workflow.worktree import (
    _create_scoped_snapshot_sandbox,
    _sync_uncommitted_changes_into_worktree,
    repository_content_paths,
)


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True)


def _repo(path, *, tracked_config=False):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    (path / "pom.xml").write_text("<project/>\n")
    if tracked_config:
        (path / "kriya.yaml").write_text("project: tracked\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "base")
    return path


def _operator_config(path):
    (path / "kriya.yaml").write_text("llm:\n  model: operator\n")


def _view_names(view):
    return sorted(os.listdir(view.root))


def test_predicate_is_exactly_the_canonical_root_regular_file(tmp_path):
    root = _repo(tmp_path / "r")
    _operator_config(root)
    (root / "kriya.yml").write_text("x\n")
    (root / "sub").mkdir()
    (root / "sub" / "kriya.yaml").write_text("x\n")
    assert is_kriya_operator_config(str(root), "kriya.yaml")
    assert not is_kriya_operator_config(str(root), "kriya.yml")
    assert not is_kriya_operator_config(str(root), "sub/kriya.yaml")
    (root / "kriya.yaml").unlink()
    (root / "kriya.yaml").symlink_to("kriya.yml")
    assert not is_kriya_operator_config(str(root), "kriya.yaml"), "a symlink is a user entry, never Kriya's configuration"
    assert execution_untracked(str(root), {"kriya.yaml", "kriya.yml", "sub/kriya.yaml"}) == {"kriya.yaml", "kriya.yml", "sub/kriya.yaml"}


def test_gate_view_without_binding_drops_only_the_operator_config(tmp_path):
    root = _repo(tmp_path / "r")
    _operator_config(root)
    (root / "notes-unlicensed.txt").write_text("project file without a licence header\n")
    view = build_gate_view(str(root), state_root=str(tmp_path / "state"))
    try:
        assert _view_names(view) == ["notes-unlicensed.txt", "pom.xml"], "the operator config is dropped; every other untracked project file stays (RAT still sees it)"
    finally:
        view.close()


def test_gate_view_keeps_a_project_tracked_kriya_yaml(tmp_path):
    root = _repo(tmp_path / "r", tracked_config=True)
    view = build_gate_view(str(root), state_root=str(tmp_path / "state"))
    try:
        assert "kriya.yaml" in _view_names(view), "a kriya.yaml the project tracks is project content and is never hidden from its build"
    finally:
        view.close()


def test_bound_view_drops_the_operator_config_and_check_view_stays_clean(tmp_path):
    root = _repo(tmp_path / "r")
    _operator_config(root)
    (root / "extra.txt").write_text("untracked project file\n")
    binding = VerificationTreeBinding(str(root), repository_content_paths(str(root)), [])
    assert "kriya.yaml" not in binding.view_untracked() and "extra.txt" in binding.view_untracked()
    view = build_gate_view(str(root), state_root=str(tmp_path / "state"), manifest=binding.view_manifest(), extra_paths=binding.view_untracked())
    try:
        assert _view_names(view) == ["extra.txt", "pom.xml"]
        assert binding.check_view(view.root, "compile", output_roots=["target"]) == [], "a dropped operator config is not a created or mutated path"
    finally:
        view.close()


def test_bound_view_keeps_a_candidate_written_kriya_yaml(tmp_path):
    root = _repo(tmp_path / "r")
    _operator_config(root)
    binding = VerificationTreeBinding(str(root), repository_content_paths(str(root)), ["kriya.yaml"])
    view = build_gate_view(str(root), state_root=str(tmp_path / "state"), manifest=binding.view_manifest(), extra_paths=binding.view_untracked())
    try:
        assert "kriya.yaml" in _view_names(view), "a candidate path is verified as the candidate wrote it, whatever its name"
    finally:
        view.close()


def test_sandbox_sync_skips_the_untracked_operator_config_but_syncs_project_changes(tmp_path):
    root = _repo(tmp_path / "r")
    _operator_config(root)
    (root / "new.txt").write_text("new untracked project file\n")
    (root / "pom.xml").write_text("<project>changed</project>\n")
    sandbox = tmp_path / "sandbox"
    _git(tmp_path, "clone", "-q", str(root), str(sandbox))
    synced = _sync_uncommitted_changes_into_worktree(str(root), str(sandbox))
    assert sorted(synced) == ["new.txt", "pom.xml"]
    assert not (sandbox / "kriya.yaml").exists()
    assert (sandbox / "pom.xml").read_text() == "<project>changed</project>\n"


def test_sandbox_sync_still_carries_a_modified_tracked_kriya_yaml(tmp_path):
    root = _repo(tmp_path / "r", tracked_config=True)
    (root / "kriya.yaml").write_text("project: tracked and modified\n")
    sandbox = tmp_path / "sandbox"
    _git(tmp_path, "clone", "-q", str(root), str(sandbox))
    assert _sync_uncommitted_changes_into_worktree(str(root), str(sandbox)) == ["kriya.yaml"]
    assert (sandbox / "kriya.yaml").read_text() == "project: tracked and modified\n"


def test_copy_bound_tree_and_scoped_sandbox_drop_only_the_operator_config(tmp_path):
    root = _repo(tmp_path / "r")
    _operator_config(root)
    (root / "extra.txt").write_text("x\n")
    assert execution_tree_paths(str(root)) == {"pom.xml", "extra.txt"}
    present = copy_bound_tree(str(root), str(tmp_path / "copy"))
    assert present == {"pom.xml", "extra.txt"} and not (tmp_path / "copy" / "kriya.yaml").exists()
    sandbox = tmp_path / "scoped"
    _create_scoped_snapshot_sandbox(str(root), str(sandbox))
    assert not (sandbox / "kriya.yaml").exists() and (sandbox / "extra.txt").exists()


@pytest.mark.parametrize("name", ["kriya.yml", "notes.txt"])
def test_other_untracked_root_files_are_never_dropped(tmp_path, name):
    root = _repo(tmp_path / "r")
    (root / name).write_text("x\n")
    assert name in execution_tree_paths(str(root))


# --- end to end through the REAL WorkflowController (scripted model, stubbed toolchain gates) ----------------------------------------------------------------------------
# The fix removes the untracked operator config from the run's sandbox, so the sandbox now lacks a file the workspace has. What must still hold after a
# multi-unit enforce run: every gate's tree lacks it (each unit, and the terminal gate), the delivered work is applied, the workspace's kriya.yaml is byte-identical
# and still untracked (never committed, never deleted), and nothing in the delivered batch names it. TRACED: every delivered write set is built from the planned or
# written paths only (workflow._direct_terminal_writes, commit_service.plan_terminal_writes, accepted_candidate.capture_unit), never from a sandbox/workspace diff.

_OPERATOR_CONFIG = "llm:\n  model: operator\nautonomy:\n  mode: guardrails\n"
_UNITS = {"s1": ("shop/a.py", "def a():\n    return 1\n"), "s2": ("shop/b.py", "def b():\n    return 2\n"), "s3": ("shop/c.py", "def c():\n    return 3\n")}


def _three_unit_plan():
    from kriya.workflow.plan_schema import EngineeringPlan

    def unit(sid, path, **more):
        return {"id": sid, "description": f"write {path}", "execution_method": "model", "planned_files": [{"path": path, "action": "create"}],
                "relevant_global_invariant_ids": ["gi1"], "verification": [{"type": "tool", "tool_name": "test", "description": "test"}], **more}
    return EngineeringPlan.model_validate({
        "plan_id": "p", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "x"}], "acceptance_criteria": [],
        "subtasks": [unit("s1", _UNITS["s1"][0], provides=["a"]), unit("s2", _UNITS["s2"][0], depends_on=["s1"], requires=["a"], provides=["b"]),
                     unit("s3", _UNITS["s3"][0], depends_on=["s2"], requires=["b"])]})


@pytest.mark.usefixtures("requirements_closed", "complete_change_approved")
def test_an_enforce_run_beside_an_untracked_operator_config_delivers_its_work_and_never_touches_the_config(tmp_path):
    from _enforce_unit_harness import PASSING, run_enforce

    trees = []

    def tests_gate(validator):
        tree = validator.workspace_path
        trees.append((tree, os.path.lexists(os.path.join(tree, "kriya.yaml"))))
        return PASSING

    run = run_enforce(tmp_path, plan=_three_unit_plan(), goal="Write a, b and c", mode="guardrails", units=_UNITS, on_tests=tests_gate,
                      base_files={"shop/__init__.py": "", "README.md": "base\n"}, on_workspace=lambda ws: (ws / "kriya.yaml").write_text(_OPERATOR_CONFIG))
    ws = run.workspace
    assert run.result.legacy_result["status"] == "success", run.result.legacy_result
    assert len(trees) >= 3, f"every unit's tests gate ran: {trees}"
    assert not any(present for _, present in trees), f"no gate tree ever held the operator config: {trees}"
    assert all(os.path.realpath(tree) != os.path.realpath(ws) for tree, _ in trees), "the gates ran on the run's own trees, not the workspace"
    for path, source in _UNITS.values():
        assert (ws / path).read_text() == source, f"{path} was delivered to the workspace"
    assert (ws / "kriya.yaml").read_text() == _OPERATOR_CONFIG, "the operator config is byte-identical after the run"
    status = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all", "--", "kriya.yaml"], cwd=ws, capture_output=True, text=True, check=True).stdout
    assert status == "?? kriya.yaml\n", f"still untracked: never committed, never deleted ({status!r})"
    history = subprocess.run(["git", "log", "--all", "--name-status", "--format="], cwd=ws, capture_output=True, text=True, check=True).stdout
    assert "kriya.yaml" not in history, "no commit of any branch ever added or deleted it"

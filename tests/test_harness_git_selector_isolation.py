"""TEST-HARNESS-GIT-SELECTOR-ISOLATION-001: an inherited GIT_DIR / GIT_WORK_TREE never redirects a test's git into the caller's repository.

MEASURED 2026-12-02: run from a linked worktree, `git bisect run` hands its script GIT_DIR=<main>/.git/worktrees/<wt>. Under it the chaos
harness (tests/_chaos_harness.git_workspace: init, config user.*, add, commit "seed") committed into the caller's worktree and rewrote the
shared repository config (core.bare=true, user.name=Chaos). tests/conftest.py now removes the repository-selecting variables at import.

The caller here is a disposable repository under tmp_path with a recognizable HEAD, tree and config; only that repository is ever exposed.
"""
import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INNER = "tests/test_prd032_chaos_injection.py::test_injected_network_target_is_refused_before_any_request"


def _git(repo: Path, *args: str, env=None) -> str:
    return subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True, text=True,
                          env=env if env is not None else _clean_env()).stdout.strip()


def _clean_env() -> dict:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {"GIT_CONFIG_GLOBAL": os.devnull,
                                                                                "GIT_CONFIG_NOSYSTEM": "1"}


def _caller_repository(root: Path) -> Path:
    repo = root / "caller"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "caller@example.invalid")
    _git(repo, "config", "user.name", "Caller")
    (repo / "CALLER.txt").write_text("the caller's own file\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "caller")
    return repo


def _state(repo: Path) -> dict:
    git_dir = repo / ".git"
    return {
        "head": _git(repo, "rev-parse", "HEAD"),
        "tree": _git(repo, "rev-parse", "HEAD^{tree}"),
        "commits": _git(repo, "rev-list", "--count", "--all"),
        "config": hashlib.sha256((git_dir / "config").read_bytes()).hexdigest(),
        "index": hashlib.sha256((git_dir / "index").read_bytes()).hexdigest(),
        "status": _git(repo, "status", "--porcelain", "--ignored"),
    }


def _selectors(repo: Path, with_work_tree: bool) -> dict:
    env = {"GIT_DIR": str(repo / ".git")}
    if with_work_tree:
        env["GIT_WORK_TREE"] = str(repo)
    return env


def test_the_harness_removed_no_selector_this_run_did_not_inherit():
    from conftest import INHERITED_GIT_SELECTORS_REMOVED

    from kriya.repository.git import _REPOSITORY_SELECTING_ENV

    assert set(INHERITED_GIT_SELECTORS_REMOVED) <= set(_REPOSITORY_SELECTING_ENV)
    assert not [name for name in _REPOSITORY_SELECTING_ENV if name in os.environ]


@pytest.mark.parametrize("with_work_tree", [False, True], ids=["git_dir_only(bisect_in_worktree)", "git_dir_and_work_tree"])
def test_a_test_run_under_inherited_selectors_leaves_the_caller_repository_unchanged(tmp_path, with_work_tree):
    repo = _caller_repository(tmp_path)
    before = _state(repo)
    env = os.environ | _selectors(repo, with_work_tree)
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist", INNER],
                         cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-2000:]
    assert "1 passed" in run.stdout          # the inner test really built its own git workspace (init, config, commit)
    assert _state(repo) == before


@pytest.mark.parametrize("with_work_tree", [False, True], ids=["git_dir_only(bisect_in_worktree)", "git_dir_and_work_tree"])
def test_negative_control_the_same_harness_without_the_conftest_writes_into_the_caller(tmp_path, with_work_tree):
    """The exposure is real: the harness function itself, outside pytest (no conftest), under the same selectors rewrites the caller."""
    repo = _caller_repository(tmp_path)
    before = _state(repo)
    probe = tmp_path / "elsewhere"
    probe.mkdir()
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from _chaos_harness import git_workspace, CALC; "
            "git_workspace(sys.argv[2], {'calc.py': CALC})")
    env = _clean_env() | _selectors(repo, with_work_tree)
    subprocess.run([sys.executable, "-c", code, str(ROOT / "tests"), str(probe)], cwd=str(ROOT), env=env,
                   capture_output=True, text=True, timeout=120)
    after = _state(repo)
    assert after["config"] != before["config"] or after["head"] != before["head"]
    assert after != before

"""Git worktree sandbox lifecycle for the Developer + Quality Gates retry loop - create/reset/sync/remove. Extracted from kriya/workflow/workflow.py (2026-08-11 modularization)."""

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
from typing import FrozenSet, Iterable, Iterator, List, Optional, Set, Tuple

from kriya.config.environment import child_environment
from kriya.platform import git_argv, git_environment
from kriya.platform.filesystem_semantics import OS_METADATA_FILE_NAMES
from kriya.policy.enforcement import enforce_hard_invariants
from kriya.policy.errors import PolicyDeniedError
from kriya.policy.execution import ExecutionPolicy
from kriya.policy.filesystem import (
    SCOPED_SNAPSHOT_SENTINEL,
    TRUSTED_CONTROL_PATH_DENIED,
    ControlObjectIdentities,
    is_trusted_control_name,
    names_trusted_control_path,
)
from kriya.policy.model import ActionRequest, ActionType
from kriya.repository.bound_tree import (
    BOUND_TREE_OPERATING_SCOPE_EXCLUDED,
    BOUND_TREE_UNAVAILABLE,
    GIT_BACKED,
    BoundTreeError,
    admit_workspace_for_mutation,
    bound_tree_declaration,
    bound_tree_paths,
    copy_bound_paths,
    execution_untracked,
    is_kriya_operator_config,
    operating_root_excluded_by_authority,
    workspace_root_class,
)
from kriya.repository.git import (
    GIT_READ_FAILURES,
    RepositoryContentFilterRefused,
    git_discovery,
    refuse_dubious_ownership,
    refuse_repository_content_filters,
)
from kriya.workflow.file_integrity import WORKTREE_CONTENT_MISMATCH, WORKTREE_SYNC_FAILED, file_raw_digest

logger = logging.getLogger(__name__)

# SEC-001-P1 (2026-09-11): every Kriya-internal git invocation that can
# trigger a repository-defined hook (checkout, worktree add - which
# implicitly checks out - and commit) gets this prepended. A target repo
# (adversarial or merely pre-existing) can define .git/hooks/post-checkout,
# pre-commit, post-commit, etc. - none of Kriya's own control-plane git
# operations are supposed to execute repository-controlled code as a side
# effect of managing the sandbox worktree, and none did intentionally, but
# nothing previously suppressed them either (SEC-001 execution-surface
# inventory finding). `core.hooksPath=/dev/null` is a real git mechanism
# (not a Kriya invention) - git looks up hooks under this path and finds
# nothing, so every hook type is suppressed uniformly rather than
# enumerating one --no-verify-style flag per hook type (--no-verify only
# covers pre-commit/commit-msg, not post-checkout/post-commit). Read-only
# plumbing (status/rev-parse/worktree list/worktree prune) is untouched -
# it cannot trigger a hook and this stays a minimal, targeted diff.
_HOOKS_DISABLED = ["-c", "core.hooksPath=/dev/null"]

# WORKTREE-CANONICAL-ROOT-001: where Kriya-managed worktrees live. A workspace's
# own reusable worktree is <workspace>/.kriya/worktree (or the scoped snapshot
# <workspace>/.kriya/scoped-worktree). A worktree for an isolated candidate
# workspace the active run authorized (the enforce plan worktree, in which the
# subtask engine runs) is a sibling rooted at the run's canonical workspace:
# <workspace>/.kriya/worktrees/<name>, never inside the candidate. No
# Kriya-managed worktree is ever a descendant of another one.
WORKSPACE_WORKTREE = (".kriya", "worktree")
WORKSPACE_SCOPED_WORKTREE = (".kriya", "scoped-worktree")
CANDIDATE_WORKTREES = (".kriya", "worktrees")


class NestedWorktreeError(RuntimeError):
    """A Kriya-managed worktree would be created inside another one."""


def managed_worktree_ancestor(path: str) -> Optional[str]:
    """The Kriya-managed worktree location ``path`` lies strictly inside, or
    None. A managed location itself is not inside one."""
    parts = os.path.realpath(path).split(os.sep)
    for index, part in enumerate(parts[:-1]):
        if part != ".kriya":
            continue
        following = parts[index + 1]
        if following in (WORKSPACE_WORKTREE[1], WORKSPACE_SCOPED_WORKTREE[1]):
            end = index + 2
        elif following == CANDIDATE_WORKTREES[1] and index + 2 < len(parts):
            end = index + 3
        else:
            continue
        if end < len(parts):
            return os.sep.join(parts[:end])
    return None


def managed_worktree_path(repo_path: str, *, scoped: bool = False) -> str:
    """Where the worktree for ``repo_path`` lives. It is rooted at the
    canonical workspace: ``repo_path`` itself, or, for a candidate workspace
    the active run authorized, that run's workspace (supplied by the
    RunCoordinator, never inferred from the working directory). The candidate's
    name is derived from its path relative to that root, so a resumed run
    resolves the same worktree. Raises NestedWorktreeError rather than place
    one managed worktree inside another."""
    from kriya.control.run_coordinator import candidate_workspace_root

    canonical = os.path.realpath(repo_path)
    root = candidate_workspace_root(canonical)
    if root is None:
        path = os.path.join(canonical, *(WORKSPACE_SCOPED_WORKTREE if scoped else WORKSPACE_WORKTREE))
    else:
        relative = os.path.relpath(canonical, root)
        hint = re.sub(r"[^A-Za-z0-9]+", "-", relative).strip("-")[:40] or "workspace"
        digest = hashlib.sha256(relative.encode("utf-8")).hexdigest()[:8]
        path = os.path.join(root, *CANDIDATE_WORKTREES, f"{'scoped-' if scoped else ''}candidate-{hint}-{digest}")
    ancestor = managed_worktree_ancestor(path)
    if ancestor is not None:
        raise NestedWorktreeError(
            f"refusing a Kriya-managed worktree at {path!r}: it would be inside the Kriya-managed worktree "
            f"{ancestor!r}. A worktree for a candidate workspace is rooted at the run's canonical workspace; "
            "this path is not a candidate the active run authorized."
        )
    return path


def _registered_worktrees(repo_path: str) -> List[str]:
    res = subprocess.run(git_argv(["git", "worktree", "list", "--porcelain"]), cwd=repo_path, capture_output=True, text=True, env=git_environment(child_environment()))
    return [os.path.realpath(line[len("worktree "):]) for line in res.stdout.splitlines() if line.startswith("worktree ")]


def _remove_legacy_nested_worktrees(repo_path: str, registered: List[str]) -> None:
    """Remove what the pre-WORKTREE-CANONICAL-ROOT-001 layout left behind.

    Kriya now refuses to create a managed worktree inside another one, so a
    registered worktree of this repository that lies inside one of this
    repository's own registered managed worktrees (the old subtask worktree
    ``<ws>/.kriya/worktree/.kriya/worktree``) was left by an earlier version.
    Resetting the outer worktree never removes it: ``git clean`` skips a
    directory holding a ``.git`` file. The main worktree, and anything whose
    managed ancestor is not a worktree of this repository, is never touched.
    A locked one is removed too (``--force`` twice). Innermost first: removing
    an outer one first can delete an inner one's ``.git`` file while it stays
    registered, which git then refuses to remove. A removal that fails
    raises, and both callers fail closed."""
    registered_set = set(registered)
    nested = [path for path in registered if managed_worktree_ancestor(path) in registered_set]
    for path in sorted(nested, key=len, reverse=True):
        logger.warning("Removing a nested Kriya worktree left by an earlier layout: %s", path)
        subprocess.run(git_argv(["git", "worktree", "remove", "--force", "--force", path]),
                       cwd=repo_path, check=True, capture_output=True, env=git_environment(child_environment()))


# MA4.8 (control-plane implementation plan) - audit-only, module-level since
# this file has no class/instance to hold it (same pattern as
# kriya/workflow/edit_safety.py's MA4.5 integration and kriya/tools/web.py's
# MA4.6 one). See _audit_git_write below.
_execution_policy = ExecutionPolicy()


def _audit_git_write(command: List[str], workspace_path: str) -> None:
    """MA4.8 - ExecutionPolicy consultation, mirroring kriya/core/llm.py's
    _audit_llm_network_access (MA4.3), kriya/tools/validate.py's
    _audit_run_command (MA4.4/4.7), kriya/workflow/edit_safety.py's
    _audit_write_file (MA4.5), and kriya/tools/web.py's
    _audit_network_access (MA4.6): the decision is logged, never branched
    on for ALLOW/ALLOW_SANDBOXED/REQUIRE_APPROVAL/most DENY reasons - those
    can never affect whether the real git command actually runs.

    MA7.3 (2026-08-24): kriya.policy.enforcement.enforce_hard_invariants
    now really raises PolicyDeniedError for a small, fixed set of DENY
    reason_codes (force-push, protected-ref mutation, git config/remote
    mutation) - the same narrow, explicitly-authorized real-enforcement
    pattern as kriya/policy/filesystem.py's AuthorizedFileWriter. A
    PolicyDeniedError propagates out of this function (this function's own
    caller - the bootstrap-commit try/except below - is what actually
    stops the real git command from running); every other exception
    (a broken/misconfigured policy engine, not a real denial) is still
    caught and logged here, exactly as before.

    This is the ONE real GIT_WRITE call this file (or anywhere else in
    Kriya's pipeline - confirmed via a full-codebase grep before
    implementing MA4.8) performs today: create_git_worktree's own
    `git commit --allow-empty` bootstrap for a zero-commit repo, below.
    Real signal: this specific invocation falls through
    kriya/policy/execution.py's _check_git_destructive to its ordinary-write
    GIT_WRITE_REQUIRES_APPROVAL backstop, never one of MA7.3's hard-enforced
    reason_codes - GitTool (plugins/core_tools) has no push/branch-delete/
    config/remote code path at all, so this enforcement is real defense-in-
    depth for a future change here, not the closure of a currently-live gap."""
    try:
        result = enforce_hard_invariants(
            _execution_policy,
            ActionRequest(action_type=ActionType.GIT_WRITE, command=tuple(command), workspace_path=workspace_path),
        )
        logger.debug(
            "MA4 policy audit: GIT_WRITE '%s' -> %s (%s)",
            " ".join(command), result.decision.value, result.reason_code,
        )
    except PolicyDeniedError:
        raise
    except Exception as e:
        logger.debug("MA4 policy audit call failed (ignored, audit-only): %s", e)


# WORKTREE-SYNC-BYTECODE-CACHE-001 (REG-R1 finding): interpreter caches the
# gates themselves produce (validate.gate_output_roots: __pycache__/ of every
# Python directory, pytest's .pytest_cache/) are never synced into the
# candidate tree. In a repository that does not ignore __pycache__, the
# baseline run's assertion-rewritten bytecode (compiled at the workspace path,
# copy2 keeps the mtime so the interpreter accepts it) was reused in the
# worktree and a failure's crash line named the workspace file (MEASURED 2/5
# runs). The candidate tree rebuilds them from its own sources.
_INTERPRETER_CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache"})


def _interpreter_cache_path(rel: str) -> bool:
    return any(part in _INTERPRETER_CACHE_DIRS for part in rel.replace("\\", "/").split("/"))


def _not_synced(rel: str) -> bool:
    """Kriya's own state and interpreter caches never travel into the sandbox."""
    return rel == ".kriya" or rel.startswith(".kriya/") or _interpreter_cache_path(rel)


def _sync_uncommitted_changes_into_worktree(repo_path: str, worktree_path: str) -> List[str]:
    """After create_git_worktree resets the sandbox to a clean git HEAD checkout, copy
    over any uncommitted changes (modified tracked files, new untracked files) from the
    real workspace so the Developer's sandbox reflects what's actually on disk, not just
    git history. Without this, a project with any uncommitted work - the normal state of
    an in-progress feature branch - looks to the sandbox exactly like a completely fresh
    checkout of HEAD: every uncommitted file the goal expects to already exist (and any
    goal asking to "preserve"/"extend" existing work) silently vanishes from compilation,
    producing confusing "package does not exist" failures that have nothing to do with
    the actual generated code. Confirmed live: an additive goal building on a previous
    run's uncommitted output failed every retry attempt this way, with pom.xml (never
    touched by the Developer, since the goal said to leave it as-is) simply absent from
    the sandbox because it was never git-committed.

    Excludes .kriya/ (checkpoints, this very worktree) via the same pathspec already used
    for workspace-fingerprint dirty checks, and deleted-in-working-tree files are removed
    from the worktree rather than left as a stale HEAD-only copy.

    `--untracked-files=all` is required, not the default mode: a directory that is
    ENTIRELY untracked (no committed content anywhere under it) gets collapsed by git
    into one line (`?? src/`) under the default `normal` mode, rather than one line per
    file - which silently dropped the whole directory here, since the per-line copy loop
    below treats a directory entry as a no-op (`if os.path.isdir(src): continue`) and
    never recurses into it. Confirmed live: a from-scratch `src/` tree (regenerated by a
    prior run but never git-committed) never reached the worktree at all, producing a
    "package does not exist" compile failure that looked like a model mistake but was
    purely this sync gap."""
    try:
        entries = git_status_entries(repo_path, untracked="all", pathspec=(".", ":!.kriya"))
    except RepositoryContentFilterRefused:
        raise                                       # S19 Q1: a typed refusal, never a generic sync failure
    except Exception as error:
        raise WorktreeSyncError(WORKTREE_SYNC_FAILED, f"git status failed: {error}") from error
    # OI-164: before anything is copied, a file that is another name (a hard link) for repository metadata or Kriya
    # control state is refused - copied, it would become a new single-link candidate file holding the control bytes,
    # which no identity rule can recognise afterwards.
    identities = ControlObjectIdentities((repo_path,))
    _refuse_control_object_aliases(identities, (os.path.join(repo_path, rel) for _code, rel, _original in entries
                                                if not (_not_synced(rel) or names_trusted_control_path(rel))))
    synced: List[str] = []
    try:
        for code, rel, original in entries:
            if _not_synced(rel) or (code == "??" and is_kriya_operator_config(repo_path, rel)):
                continue  # KRIYA-CONFIG-RAT-INDETERMINATE-001: Kriya's untracked operator configuration is control-plane state, never sandbox content
            if original and not os.path.lexists(os.path.join(repo_path, original)):
                _remove_path(os.path.join(worktree_path, original))
                synced.append(original)
            src = os.path.join(repo_path, rel)
            dst = os.path.join(worktree_path, rel)
            if not os.path.lexists(src):
                _remove_path(dst)
                synced.append(rel)
                continue
            if os.path.isdir(src) and not os.path.islink(src):
                continue  # an untracked nested repository/submodule directory
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.lexists(dst) and (os.path.islink(dst) or os.path.isdir(dst) or os.path.islink(src)):
                _remove_path(dst)
            if os.path.islink(src):
                os.symlink(os.readlink(src), dst)
            else:
                shutil.copy2(src, dst, follow_symlinks=False)
            synced.append(rel)
    except Exception as error:
        raise WorktreeSyncError(WORKTREE_SYNC_FAILED, f"copying uncommitted work failed: {error}") from error
    mismatched = [rel for rel in synced if _path_identity(os.path.join(repo_path, rel))
                  != _path_identity(os.path.join(worktree_path, rel))]
    if mismatched:
        raise WorktreeSyncError(
            WORKTREE_CONTENT_MISMATCH,
            f"the sandbox does not hold the workspace's bytes after sync: {', '.join(mismatched[:10])}",
        )
    return synced


_COMPARE_CHUNK = 1 << 20


def _same_bytes(first: str, second: str, chunk: int = _COMPARE_CHUNK) -> bool:
    """Exactly equal file bytes: the sizes first (a cheap early rejection), then a streaming byte-for-byte comparison. No
    decoding and no newline normalization - 'equal after normalizing' is precisely the claim this check exists to refuse."""
    if os.stat(first).st_size != os.stat(second).st_size:
        return False
    with open(first, "rb") as one, open(second, "rb") as other:
        while True:
            left, right = one.read(chunk), other.read(chunk)
            if left != right:
                return False
            if not left:
                return True


def _materialization_differences(repo_path: str, worktree_path: str, synced: Iterable[str]) -> List[str]:
    """The tracked paths whose sandbox bytes are not the workspace's. Membership is ``repository_content_paths`` (the one
    definition of repository content: tracked, ``.kriya`` excluded - ignored and generated output is never scanned). The paths the
    sync itself copied are already proven byte-identical by its own check and are not compared a second time, and the paths it
    deliberately never copies (``_not_synced``: interpreter caches the candidate tree rebuilds) are not claimed to match."""
    proven = set(synced)
    differing: List[str] = []
    for rel in repository_content_paths(repo_path):
        if rel in proven or _not_synced(rel):
            continue
        source, sandbox = os.path.join(repo_path, rel), os.path.join(worktree_path, rel)
        try:
            if os.path.islink(source) or os.path.islink(sandbox):
                if not (os.path.islink(source) and os.path.islink(sandbox) and os.readlink(source) == os.readlink(sandbox)):
                    differing.append(rel)
            elif os.path.isdir(source):
                continue                                    # a gitlink / nested repository: a directory holds no bytes of its own
            elif not os.path.lexists(source) and not os.path.lexists(sandbox):
                continue                                    # absent on both sides (a sparse / skip-worktree path)
            elif not (os.path.isfile(source) and os.path.isfile(sandbox)) or not _same_bytes(source, sandbox):
                differing.append(rel)
        except OSError:
            differing.append(rel)                           # bytes that cannot be read cannot be proven equal: fail closed
    return differing


def _verify_materialized_tracked_bytes(repo_path: str, worktree_path: str, synced: Iterable[str]) -> None:
    """W3-2 materialization invariant, before any model or edit execution touches the sandbox: every clean tracked file the
    checkout materialized holds EXACTLY the bytes the workspace holds. A repository-owned attribute (``eol``, ``text``,
    ``working-tree-encoding``, ``ident`` in ``.gitattributes`` / ``info/attributes``) can legitimately rewrite bytes at checkout;
    host configuration cannot (the Git authority pins it). When the repository's attributes do rewrite them, the sandbox is a
    DIFFERENT candidate base than the approved workspace and a run verified against it would claim equivalence it never had: it
    fails closed, naming the paths. Neither side is rewritten to manufacture equality."""
    differing = _materialization_differences(repo_path, worktree_path, synced)
    if not differing:
        return
    more = f" (and {len(differing) - 10} more)" if len(differing) > 10 else ""
    raise WorktreeSyncError(
        WORKTREE_CONTENT_MISMATCH,
        f"the sandbox does not hold the workspace's bytes after checkout: {', '.join(differing[:10])}{more}. A repository attribute "
        "(eol, text, working-tree-encoding or ident in .gitattributes or info/attributes) rewrote them at checkout, so what Kriya "
        "would verify is not what the workspace holds. Nothing was changed on either side. If the repository's attributes are meant "
        "to apply to these files, normalize them yourself (for example `git add --renormalize .` and a commit); Kriya never "
        "normalizes the workspace or the sandbox.",
    )


def _refuse_control_object_aliases(identities: ControlObjectIdentities, sources: Iterable[str]) -> None:
    """OI-164: the sandbox never copies another name for a control object of the source workspace (``identities``, the
    PLAT-039 owner's index, bounded to this one sandbox creation). A symlink is copied as a link and judged by the
    read-side rule where it resolves; a directory holds nothing itself. Typed WorktreeSyncError (both run paths report
    its reason code); the explanation names only the alias, never the object it aliases."""
    for source in sources:
        if os.path.islink(source) or os.path.isdir(source):
            continue
        if identities.aliases_control_object(source):
            raise WorktreeSyncError(
                TRUSTED_CONTROL_PATH_DENIED,
                f"'{source}' is another name (a hard link) for repository metadata or Kriya control state, or its "
                "identity cannot be established; the sandbox never copies it",
            )


def _scoped_member_sources(workspace_path: str, members: Iterable[str]) -> Iterator[str]:
    """Every file of the authoritative membership ``members`` that the scoped snapshot copies and that does not itself lie at a trusted control path - the SAME set the
    sandbox is materialised from, so the alias refusal covers exactly what is copied (no second listing). A directory entry (an embedded repository, a submodule) is not a
    file: nothing beneath it is copied."""
    for relative in sorted(members):
        if names_trusted_control_path(relative):
            continue
        source = os.path.join(workspace_path, relative)
        if not os.path.isdir(source) or os.path.islink(source):
            yield source


def repository_content_paths(workspace_path: str) -> List[str]:
    """The repository's own content under ``workspace_path``: every path Git
    tracks there (``git ls-files -z``, relative to the workspace - also for a
    workspace nested inside an enclosing repository), Kriya's ``.kriya/``
    state excluded. Untracked output (target/, build/, caches) is never
    repository content. A workspace that is not a Git work tree has none (a
    real run never gets here: create_git_worktree bootstraps Git first); any
    other failure to list it raises (fail closed)."""
    inside = subprocess.run(git_argv(["git", "rev-parse", "--is-inside-work-tree"]), cwd=workspace_path,
                            capture_output=True, text=True, env=git_environment(child_environment()))
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        return []
    result = subprocess.run(git_argv(["git", "ls-files", "-z"]), cwd=workspace_path, capture_output=True, env=git_environment(child_environment()))
    if result.returncode != 0:
        raise RuntimeError(f"git ls-files failed: {os.fsdecode(result.stderr).strip() or result.returncode}")
    return [path for path in (os.fsdecode(item) for item in result.stdout.split(b"\0") if item)
            if path != ".kriya" and not path.startswith(".kriya/")]


class WorktreeSyncError(RuntimeError):
    """FILE-INTEGRITY-CONTRACT-001: the sandbox could not be made to hold the
    workspace's uncommitted work exactly; nothing is verified against it."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code


def git_status_entries(
    repo_path: str, *, untracked: str = "all", pathspec: Tuple[str, ...] = (),
) -> List[Tuple[str, str, Optional[str]]]:
    """``git status --porcelain=v1 -z`` as (XY code, path, original path of a
    rename/copy). NUL-delimited, so spaces, tabs, newlines and non-UTF-8
    bytes in names reach the caller exactly (never Git's quoted display
    form). Raises on a failed ``git status``; refuses (S19 Q1) a repository
    whose own configuration defines a content-filter command."""
    refuse_repository_content_filters(repo_path)
    command = ["git", "status", "--porcelain=v1", "-z", f"--untracked-files={untracked}"]
    if pathspec:
        command += ["--", *pathspec]
    result = subprocess.run(git_argv(command), cwd=repo_path, capture_output=True, env=git_environment(child_environment()))
    if result.returncode != 0:
        raise RuntimeError(os.fsdecode(result.stderr).strip() or f"exit {result.returncode}")
    records = result.stdout.split(b"\0")
    entries: List[Tuple[str, str, Optional[str]]] = []
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if not record:
            continue
        if len(record) < 4 or record[2:3] != b" ":
            raise RuntimeError(f"unparseable git status record {record!r}")
        code, path = record[:2].decode("ascii"), os.fsdecode(record[3:])
        original = None
        if code[0] in "RC":
            if index >= len(records) or not records[index]:
                raise RuntimeError(f"rename/copy record without its original path: {record!r}")
            original = os.fsdecode(records[index])
            index += 1
        entries.append((code, path, original))
    return entries


def _remove_path(path: str) -> None:
    if os.path.islink(path) or os.path.isfile(path):
        os.remove(path)
    elif os.path.isdir(path):
        shutil.rmtree(path)


def _path_identity(path: str) -> Optional[Tuple[str, str]]:
    """What a path is, byte-exactly: absent, a link (its target) or a file
    (its raw digest). Directories are not synced and compare as themselves."""
    if not os.path.lexists(path):
        return None
    if os.path.islink(path):
        return ("link", os.readlink(path))
    if os.path.isdir(path):
        return ("dir", "")
    return ("file", file_raw_digest(path))


def _resolve_repo_head(repo_path: str) -> Optional[str]:
    """Resolves repo_path's actual current HEAD commit SHA. Needed because a
    worktree created with `git worktree add --detach` gets its own fixed HEAD
    pointer at creation time, not a moving ref to repo_path's branch - so
    `git checkout -f HEAD` run *inside* that worktree resolves against its own
    frozen pointer and is a no-op, never advancing to match new commits landed
    on repo_path since. Returns None if resolution fails (e.g. an empty repo
    with no commits yet), in which case callers fall back to the old "HEAD"
    behavior rather than crash."""
    try:
        res = subprocess.run(
            git_argv(["git", "rev-parse", "HEAD"]), cwd=repo_path, capture_output=True, text=True, env=git_environment(child_environment()),
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception as e:
        logger.debug(f"Failed to resolve HEAD for '{repo_path}': {e}")
    return None


_SCOPED_SNAPSHOT_SENTINEL = SCOPED_SNAPSHOT_SENTINEL  # S18d: owned by the PLAT-039 control-path rule
_SCOPED_SNAPSHOT_IGNORED = {".git", ".kriya"}


def _bootstrap_greenfield_repository(workspace_path: str) -> None:
    """Initialize a truly non-Git workspace before any model-originated write.

    Nested workspaces never reach this helper: Git discovery succeeds for
    them and create_git_worktree keeps using its scoped-snapshot boundary.
    Command-local identity avoids mutating repository/global configuration.
    Any failure propagates so sandboxed generation fails closed. W3-3 U4: only an EMPTY folder (``admit_workspace_for_mutation``) is bootstrapped; a folder that
    already holds user entries is the typed ``BoundTreeError`` before ``git init``, so the bootstrap can never turn the filesystem into the repository's membership.
    """
    admit_workspace_for_mutation(workspace_path)
    init_command = ["git", *_HOOKS_DISABLED, "init"]
    _audit_git_write(init_command, workspace_path)
    initialized = subprocess.run(
        git_argv(init_command), cwd=workspace_path, capture_output=True, text=True, env=git_environment(child_environment()),
    )
    if initialized.returncode != 0:
        raise RuntimeError(
            f"greenfield Git initialization failed: {initialized.stderr.strip() or initialized.stdout.strip()}"
        )

    info_dir = os.path.join(workspace_path, ".git", "info")
    os.makedirs(info_dir, exist_ok=True)
    exclude_path = os.path.join(info_dir, "exclude")
    existing_excludes = ""
    try:
        with open(exclude_path, "r", encoding="utf-8") as handle:
            existing_excludes = handle.read()
    except FileNotFoundError:
        pass
    # Kriya's own state, and (owner sign-off 2026-11-07) the desktop shell's metadata files the admission looked past (``OS_METADATA_FILE_NAMES``), anchored to the root exactly like
    # the admission: the repository's local, uncommitted exclude file is the one place this bootstrap already writes, so such a file is neither committed nor part of the bound tree's membership.
    wanted_excludes = [".kriya/", *(f"/{name}" for name in sorted(OS_METADATA_FILE_NAMES))]
    present_excludes = set(existing_excludes.splitlines())
    missing_excludes = [entry for entry in wanted_excludes if entry not in present_excludes]
    if missing_excludes:
        with open(exclude_path, "a", encoding="utf-8") as handle:
            if existing_excludes and not existing_excludes.endswith("\n"):
                handle.write("\n")
            handle.write("".join(f"{entry}\n" for entry in missing_excludes))

    commit_command = [
        "git", *_HOOKS_DISABLED, "-c", "user.name=Kriya", "-c", "user.email=kriya@local",
        "commit", "--allow-empty", "-m", "Kriya: initial commit to enable isolation",
    ]
    _audit_git_write(commit_command, workspace_path)
    committed = subprocess.run(
        git_argv(commit_command), cwd=workspace_path, capture_output=True, text=True, env=git_environment(child_environment()),
    )
    if committed.returncode != 0:
        # S19e (OI-163): `git init` does not check ownership but the commit does - a folder owned by another user is
        # git's ownership refusal, asked again in the C locale; any other commit failure is the bootstrap's own.
        refuse_dubious_ownership(workspace_path, git_discovery(workspace_path))
        raise RuntimeError(
            f"greenfield Git bootstrap commit failed: {committed.stderr.strip() or committed.stdout.strip()}"
        )


def _resolved_git_toplevel(workspace_path: str) -> Optional[str]:
    """Return Git's owning worktree root for ``workspace_path``, if any."""
    try:
        result = subprocess.run(
            git_argv(["git", "rev-parse", "--show-toplevel"]),
            cwd=workspace_path, capture_output=True, text=True, env=git_environment(child_environment()),
        )
        if result.returncode == 0 and result.stdout.strip():
            return os.path.realpath(result.stdout.strip())
    except Exception as exc:
        logger.debug("Failed to resolve Git top-level for '%s': %s", workspace_path, exc)
    return None


_SCOPED_PROJECTION_FILE = "kriya-candidate-membership.json"      # inside the sandbox's synthetic .git: written once when the sandbox is built
_SCOPED_WRITES_FILE = "kriya-candidate-writes"                      # inside the sandbox's synthetic .git: one "+path" / "-path" line per change of the candidate's own writes


def _scoped_membership(root: str) -> Tuple[FrozenSet[str], FrozenSet[str], FrozenSet[str]]:
    """W3-3 C2: ``(tracked, untracked, written)`` of ONE scoped snapshot sandbox - Git's declaration of the operating subtree captured when the sandbox was built (the
    projection that was materialised), and the paths this candidate itself wrote (the same path-exact provenance as ``state.all_files_written``, mirrored at the one place
    it is maintained). The state lives IN the sandbox's own synthetic ``.git`` - a trusted control path no candidate write can target - so it has exactly the sandbox's
    lifetime: no registry outlives it. Nothing else acquires membership by being on disk in the sandbox (compiler output, verifier output and caches do not). A sandbox
    that carries no readable projection is the typed ``BoundTreeError``, never \"everything on disk\"."""
    git_dir = os.path.join(root, ".git")
    try:
        with open(os.path.join(git_dir, _SCOPED_PROJECTION_FILE), "r", encoding="utf-8") as handle:
            projection = json.load(handle)
        tracked, untracked = frozenset(projection["tracked"]), frozenset(projection["untracked"])
        written: Set[str] = set()
        with open(os.path.join(git_dir, _SCOPED_WRITES_FILE), "r", encoding="utf-8") as handle:
            for line in handle.read().splitlines():
                (written.add if line.startswith("+") else written.discard)(line[1:])
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise BoundTreeError(BOUND_TREE_UNAVAILABLE, f"the scoped snapshot sandbox {root} has no readable candidate membership: {error}") from error
    return tracked, untracked, frozenset(written)


def _record_candidate_write_change(worktree_path: str, relative: str, sign: str) -> None:
    if not _is_scoped_snapshot(worktree_path):
        return
    try:
        with open(os.path.join(worktree_path, ".git", _SCOPED_WRITES_FILE), "a", encoding="utf-8") as handle:
            handle.write(f"{sign}{os.path.normpath(relative)}\n")
    except OSError as error:
        raise BoundTreeError(BOUND_TREE_UNAVAILABLE, f"the candidate's write of {relative} could not be recorded in {worktree_path}: {error}") from error


def record_candidate_write(worktree_path: str, relative: str) -> None:
    """The candidate wrote ``relative`` (the current-run write provenance, ``state.all_files_written.add``): it is a member of a scoped sandbox. No-op for every other worktree."""
    _record_candidate_write_change(worktree_path, relative, "+")


def discard_candidate_write(worktree_path: str, relative: str) -> None:
    """``relative`` is no longer a write of the candidate (``state.all_files_written.discard``: an abandoned or byte-identical write). No-op for every other worktree."""
    _record_candidate_write_change(worktree_path, relative, "-")


def _create_scoped_snapshot_sandbox(workspace_path: str, sandbox_path: str) -> str:
    """Isolate a requested directory that is merely nested inside another repo.

    A Git worktree always checks out the owning repository's complete root. If
    ``workspace_path`` is only an untracked/ordinary directory below that root,
    using ``git worktree add`` silently imports the enclosing project's files
    and build markers into Quality Gates. The sandbox is therefore the
    authoritative bound-tree projection of the operating subtree (W3-3 U3): the
    files Git tracks or leaves visible under it - what the exact-root sandbox
    holds - and never an ignored ``.env``, ``node_modules`` or generated file
    that merely exists on the host. The membership is listed ONCE and that same
    set feeds the alias refusal, the copy and the candidate's membership record
    (C2). A subtree Git lists nothing for is either genuinely new (an empty
    sandbox) or excluded by the authority repository's ignore rules (a typed
    ``BoundTreeError``: ignored bytes are not repository source, and the run is
    not a greenfield workspace). The apply-back contract is unchanged.
    """
    tracked, untracked = bound_tree_declaration(workspace_path)
    untracked = execution_untracked(workspace_path, untracked)   # KRIYA-CONFIG-RAT-INDETERMINATE-001: never Kriya's operator configuration
    members = set(tracked | untracked)
    if not members and operating_root_excluded_by_authority(workspace_path):
        raise BoundTreeError(
            BOUND_TREE_OPERATING_SCOPE_EXCLUDED,
            f"{workspace_path} is excluded by the ignore rules of its repository, so none of its files is repository source and no candidate is built from them",
        )
    _refuse_control_object_aliases(ControlObjectIdentities((workspace_path,)), _scoped_member_sources(workspace_path, members))
    if os.path.exists(sandbox_path):
        shutil.rmtree(sandbox_path)
    try:
        present = copy_bound_paths(workspace_path, sandbox_path, members)
    except BoundTreeError:
        shutil.rmtree(sandbox_path, ignore_errors=True)
        raise

    # Stop Git commands issued from inside the snapshot from walking upward
    # and rediscovering the enclosing repository we deliberately excluded.
    # Build the small on-disk shape of an empty repository directly. This is a
    # real Git discovery boundary (`rev-parse --show-toplevel` resolves to the
    # snapshot), but does not depend on spawning `git init`; validation tests
    # and embedders may replace subprocess/Popen globally while testing build
    # commands. No commit or application-repository mutation is involved.
    git_dir = os.path.join(sandbox_path, ".git")
    os.makedirs(os.path.join(git_dir, "objects", "info"), exist_ok=True)
    os.makedirs(os.path.join(git_dir, "objects", "pack"), exist_ok=True)
    os.makedirs(os.path.join(git_dir, "refs", "heads"), exist_ok=True)
    os.makedirs(os.path.join(git_dir, "refs", "tags"), exist_ok=True)
    with open(os.path.join(git_dir, "HEAD"), "w", encoding="utf-8") as head:
        head.write("ref: refs/heads/main\n")
    with open(os.path.join(git_dir, "config"), "w", encoding="utf-8") as config:
        config.write(
            "[core]\n"
            "\trepositoryformatversion = 0\n"
            "\tfilemode = true\n"
            "\tbare = false\n"
            "\tlogallrefupdates = true\n"
        )
    with open(os.path.join(git_dir, "description"), "w", encoding="utf-8") as description:
        description.write("Kriya workspace-scoped snapshot sandbox\n")
    with open(os.path.join(sandbox_path, _SCOPED_SNAPSHOT_SENTINEL), "w", encoding="utf-8") as marker:
        marker.write("workspace-scoped sandbox; not an enclosing-repository checkout\n")
    with open(os.path.join(git_dir, _SCOPED_PROJECTION_FILE), "w", encoding="utf-8") as projection:
        json.dump({"tracked": sorted(tracked & present), "untracked": sorted(untracked & present)}, projection)
    with open(os.path.join(git_dir, _SCOPED_WRITES_FILE), "w", encoding="utf-8"):
        pass
    return sandbox_path


_PROVENANCE_MAX_UNTRACKED_BYTES = 4 * 1024 * 1024


def literals_held_only_by_unchanged_tracked_files(worktree_path: str, literals: Tuple[str, ...]) -> bool:
    """BROWNFIELD-MARKER-PROVENANCE-001: True only when at least one file of the candidate worktree holds one of ``literals`` and EVERY
    file that holds one is tracked at the worktree's HEAD (the run's start commit: a candidate worktree is detached there and every
    write of every unit of the run stays a working-tree change - MEASURED) and unchanged (no ``git status`` entry, untracked files
    included). False on any doubt: Git failing, no holder found, a changed, renamed or untracked file holding a literal, an untracked
    file too large to read, or anything unreadable. Kriya's own state files are not candidate content (``_not_synced``)."""
    if not literals:
        return False
    try:
        entries = git_status_entries(worktree_path)
        args = ["grep", "-l", "-I", "-F"]
        for literal in literals:
            args += ["-e", literal]
        holders = set(git_read_lines(worktree_path, *args))
    except (RuntimeError, *GIT_READ_FAILURES):
        return False                     # includes git grep's exit 1 ("no tracked file holds it"): no producer found is a doubt
    changed: set = set()
    untracked: List[str] = []
    for code, path, original in entries:
        if _not_synced(path):            # Kriya's own state and interpreter caches are not candidate content
            continue
        changed.add(path)
        if original:
            changed.add(original)
        if code == "??":
            untracked.append(path)
    if not holders or holders & changed:
        return False
    encoded = tuple(literal.encode("utf-8") for literal in literals)
    for path in untracked:
        full = os.path.join(worktree_path, path)
        try:
            if os.path.islink(full) or os.path.getsize(full) > _PROVENANCE_MAX_UNTRACKED_BYTES:
                return False
            with open(full, "rb") as handle:
                data = handle.read()
        except OSError:
            return False
        if any(literal in data for literal in encoded):
            return False
    return True


def tracked_and_unchanged_at_head(worktree_path: str, path: str) -> bool:
    """BROWNFIELD-EXISTING-SOURCE-001: True only when ``path`` is a file tracked at the candidate worktree's HEAD (the run's start
    commit: a candidate worktree is detached there and every write of the run stays a working-tree change - MEASURED) and has no
    ``git status`` entry (not modified, deleted, renamed or replaced). The literal pathspec matches exactly that path, never a glob.
    False on any doubt: Git failing (no repository included), a path outside the tree, untracked, or changed."""
    literal = f":(literal){path}"
    try:
        tracked = git_read_lines(worktree_path, "ls-files", "--error-unmatch", "--", literal)
        entries = git_status_entries(worktree_path, pathspec=(literal,))
    except (RuntimeError, *GIT_READ_FAILURES):
        return False
    return tracked == [path] and not entries


def git_read_lines(cwd: str, *args: str) -> List[str]:
    """A read-only git query (``rev-parse``, ``ls-tree``, ``diff --name-only``,
    ``ls-files``) in ``cwd``: its non-empty output lines. Raises on failure
    (``kriya.repository.git.GIT_READ_FAILURES``), so a caller that needs the answer can fail closed."""
    completed = subprocess.run(git_argv(["git", *args]), cwd=cwd, capture_output=True, text=True, check=True, timeout=60, env=git_environment(child_environment()))
    return [line for line in completed.stdout.splitlines() if line.strip()]


def _add_worktree(repo_path: str, worktree_path: str) -> None:
    """``git worktree add --detach`` in two steps (S19 P1c, finding 8(b)): the checkout runs in the NEW worktree's
    context (git dir ``<common>/worktrees/<id>``), where configuration the main work tree's context never sees can
    apply - MEASURED: a local ``includeIf "gitdir:**/worktrees/**"`` defining a smudge filter passed the inspection of
    the main work tree and ran in ``worktree add``. So the worktree is added WITHOUT a checkout (runs no filter), the
    new worktree is inspected in its own context, and only then populated with exactly what ``worktree add`` itself
    runs (``reset --hard --no-recurse-submodules``; MEASURED identical index, bytes, modes, HEAD and status). A refusal
    leaves the registered, unpopulated worktree: the reuse path inspects it again before its checkout."""
    subprocess.run(git_argv(["git", *_HOOKS_DISABLED, "worktree", "add", "--detach", "--no-checkout", worktree_path]),
                   cwd=repo_path, check=True, capture_output=True, env=git_environment(child_environment()))
    refuse_repository_content_filters(worktree_path, revisions=("HEAD",))    # S19 P1d: no index yet; reset reads HEAD
    subprocess.run(git_argv(["git", *_HOOKS_DISABLED, "reset", "--hard", "--no-recurse-submodules", "-q"]),
                   cwd=worktree_path, check=True, capture_output=True, env=git_environment(child_environment()))


def create_git_worktree(repo_path: str) -> str:
    # S19 Q1: worktree add / checkout run smudge filters - refused, typed, before any git runs here.
    refuse_repository_content_filters(repo_path)
    # 1. Quick pre-check: Is this a git repository? (S19e: a repository git refuses for its ownership is not a
    # greenfield folder - the typed refusal, raised before the bootstrap writes anything, passes the wrapping below.)
    try:
        res = git_discovery(repo_path)
        if res.returncode != 0:
            refuse_dubious_ownership(repo_path, res)
            logger.info(
                "Workspace '%s' is not a Git repository; initializing the "
                "greenfield repository before creating its isolated worktree.", repo_path,
            )
            _bootstrap_greenfield_repository(os.path.realpath(repo_path))
    except (RepositoryContentFilterRefused, BoundTreeError):
        raise                   # W3-3 U4: the typed refusal of a populated non-Git folder is not "bootstrap failed"
    except Exception as e:
        if not os.path.isdir(repo_path):
            raise ValueError(f"Workspace directory is unavailable: {e}") from e
        raise RuntimeError(f"Git repository detection/bootstrap failed for {repo_path!r}: {e}") from e

    # `git rev-parse --is-inside-work-tree` is true for every ordinary
    # directory nested below a repository. That does not make the directory
    # itself the requested project's repository root. Checking out the owning
    # repository here contaminated a from-scratch Maven workspace with Kriya's
    # parent requirements.txt/pyproject.toml, causing the ecosystem invariant
    # to reject pom.xml indefinitely. Preserve the explicit workspace boundary.
    workspace_realpath = os.path.realpath(repo_path)
    git_toplevel = _resolved_git_toplevel(repo_path)
    if git_toplevel is not None and git_toplevel != workspace_realpath:
        logger.info(
            "Workspace '%s' is nested inside enclosing Git repository '%s'; "
            "using a workspace-scoped snapshot sandbox.",
            workspace_realpath, git_toplevel,
        )
        return _create_scoped_snapshot_sandbox(workspace_realpath, managed_worktree_path(repo_path, scoped=True))

    # 1b. `git worktree add --detach` needs a commit-ish to detach at - a repo
    # with zero commits has no HEAD and this fails with exit 128, silently
    # falling back to the unisolated real workspace (see the "Falling back to
    # default workspace" warning at this function's only caller) for every
    # milestone until something else happens to create a first commit.
    # Confirmed live, 2026-08-22 (ignite_qpid_protocol): a fresh repo lost
    # worktree isolation on milestones 1 AND 2 this way - isolation only
    # started working on milestone 3, once an unrelated skill-verification
    # auto-commit had incidentally created the repo's first commit. An empty
    # initial commit is enough to give worktree creation something to detach
    # at, and is safe: it adds no files, so it can't collide with or hide any
    # real content the target repo already has.
    if _resolve_repo_head(repo_path) is None:
        try:
            bootstrap_commit_command = [
                "git", *_HOOKS_DISABLED, "-c", "user.name=Kriya", "-c", "user.email=kriya@local",
                "commit", "--allow-empty", "-m", "Kriya: initial commit (empty) to enable worktree isolation",
            ]
            _audit_git_write(bootstrap_commit_command, repo_path)
            subprocess.run(
                git_argv(bootstrap_commit_command),
                cwd=repo_path, check=True, capture_output=True, env=git_environment(child_environment()),
            )
        except Exception as e:
            logger.warning(
                f"Repo at '{repo_path}' has no commits yet and creating an initial empty commit "
                f"failed ({e}) - worktree creation will likely fail and fall back to the unisolated workspace."
            )

    worktree_path = managed_worktree_path(repo_path)
    os.makedirs(os.path.dirname(worktree_path), exist_ok=True)

    # 2. Prune any stale/orphaned worktree records in git administrative data
    try:
        subprocess.run(git_argv(["git", "worktree", "prune"]), cwd=repo_path, capture_output=True, env=git_environment(child_environment()))
    except Exception as e:
        logger.debug(f"git worktree prune failed (non-fatal): {e}")

    try:
        registered = _registered_worktrees(repo_path)
    except Exception as e:
        logger.debug(f"git worktree list failed, assuming worktree is not registered: {e}")
        registered = []
    _remove_legacy_nested_worktrees(repo_path, registered)
    # The managed path is never nested (managed_worktree_path refuses), so the
    # removal above cannot change whether it is registered. An exact path match: <ws>/.kriya/worktree is a string prefix of
    # every <ws>/.kriya/worktrees/<name>, so a substring test is wrong.
    worktree_registered = os.path.realpath(worktree_path) in registered

    if not worktree_registered:
        if os.path.exists(worktree_path):
            shutil.rmtree(worktree_path, ignore_errors=True)
        _add_worktree(repo_path, worktree_path)
    else:
        # Recreate the directory physically if it was deleted but still registered
        if not os.path.exists(worktree_path):
            try:
                subprocess.run(git_argv(["git", "worktree", "prune"]), cwd=repo_path, capture_output=True, env=git_environment(child_environment()))
            except Exception as e:
                logger.debug(f"git worktree prune failed (non-fatal): {e}")
            _add_worktree(repo_path, worktree_path)
        else:
            # Reset to the repository's HEAD. `git clean -fd` removes every
            # untracked file and directory that is not git-ignored, and keeps
            # ignored ones: build output (target/, build/, ...) survives only
            # when the project's .gitignore ignores it, and is then whatever an
            # earlier work unit built. Nothing may rely on it either way; a
            # runtime verification rebuilds from the current source itself
            # (D3, PolymorphicValidator._prepare_runtime). "HEAD" here must be
            # resolved against repo_path, not checked out literally inside the
            # worktree - see _resolve_repo_head for why.
            target = _resolve_repo_head(repo_path)
            # S19 Q1: the reused worktree's own config.worktree; S19 P1d: the checkout materializes ``target``'s tree.
            refuse_repository_content_filters(worktree_path, revisions=(target or "HEAD",))
            # S19 P1e: never recurse into submodules (as _add_worktree): a repository's submodule.recurse made this
            # checkout reattach a kept <gitdir>/modules/<name> or load a child include the checkout itself created,
            # and run that child's filter where no inspection can see it (MEASURED).
            subprocess.run(git_argv(["git", *_HOOKS_DISABLED, "checkout", "-f", "--no-recurse-submodules", target or "HEAD"]),
                           cwd=worktree_path, check=True, capture_output=True, env=git_environment(child_environment()))
            subprocess.run(git_argv(["git", "clean", "-fd"]), cwd=worktree_path, check=True, capture_output=True, env=git_environment(child_environment()))

    # A worktree only ever reflects git HEAD - it knows nothing about uncommitted
    # changes in the real workspace, which is the normal state of an in-progress
    # project. Copy those over now so the sandbox matches what's actually on disk.
    synced = _sync_uncommitted_changes_into_worktree(repo_path, worktree_path)
    # W3-2: the checkout above (a fresh `worktree add`, or the reuse path's `checkout -f`) ran under the repository's own attributes;
    # prove it left the workspace's bytes before anything is edited or verified here.
    _verify_materialized_tracked_bytes(repo_path, worktree_path, synced)

    return worktree_path


_SNAPSHOT_FALLBACK_IGNORED_DIRS = {
    "__pycache__", "node_modules", "target", ".venv", "venv",
}


class _FilesystemSnapshot(set):
    """TAF-4: a snapshot of EVERY file on disk (the no-git fallback), not only untracked ones - a different source from
    a git snapshot, so clean_untracked_files_since never compares the two (MEASURED at ea56d08: a git baseline against a
    fallback clean-time snapshot deleted every tracked file of the worktree)."""


def _raise(error: OSError) -> None:
    raise error


def _snapshot_all_files_without_git(worktree_path: str) -> Optional[set]:
    """Plain filesystem-walk fallback for snapshot_untracked_files() when
    worktree_path isn't a git repository at all (git status itself fails) -
    exactly the case create_git_worktree() already falls back to operating
    directly on the real workspace for (see its own "Falling back to default
    workspace" warning). Without this, snapshot_untracked_files() returned
    None and clean_untracked_files_since() silently no-op'd, so the runtime-
    state-leak bug that pair of functions exists to close (see
    clean_untracked_files_since's own docstring) reproduced identically in a
    non-git workspace - confirmed live, 2026-08-21 (milestone_task_cli): task
    IDs climbed 1->5 across retry attempts with the exact same signature as
    the original python_task_tracker incident this mechanism was built for.

    There is no tracked/untracked distinction without git, so this returns
    every file currently on disk under worktree_path - correct for this
    caller's purpose regardless: clean_untracked_files_since() only ever acts
    on paths present in a LATER snapshot but absent from this one, i.e. files
    a run just created, never anything that already existed. Ignores the same
    directories _list_workspace_files() in kriya/workflow/milestones.py
    already treats as noise/build-cache, so compile artifacts aren't misread
    as runtime state and wiped between attempts.

    TAF-4: runs no process (no git, no filter, no hook); a file or directory at a protected control name, under any
    spelling and by the one fold-aware definition (``.git`` / ``.kriya`` directories, a nested or managed worktree's
    ``.git`` gitfile, the scoped-snapshot sentinel), is never listed or descended into, so it can never be cleaned; a directory
    the walk cannot list makes the snapshot None ("couldn't tell"), never a partial set passed off as complete."""
    try:
        files = _FilesystemSnapshot()
        for root, dirs, filenames in os.walk(worktree_path, onerror=_raise):
            dirs[:] = [d for d in dirs if d not in _SNAPSHOT_FALLBACK_IGNORED_DIRS and not is_trusted_control_name(d)]
            for fn in filenames:
                if not is_trusted_control_name(fn):
                    files.add(os.path.relpath(os.path.join(root, fn), worktree_path))
        return files
    except OSError as e:
        logger.debug(f"Failed to snapshot files without git in '{worktree_path}' (non-fatal): {e}")
        return None


def snapshot_untracked_files(worktree_path: str) -> Optional[set]:
    """Returns the set of currently-untracked file paths (relative to
    worktree_path) - the same `git status --porcelain --untracked-files=all`
    source _sync_uncommitted_changes_into_worktree already uses, so a
    directory that's entirely untracked is enumerated file-by-file rather
    than collapsed into one `?? dir/` line. Falls back to
    _snapshot_all_files_without_git() (see its own docstring) when git itself
    isn't usable in this worktree, rather than returning None and leaving the
    caller unable to clean up at all. Still returns None (not an empty set)
    if even that fallback fails, so a caller can distinguish "definitely no
    untracked files" from "couldn't tell" and skip cleanup rather than risk
    deleting something real off an unreliable read.

    Paired with clean_untracked_files_since() below - see that function's own
    docstring for the real incident this closes (Runtime Verification's
    generated-app runtime state, e.g. a JSON store, leaking across retry
    attempts inside the same reused worktree)."""
    try:
        entries = git_status_entries(worktree_path, untracked="all")
    except Exception as e:
        logger.debug(f"Failed to snapshot untracked files in '{worktree_path}' via git (non-fatal): {e}")
        return _snapshot_all_files_without_git(worktree_path)
    return {path for code, path, _original in entries if code == "??"}


def clean_untracked_files_since(worktree_path: str, baseline: Optional[set]) -> None:
    """Removes any file that became untracked in the worktree SINCE `baseline`
    was snapshotted (via snapshot_untracked_files, taken immediately before
    the just-finished operation) - i.e. exactly what that operation created,
    nothing that already existed beforehand.

    Added 2026-08-17 after the corpus survey's dig into `run_verification`
    found a real, previously-undiscovered mechanism bug: run_app_sequence()
    deliberately runs each verification command in the SAME worktree
    directory so state one step creates (a JSON file, a database) is visible
    to the next step WITHIN one attempt - correct and necessary for a
    goal like "add a task, then list it". But the worktree itself is reused
    across an ENTIRE run's retry attempts (create_git_worktree's own
    docstring: "so compile caches... survive between retries"), and nothing
    ever cleaned up what a PRIOR attempt's own verification run wrote to
    disk. Confirmed live (python_task_tracker, runs b-6/b-7, 2026-08-16):
    attempt 1's generated code was actually CORRECT (task added as id 1,
    marked done, correctly excluded from the final pending list) - grade()
    hallucinated a failure ("Task 1 should still be listed as completed",
    not anything the goal actually asked for), triggering a retry. From
    there, EVERY subsequent attempt's verification ran against the SAME
    tasks.json the previous attempt's run had already written to - task
    IDs kept climbing (1,2 -> ... -> 5,6 by attempt 7) and `done 1` failed
    every time because task 1 had already been consumed/renumbered by an
    earlier attempt's leftover state, producing a cascade of "the done
    command doesn't work" failures that had nothing to do with the
    generated code, which never changed in the way that mattered.

    Snapshotting immediately before run_app_sequence() and cleaning up
    immediately after (regardless of pass/fail) means every attempt's
    verification always starts from the same "freshly compiled, never run"
    baseline - compile-time build caches (target/, node_modules/, __pycache__/)
    are untouched since they already existed in `baseline` by the time this
    runs (compile always happens earlier in the same attempt), only files
    the run itself just created get removed. A None baseline (snapshot
    failed) or None/empty diff is a silent no-op, not an error - this is a
    hygiene improvement, never a gate that can itself fail the run."""
    if baseline is None:
        return
    current = snapshot_untracked_files(worktree_path)
    if current is None:
        return
    if isinstance(current, _FilesystemSnapshot) is not isinstance(baseline, _FilesystemSnapshot):
        # TAF-4: one snapshot is git's untracked files, the other every file on disk - their difference is not what
        # the run created (it would be every tracked file, or files the fallback's pruned directories hid).
        logger.warning("Runtime-artifact cleanup skipped in '%s': the before/after snapshots come from different "
                       "sources (git and the filesystem fallback), so what the run created cannot be told.", worktree_path)
        return
    for rel in current - baseline:
        full = os.path.join(worktree_path, rel)
        if names_trusted_control_path(rel) or _holds_trusted_control_path(full):
            # Q3: cleanup removes ordinary run artifacts, never a trusted control path - `.kriya/...`, the scoped-snapshot
            # sentinel, a `.git` - in any spelling (the one canonical rule), nor a directory entry (git lists an untracked
            # embedded repository as one) that holds one beneath it.
            logger.debug(f"Runtime-artifact cleanup kept '{rel}': it is or holds a trusted control path.")
            continue
        try:
            _remove_without_following_links(worktree_path, rel)
        except OSError as e:
            logger.debug(f"Failed to clean up runtime artifact '{rel}' after verification run (non-fatal): {e}")


def _remove_without_following_links(root: str, rel: str) -> None:
    """Remove the entry ``rel`` beneath ``root`` without ever resolving a symbolic link below ``root``.

    The cleanup runs after a verification step whose processes may still be alive in the worktree, so a path that was a plain
    directory when it was snapshotted can be a link to somewhere else by the time it is removed (MEASURED by the addendum #4
    review: an ``os.remove`` through such a swapped directory deleted a file outside the worktree). Every parent is therefore
    opened relative to the one before it with O_NOFOLLOW, and the entry is removed relative to its parent: a link at any level
    raises instead of being followed. An entry that is itself a link (to a directory, a file, or nothing) is unlinked, never its
    target; a real directory is emptied the same way."""
    parts = [part for part in rel.split("/") if part and part != "."]
    if not parts or ".." in parts:
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        _remove_entry(fd, parts[-1], flags)
    finally:
        os.close(fd)


def _remove_entry(parent_fd: int, name: str, flags: int) -> None:
    try:
        is_directory = stat.S_ISDIR(os.stat(name, dir_fd=parent_fd, follow_symlinks=False).st_mode)
    except FileNotFoundError:
        return
    if not is_directory:
        os.unlink(name, dir_fd=parent_fd)         # a file, or a link of any kind: the link itself
        return
    fd = os.open(name, flags, dir_fd=parent_fd)
    try:
        with os.scandir(fd) as entries:
            children = [entry.name for entry in entries]
        for child in children:
            _remove_entry(fd, child, flags)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=parent_fd)


def _holds_trusted_control_path(directory: str) -> bool:
    """A real directory (never a link to one: a link is only itself removed) that has a trusted control path (the canonical
    ``is_trusted_control_name``) anywhere beneath it."""
    return (os.path.isdir(directory) and not os.path.islink(directory)) and any(
        is_trusted_control_name(name) for _root, dirs, files in os.walk(directory) for name in (*dirs, *files))


def _is_scoped_snapshot(worktree_path: str) -> bool:
    """A Kriya scoped snapshot sandbox at a managed location (never an
    arbitrary directory that happens to carry the sentinel)."""
    path = os.path.realpath(worktree_path)
    parent, name = os.path.split(path)
    at_managed_location = (
        (name == WORKSPACE_SCOPED_WORKTREE[1] and os.path.basename(parent) == ".kriya")
        or (name.startswith("scoped-candidate-") and parent.endswith(os.path.join(*CANDIDATE_WORKTREES)))
    )
    return at_managed_location and os.path.exists(os.path.join(path, _SCOPED_SNAPSHOT_SENTINEL))


def candidate_has_canonical_membership(root: str) -> bool:
    """W3-3: whether ``root`` has a canonical membership owner - a Git-backed (D-001) root, or a scoped snapshot sandbox (its candidate-lifetime projection, C2:
    its synthetic ``.git`` proves root identity, not selected-path provenance, so Git is NOT asked about it). Only the pre-bootstrap ``NO_GIT_REPOSITORY`` workspace
    has none: ``candidate_member_files`` and every consumer of the bound tree's declaration split dispatch on it."""
    return _is_scoped_snapshot(root) or workspace_root_class(root) == GIT_BACKED


def candidate_member_declaration(root: str) -> Tuple[FrozenSet[str], FrozenSet[str]]:
    """``(declared, untracked)`` of a candidate or workspace ``root`` that has a canonical membership owner. A Git-backed root: Git's own split of its bound tree
    (``bound_tree_declaration``). A scoped snapshot sandbox: the projection captured when it was built, with the files THIS candidate wrote moved to (or added
    to) the declared side - never what merely exists in the sandbox. A scoped sandbox this process did not build is the typed ``BoundTreeError``."""
    if _is_scoped_snapshot(root):
        tracked, untracked, written = _scoped_membership(root)
        return tracked | written, untracked - written
    return bound_tree_declaration(root)


def candidate_member_files(root: str) -> Optional[List[str]]:
    """W3-3 (units B, C1 and C2): the real files of the canonical membership of a candidate or workspace ``root``, sorted and relative to it - the D-001 bound tree
    (``bound_tree.bound_tree_paths``: never a directory name; a legitimate ``build/`` package is in, a git-ignored output is out) for a Git-backed root, the candidate's
    own captured projection plus its own writes for a scoped snapshot sandbox (``candidate_member_declaration``) - narrowed to what is a file on disk NOW (a tracked path
    deleted from the work tree, or a submodule's directory entry, is a bound path but not a readable source). ``None`` means the one root class with NO canonical
    membership owner today, which the caller keeps on its legacy walk UNCHANGED (PARKED, not endorsed): the pre-bootstrap ``NO_GIT_REPOSITORY`` workspace. A Git-backed
    root Git cannot list, or that D-001 and Git disagree about, is the typed ``BoundTreeError`` - NEVER ``None`` and never an empty list: absence of membership is
    not absence of the file."""
    if not candidate_has_canonical_membership(root):
        return None
    if _is_scoped_snapshot(root):
        declared, untracked = candidate_member_declaration(root)
        members = declared | untracked
    else:
        members = bound_tree_paths(root)
    return sorted(member for member in members
                  if os.path.lexists(os.path.join(root, member)) and not os.path.isdir(os.path.join(root, member)))


def candidate_member_paths(root: str, parked_root_pruned_directory_names: Iterable[str]) -> Iterator[str]:
    """W3-3 unit C1: the root-relative paths of the files of ``root`` for a result-truth scan - ``candidate_member_files`` (the canonical bound tree) for a Git-backed
    root, never a directory name. The PARKED root classes (``candidate_member_files`` is ``None``: the pre-bootstrap ``NO_GIT_REPOSITORY`` workspace, the
    scoped-snapshot sandbox - C2) keep the caller's legacy walk UNCHANGED, pruning the caller's own ``parked_root_pruned_directory_names``: that prune is the defect
    corrected for a Git-backed root and is not an endorsement. A Git-backed root Git cannot list is the typed ``BoundTreeError``, raised when the iteration starts."""
    members = candidate_member_files(root)
    if members is not None:
        yield from members
        return
    pruned = frozenset(parked_root_pruned_directory_names)
    for current, directories, files in os.walk(root):
        directories[:] = [name for name in directories if name not in pruned]
        for filename in files:
            yield os.path.relpath(os.path.join(current, filename), root)


def remove_git_worktree(repo_path: str, worktree_path: str) -> None:
    """Despite the name, this resets the worktree back to repo_path's current
    commit rather than truly deleting it - the worktree is deliberately reused
    across runs so compile caches inside it (target/, node_modules/, etc.)
    survive between retries and between separate generate/fix invocations. See
    _resolve_repo_head for why "HEAD" can't be checked out literally here -
    without it, this "cleanup" was a no-op that left the worktree permanently
    frozen at whatever commit existed the first time it was ever created,
    silently hiding every commit made since from any future run that doesn't
    itself rewrite the affected files."""
    if _is_scoped_snapshot(worktree_path):
        try:
            shutil.rmtree(worktree_path)
        except OSError as e:
            logger.debug(f"Failed to clean up scoped snapshot at '{worktree_path}' (non-fatal): {e}")
        return

    if os.path.exists(worktree_path):
        # S19 Q1: checkout runs smudge filters. This is cleanup (called after a durable commit and from finally blocks),
        # so a refusal is reported, typed, and the reset is skipped: raising here would turn a committed run into a
        # failure or mask the error being handled; the next create_git_worktree refuses before any git runs.
        target = _resolve_repo_head(repo_path)          # never raises; S19 P1d: the checkout materializes its tree
        try:
            refuse_repository_content_filters(worktree_path, revisions=(target or "HEAD",))
        except RepositoryContentFilterRefused as refusal:
            logger.error("Worktree reset skipped at %r: %s", worktree_path, refusal)
            return
        try:
            # S19 P1e: never recurse into submodules (see create_git_worktree's reuse checkout).
            subprocess.run(git_argv(["git", *_HOOKS_DISABLED, "checkout", "-f", "--no-recurse-submodules", target or "HEAD"]),
                           cwd=worktree_path, capture_output=True, env=git_environment(child_environment()))
            subprocess.run(git_argv(["git", "clean", "-fd"]), cwd=worktree_path, capture_output=True, env=git_environment(child_environment()))
        except Exception as e:
            logger.debug(f"Failed to clean up worktree at '{worktree_path}' (non-fatal): {e}")

"""Expected-vs-written file detection for the Developer retry loop completeness check and missing-file recovery. Extracted from kriya/workflow/workflow.py (2026-08-11 modularization)."""

import ast
import logging
import os
import re
import shlex
import shutil
import sys
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

from kriya.repository.bound_tree import GIT_BACKED, bound_tree_paths, workspace_root_class
from kriya.repository.bound_tree import JAVA_MAIN_ENTRYPOINT_RE as _JAVA_MAIN_ENTRYPOINT_RE
from kriya.workflow.failure import Failure, FileLocation
from kriya.workflow.worktree import candidate_member_declaration

logger = logging.getLogger(__name__)


_NON_EXECUTABLE_PYTEST_FILES = {"__init__.py", "conftest.py"}
_PYTHON_TEST_FILE_RE = re.compile(r"^(?:test_.+|.+_test)\.py$")
_JAVA_TEST_FILE_RE = re.compile(
    r"^(?:Test.+|.+(?:Test|Tests|TestCase))\.(?:java|kt|kts|groovy)$",
)
_RUBY_TEST_FILE_RE = re.compile(r"^(?:test_.+|.+_(?:test|spec))\.rb$")
# Additive coverage beyond the three PolymorphicValidator-recognized stacks
# above - closes a real regression found in review: the goal-explicitly-
# requires-tests hard-fail gate below fires purely on this module's own
# filename recognition, independent of whether PolymorphicValidator can
# actually run anything for the target stack. Without these, a correctly
# generated JS/TS/Go/C# test file (e.g. calculator.test.js) was silently
# invisible to is_runnable_test_file(), hard-failing a goal that explicitly
# required tests even though a real, correctly-named test file existed.
_JS_TS_TEST_FILE_RE = re.compile(r"^.+\.(?:test|spec)\.(?:js|jsx|ts|tsx|mjs|cjs)$")
_GO_TEST_FILE_RE = re.compile(r"^.+_test\.go$")
_CSHARP_TEST_FILE_RE = re.compile(r"^.+(?:Test|Tests)\.cs$")


def is_runnable_test_file(filepath: str) -> bool:
    """Return whether ``filepath`` names a test module a supported runner can execute.

    Directory names such as ``tests/`` and ``src/test/`` are classification
    context, not proof that every file below them is itself a test.  In particular,
    package initializers, pytest configuration, fixtures, and helper modules can all
    live there.  Passing one of those files as pytest's targeted argument produces a
    valid zero-collection result, which is a test-selection error rather than a code
    failure.

    The filename conventions mirror the runners Kriya actually invokes: pytest,
    Maven Surefire/Gradle's common Java test names, and RSpec/minitest - plus
    Jest/Mocha/Vitest (JS/TS), `go test` (Go), and common .NET test naming (C#)
    for goal_explicitly_requires_tests()'s hard-fail acceptance gate, which
    checks filename recognition independent of PolymorphicValidator's own
    (narrower) set of stacks it can actually execute tests for. Unknown or
    unusually named tests remain covered by the full-suite fallback instead of
    being guessed as a target.
    """
    normalized = (filepath or "").replace("\\", "/")
    basename = normalized.rsplit("/", 1)[-1]
    lowered = basename.lower()
    if lowered in _NON_EXECUTABLE_PYTEST_FILES:
        return False
    return bool(
        _PYTHON_TEST_FILE_RE.match(basename)
        or _JAVA_TEST_FILE_RE.match(basename)
        or _RUBY_TEST_FILE_RE.match(basename)
        or _JS_TS_TEST_FILE_RE.match(basename)
        or _GO_TEST_FILE_RE.match(basename)
        or _CSHARP_TEST_FILE_RE.match(basename)
    )


def find_runnable_test_files(files_written: Iterable[str]) -> List[str]:
    """Return deterministic, deduplicated executable test candidates."""
    return sorted({path for path in files_written if is_runnable_test_file(path)})


def extract_target_test(error_context: str, files_written: List[str]) -> Optional[str]:
    """Choose a target only when deterministic evidence identifies one test file.

    A failure that names exactly one known runnable test wins.  Otherwise a single
    candidate is unambiguous.  Multiple unreferenced candidates deliberately return
    ``None`` so the caller runs the suite; choosing the first element of a set made
    this decision nondeterministic and selected ``tests/__init__.py`` in the
    python_task_tracker live incident (2026-08-20).
    """
    candidates = find_runnable_test_files(files_written)
    if not candidates:
        return None

    error_lower = (error_context or "").replace("\\", "/").lower()
    referenced = []
    for candidate in candidates:
        normalized = candidate.replace("\\", "/")
        basename = normalized.rsplit("/", 1)[-1]
        if normalized.lower() in error_lower or basename.lower() in error_lower:
            referenced.append(candidate)
    if len(referenced) == 1:
        return referenced[0]
    if len(candidates) == 1:
        return candidates[0]
    return None


def normalize_written_filepath(filepath: str, workspace_path: str) -> Optional[str]:
    """Normalizes a filepath the Developer Agent returned to one relative to
    workspace_path. The Agent occasionally returns an absolute path instead of a
    relative one (observed in a real run); os.path.join(base, filepath) silently
    discards `base` whenever `filepath` is absolute, so an unnormalized absolute path
    bypasses the worktree sandbox entirely and writes straight into the real
    workspace - which then collides with itself as both "source" and "destination"
    when the apply step tries to copy worktree -> workspace, and can trip substring-
    based heuristics (like extract_target_test's "test" in f.lower()) that assume a
    short relative path, not an absolute one that might contain that substring
    incidentally (e.g. a workspace directory whose own name contains "test").

    Returns None (caller should skip the file and log a warning) if the result would
    resolve outside workspace_path - i.e. treat it as invalid Agent output rather than
    ever writing outside the sandbox, not just a cosmetic path issue.
    """
    if not filepath:
        return None
    if os.path.isabs(filepath):
        try:
            filepath = os.path.relpath(filepath, workspace_path)
        except ValueError:
            return None  # e.g. different drive on Windows
    filepath = os.path.normpath(filepath)
    if filepath == os.pardir or filepath.startswith(os.pardir + os.sep) or os.path.isabs(filepath):
        return None
    return filepath


_MAIN_METHOD_PATTERN = re.compile(r"public\s+static\s+void\s+main\s*\(\s*String(?:\s*\[\s*\]|\.\.\.)\s+\w+\s*\)")
_PACKAGE_DECL_PATTERN = re.compile(r"^\s*package\s+([\w.]+)\s*;", re.MULTILINE)


def _bound_workspace_files(workspace_path: str) -> List[str]:
    """The files of the git-backed real workspace that a result-truth guard may reason about: the canonical bound tree's membership
    (``kriya.repository.bound_tree.bound_tree_paths``: tracked and untracked-but-not-ignored, ``.git``/``.kriya`` never), sorted. NEVER a
    directory name: a legitimate ``build/``, ``target/`` or ``dist/`` package is in, a git-ignored output is out. A tracked path that is
    gone from disk, or a submodule's directory entry, is not a readable file: every reader opens it under ``except OSError: continue``.
    A root Git cannot list is the typed ``BoundTreeError(BOUND_TREE_UNAVAILABLE)`` - never an empty list: "no membership" is not "no such
    file", and a guard that read it that way would stand down (fail open)."""
    return sorted(bound_tree_paths(workspace_path))


# W3-3 A2 PARKED ROOT CLASS (NOT FIXED): NO_GIT_REPOSITORY - no repository at or above the workspace (the pre-bootstrap design stage, A0.2: a typed refusal there
# would break the normal greenfield path) has no canonical membership owner today. It keeps the legacy filesystem walk with its basename prune UNCHANGED until the
# owner decides; the prune is the very defect A2 corrects for a Git-backed workspace, so it must not be read as an endorsement. (A ``.git``-less folder UNDER a
# repository is not this class: D-001 binds it to that repository, so it is Git-backed.)
_PARKED_ROOT_PRUNED_DIRECTORY_NAMES = frozenset({".git", ".kriya", "target", "build", "dist", "node_modules", ".venv", "venv"})


def _parked_root_filesystem_files(workspace_path: str) -> List[str]:
    files: List[str] = []
    for root, dirs, filenames in os.walk(workspace_path):
        dirs[:] = [name for name in dirs if name not in _PARKED_ROOT_PRUNED_DIRECTORY_NAMES]
        for filename in filenames:
            files.append(os.path.relpath(os.path.join(root, filename), workspace_path))
    return files


def _owner_candidates(workspace_path: str, declared_paths: Iterable[str] = ()) -> Tuple[List[str], List[str]]:
    """``(DECLARED, AMBIGUOUS)`` - the existing files a planned or discovered ARTIFACT OWNER may be considered from (W3-3 A2 and its responsibility-owner
    eligibility follow-on: ``resolve_planned_artifact_owners`` and ``discover_response_construction_owners``). Root-class dispatch on the canonical
    classification (``bound_tree.workspace_root_class``):
    - ``GIT_BACKED`` (the operating root belongs to a Git repository by its D-001 authority root - the root itself, a subdirectory of it, or a ``.git``-less child): the
      canonical bound tree's membership of the operating subtree, never a directory name, narrowed to what is a real file on disk NOW (a tracked path deleted
      from the work tree, or a submodule's directory entry, is a bound path but not an owner a redirect or a write scope may name). Membership answers "which
      files exist for consideration"; it does NOT answer "may this file claim an existing responsibility". That needs a positive DECLARATION:
      DECLARED = Git tracked (``bound_tree_declaration``, the same single listing) or proven written by the CURRENT run (``declared_paths``, path-exact);
      AMBIGUOUS = a pre-existing untracked non-ignored file (a project's own uncommitted source and a dependency tree nobody ignored look identical to every
      signal measured: reference edges, sibling files, locality - the G/H cases - so none of them is authority). The order is immaterial to every consumer.
    - the PARKED class (NO_GIT_REPOSITORY): the legacy filesystem walk (see ``_PARKED_ROOT_PRUNED_DIRECTORY_NAMES``), every file DECLARED as before - UNCHANGED
      until the owner decides that root.
    A root git cannot ANSWER for is the typed ``BoundTreeError`` (never the legacy walk): the classification refuses, it does not fall through."""
    if workspace_root_class(workspace_path) != GIT_BACKED:
        return _parked_root_filesystem_files(workspace_path), []
    return declared_and_ambiguous_member_files(workspace_path, declared_paths)


def declared_and_ambiguous_member_files(workspace_path: str, declared_paths: Iterable[str] = ()) -> Tuple[List[str], List[str]]:
    """``(DECLARED, AMBIGUOUS)`` of a Git-backed root or scoped snapshot sandbox (the one positive-declaration split; ``_owner_candidates`` and W3-3 unit U1's Python runtime-target grounding
    consume it, neither re-derives it): DECLARED = Git tracked or proven written by the CURRENT run (``declared_paths``, path-exact); AMBIGUOUS = a pre-existing untracked
    non-ignored file - present, but its mere presence is no authority. Both are real files on disk NOW, root-relative (``os.path.normpath``). The caller has dispatched on
    the root class: a root git cannot answer for is the typed ``BoundTreeError`` (``bound_tree_declaration``), never an empty answer."""
    tracked, untracked = candidate_member_declaration(workspace_path)     # W3-3 C2: also the scoped sandbox's captured projection (+ this candidate's own writes)
    written = {os.path.normpath(path) for path in declared_paths}
    declared: List[str] = []
    ambiguous: List[str] = []
    for is_tracked, members in ((True, tracked), (False, untracked)):
        for member in (os.path.normpath(path) for path in members):
            full = os.path.join(workspace_path, member)
            if not os.path.lexists(full) or os.path.isdir(full):
                continue
            (declared if is_tracked or member in written else ambiguous).append(member)
    return declared, ambiguous


def _semantic_tokens(text: str) -> set[str]:
    expanded = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    return {
        token.lower() for token in re.split(r"[^A-Za-z0-9]+", expanded)
        if len(token) > 1
    }


def _artifact_name_tokens(path: str) -> set[str]:
    return _semantic_tokens(os.path.basename(path).rsplit(".", 1)[0])


def _explicitly_requests_new_artifact(path: str, goal: str) -> bool:
    """Scope explicit-new intent to the artifact phrase that carries it."""
    phrases = re.findall(
        r"\b(?:create|introduce|add)\s+(?:(?:a|an)\s+)?new\s+"
        r"([^,.;:\n]+?)(?=\s+(?:and|while|without|that|which|to)\b|[,.;:\n]|$)",
        goal or "",
        re.IGNORECASE,
    )
    if not phrases:
        return False
    path_tokens = _artifact_name_tokens(path)
    path_is_test = is_runnable_test_file(path)
    test_tokens = {"test", "tests", "spec", "specs", "regression"}
    generic_tokens = {"artifact", "file", "component", "module"}
    implementation_tokens = {"implementation", "source", "class", "service", "helper"}
    for phrase in phrases:
        phrase_tokens = _semantic_tokens(phrase)
        describes_test = bool(phrase_tokens & test_tokens)
        describes_implementation = bool(phrase_tokens & implementation_tokens)
        if describes_test and not describes_implementation:
            if path_is_test:
                return True
            continue
        if describes_implementation and not describes_test:
            if not path_is_test:
                return True
            continue
        if phrase_tokens & generic_tokens:
            return True
        if len(path_tokens & phrase_tokens) >= 2:
            return True
    return False


FILE_RESOLUTION_REDIRECT_OUT_OF_SCOPE = "FILE_RESOLUTION_REDIRECT_OUT_OF_SCOPE"
# W3-3 A2 follow-on: an existing owner the evidence points at that is only PRESENT (untracked, not written by this run), so it may not redirect or widen
# anything automatically in an unrestricted run; it is reported, never applied.
FILE_RESOLUTION_OWNER_UNDECLARED = "FILE_RESOLUTION_OWNER_UNDECLARED"
_RESOLUTION_TIER_MESSAGES = {
    "exact_name": "Resolved nonexistent planned artifact '%s' to unique exact-name existing owner '%s'.",
    "token_containment": "Resolved renamed planned artifact '%s' to unique token-containing existing owner '%s'.",
    "scored": "Resolved planned artifact '%s' to existing owner '%s'.",
}


@dataclass(frozen=True)
class ArtifactOwnerResolution:
    """FILE-RESOLUTION-SCOPE-ESCAPE-001: ``resolved`` has one entry per planned
    path, in order; ``refused_redirects`` lists every owner the authorized scope
    refused (planned, owner, tier, reason_code - the planned path was kept);
    ``new_artifacts_kept`` the planned paths an explicit create action exempted;
    ``undeclared_owner_indications`` the owners an UNRESTRICTED run's evidence pointed at that were only present (AMBIGUOUS: untracked, not written by this
    run) - reported with FILE_RESOLUTION_OWNER_UNDECLARED, never applied (the planned path was kept)."""

    resolved: List[str]
    refused_redirects: List[Dict[str, Any]]
    new_artifacts_kept: List[str]
    undeclared_owner_indications: List[Dict[str, Any]] = field(default_factory=list)


def artifact_resolution_scope(write_scope_mode: Any, allowed_write_relpaths: Optional[Iterable[str]]) -> Optional[List[str]]:
    """The one reading of (write scope mode, allowed paths) as the resolver's
    ``authorized_paths`` (review F4): None - unrestricted - for an explicit
    UNRESTRICTED mode (even beside a non-empty list: the write authority,
    AuthorizedFileWriter, ignores the allowlist in that mode, and the resolver
    reads the scope exactly as the authority does) or no mode with no
    allowlist (the legacy inference); otherwise the allowlist (empty for
    DENY_ALL: nothing may be redirected to). No production caller passes an
    explicit UNRESTRICTED mode with an allowlist today."""
    mode = getattr(write_scope_mode, "value", write_scope_mode)
    paths = list(allowed_write_relpaths or [])
    if mode == "unrestricted" or (mode is None and not paths):
        return None
    return paths


def planned_new_artifact_paths(plan: Any, subtask_id: Optional[str]) -> List[str]:
    """The planned files of ``subtask_id`` whose validated action is ``create``
    (kriya/workflow/plan_validation.py canonicalizes the action against the
    baseline tree) - never redirected to an existing owner."""
    if plan is None or not subtask_id:
        return []
    subtask = plan.subtask_by_id(subtask_id)
    if subtask is None:
        return []
    return [pf.path for pf in subtask.planned_files if getattr(pf.action, "value", pf.action) == "create"]


def _existing_owner_for(
    path: str, existing: List[str], claimed: set, goal_tokens: set,
) -> Optional[Tuple[str, str]]:
    """The unique existing owner a nonexistent planned ``path`` resolves to, with
    its tier name - or None. The three tiers, in order (each fires only when its
    evidence is unique):
    exact basename (a basename of at least 2 meaningful tokens - see
    prefer_existing_artifact_owners), strict basename-token containment, then
    filename tokens plus goal vocabulary (scored)."""
    extension = os.path.splitext(path)[1].lower()
    planned_tokens = _artifact_name_tokens(path)
    planned_is_test = is_runnable_test_file(path)
    peers = [
        candidate for candidate in existing
        if candidate not in claimed
        and os.path.splitext(candidate)[1].lower() == extension
        and is_runnable_test_file(candidate) == planned_is_test
    ]
    if len(planned_tokens) >= 2:
        exact_name_candidates = [c for c in peers if os.path.basename(c) == os.path.basename(path)]
        if len(exact_name_candidates) == 1:
            return exact_name_candidates[0], "exact_name"
        containment_candidates = []
        for candidate in peers:
            candidate_tokens = _artifact_name_tokens(candidate)
            if len(candidate_tokens) >= 2 and (planned_tokens < candidate_tokens or candidate_tokens < planned_tokens):
                containment_candidates.append(candidate)
        if len(containment_candidates) == 1:
            return containment_candidates[0], "token_containment"
    scored = []
    for candidate in peers:
        candidate_tokens = _artifact_name_tokens(candidate)
        name_overlap = len(planned_tokens & candidate_tokens)
        goal_overlap = len(goal_tokens & candidate_tokens)
        if name_overlap == 0 or goal_overlap < 2:
            continue
        scored.append((name_overlap * 3 + goal_overlap, candidate))
    scored.sort(reverse=True)
    if scored and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][1], "scored"
    return None


def resolve_planned_artifact_owners(
    planned_files: Iterable[str], goal: str, workspace_path: str, *,
    authorized_paths: Optional[Iterable[str]] = None, new_artifact_paths: Iterable[str] = (),
    declared_paths: Iterable[str] = (),
) -> ArtifactOwnerResolution:
    """prefer_existing_artifact_owners with its decisions reported.

    FILE-RESOLUTION-SCOPE-ESCAPE-001 (BACKEND-FINAL-CLOSURE-005 cohort 2,
    C2-S4_A): a planned NEW test file of an enforce unit was redirected
    (scored tier, on the controller-built goal vocabulary) to an existing
    test in another module - outside the unit's validated write scope - and
    the write authority then refused the resolver's own target; the run
    ended PLAN_SCOPE_REVISION_REQUIRED and discarded an earlier unit's
    correct, applied fix. Two rules close it, both decided here and reported
    to the caller (never silently):
    - ``authorized_paths`` (the unit's validated write scope; None means the
      caller is unrestricted, the legacy direct path): an owner outside it is
      REFUSED - the planned path is kept and the refusal is returned with
      reason_code FILE_RESOLUTION_REDIRECT_OUT_OF_SCOPE. The scope is read
      per call, never cached: a revised plan scope is honoured on the next
      call and a retry with the same scope decides identically (never widened).
    - ``new_artifact_paths`` (the unit's planned files with a validated
      ``create`` action): an explicit new artifact is never redirected, the
      way an explicit "create a new ..." goal phrase already exempts one.

    W3-3 A2 follow-on (responsibility-owner eligibility): in an UNRESTRICTED run (``authorized_paths`` None) only a DECLARED candidate may redirect a planned
    path - Git tracked, or in ``declared_paths`` (written by the current run). An AMBIGUOUS one (untracked, pre-existing) never does; when the evidence
    points at it the planned path is kept and the pointer is reported in ``undeclared_owner_indications``. A scoped run keeps every Git-visible candidate: the
    typed scope refusal above owns that decision, unchanged."""
    planned = list(planned_files)
    scope = None if authorized_paths is None else {os.path.normpath(p) for p in authorized_paths}
    explicit_new = {os.path.normpath(p) for p in new_artifact_paths}

    declared, ambiguous = _owner_candidates(workspace_path, declared_paths)
    existing = declared if scope is None else declared + ambiguous
    ambiguous_set = set(ambiguous)
    undeclared: List[Dict[str, Any]] = []

    goal_tokens = _semantic_tokens(goal or "")
    resolved: List[str] = []
    refused: List[Dict[str, Any]] = []
    new_kept: List[str] = []
    claimed = {path for path in planned if os.path.exists(os.path.join(workspace_path, path))}
    for path in planned:
        if os.path.exists(os.path.join(workspace_path, path)):
            resolved.append(path)
            continue
        if os.path.normpath(path) in explicit_new:
            new_kept.append(path)
            resolved.append(path)
            logger.info("Planned artifact '%s' is an explicit new artifact (action=create): kept as planned.", path)
            continue
        if _explicitly_requests_new_artifact(path, goal):
            resolved.append(path)
            continue
        found = _existing_owner_for(path, existing, claimed, goal_tokens)
        if scope is None and ambiguous:
            pointed = _existing_owner_for(path, declared + ambiguous, claimed, goal_tokens)
            if pointed is not None and pointed[0] in ambiguous_set:
                undeclared.append({"planned": path, "owner": pointed[0], "tier": pointed[1],
                                   "reason_code": FILE_RESOLUTION_OWNER_UNDECLARED})
                logger.info(
                    "%s: planned artifact '%s' points at existing owner '%s' (%s tier), which is only present (untracked, not written by this run): "
                    "reported, not redirected.", FILE_RESOLUTION_OWNER_UNDECLARED, path, pointed[0], pointed[1],
                )
        if found is None:
            resolved.append(path)
            continue
        owner, tier = found
        if scope is not None and os.path.normpath(owner) not in scope:
            refused.append({"planned": path, "owner": owner, "tier": tier,
                            "reason_code": FILE_RESOLUTION_REDIRECT_OUT_OF_SCOPE})
            logger.warning(
                "%s: planned artifact '%s' resolves (%s tier) to existing owner '%s', outside this unit's "
                "authorized files - redirect refused, the planned path is kept.",
                FILE_RESOLUTION_REDIRECT_OUT_OF_SCOPE, path, tier, owner,
            )
            resolved.append(path)
            continue
        resolved.append(owner)
        claimed.add(owner)
        logger.info(_RESOLUTION_TIER_MESSAGES[tier], path, owner)
    return ArtifactOwnerResolution(resolved=resolved, refused_redirects=refused, new_artifacts_kept=new_kept,
                                   undeclared_owner_indications=undeclared)


def prefer_existing_artifact_owners(
    planned_files: Iterable[str], goal: str, workspace_path: str, *,
    authorized_paths: Optional[Iterable[str]] = None, new_artifact_paths: Iterable[str] = (),
) -> List[str]:
    """Resolve invented parallel artifact names back to a unique brownfield owner.

    This is stack-neutral: candidates compete only within the same extension
    and executable-test role. A unique exact basename or strict basename-token
    containment match is deterministic; otherwise filename tokens plus goal
    vocabulary provide the semantic score.
    An existing owner replaces a nonexistent planned path only when that
    evidence is unique and the request does not explicitly ask for a new artifact.
    FILE-RESOLUTION-SCOPE-ESCAPE-001: an owner outside ``authorized_paths`` is
    never chosen and a planned ``new_artifact_paths`` entry is never redirected
    (see resolve_planned_artifact_owners, which also reports the decisions).

    PRV-17 Run 12 fix (2026-09-04): a bare basename match is NOT sufficient
    identity evidence on its own for a directory-scoped artifact whose own
    name carries no distinguishing content - "__init__.py" identifies a
    package only via which DIRECTORY it's in, unlike "CustomerService.java"
    (a proper name that stays meaningful anywhere in the tree). Confirmed
    live: a Django app subtask's own approved `customers/__init__.py` was
    silently redirected to an unrelated, already-owned
    `customers_project/__init__.py` purely because both share the basename
    "__init__.py" - two genuinely different, both-legitimate package
    markers in a real Django project, not a Developer-invented duplicate.
    The exact-basename tier requires the basename (stripped of extension)
    to tokenize into at least 2 meaningful tokens before it may fire at all
    - the SAME threshold the containment tier immediately below it already
    requires for its own match, not a new one invented for this fix. A
    thin/generic name (one token or fewer) is exactly the case where path
    context is semantically significant and basename equality alone must
    not decide identity; it falls through to the containment/scored tiers
    (which themselves already guard on multi-token names) and, finding no
    match there either, is correctly left as its own genuinely new path
    rather than merged into an unrelated existing file that happens to
    share a generic name.
    """
    return resolve_planned_artifact_owners(
        planned_files, goal, workspace_path, authorized_paths=authorized_paths, new_artifact_paths=new_artifact_paths,
    ).resolved


def identify_redirected_test_obligations(
    planned_files: List[str], resolved_files: List[str], workspace_path: str,
) -> Dict[str, str]:
    """Given a planned file list (as originally requested, e.g. the
    Architect's own file list) and its resolved counterpart (after
    prefer_existing_artifact_owners() has run over it), returns a mapping
    {resolved_owner_path: original_planned_path} for every entry where a
    genuinely NEW test artifact (is_runnable_test_file()==True, no file at
    that path in the pristine workspace) was redirected onto an
    ALREADY-EXISTING owner instead. Generic - no language/framework/
    G1-specific hardcoding beyond is_runnable_test_file()'s own
    already-established recognition of what counts as a test file.

    Callers (kriya/workflow/attempt.py's own run_attempt()) use this to
    refuse a bare NO CHANGE NEEDED response for the resolved owner - a
    file/semantic-similarity redirect may RELOCATE the acceptance
    obligation the goal's own test-coverage intent created, but must never
    let that redirect alone DISCHARGE it. `planned_files`/`resolved_files`
    must be the same length and order (as prefer_existing_artifact_owners()
    itself always returns) - a length mismatch is a caller bug, not
    something this function silently tolerates by zipping to the shorter
    one, so it raises rather than returning a partial/misleading mapping."""
    if len(planned_files) != len(resolved_files):
        raise ValueError(
            "identify_redirected_test_obligations: planned_files and resolved_files "
            f"must be the same length ({len(planned_files)} != {len(resolved_files)})"
        )
    obligations: Dict[str, str] = {}
    for original, resolved_path in zip(planned_files, resolved_files, strict=True):  # lengths checked above
        if original == resolved_path:
            continue
        if not is_runnable_test_file(original):
            continue
        if os.path.exists(os.path.join(workspace_path, original)):
            continue
        obligations[resolved_path] = original
    return obligations


def find_unpreserved_test_obligation(
    files: List[Dict[str, Any]],
    redirected_test_obligations: Dict[str, str],
    all_files_written: Iterable[str],
    attempt_number: int,
) -> Optional[Failure]:
    """Pure check, called from kriya/workflow/attempt.py's own run_attempt()
    on EVERY attempt (not only targeted/fallback_targeted retries): does
    this batch of Developer file responses (`files`, the same per-file
    {"filepath", "content", "edits", "analysis", ...} shape agent.py's own
    DeveloperAgent.run_generation() returns) discharge a redirected test
    obligation (identify_redirected_test_obligations()'s own output) with a
    bare NO CHANGE NEEDED response - `content is None` and no `edits` - for
    a file that has never been genuinely written in this run before?

    Returns the first such violation as a Failure ready for
    QualityGateFailure (never raises itself, and never partially mutates
    caller state - the caller decides what to do with the result). Returns
    None when every redirected obligation either isn't present in this
    batch, was already discharged by a real write on an earlier attempt
    (`filepath in all_files_written`), or received real content/edits this
    attempt. Generic - no language/framework/G1-specific hardcoding; the
    only inputs are structural (redirect map, per-file response shape,
    already-written set)."""
    all_files_written = set(all_files_written)
    for file_obj in files:
        filepath = file_obj.get("filepath", "")
        original_planned = redirected_test_obligations.get(filepath)
        if original_planned is None or filepath in all_files_written:
            continue
        if file_obj.get("content") is not None or file_obj.get("edits"):
            continue
        return Failure(
            type="test_obligation_not_preserved",
            message=(
                f"TEST OBLIGATION NOT PRESERVED: '{filepath}' was substituted for the "
                f"originally planned new test artifact '{original_planned}' (a file/name-"
                "similarity redirect - see kriya/workflow/file_resolution.py::"
                "prefer_existing_artifact_owners), but the Developer reported NO CHANGE "
                f"NEEDED for it. {file_obj.get('analysis') or 'No FIX ANALYSIS was supplied.'} "
                "A redirect may relocate the acceptance obligation the goal's own "
                "test-coverage intent created; it must never discharge it. Add equivalent "
                f"regression coverage to '{filepath}' for the goal's own described "
                "behavior - a claim that existing tests already cover it is not "
                "sufficient without an actual corresponding change to this file."
            ),
            raw_output=file_obj.get("analysis") or "",
            source="developer",
            likely_files=[filepath],
            file_locations=[FileLocation(filepath=filepath)],
            attempt=attempt_number,
        )
    return None


# Bounded deterministic positive-intent gate (Production Validation P4,
# 2026-09-07). The previous entry check (_RESPONSE_SHAPE_GOAL_RE, a bare
# `response|payload|endpoint|json|...` match anywhere in the goal) fired on
# ANY mention of "response," including a goal explicitly PRESERVING one -
# found live: P4's own goal.md said "the response type... must not
# change"/"response shape must remain unchanged" to protect an existing
# HTTP contract, and that preservation language alone was enough to trigger
# a repo-wide scan that pulled in BindingErrorsResponse.java (an unrelated
# validation-error wrapper matching on path + a construction-call-shaped
# method + the shared token "response") as an authorized target - the
# Developer regenerated it, got its real API wrong, and Kriya's own
# brownfield-API safety net correctly rejected the write, but only after
# real damage (a wrongly-widened PLAN_SCOPE_DEFECT on one subtask, a
# NO_AUTHORIZED_REPAIR_TARGET stop on another).
#
# Redesigned as positive-intent-first, not negation-first: ordinary
# preservation prose ("response type," "response shape," "HTTP response
# contract") must be safe WITHOUT needing to match any negation pattern at
# all - it simply never contains a mutation verb adjacent to a response
# noun, so it never reaches the preservation check in the first place. Only
# text pairing an explicit mutation verb (change/modify/update/alter/add/
# extend/include/construct/build/create/introduce/enhance) with a response-
# shape noun (response/payload/endpoint/json) within a short span, in
# either order, counts as positive intent - and an explicit preservation/
# negation statement anywhere in the goal (checked whole-text, not locally
# scoped to the matched clause - same deliberate simplification
# goal_requires_runtime_behavior's own negation check uses, kriya/workflow/
# acceptance.py, for the same reason: this bounded detector cannot safely
# attribute which specific mutation a negation elsewhere in the goal refers
# to) suppresses it. A goal that both preserves one response surface and
# genuinely mutates a different one (e.g. "keep the success response
# unchanged, but change the error response to include errorCode") is a
# known, accepted limitation of this whole-text scoping - conservatively
# treated as no expansion rather than guessing which surface the negation
# was about; inventing authorization here would be worse than under-
# triggering.
_RESPONSE_MUTATION_INTENT_RE = re.compile(
    r"\b(?:change|modify|update|alter|add|extend|include|construct|build|create|introduce|enhance)\w*\b"
    r"(?:\s+\S+){0,6}?\s+\b(?:response|payload|endpoint|json)\b"
    r"|\b(?:response|payload|endpoint|json)\b(?:\s+\S+){0,6}?"
    r"\s+\b(?:change|modify|update|alter|add|extend|include|construct|build|create|introduce|enhance)\w*\b",
    re.IGNORECASE,
)
_RESPONSE_PRESERVATION_RE = re.compile(
    r"\b(?:do\s+not|does\s+not|don'?t|doesn'?t|never|must\s+not|should\s+not|need\s+not)\b"
    r"(?:\s+\S+){0,4}?\s+(?:change|modify|update|alter)\w*\b"
    r"|\b(?:change|modify|update|alter)\w*\b(?:\s+\S+){0,4}?\s+(?:is|are)\s+not\s+(?:required|needed|necessary)\b"
    r"|\bno\b(?:\s+\S+){0,6}?\s+(?:change|modification|update)s?\b(?:\s+\S+){0,4}?"
    r"\s+(?:is|are)\s+(?:required|needed|necessary)\b"
    r"|\b(?:must|should)\s+(?:remain|stay)\s+unchanged\b"
    r"|\bunchanged\b",
    re.IGNORECASE,
)


def _goal_expresses_positive_response_mutation_intent(goal: str) -> bool:
    """True only when the goal pairs an explicit mutation verb with a
    response-shape noun, with no preservation/negation statement anywhere
    in the goal - see the comment above these two patterns for the exact
    live false positive (P4) this replaces and the documented mixed-
    polarity limitation."""
    text = goal or ""
    if not _RESPONSE_MUTATION_INTENT_RE.search(text):
        return False
    if _RESPONSE_PRESERVATION_RE.search(text):
        return False
    return True


_RESPONSE_OWNER_PATH_RE = re.compile(
    r"(?:controller|handler|resource|presenter|serializer|view|response|endpoint)",
    re.IGNORECASE,
)
_RESPONSE_CONSTRUCTION_RE = re.compile(
    # Deliberately excludes a bare `\b(?:Map|dict|object|json)\b` alternative -
    # that matched on a stray import/comment/unrelated field in almost any
    # source file, with no actual construction-call context, and a match
    # here is trusted at hardcoded confidence="high" downstream
    # (attribution.py) to move file ownership during plan surgery.
    r"\b(?:put|set|add|write|render|serializ\w*|toJson|response|payload)\s*\(",
    re.IGNORECASE,
)


def _response_owner_scan(
    workspace_path: str, goal: str, planned_files: Iterable[str], authorized_paths: Optional[Iterable[str]],
    declared_paths: Iterable[str], *, undeclared_only: bool,
) -> List[str]:
    """The one scan behind ``discover_response_construction_owners`` (``undeclared_only`` False: the owners that may be ADDED) and
    ``undeclared_response_construction_owners`` (True: the AMBIGUOUS ones the same evidence points at, reported only). W3-3 A2 follow-on: in an UNRESTRICTED
    run (``authorized_paths`` None) only a DECLARED candidate may be added - an untracked pre-existing file would widen the planned work on presence alone;
    a scoped run keeps every Git-visible candidate (its scope, not this scan, owns what may be written)."""
    if not _goal_expresses_positive_response_mutation_intent(goal):
        return []
    vocabulary = _semantic_tokens(goal or "")
    for path in planned_files:
        vocabulary.update(_artifact_name_tokens(path))
    declared, ambiguous = _owner_candidates(workspace_path, declared_paths)
    unrestricted = authorized_paths is None
    if undeclared_only:
        pool = ambiguous if unrestricted else []
    else:
        pool = declared if unrestricted else declared + ambiguous
    owners = []
    for path in pool:
        if _is_test_or_doc_file(path) or not _RESPONSE_OWNER_PATH_RE.search(path):
            continue
        try:
            with open(os.path.join(workspace_path, path), encoding="utf-8", errors="replace") as handle:
                content = handle.read()
        except OSError:
            continue
        if not _RESPONSE_CONSTRUCTION_RE.search(content):
            continue
        candidate_tokens = _artifact_name_tokens(path) | _semantic_tokens(content[:4000])
        if vocabulary & candidate_tokens:
            owners.append(path)
    return sorted(set(owners))


def discover_response_construction_owners(
    workspace_path: str, goal: str, planned_files: Iterable[str] = (), *,
    authorized_paths: Optional[Iterable[str]] = None, declared_paths: Iterable[str] = (),
) -> List[str]:
    """Find existing files that construct a requested endpoint/response shape.

    Domain and service owners are insufficient when the repository explicitly
    materializes responses in a controller/presenter/serializer. Candidates
    must have both an architectural owner signal and response-construction
    syntax; goal/planned-file vocabulary then grounds them to this request.
    Only DECLARED candidates are returned in an unrestricted run (``_response_owner_scan``).
    """
    return _response_owner_scan(workspace_path, goal, planned_files, authorized_paths, declared_paths, undeclared_only=False)


def undeclared_response_construction_owners(
    workspace_path: str, goal: str, planned_files: Iterable[str] = (), *,
    authorized_paths: Optional[Iterable[str]] = None, declared_paths: Iterable[str] = (),
) -> List[str]:
    """The AMBIGUOUS (untracked, not written by this run) files the same evidence points at in an unrestricted run - reported as an advisory pointer, never
    added to the planned work. Empty for a scoped run."""
    return _response_owner_scan(workspace_path, goal, planned_files, authorized_paths, declared_paths, undeclared_only=True)


def include_response_construction_owners(
    planned_files: Iterable[str], goal: str, workspace_path: str, *,
    authorized_paths: Optional[Iterable[str]] = None, declared_paths: Iterable[str] = (),
) -> List[str]:
    """Add grounded existing response owners without replacing planned owners."""
    planned = list(planned_files)
    if any(_explicitly_requests_new_artifact(path, goal) for path in planned):
        # Same guard prefer_existing_artifact_owners applies: if the goal
        # explicitly asks for a brand-new artifact, this heuristic must not
        # widen write scope onto an unrelated existing file just because it
        # shares vocabulary tokens with the goal.
        return planned
    return list(dict.fromkeys(
        planned + discover_response_construction_owners(
            workspace_path, goal, planned, authorized_paths=authorized_paths, declared_paths=declared_paths)
    ))


_PRODUCTION_SOURCE_EXTENSIONS = {
    ".py", ".java", ".kt", ".kts", ".groovy", ".rb", ".js", ".jsx",
    ".ts", ".tsx", ".go", ".rs", ".cs", ".c", ".cc", ".cpp", ".h", ".hpp",
}
_DECLARED_OWNER_RE = re.compile(
    r"\b(?:class|interface|record|enum|def|function|func|struct|trait)\s+([A-Za-z_$][\w$]*)",
)


def _behavioral_owner_identifiers(path: str, content: str) -> set[str]:
    """Return bounded, language-neutral identifiers a test can reference."""
    stem = os.path.splitext(os.path.basename(path))[0]
    identifiers = {stem} if len(stem) >= 3 else set()
    identifiers.update(
        match for match in _DECLARED_OWNER_RE.findall(content or "") if len(match) >= 3
    )
    return identifiers


def _references_any_identifier(content: str, identifiers: Iterable[str]) -> bool:
    return any(
        re.search(rf"(?<![\w$]){re.escape(identifier)}(?![\w$])", content or "")
        for identifier in identifiers
    )


def find_brownfield_test_redirections(
    workspace_path: str,
    original_contents: Dict[str, str],
    final_contents: Dict[str, str],
) -> List[Dict[str, str]]:
    """Detect a new parallel implementation taking over an existing owner's tests.

    Existing tests are strong ownership evidence.  A violation requires all three
    facts, so ordinary new production files and legitimate test extensions remain
    allowed: an existing production owner was referenced before the run, a new
    production candidate was created, and an existing test removed the old owner
    reference while adding a reference to the new candidate.
    """
    new_candidates = []
    for path, content in final_contents.items():
        if original_contents.get(path, "") or is_runnable_test_file(path) or _is_test_or_doc_file(path):
            continue
        if os.path.splitext(path)[1].lower() not in _PRODUCTION_SOURCE_EXTENSIONS:
            continue
        new_candidates.append((path, _behavioral_owner_identifiers(path, content)))
    if not new_candidates:
        return []

    existing_owners = []
    for path in _bound_workspace_files(workspace_path):
        if is_runnable_test_file(path) or _is_test_or_doc_file(path):
            continue
        if os.path.splitext(path)[1].lower() not in _PRODUCTION_SOURCE_EXTENSIONS:
            continue
        try:
            with open(os.path.join(workspace_path, path), encoding="utf-8", errors="replace") as fh:
                content = fh.read()
        except OSError:
            continue
        existing_owners.append((path, _behavioral_owner_identifiers(path, content)))

    violations = []
    for test_path, final_test in final_contents.items():
        original_test = original_contents.get(test_path, "")
        if not original_test or not is_runnable_test_file(test_path):
            continue
        for owner_path, owner_ids in existing_owners:
            if not _references_any_identifier(original_test, owner_ids):
                continue
            if _references_any_identifier(final_test, owner_ids):
                continue
            for candidate_path, candidate_ids in new_candidates:
                if (
                    not _references_any_identifier(original_test, candidate_ids)
                    and _references_any_identifier(final_test, candidate_ids)
                ):
                    violations.append({
                        "existing_owner": owner_path,
                        "new_candidate": candidate_path,
                        "redirected_test": test_path,
                    })
    return violations


_JAVA_PUBLIC_METHOD_RE = re.compile(
    r"\bpublic\s+(?!class\b|interface\b|record\b|enum\b)(?:static\s+)?"
    r"(?:final\s+)?(?:<[^>{}]+>\s*)?([\w.$<>?,\[\]\s]+)\s+"
    r"([A-Za-z_$][\w$]*)\s*\(([^)]*)\)",
)
_PYTHON_PUBLIC_FUNCTION_RE = re.compile(
    # VAL-001 G1 D3-part-1 (2026-09-18): the name group was `[A-Za-z][A-Za-z0-9]*`
    # - no underscore anywhere in the name, not even mid-word - which silently
    # missed essentially every real snake_case Python function (public or
    # private) rather than just filtering leading-underscore ones the way the
    # separate `name.startswith("_")` check right after every use of this
    # pattern clearly intends. Widened to allow underscores throughout the
    # name (still requires an alphabetic first character); this only WIDENS
    # which real signatures get tracked - the separate leading-underscore
    # filter, unchanged, is still what decides public vs. private.
    r"^[ \t]*(?:async\s+)?def\s+([A-Za-z][A-Za-z0-9_]*)\s*\(([^)]*)\)", re.MULTILINE,
)


def _python_module_and_class_level_signatures(content: str) -> Dict[str, str]:
    """VAL-001 G1 D3-part-1 (2026-09-18): scope-correct replacement for the
    indentation-blind regex this function used to use directly. A function
    NESTED inside another function or method is lexically private - Python
    scoping makes it uncallable from any other module - and must never be
    treated as public API regardless of its name. Demonstrated live in run
    8b6ee803: `bind`/`visit`/`walk`, all function-nested closures never
    returned or otherwise exposed by their enclosing function, were flagged
    as "removed public signatures" purely because a regex over indentation
    can't tell a closure from a module-level function.

    Scope rule (exactly two levels, matching this function's own prior,
    intended behavior for the cases that were never actually buggy):
    - `tree.body` (module-level) functions - the primary case.
    - Each module-level class's own direct body - a class's methods are
      externally reachable via attribute access even though they're not a
      bare module-level name, so they keep being captured (bare method
      name, same key shape as a module-level function - `find_brownfield_
      public_api_changes()`'s evidence_files search already only ever
      matched on the bare callable name, never a class-qualified one, so
      this preserves that existing contract exactly rather than changing
      it).
    - Anything nested inside a function OR a method (a closure, a nested
      def, a method defined inside another method) is excluded outright -
      never captured, regardless of name. This is the actual fix.

    A class nested inside another class, or a function/class defined
    inside a function, is intentionally NOT walked into beyond these two
    levels - out of scope for this fix (neither is the shape G1 or any
    known adjacent case demonstrated), and going further would risk
    capturing MORE than the established two-level contract rather than
    correcting the one real gap.

    Falls back to the empty dict (never raises) on a syntax error - the
    caller's existing contract already tolerates a signature-free file
    (see the regex-based version's own implicit behavior: `.findall()`
    against unparseable text just finds nothing, never raises either).

    Parameter text is read back from the SOURCE via ast.get_source_segment()
    (Python's own exact-span slice, not a reconstruction from `ast.arguments`
    field names) and run through the exact same `_PYTHON_PUBLIC_FUNCTION_RE`
    the old whole-file regex used - applied here to one node's own source
    segment instead of the whole file. This is deliberate, not incidental:
    reconstructing the parameter list from AST fields alone would silently
    DROP type annotations and default values (`bind(name: str | None,
    type_name: str | None, scope_node)` would become `bind(name, type_name,
    scope_node)`), which would break every EXISTING exact-signature-string
    comparison this module's callers already rely on - not just for nested
    closures, for every function in every file. AST supplies the scope
    decision (which defs even count); the original regex still supplies the
    exact text, unchanged, only ever applied to a definition already known
    to be at module or class level."""
    signatures: Dict[str, str] = {}
    try:
        tree = ast.parse(content or "")
    except (SyntaxError, ValueError):
        return signatures

    def _record(node) -> None:
        if node.name.startswith("_"):
            return
        segment = ast.get_source_segment(content, node)
        if not segment:
            return
        match = _PYTHON_PUBLIC_FUNCTION_RE.match(segment.lstrip("\n"))
        if not match or match.group(1) != node.name:
            return
        normalized_parameters = re.sub(r"\s+", " ", match.group(2).strip())
        signatures[f"{node.name}({normalized_parameters})"] = node.name

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _record(node)
        elif isinstance(node, ast.ClassDef):
            for member in node.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    _record(member)
    return signatures
# A public Java/Kotlin/Groovy record's own canonical constructor component
# list - its real, established data contract, distinct from any method it
# declares. _JAVA_PUBLIC_METHOD_RE explicitly excludes `record` declarations
# (its own negative lookahead), so without this a record's component shape
# is invisible to _normalized_public_signatures entirely.
_JAVA_RECORD_DECLARATION_RE = re.compile(
    r"\bpublic\s+record\s+([A-Za-z_$][\w$]*)\s*\(([^)]*)\)",
)


def _normalize_java_type_list(raw: str) -> str:
    """Shared by method parameters and record components: strip annotations/
    `final`/parameter names, keep only the normalized type list, matching
    the same normalization already applied to method parameters below."""
    types = []
    for part in filter(None, (p.strip() for p in raw.split(","))):
        part = re.sub(r"@\w+(?:\([^)]*\))?\s*", "", part)
        part = re.sub(r"\bfinal\s+", "", part).strip()
        types.append(re.sub(r"\s+[A-Za-z_$][\w$]*$", "", part))
    return ", ".join(types)


def _normalized_public_signatures(path: str, content: str) -> Dict[str, str]:
    """Extract stable public method/function signatures for common brownfield
    stacks, PLUS (Java/Kotlin/Groovy only) a public record's own canonical
    constructor component shape - its real, established data contract, not
    just its methods.

    The Java/Kotlin/Groovy signature key includes the normalized RETURN TYPE
    (e.g. "Customer find(long)"), not just name+params - found live, PRV-03
    legacy (2026-08-27): a retry changed CustomerService.find(long) to
    return CustomerDto instead of the established Customer, an established-
    contract-breaking change find_brownfield_public_api_changes() couldn't
    see at all when the signature key was name+params only (identical
    before and after, since the parameter list never changed).

    The record-component signature family (found live, PRV-03 hardened,
    same date) closes a sibling gap: a retry changed Customer from a
    4-component record to 5 (adding displayName as a canonical component
    instead of a derived accessor), breaking every existing caller's
    constructor call - this had no representation in this function's output
    at all before, so there was nothing to diff against."""
    extension = os.path.splitext(path)[1].lower()
    signatures: Dict[str, str] = {}
    if extension in {".java", ".kt", ".kts", ".groovy"}:
        for return_type, name, parameters in _JAVA_PUBLIC_METHOD_RE.findall(content or ""):
            normalized_return_type = re.sub(r"\s+", " ", return_type.strip())
            # Matches the pre-existing scoping exactly: only .java/.groovy
            # use "TYPE name" parameter syntax that _normalize_java_type_list
            # can correctly strip down to bare types. Kotlin's "name: TYPE"
            # syntax was never covered by that normalization before this
            # change either - preserved as-is (whitespace-collapsed only)
            # rather than risk mis-stripping a Kotlin parameter's real type.
            normalized_parameters = (
                _normalize_java_type_list(parameters) if extension in {".java", ".groovy"}
                else re.sub(r"\s+", " ", parameters.strip())
            )
            signatures[f"{normalized_return_type} {name}({normalized_parameters})"] = name
        for record_name, components in _JAVA_RECORD_DECLARATION_RE.findall(content or ""):
            normalized_components = _normalize_java_type_list(components)
            signatures[f"record {record_name}({normalized_components})"] = record_name
    elif extension == ".py":
        # VAL-001 G1 D3-part-1: scope-aware (module-level + class-method only,
        # never a function-nested closure) - see _python_module_and_class_
        # level_signatures's own docstring for why this replaced the prior
        # indentation-blind regex-over-the-whole-file approach.
        signatures.update(_python_module_and_class_level_signatures(content or ""))
    return signatures


def _goal_explicitly_requests_api_change(goal: str) -> bool:
    return bool(re.search(
        r"\b(?:rename|remove|replace|break|migrate)\b[^.\n]{0,50}"
        r"\b(?:public\s+)?(?:api|signature|callers?)\b",
        goal or "", re.IGNORECASE,
    ))


def find_brownfield_public_api_changes(
    workspace_path: str,
    original_contents: Dict[str, str],
    final_contents: Dict[str, str],
    goal: str,
    active_authorizations: Optional[List[Any]] = None,
) -> List[Dict[str, Any]]:
    """Reject model-preferred API renames during an ordinary brownfield repair.

    A removed signature is blocking only when existing tests or call sites name
    that API. Explicit API-migration requests are outside this repair guard.

    CORR-016 (P9/PRV-08, 2026-09-08): a real P9 production run found this
    function had no way to distinguish an incidental, unrequested public-API
    mutation from one the raw, authoritative user goal itself explicitly
    requests. A first authorization channel, keyed off the current subtask's
    entire legal write scope, was built, caught authorizing an unrelated
    incidental rename, and was reverted (see git history / the Risk
    Register's CORR-016 row). A revised architecture design
    (docs/architecture/CORR016_AUTHORIZED_CONTRACT_EVOLUTION_DESIGN.md,
    Revision 2) then found the real PRV-08 defect was not a missing
    authorization at all: the frozen authoritative goal never asked for
    CustomerSummary's own contract to change, so this function's original
    rejection was CORRECT. Only the narrow DIRECT slice of that design is
    implemented here (kriya/workflow/contract_authority.py) - a
    ContractEvolutionAuthorization exists only when the raw grounding_goal
    text itself, in one clause, independently names the owner, the symbol,
    and the change category. DERIVED authorization (permitting a downstream
    file to change because an upstream one did) remains designed but
    deliberately NOT implemented - no production scenario has yet
    demonstrated the need, and the general case is not soundly decidable
    from repository evidence alone (see the design doc's own §3/§19).

    active_authorizations is a caller-filtered, caller-scoped list of
    ContractEvolutionAuthorization records (kriya/workflow/contract_authority.py)
    - the caller is responsible for including only records whose legal_scope
    already matches the current subtask; this function does not re-derive
    subtask ownership itself. A match is per EXACT (owner, symbol) pair,
    never a whole-owner or whole-batch grant (a second, unrelated violation
    in the same file or the same candidate batch is entirely unaffected by
    an unrelated authorization) - see SAME_FILE_OVERREACH/UNRELATED_OWNER
    tests in tests/test_workflow.py.
    """
    if _goal_explicitly_requests_api_change(goal):
        return []
    evidence_contents: Dict[str, str] = {}
    for evidence_path in _bound_workspace_files(workspace_path):
        try:
            with open(os.path.join(workspace_path, evidence_path), encoding="utf-8", errors="replace") as fh:
                evidence_contents[evidence_path] = fh.read()
        except OSError:
            continue
    # Candidate overlay (Step 6, CORR-016 investigation - independently
    # correct, kept unmodified across every CORR-016 revision): a consumer
    # file already updated in this SAME candidate batch must be evaluated on
    # its own new content, not stale on-disk text - otherwise a compatible
    # co-update looks like outstanding evidence of continued old-API usage
    # forever.
    evidence_contents.update(final_contents)

    authorizations_by_owner_symbol: Dict[tuple, Any] = {}
    for authorization in active_authorizations or []:
        authorizations_by_owner_symbol[
            (authorization.affected_owner, authorization.affected_symbol)
        ] = authorization

    violations = []
    for path, final_content in final_contents.items():
        original_content = original_contents.get(path, "")
        if not original_content or is_runnable_test_file(path) or _is_test_or_doc_file(path):
            continue
        original_signatures = _normalized_public_signatures(path, original_content)
        final_signatures = _normalized_public_signatures(path, final_content)
        final_api_names = set(final_signatures.values())
        for signature, api_name in sorted(original_signatures.items()):
            if signature in final_signatures:
                continue
            evidence_files = sorted(
                evidence_path for evidence_path, evidence_content in evidence_contents.items()
                if evidence_path != path
                and re.search(rf"(?<![\w$]){re.escape(api_name)}\s*\(", evidence_content)
            )
            if not evidence_files:
                continue
            authorization = authorizations_by_owner_symbol.get((path, api_name))
            if authorization is not None:
                # Rule 6: category must agree, not just identity. api_name
                # still present in final_signatures (just reshaped) means
                # this is an ADD/MODIFY, not a REMOVE - matched against
                # whichever category the authorization actually grants.
                symbol_still_present = api_name in final_api_names
                category_ok = (
                    authorization.allowed_change_category.value in ("add", "modify")
                    if symbol_still_present
                    else authorization.allowed_change_category.value == "remove"
                )
                if category_ok:
                    continue  # authorized: this one violation is dropped
            violations.append({
                "owner": path,
                "removed_signature": signature,
                "evidence_files": evidence_files,
            })
    violations.sort(key=lambda v: (v["owner"], v["removed_signature"]))
    return violations


def _goal_explicitly_requests_new_entrypoint(goal: str) -> bool:
    """Mirrors _goal_explicitly_requests_api_change's own narrow, high-
    precision-only convention (see that function) - a false negative here
    only costs one more retry cycle on a genuinely wanted new entrypoint; a
    false positive would silently disable this whole gate for the goal that
    needed it most."""
    return bool(re.search(
        r"\b(?:add|create|introduce|new)\b[^.\n]{0,60}"
        r"\b(?:new\s+)?(?:entry\s*point|entrypoint|main\s+class|"
        r"cli\s+command|application\s+entrypoint)\b",
        goal or "", re.IGNORECASE,
    ))


# ENTRYPOINT-BASELINE-RUN-START-001 (owner option (b), 2026-12-04): a test-source main() is authorized only by a goal that asks for one IN TEST SOURCE - a request for an
# application entrypoint never covers it. Narrow and high-precision like the detector above: a false negative costs one retry, a false positive would let
# verification scaffolding grow a test entrypoint. Matches a creation verb, then either "<entrypoint> in/into/to/for/inside [the|a|an] <test source>" or
# "<test source> [with a|an|its own] <entrypoint>" or "test main|entrypoint|entry point", within one sentence. <test source>: "test class|classes|source|sources|file|files", "src/test", or a
# CamelCase name ending in Test/Tests (case-sensitive); <entrypoint>: "main(...)", "main method", "entry point", "entrypoint".
_TEST_SOURCE_PHRASE = r"(?:\btest[-\s]+(?:class|classes|source|sources|file|files)\b|\bsrc/test\b|\b(?-i:[A-Z]\w*Tests?)\b)"
_ENTRYPOINT_PHRASE = r"(?:\bmain\s*\([^)]*\)|\bmain\s+method\b|\bentry\s*point\b|\bentrypoint\b)"
_TEST_ENTRYPOINT_REQUEST_RE = re.compile(
    r"\b(?:add|create|introduce|give|write|put)\b[^.\n]{0,60}?"
    rf"(?:{_ENTRYPOINT_PHRASE}[^.\n]{{0,40}}?\b(?:in|into|to|for|inside)\s+(?:(?:the|a|an|its|each)\s+)?{_TEST_SOURCE_PHRASE}"
    rf"|{_TEST_SOURCE_PHRASE}\s+(?:with\s+(?:a|an|its\s+own)\s+)?{_ENTRYPOINT_PHRASE}"
    r"|\btest[-\s]+(?:main\b|entry\s*point\b|entrypoint\b))",
    re.IGNORECASE,
)


def _goal_explicitly_requests_test_entrypoint(goal: str) -> bool:
    return bool(_TEST_ENTRYPOINT_REQUEST_RE.search(goal or ""))


def _is_java_test_source(path: str) -> bool:
    """A Java test source: a runnable test file name (``is_runnable_test_file``: Test*/..Test/..Tests/..TestCase) or anything under a ``src/test/`` source root."""
    normalized = (path or "").replace("\\", "/")
    return is_runnable_test_file(normalized) or normalized.startswith("src/test/") or "/src/test/" in normalized


def _working_copy_entrypoints(workspace_path: str) -> List[str]:
    """The strict UNKNOWN-baseline answer: every Java member of the working copy that declares a main, whoever wrote it."""
    found = []
    for path in _bound_workspace_files(workspace_path):
        if not path.endswith(".java"):
            continue
        try:
            with open(os.path.join(workspace_path, path), encoding="utf-8", errors="replace") as fh:
                content = fh.read()
        except OSError:
            continue
        if _JAVA_MAIN_ENTRYPOINT_RE.search(content):
            found.append(path)
    return sorted(found)


def find_unrequested_architectural_surfaces(
    workspace_path: str,
    original_contents: Dict[str, str],
    final_contents: Dict[str, str],
    goal: str,
) -> List[Dict[str, Any]]:
    """UNREQUESTED_ARCHITECTURAL_SURFACE: reject a candidate that introduces a
    NEW executable entrypoint (Java `public static void main(String[] args)`,
    in either production or test source) into a repository that already has
    an established one, when the goal never asked for a second one.

    This is deliberately framed as the general case, not "reject main() in
    test files": the underlying failure is that verification strategy is
    allowed to mutate the product's real architectural surface - a test file
    growing a scaffolding main() is just the one CONFIRMED shape of it (see
    below). A narrower rule keyed on the test-filename convention would have
    missed the sibling incident where the SAME mistake lands in a production
    file instead (e.g. a second Application/Main class introduced purely to
    print a verification verdict). Scoped for now to Java main() entrypoints
    only - REST endpoints, CLI subcommands, schedulers, and bootstrap classes
    are the same failure family in spirit (verification-owned architecture),
    but each needs its own confirmed live incident and detection shape before
    being added here, matching this module's own established practice (see
    find_brownfield_public_api_changes's sibling docstrings) of extending a
    real signal rather than guessing at unconfirmed ones.

    Found live, PRV-04 (2026-08-27): the goal asked to extend the existing
    shared `App.main(String[] args)` entrypoint - done correctly, in place.
    The SAME generation also introduced a brand-new `public static void
    main(String[] args)` into AppTest.java, whose entire body was
    `System.out.println("[VERIFICATION] PASS");` - runtime-verification
    scaffolding satisfied by giving a TEST file its own executable
    entrypoint, instead of using the real application entrypoint, an
    existing test, or a harness-level invocation. "Confirm exactly one
    intended application entrypoint remains" - the goal's own acceptance
    criterion - no longer held once that second main() existed.

    Symmetric with find_brownfield_public_api_changes: same signature shape
    (workspace_path, original_contents, final_contents, goal ->
    List[violation dict]), same pre-write call site convention (compare a
    candidate against real baseline content before any byte reaches the
    worktree), same goal-explicit-request escape hatch. Deliberately does
    NOT reuse the api_contract_recovery phased state machine (RESTORE_
    PUBLIC_CONTRACT -> REPAIR_BEHAVIOR) - that machine exists because
    restoring a REMOVED contract and then repairing behavior behind it are
    two genuinely separate concerns needing two prompts. Here the whole fix
    is one concern ("remove the unrequested surface"), so a plain typed
    Failure with likely_files set is sufficient to ground a normal targeted
    retry at this file - see this function's call site in attempt.py.

    ENTRYPOINT-BASELINE-RUN-START-001 (owner GO 2026-12-04; found live, Scenario D
    live-3, run 20261204T142312-bde80b56): the "established" entrypoints were the
    working copy's, so in a greenfield enforce run the main() unit s3 had just
    created (BrokerServer) became the baseline that refused s5's planned
    MainApp.main four times. The baseline is now the USER's: the active run's
    run-start baseline (``run_coordinator.run_entrypoint_baseline``), captured
    before the run's first write and carried by its resumes; UNKNOWN keeps the
    strict working-copy answer. And a test-source main() (``_is_java_test_source``)
    is refused in every mode, greenfield included, unless the goal asks for one
    in test source (``_goal_explicitly_requests_test_entrypoint``) - a request
    for an application entrypoint does not cover it. Each violation names its
    ``rule``: TEST_SOURCE_ENTRYPOINT or SECOND_ENTRYPOINT."""
    # ENTRYPOINT-BASELINE-RUN-START-001 (owner GO 2026-12-04). Which mains the candidate INTRODUCES (a file whose current content had none) is unchanged.
    introduced = [
        path for path, final_content in sorted(final_contents.items())
        if path.endswith(".java") and _JAVA_MAIN_ENTRYPOINT_RE.search(final_content)
        and not _JAVA_MAIN_ENTRYPOINT_RE.search(original_contents.get(path, ""))
    ]
    if not introduced:
        return []
    test_mains = [path for path in introduced if _is_java_test_source(path)]
    production_mains = [path for path in introduced if path not in test_mains]
    violations: List[Dict[str, Any]] = []
    baseline_entrypoints: Optional[List[str]] = None

    def baseline() -> List[str]:
        # The USER's established entrypoints: the run-start baseline of the active run (captured under the run lock before the run's first write, carried by
        # its resumes), so an entrypoint an earlier unit or milestone of the SAME run created is never promoted into one. UNKNOWN (no active run, a schema-3
        # record, a capture or a resume adoption that failed, a path that is not the run's) is the strict working-copy answer - never empty.
        nonlocal baseline_entrypoints
        if baseline_entrypoints is None:
            from kriya.control.run_coordinator import run_entrypoint_baseline
            run_start = run_entrypoint_baseline(workspace_path)
            baseline_entrypoints = list(run_start) if run_start is not None else _working_copy_entrypoints(workspace_path)
        return baseline_entrypoints

    # Option (b): a test-source main() is refused in EVERY mode - greenfield included, whatever the baseline - unless the goal asks for one in test source.
    if test_mains and not _goal_explicitly_requests_test_entrypoint(goal):
        violations.extend({"file": path, "baseline_entrypoints": sorted(baseline()), "reason_code": "UNREQUESTED_ARCHITECTURAL_SURFACE",
                           "rule": "TEST_SOURCE_ENTRYPOINT"} for path in test_mains)
    # A second production entrypoint: refused when the user's baseline already has one and the goal never asked for a new one. Nothing established (a
    # greenfield whose run started empty) is no baseline to protect, matching find_established_stack_drift's own "nothing established" no-op.
    if production_mains and not _goal_explicitly_requests_new_entrypoint(goal) and baseline():
        violations.extend({"file": path, "baseline_entrypoints": sorted(baseline()), "reason_code": "UNREQUESTED_ARCHITECTURAL_SURFACE",
                           "rule": "SECOND_ENTRYPOINT"} for path in production_mains)
    return sorted(violations, key=lambda violation: violation["file"])


def find_unrestored_public_api_contracts(
    final_contents: Dict[str, str], recovery: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Cheap pre-gate check for a sticky API_CONTRACT_RECOVERY contract."""
    if not recovery:
        return []
    missing = []
    for violation in recovery.get("violations", []):
        owner = violation["owner"]
        signature = violation["removed_signature"]
        if signature not in _normalized_public_signatures(owner, final_contents.get(owner, "")):
            missing.append(dict(violation))
    return missing


def find_protected_api_reference_changes(
    original_contents: Dict[str, str], final_contents: Dict[str, str],
    recovery: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Prevent retries from erasing baseline references that prove the API contract."""
    if not recovery:
        return []
    def balanced_invocations(content: str, name_pattern: str) -> set[str]:
        """Extract formatting/order-insensitive call expressions with balanced parens."""
        fingerprints = set()
        for match in re.finditer(rf"\b({name_pattern})\s*\(", content or "", re.IGNORECASE):
            depth = 1
            index = match.end()
            quote = None
            escaped = False
            while index < len(content) and depth:
                char = content[index]
                if quote:
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == quote:
                        quote = None
                elif char in {'"', "'"}:
                    quote = char
                elif char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                index += 1
            if depth == 0:
                expression = content[match.start():index]
                fingerprints.add(re.sub(r"\s+", "", expression))
        return fingerprints

    violations = []
    for contract in recovery.get("violations", []):
        # _normalized_public_signatures() now prefixes a Java/Kotlin/Groovy
        # method signature with its return type ("String format(String)")
        # and a record signature with the literal word "record"
        # ("record Customer(long, String)") - the bare callable name is the
        # LAST whitespace-separated token before "(", not everything before
        # it. A plain split("(", 1)[0] would return "String format" or
        # "record Customer" here, which then matches nothing in real call
        # sites (`format(...)`/`new Customer(...)`) and silently defeats
        # this whole evidence check. Still correct for a bare name with no
        # prefix (Python's "format(String)" shape) - .split() on a single
        # token just returns that token.
        api_name = contract["removed_signature"].split("(", 1)[0].split()[-1]
        for path in contract.get("evidence_files", []):
            if path not in final_contents:
                continue
            original = original_contents.get(path, "")
            final = final_contents[path]
            reference = re.compile(rf"(?<![\w$]){re.escape(api_name)}\s*\(")
            baseline_count = len(reference.findall(original))
            final_count = len(reference.findall(final))
            baseline_assertions = balanced_invocations(
                original, r"assert\w*|expect|should\w*",
            )
            final_assertions = balanced_invocations(
                final, r"assert\w*|expect|should\w*",
            )
            missing_assertions = sorted(baseline_assertions - final_assertions)
            # Contract evidence is presence-based, not cardinality-based. This
            # permits equivalent duplicate calls to be consolidated while still
            # refusing complete removal/redirection of the established API.
            contract_reference_missing = baseline_count > 0 and final_count == 0
            if contract_reference_missing or missing_assertions:
                violations.append({
                    "evidence_file": path,
                    "required_api": api_name,
                    "baseline_call_count": baseline_count,
                    "final_call_count": final_count,
                    "contract_reference_missing": contract_reference_missing,
                    "missing_assertions": missing_assertions,
                })
    return violations


def classify_api_recovery_file_roles(
    violations: Iterable[Dict[str, Any]], all_files: Iterable[str] = (),
) -> Dict[str, str]:
    """Assign explicit recovery roles without repository- or PRV-specific names."""
    roles: Dict[str, str] = {path: "OTHER" for path in all_files}
    for violation in violations:
        roles[violation["owner"]] = "API_OWNER"
        for path in violation.get("evidence_files", []):
            roles[path] = "EVIDENCE_TEST" if is_runnable_test_file(path) else "EVIDENCE_CALLER"
    return roles


_PROSE_CONTAMINATION_PATTERNS = (
    re.compile(r"^\s*(?:The|This)\s+(?:error|failure|issue|code|test|method)\s+"
               r"(?:is|was|occurs|fails|indicates|contains)\b", re.IGNORECASE),
    re.compile(r"^\s*(?:The fix is|Looking at|To fix this|I (?:changed|updated|removed))\b", re.IGNORECASE),
)


def find_explanatory_prose_contamination(path: str, content: str, baseline: Optional[str] = None) -> Optional[str]:
    """Return an obvious un-commented model explanation the candidate put in
    source. P3-C: only lines the candidate added count - a line occurring in
    ``content`` more often than in ``baseline`` (the file before this write;
    None for a new file, all of whose lines are the candidate's). An
    unchanged baseline line is never the candidate's contamination: judging
    it made a file whose base already held such a line unmodifiable."""
    if os.path.splitext(path)[1].lower() not in _PRODUCTION_SOURCE_EXTENSIONS:
        return None
    unchanged = Counter((baseline or "").splitlines())
    for line_number, line in enumerate((content or "").splitlines(), start=1):
        if unchanged[line] > 0:
            unchanged[line] -= 1
            continue
        stripped = line.lstrip()
        if not stripped or stripped.startswith(("//", "#", "/*", "*", "--")):
            continue
        if any(pattern.search(line) for pattern in _PROSE_CONTAMINATION_PATTERNS):
            return f"line {line_number}: {stripped[:160]}"
    return None


def _resolve_maven_main_class(worktree_path: str) -> Optional[str]:
    """Scans src/main/java for a class with a real `public static void
    main(String[] args)` method and returns its fully-qualified name (package
    + filename) - deterministic ground truth for exec-maven-plugin's
    mainClass, confirmed live as a recurring gap (2026-08-11, staged-build
    validation): RunVerifierAgent.judge() infers `mvn exec:java` correctly
    per the pom's own shape, but has no way to verify the pom's mainClass
    VALUE actually names a real class - seen twice, once as a completely
    missing mainClass (PluginParameterException: "mainClass ... missing or
    invalid", pom.xml never configured exec-maven-plugin at all) and once as
    a stale/wrong one (ClassNotFoundException: com.example.MainApp - pom.xml
    named a class that was never actually generated that attempt). Both are
    the same underlying gap: the pom's own mainClass claim was never checked
    against the real, generated source tree.

    Deliberately returns None (no correction applied, existing behavior
    unchanged) when zero or MORE THAN ONE class has a main method - a
    genuine multi-entry-point project is a real, if rare, possibility this
    function should never guess about; only an unambiguous single candidate
    is trustworthy enough to override what the model wrote."""
    src_root = os.path.join(worktree_path, "src", "main", "java")
    if not os.path.isdir(src_root):
        return None
    candidates = []
    for dirpath, _dirnames, filenames in os.walk(src_root):
        for fname in filenames:
            if not fname.endswith(".java"):
                continue
            try:
                with open(os.path.join(dirpath, fname), "r", encoding="utf-8", errors="replace") as fh:
                    content = fh.read()
            except Exception:
                continue
            if not _MAIN_METHOD_PATTERN.search(content):
                continue
            class_name = fname[: -len(".java")]
            pkg_match = _PACKAGE_DECL_PATTERN.search(content)
            candidates.append(f"{pkg_match.group(1)}.{class_name}" if pkg_match else class_name)
    if len(candidates) == 1:
        return candidates[0]
    return None


def _find_plugin_configuration_span(pom_content: str, artifact_id: str) -> Optional[Tuple[int, int, bool]]:
    """Locates the <plugin>...</plugin> block for a given artifactId and
    whether it already has its own <configuration> element. Returns
    (block_start, block_end, has_configuration), or None if the plugin isn't
    present at all. Bounded to this ONE plugin's own block (not just the
    next "<configuration>" anywhere in the file) so a compiler-plugin
    correction can never accidentally land inside a DIFFERENT plugin's
    configuration (e.g. exec-maven-plugin's) when the compiler plugin
    itself happens to have none of its own."""
    marker = f"<artifactId>{artifact_id}</artifactId>"
    marker_idx = pom_content.find(marker)
    if marker_idx == -1:
        return None
    block_start = pom_content.rfind("<plugin>", 0, marker_idx)
    if block_start == -1:
        return None
    block_end = pom_content.find("</plugin>", marker_idx)
    if block_end == -1:
        return None
    block_end += len("</plugin>")
    has_configuration = "<configuration>" in pom_content[block_start:block_end]
    return block_start, block_end, has_configuration


def ensure_maven_covers_nonconventional_java_files(
    pom_content: str, java_files: Iterable[str], skills_relpath: Optional[str],
) -> Optional[str]:
    """Deterministic pom.xml correction for a real live incident, 2026-08-22
    (ignite_qpid_protocol milestone 3/4): milestones 1-2 ran with NO build
    file at all, writing Protocol.java/ProtocolParser.java directly at the
    workspace root (Java's default package needs no directory nesting) -
    exactly what the deterministic no-build-file entrypoint path above
    expects. Milestone 3 then introduced a pom.xml for the first time, and
    its own App.java was ALSO written at the workspace root, matching the
    established files' convention - but Maven's default `sourceDirectory`
    is `src/main/java`, which covers none of them. `mvn clean compile`
    found zero source files, reported success anyway (finding nothing to
    compile isn't itself a build error), and `target/classes` ended up
    empty - so `mvn exec:exec` then failed at RUNTIME with "Could not find
    or load main class App", a failure that looks like a code/classpath
    bug but is actually a build-layout gap the compile gate never caught (a
    genuine false positive: PolymorphicValidator's Maven branch treats
    returncode 0 as success unconditionally, without ever checking that
    anything was actually compiled). 5 straight retries chased phantom
    import/package theories because nothing in the Developer's own context
    said "Maven isn't looking where your established files actually live."

    Fix: add a narrow POM sourceDirectory only when known main sources share
    a bounded nonstandard directory outside `src/main/java`. Standard test
    roots are never main-source evidence. Workspace-root widening is refused
    because `${project.basedir}` recursively captures `src/test/java` and
    unrelated Java fixtures; root-level sources instead remain an explicit
    build-layout failure for plan/model recovery.

    Second real incident, same day, found via live validation of THIS fix:
    A broad `${project.basedir}` also recursively covers `.kriya/worktree/` -
    Kriya's own sandbox git worktree (kriya/workflow/worktree.py), which
    contains its own nested copy of every active skill's `examples/`
    folder. A top-level `skills/**` exclude does not match that nested
    `.kriya/worktree/skills/**` copy, so it slipped straight through -
    `mvn compile` picked up `.kriya/worktree/skills/qpid/examples/*.java`
    (real external Qpid Broker-J/JMS classes not on this project's
    classpath) and failed a milestone that had already passed its own
    compile+run-verification, burning the whole retry budget on files that
    were never part of the goal. `.kriya` is unconditionally excluded below
    for this reason, independent of whether a skills directory is even
    configured - `.kriya/worktree` exists unconditionally the moment
    Quality Gates has run once (create_git_worktree()), matching the same
    "always exclude .kriya" convention worktree.py itself already applies
    (see its own untracked-file walk and DEFAULT_EXCLUDED_DIRS).

    Deliberately conservative: a no-op if `<sourceDirectory>` already
    appears anywhere in the pom (a real customization already exists -
    don't guess about overriding it), if only Maven main/test convention
    paths exist, if the only safe common root is the workspace itself, or
    if the content has no `<build>`/`</project>` anchor. Textual insertion
    (matching this module's existing pom.xml-
    adjacent corrections just above - exec:java/exec:exec and mainClass
    handling - rather than full XML-tree reconstruction: round-tripping
    this file's default Maven namespace through ElementTree risks mangling
    attributes/formatting well beyond the two small, targeted insertions
    actually needed here."""
    normalized_java_files = [
        f.replace("\\", "/").lstrip("./")
        for f in java_files
        if f.endswith(".java")
    ]

    # Maven's standard test tree is deliberately outside main sourceDirectory.
    # It is not evidence that the main-source layout needs widening. The old
    # predicate classified every path outside src/main/java as nonstandard,
    # so the mere presence of src/test/java triggered project.basedir and made
    # Maven compile JUnit tests during its main compile phase.
    def _under_path_segment(path: str, segment: str) -> bool:
        return path.startswith(segment) or f"/{segment}" in path

    relevant = [
        f for f in normalized_java_files
        if not _under_path_segment(f, "src/main/java/")
        and not _under_path_segment(f, "src/test/")
        and not f.startswith(("test/", "tests/"))
    ]
    if not relevant:
        return None
    if "<sourceDirectory>" in pom_content:
        return None

    # A workspace-root source directory is too broad to be a safe automatic
    # Maven repair: it recursively captures src/test/java and any unrelated
    # Java fixtures. Only configure a narrow, common nonstandard source root.
    # Root-level Java remains a detectable build-layout failure (the compile
    # gate's zero-class safety net) for explicit plan/model recovery.
    top_level_roots = {path.split("/", 1)[0] for path in relevant if "/" in path}
    if len(top_level_roots) != 1:
        return None
    source_root = next(iter(top_level_roots))
    if source_root in ("", ".", "..") or os.path.isabs(source_root):
        return None

    # Real live incident, same day this widening itself first shipped: when
    # worktree isolation is unavailable (e.g. create_git_worktree() fell back
    # to the real, unisolated workspace), this insertion lands directly in
    # the persistent, often-untracked pom.xml - which then gets synced into a
    # LATER milestone's fresh worktree as ordinary "existing content" the
    # Developer is told to preserve, with nothing explaining what it is or
    # that Quality Gates reapplies it automatically every attempt regardless.
    # A later milestone's Developer, confused by an unexplained non-standard
    # element, tried to imitate/extend it and produced malformed XML,
    # burning that milestone's entire retry budget on a self-inflicted
    # structural-corruption failure. The comment markers make this
    # self-explanatory wherever the file's raw content is later shown,
    # without needing every context-building call site to know about it.
    source_dir_block = (
        "<!-- Kriya: auto-managed by Quality Gates, reapplied automatically "
        "on every attempt when needed - do not duplicate, edit, or remove "
        "this element. -->\n"
        f"<sourceDirectory>${{project.basedir}}/{source_root}</sourceDirectory>"
    )
    if "<build>" in pom_content:
        new_content = pom_content.replace("<build>", f"<build>\n{source_dir_block}", 1)
    elif "</project>" in pom_content:
        new_content = pom_content.replace(
            "</project>", f"<build>\n{source_dir_block}\n</build>\n</project>", 1,
        )
    else:
        return None

    exclude_names = [".kriya"]
    if skills_relpath:
        normalized_skills = skills_relpath.replace("\\", "/").strip("/")
        if normalized_skills and not normalized_skills.startswith(".."):
            exclude_names.append(normalized_skills)

    plugin_span = _find_plugin_configuration_span(new_content, "maven-compiler-plugin")
    if plugin_span:
        block_start, block_end, has_configuration = plugin_span
        exclude_block = "<excludes>" + "".join(
            f"<exclude>{name}/**</exclude>" for name in exclude_names
        ) + "</excludes>"
        if has_configuration:
            config_idx = new_content.index("<configuration>", block_start, block_end)
            insert_at = config_idx + len("<configuration>")
            new_content = new_content[:insert_at] + f"\n{exclude_block}" + new_content[insert_at:]
        else:
            artifact_marker = "<artifactId>maven-compiler-plugin</artifactId>"
            insert_at = new_content.index(artifact_marker, block_start, block_end) + len(artifact_marker)
            new_content = (
                new_content[:insert_at]
                + f"\n<configuration>{exclude_block}</configuration>"
                + new_content[insert_at:]
            )
    return new_content


_EXEC_MAIN_CLASS_PROPERTY_RE = re.compile(r"(<exec\.mainClass>)([^<]*)(</exec\.mainClass>)")


def correct_exec_main_class_property(pom_content: str, java_main_classes: Dict[str, str]) -> Optional[str]:
    """Deterministically corrects pom.xml's <exec.mainClass> property when it
    doesn't match the real class Kriya actually generated.

    Found live, 2026-08-22 (ignite_qpid_protocol): every active skill's own
    example pom.xml (skills/ignite-java17/examples/pom.xml,
    skills/qpid/examples/pom.xml, skills/activemq-artemis/examples/pom.xml)
    sets a concrete, plausible-looking default for this property -
    `<exec.mainClass>com.example.App</exec.mainClass>` and siblings - meant as
    illustration, but with nothing marking it as a placeholder rather than a
    real value. The skill's own rule text correctly warns against a
    HARDCODED ARGUMENT ("never a hardcoded literal class name - use
    ${exec.mainClass}"), and the Developer follows that rule faithfully - the
    exec:exec <argument> element genuinely is ${exec.mainClass}, not a
    literal. But the PROPERTY'S OWN DEFAULT VALUE is a separate, unguarded
    copy risk the rule text never addresses: every class Kriya has generated
    all day lives in the DEFAULT package (no `com.example` wrapper, matching
    Protocol.java/ProtocolParser.java/App.java's own established layout), so
    a Developer that copies the example's `com.example.App` value verbatim
    produces a pom.xml where ${exec.mainClass} correctly resolves to
    "com.example.App" - a class that was never written. `mvn exec:exec` then
    fails at RUNTIME (compile succeeds - this property has no bearing on
    what compiles) with "Could not find or load main class App" /
    ClassNotFoundException, reproducing this exact live incident's final
    failure byte-for-byte.

    This is the same "don't trust an LLM's guess at a concrete generated-
    artifact reference when Kriya can already compute ground truth for it
    deterministically" principle as ground_java_entrypoint_in_no_build_file_
    projects() (which already does this for the NO-pom.xml case) - extended
    to the case that function explicitly declines to touch (a real pom.xml
    already exists). java_main_classes is the same {filepath: class_name}
    map that function's own caller already builds via
    kriya.analyzer.graph.DependencyGraph.find_java_main_class().

    Deliberately conservative, matching this whole session's established
    safe-degrade posture: no-op if pom_content has no <exec.mainClass>
    property at all (this mechanism isn't in play), or if
    len(java_main_classes) != 1 (zero real entrypoints, or a genuinely
    ambiguous multi-entrypoint project - this function has no evidence to
    guess which one confidently, same as its sibling function's own
    len != 1 case)."""
    match = _EXEC_MAIN_CLASS_PROPERTY_RE.search(pom_content)
    if not match:
        return None
    if len(java_main_classes) != 1:
        return None
    real_class = next(iter(java_main_classes.values()))
    if match.group(2).strip() == real_class:
        return None
    return (
        pom_content[:match.start()]
        + match.group(1) + real_class + match.group(3)
        + pom_content[match.end():]
    )


# JAVA-ENTRYPOINT-IDENTITY-001 (Stage C run c1, 20261119T101125-d5e300d1): the four answers to "does the Maven-configured application
# entry point name the application's real main class?".
ENTRYPOINT_VERIFIED = "VERIFIED"        # the configured fully qualified name is exactly the name of a real main class
ENTRYPOINT_PENDING = "PENDING"          # an entry point is configured and no main class exists yet (a later unit may still write it)
ENTRYPOINT_MISMATCH = "MISMATCH"        # real main classes exist, and the configured fully qualified name is none of them
ENTRYPOINT_UNVERIFIED = "UNVERIFIED"    # not decidable from static text: never a pass, never a failure


@dataclass(frozen=True)
class EntrypointIdentity:
    """What ``exec_main_class_identity`` found. ``configured`` is the ``<exec.mainClass>`` value. VERIFIED: ``actual`` is the matching
    main class and ``source_file`` the file that declares it. MISMATCH: ``actual`` and ``source_file`` are the real main class(es)
    (package declaration plus top-level type name) and the file(s) declaring them, each sorted and joined by ", " when there are
    several; ``main_class_count`` says how many."""

    status: str
    configured: Optional[str] = None
    actual: Optional[str] = None
    source_file: Optional[str] = None
    reason: str = ""
    main_class_count: int = 0

    def actual_description(self) -> str:
        """The real main class(es) of a MISMATCH, as a clause for a message."""
        if self.main_class_count > 1:
            return (f"none of the application's {self.main_class_count} classes with a main method has that name "
                    f"({self.actual}; declared in {self.source_file})")
        return f"the application's only class with a main method is {self.actual!r} (declared in {self.source_file})"


def exec_main_class_identity(pom_content: str, java_main_classes: Dict[str, str]) -> EntrypointIdentity:
    """Compares pom.xml's ``<exec.mainClass>`` property with the application's real main class. Pure: nothing is read or written.

    The check-only form of ``correct_exec_main_class_property`` above, over the same two facts: the same property (the same pattern) and
    the same {file: fully qualified main class} map (kriya.analyzer.graph.DependencyGraph.find_java_main_class: package declaration plus the
    one top-level type that has a real main method; a file name alone decides nothing). Run c1, MEASURED: s1 wrote
    ``<exec.mainClass>com.example.ProtocolApplication</exec.mainClass>`` before any class existed, s5 wrote ``ProtocolApplication`` in the
    default package without writing the pom, and the correction above runs only for a unit that wrote the pom, so nothing compared them.

    No package convention is assumed and nothing is preferred: the two names are equal or they are not. Whatever cannot be decided from
    the text is UNVERIFIED and never VERIFIED: no ``<exec.mainClass>`` property, more than one, an empty value, a value that is itself a
    property reference. Several real main classes are not a reason to give up: an explicit configured name either is one of them
    (VERIFIED) or is none of them (MISMATCH); which one was "intended" is never guessed."""
    properties = _EXEC_MAIN_CLASS_PROPERTY_RE.findall(pom_content)
    if len(properties) != 1:
        return EntrypointIdentity(ENTRYPOINT_UNVERIFIED, reason=(
            "pom.xml sets no <exec.mainClass> property" if not properties else "pom.xml sets <exec.mainClass> more than once"))
    configured = properties[0][1].strip()
    if not configured or "${" in configured:
        return EntrypointIdentity(ENTRYPOINT_UNVERIFIED, configured=configured or None, reason="<exec.mainClass> is empty or is itself a property reference")
    if not java_main_classes:
        return EntrypointIdentity(ENTRYPOINT_PENDING, configured=configured, reason="no class with a main method exists yet")
    count = len(java_main_classes)
    declaring = sorted(path for path, name in java_main_classes.items() if name == configured)
    if declaring:
        return EntrypointIdentity(ENTRYPOINT_VERIFIED, configured=configured, actual=configured, source_file=declaring[0], main_class_count=count)
    return EntrypointIdentity(
        ENTRYPOINT_MISMATCH, configured=configured, actual=", ".join(sorted(set(java_main_classes.values()))),
        source_file=", ".join(sorted(java_main_classes)), main_class_count=count,
        reason="the configured entry point is not a main class of the application")


def downgrade_ungrounded_goal_explicit_commands(judgment: Dict[str, Any], goal: str) -> Dict[str, Any]:
    """Independent brutal review finding #2 (2026-08-15): RunVerifierAgent.judge()
    self-reports command_source ("goal_explicit" vs "inferred") in the same
    untrusted JSON response as everything else, with nothing anywhere checking
    that a "goal_explicit" claim is actually grounded in the goal text - and
    attempt.py's human-in-the-loop approval gate only fires for "inferred". A
    model that mislabels a guessed command as goal_explicit (confusion, or a
    goal/design/RAG-influenced response) skips the one safety check that
    exists, even in strict human-in-the-loop mode, for a command about to be
    executed via subprocess (kriya/tools/sandbox.py's own docstring: env
    allowlist + best-effort resource limits, NOT a hard sandbox boundary - see
    that module for why this self-report is functionally the only real gate).

    This is the same "never trust an LLM claim without an independent,
    deterministic check" pattern already used elsewhere in this codebase
    (grade()'s likely_files validated against known_files; check_skill_
    conflicts()'s index bounds-checking) - not a new design, closing a gap in
    an existing one. judge()'s own system prompt already tells the model
    "extract that exact command" when the goal states one explicitly - so by
    construction, a genuinely goal_explicit command's executable should
    already appear in the goal text. If it doesn't, don't trust the label:
    downgrade to "inferred" so the existing approval gate actually fires,
    rather than adding a second, parallel enforcement mechanism.

    Deliberately conservative in a specific, considered direction: checks
    ONLY the executable (command[0]'s basename, case-insensitive substring of
    the goal text) - not the full command line or arguments, which a model
    may reasonably expand/complete even for a genuinely goal-stated case
    (e.g. Kriya's own -e/mainClass corrections happen AFTER this check, and
    were never part of what the goal itself stated). A stricter full-command
    match would produce more false positives (a legitimate goal_explicit
    command incorrectly downgraded) for comparatively little extra safety.
    Accepts a real, known false-positive class in exchange (e.g. a goal
    saying "run using Maven" rather than naming "mvn" literally would fail
    this check) - deliberately chosen: the failure mode of a false positive
    here is an extra approval prompt for a command that was actually fine,
    a safe, cheap degrade; the failure mode of a false negative is the
    actual security-relevant gap this exists to close. When in doubt, this
    always resolves toward MORE approval-gating, never less.

    For a multi-command sequence, ALL commands must have a grounded
    executable for the sequence to stay goal_explicit - one ungrounded
    command downgrades the whole sequence (same "AND semantics, one failure
    invalidates the whole thing" pattern already used by
    extract_contract_verdict() for a multi-step FAIL). judgment/goal are
    never mutated - returns a new dict (shallow-copied) when a downgrade is
    needed, the original object unchanged otherwise."""
    if judgment.get("command_source") != "goal_explicit":
        return judgment
    run_commands = judgment.get("run_commands") or []
    goal_lower = goal.lower()
    for cmd in run_commands:
        if not cmd:
            continue
        executable = os.path.basename(cmd[0]).lower()
        if executable and executable not in goal_lower:
            logger.info(
                f"Run-verification judgment claimed command_source=goal_explicit, but "
                f"'{executable}' (from {cmd}) doesn't appear anywhere in the goal text - "
                "not trusting the label; downgrading to 'inferred' so the human-in-the-loop "
                "approval gate applies."
            )
            corrected = dict(judgment)
            corrected["command_source"] = "inferred"
            return corrected
    return judgment


# JPMS module-system flags a skill's own rules.txt may document as mandatory
# for a specific library's JVM startup (e.g. skills/ignite-java17/rules.txt:
# "Always add the mandatory --add-opens flags..."). Deliberately a closed set
# of the SAME flag families judge()'s own system prompt already treats as
# load-bearing for the Maven exec:exec-vs-exec:java distinction - not a
# general "extract any CLI-flag-shaped token" scanner.
_JVM_MODULE_FLAG_RE = re.compile(r"--(?:add-opens|add-exports|illegal-access)=\S+")


def extract_jvm_module_flags(skills_prompt: str) -> List[str]:
    """Deterministically pulls real, already-verified JVM module-system flags
    (--add-opens/--add-exports/--illegal-access) out of the active skills'
    OWN rules text, in the order they appear, deduplicated. Built for the same
    gap ground_java_entrypoint_in_no_build_file_projects() (below) closes: a
    bare (non-Maven) `java` invocation for a no-pom.xml project has no
    mechanism today for picking up flags a skill documents as mandatory
    (skills/ignite-java17/rules.txt: "Always add the mandatory --add-opens
    flags..." - written with Maven's exec:exec <argument> list in mind, since
    that was the only invocation shape ever exercised before this fix, but
    the underlying JVM-startup requirement is identical for a bare `java`
    call). Reuses the SAME trusted rules text already fed to the Developer
    agent when generating code - not a new trust boundary, just reading it
    for a different purpose. Never asks an LLM to reproduce these from
    memory: skills/ignite-java17/rules.txt alone lists over 25 individual
    flags verbatim - free-text reproduction of a list that size is exactly
    the class of positive, multi-part instruction this session's own
    findings already showed local models don't reliably get right, even when
    told to."""
    if not skills_prompt:
        return []
    seen: Dict[str, None] = {}
    for match in _JVM_MODULE_FLAG_RE.finditer(skills_prompt):
        seen.setdefault(match.group(0), None)
    return list(seen.keys())


def _correct_java_entrypoint_qualification(
    run_commands: Optional[List[List[str]]],
    java_main_classes: Dict[str, str],
) -> Optional[List[List[str]]]:
    """Corrects a `java <ClassName>` invocation's class-name TOKEN to its real
    fully-qualified form when it matches exactly one known entrypoint's
    simple name - without picking WHICH entrypoint runs (that ambiguous
    choice stays the model's own, unchanged, same as before this function
    existed).

    Found live, 2026-08-25 (protocol_encoder_java): two files each had a real
    main() method (Protocol.java's own self-test main(), ProtocolMain.java's
    demo main()), so the caller's own `len(java_main_classes) != 1` branch
    correctly declined to pick one - but previously just returned the
    model's raw guess completely unchanged. RunVerifierAgent.judge()'s own
    system prompt explicitly instructs "the bare class name only, no path"
    (kriya/agents/agent.py), which is flatly wrong for a class declared
    inside a package: `java ProtocolMain` (bare) fails with
    `NoClassDefFoundError: com/example/protocol/ProtocolMain (wrong name:
    ProtocolMain)` - Java requires the FULLY QUALIFIED name (`java
    com.example.protocol.ProtocolMain`) to run a packaged class from outside
    it. The model reliably repeats this exact wrong guess on retry (the
    live run's own self-correction micro-loop re-inferred and got the
    identical wrong command again) because the underlying INSTRUCTION, not
    sampling noise, is what's wrong - a case for a deterministic fix, not
    another prompt patch, matching this whole module's own established
    pattern (see this function's sibling below).

    Builds a simple-name -> FQCN map from every known entrypoint (a name
    that maps to two DIFFERENT FQCNs - e.g. two same-named classes in
    different packages - is dropped from the map entirely rather than
    guessed at). Only the FIRST token in a `java` command matching a mapped
    simple name is rewritten (the entrypoint class token appears once; a
    later token that happens to coincidentally match, e.g. a CLI argument
    value, is a program argument and must never be touched)."""
    if not run_commands:
        return run_commands
    simple_to_fqcn: Dict[str, str] = {}
    ambiguous_simple_names = set()
    for fqcn in java_main_classes.values():
        simple = fqcn.rsplit(".", 1)[-1]
        if simple in simple_to_fqcn and simple_to_fqcn[simple] != fqcn:
            ambiguous_simple_names.add(simple)
        else:
            simple_to_fqcn[simple] = fqcn
    for simple in ambiguous_simple_names:
        simple_to_fqcn.pop(simple, None)
    if not simple_to_fqcn:
        return run_commands
    corrected: List[List[str]] = []
    for cmd in run_commands:
        if not cmd or cmd[0] != "java":
            corrected.append(cmd)
            continue
        new_cmd = list(cmd)
        for i in range(1, len(new_cmd)):
            if new_cmd[i] in simple_to_fqcn:
                new_cmd[i] = simple_to_fqcn[new_cmd[i]]
                break
        corrected.append(new_cmd)
    return corrected


def ground_java_entrypoint_in_no_build_file_projects(
    run_commands: Optional[List[List[str]]],
    command_source: str,
    files_written: List[str],
    java_main_classes: Dict[str, str],
    jvm_module_flags: List[str],
    build_file_content: Optional[str],
    *,
    prefer_grounded_runtime: bool = False,
) -> Optional[List[List[str]]]:
    """Deterministically replaces RunVerifierAgent.judge()'s command-
    construction guess with a real compile+run sequence for a Java project
    with NO pom.xml/build.gradle - the shape that has zero deterministic
    compile/test grounding today (PolymorphicValidator's stack detection is
    Maven/Gradle-marker-only). Found live, 2026-08-21 (ignite_qpid_protocol
    milestone 3/4): three consecutive same-day prompt-level patches to
    judge() (established_files visibility, an explicit "no Maven" statement,
    a javac-prepend backstop) each fixed exactly what they targeted and
    surfaced the next gap underneath, because the underlying task - "which
    files to compile, what the entrypoint class is" - is mechanically
    answerable and should never have been a free-form LLM guess in the first
    place. This removes the guess entirely for the unambiguous case.

    java_main_classes is the caller's own precomputed {filepath: class_name}
    map (via kriya.analyzer.graph.DependencyGraph.find_java_main_class()),
    scoped to exactly the files Kriya has tracked as written this run
    (files_written - already the established_files-inclusive union, so a
    file compiled by an earlier milestone is covered automatically with no
    extra plumbing here). Deliberately takes the map as input rather than
    file contents directly, keeping this function pure/trivially testable
    and the DependencyGraph/file-I/O coupling in the caller (attempt.py),
    matching this module's own existing separation (this function is a
    sibling to _resolve_run_command()/downgrade_ungrounded_goal_explicit_
    commands() above - "correct judge()'s raw guess against real evidence" -
    not a file-reading utility).

    Returns run_commands UNCHANGED (a pure no-op) for every case this can't
    confidently resolve, matching this whole session's established safe-
    degrade posture - never a wrong override:
    - build_file_content given (a real pom.xml exists - Maven already has
      full deterministic grounding via PolymorphicValidator + this module's
      own exec:exec/exec:java/mainClass corrections; untouched), unless the
      caller explicitly sets prefer_grounded_runtime for a verification-only
      subtask. That path already has grounded source/main-class evidence and
      must not let an inferred build-plugin command outrank it.
    - command_source == "goal_explicit" - a goal-stated command is
      authoritative and must never be silently replaced.
    - len(java_main_classes) > 1 - a genuinely ambiguous case, e.g. a later
      milestone adds a second entrypoint - picking one would be a guess this
      function has no evidence to make confidently; falls back to judge()'s
      own existing (already-hardened with the "no Maven" prompt instruction
      and javac-prepend backstop) reasoning instead.

    Returns None - a distinct signal from "unchanged", meaning the caller
    should force should_run to False rather than execute anything - when
    len(java_main_classes) == 0 AND the guessed commands actually try to
    invoke a `java <SomeClass>`: zero of files_written has a real main()
    method, so ANY class name in that position is provably fabricated, not
    merely unverified. Found live, 2026-08-22 (ignite_qpid_protocol
    milestone 2/5, a pure Protocol/ProtocolParser library milestone with no
    entrypoint at all): judge() decided should_run=True anyway and
    hallucinated `java ProtocolParserTest` - a JUnit-style test class name
    that was never generated (the goal never asked for a test file). The
    existing "invalidate the cached judgment and re-infer" self-correction
    (kriya/workflow/attempt.py, run_command_targets_missing_entrypoint) only
    fires AFTER a failed execution, and even then re-guessed the identical
    wrong class name on the next attempt - the model doesn't have new
    evidence to guess differently with, so nothing forces it to converge.
    Meanwhile the retry loop burned 5 attempts re-editing ProtocolParser.java
    chasing this phantom failure (the Developer's own fix-analysis correctly
    said each time "this file needs no change, the problem is the missing
    test class" - but the loop kept retrying anyway), corrupting the file by
    attempt 8. This is the SAME "don't trust an LLM's guess at a concrete
    generated-artifact reference when Kriya can already compute ground truth
    for it deterministically" principle the len==1 substitution below already
    applies - extended to the symmetric zero-match case: substitute when
    unambiguous, refuse-to-run when provably nonexistent, only ever fall back
    to the model's own guess in the genuinely ambiguous middle (len > 1).

    When it DOES activate: compiles every .java file in files_written;
    verification-only build-file override excludes test-source trees and
    recognized test files, whose framework dependencies do not belong on raw
    javac's classpath,
    together (not just the entrypoint - a multi-file program needs its real
    dependencies compiled in the SAME javac invocation), preserves any CLI
    ARGUMENTS judge()'s own guess already appended after its (possibly
    wrong) class name in a ["java", ...]-shaped command - real semantic
    reasoning about what a goal's CLI needs (e.g. "add"/"list" sequences)
    that this function has no way to derive on its own and shouldn't
    discard - and applies jvm_module_flags (extract_jvm_module_flags() above)
    between "java" and the class name on every invocation, since a flag a
    library's skill documents as mandatory is required regardless of which
    arguments follow it."""
    if (build_file_content and not prefer_grounded_runtime) or command_source == "goal_explicit":
        return run_commands
    def _verification_production_java_file(filepath: str) -> bool:
        normalized = filepath.replace("\\", "/").lstrip("./")
        return not (
            normalized.startswith(("src/test/", "test/", "tests/"))
            or "/src/test/" in normalized
            or is_runnable_test_file(filepath)
        )

    if len(java_main_classes) == 0:
        if any(cmd and cmd[0] == "java" for cmd in (run_commands or [])):
            return None
        return run_commands
    if len(java_main_classes) != 1:
        # Genuinely ambiguous WHICH class should run (2+ real main() methods -
        # e.g. one file's own self-test main() plus another file's demo
        # main()) - that choice correctly stays the model's own, unchanged
        # from before this branch existed. But whichever class name the model
        # DID choose can still be QUALIFICATION-corrected deterministically:
        # see _correct_java_entrypoint_qualification()'s own docstring for
        # the real live bug this closes.
        corrected = _correct_java_entrypoint_qualification(run_commands, java_main_classes)
        runtime_classes_dir = ".kriya/runtime-verification/classes"
        compile_files = sorted(
            f for f in files_written
            if f.endswith(".java") and not (
                prefer_grounded_runtime and not _verification_production_java_file(f)
            )
        )
        known_fqcns = set(java_main_classes.values())
        invocations: List[List[str]] = []
        for command in corrected or []:
            if not command or command[0] != "java":
                continue
            for index, token in enumerate(command[1:], start=1):
                if token in known_fqcns:
                    invocations.append(build_grounded_java_launch_command(
                        token, list(command[index + 1:]), runtime_classes_dir,
                        jvm_module_flags,
                    ))
                    break
        if compile_files and invocations:
            return [["javac", "-d", runtime_classes_dir] + compile_files] + invocations
        return corrected
    entrypoint_class = next(iter(java_main_classes.values()))
    compile_files = sorted(
        f for f in files_written
        if f.endswith(".java") and not (
            prefer_grounded_runtime and not _verification_production_java_file(f)
        )
    )
    if not compile_files:
        return run_commands

    # Whatever the model's own guess appended AFTER its class name (real
    # semantic reasoning about CLI arguments this function has no way to
    # derive on its own) is preserved - located by finding wherever the
    # REAL entrypoint class name (fully-qualified or simple) appears as its
    # own token in the model's guessed command, not by a fixed position.
    # A fixed "args start at index 2" assumption would misfire on exactly
    # the observed live shape ["java", "-cp", "target/classes:$(mvn ...)",
    # "App"] - the class name sits at index 3 there, not 1, and everything
    # before it (a garbage classpath guess for a project with no build
    # system to resolve one) must be discarded, not preserved as if it were
    # a program argument.
    simple_name = entrypoint_class.rsplit(".", 1)[-1]
    invocations: List[List[str]] = []
    for cmd in (run_commands or []):
        if cmd and cmd[0] == "java":
            extra_args: List[str] = []
            for i, tok in enumerate(cmd[1:], start=1):
                if tok in (entrypoint_class, simple_name):
                    extra_args = list(cmd[i + 1:])
                    break
            invocations.append(extra_args)
        elif prefer_grounded_runtime and cmd and cmd[0] in ("mvn", "mvnw", "./mvnw"):
            for token in cmd[1:]:
                if token.startswith("-Dexec.args="):
                    try:
                        invocations.append(shlex.split(token.split("=", 1)[1]))
                    except ValueError:
                        # A malformed model-inferred argument string is not safe
                        # evidence to reconstruct. The runtime contract can still
                        # supply its grounded input below.
                        pass
                    break
    if not invocations:
        invocations = [[]]

    runtime_classes_dir = ".kriya/runtime-verification/classes"
    return [["javac", "-d", runtime_classes_dir] + compile_files] + [
        build_grounded_java_launch_command(
            entrypoint_class, extra_args, runtime_classes_dir, jvm_module_flags,
        )
        for extra_args in invocations
    ]


def build_grounded_java_launch_command(
    entrypoint_class: str,
    argv: List[str],
    classes_dir: str = ".kriya/runtime-verification/classes",
    jvm_module_flags: Optional[List[str]] = None,
) -> List[str]:
    """Build the canonical Java application launch used by every verifier.

    Keeping this tiny constructor beside the entrypoint resolver prevents a
    generated test from defining a second, unrelated classpath policy.  The
    caller remains responsible for compiling into ``classes_dir``.
    """
    return [
        "java", "-cp", classes_dir,
        *(jvm_module_flags or []), entrypoint_class, *argv,
    ]


_PYTHON_INTERPRETER_BASENAME_RE = re.compile(r"^python[23]?(?:\.\d+)?$")


def _is_python_interpreter_token(token: str) -> bool:
    """True for a bare 'python'/'python3'/'python3.11' token OR Kriya's own
    sys.executable - the same interpreter-token shapes _substitute_python_
    interpreter() (kriya/tools/validate.py) already recognizes, matched by
    BASENAME rather than an exact-string set so a venv-qualified interpreter
    (.venv/bin/python, /usr/bin/python3) is recognized too - an exact-match
    set would silently skip grounding for any interpreter spelled slightly
    differently than the three literal strings, leaving the bare-script bug
    fully reachable through them."""
    basename = os.path.basename(token)
    return bool(_PYTHON_INTERPRETER_BASENAME_RE.match(basename)) or token == sys.executable


def python_file_is_runnable_script(content: str) -> bool:
    """Deterministically detects whether a Python file has REAL, observable
    behavior when executed directly via `python <path>` - the Python sibling
    of DependencyGraph.find_java_main_class()'s own real-main()-method
    detection for Java, but grounded in Python's own semantics rather than a
    literal transliteration of Java's: unlike Java, Python has no required
    entrypoint construct at all - ANY top-level statement runs when the file
    is executed directly, with or without an `if __name__ == "__main__":`
    guard (that guard only matters for distinguishing "also importable as a
    library" from "runs unconditionally," never for "is runnable" itself).

    An EARLIER version of this function required the literal guard text -
    wrong, found live by this repository's own independent pytest run
    (2026-09-14): 20 real test failures, every one against a fixture whose
    generated app.py was a single bare `print(...)` statement with no guard
    at all - an extremely common, completely legitimate Python script shape
    that the guard-only check incorrectly classified as "no entrypoint,"
    silently forcing should_run=False and skipping runtime verification
    entirely for a goal that explicitly needed it run.

    Parses the file's AST and returns True iff `tree.body` (top-level
    statements only, never nested inside a function/class) contains any
    statement that is NOT a definition/import/module-docstring/simple
    constant-assignment - i.e. any statement that would actually DO
    something observable when the module runs (a bare expression/call
    like `print(...)`, an `if`/`for`/`while`/`with`/`try`, or the
    `__main__` guard itself, which is just a specific `if` statement and
    needs no separate detection path). A file containing ONLY def/class/
    import statements (plus an optional leading docstring and simple
    dunder/constant assignments) is genuinely a pure library - running it
    directly produces no observable behavior at all, which IS "no runnable
    entrypoint," not merely "no guard." Any parse failure degrades to
    False - never guess a broken/unparseable file is runnable."""
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        return False
    for index, node in enumerate(tree.body):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom)):
            continue
        if (
            index == 0 and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
        ):
            continue  # module docstring
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue  # a plain constant/variable definition - still library-shaped, no side effect
        return True
    return False


def python_target_path_is_test_shaped(rel_path: str) -> bool:
    """VER-005 implementation (2026-09-13): beyond is_runnable_test_file()'s
    own filename-convention regex, a file living anywhere under a real
    tests/test directory segment is verifier-test-shaped even when its own
    basename doesn't match the naming convention (e.g. tests/fixtures.py,
    tests/helpers.py) - Task 3's "consider the tests/ hierarchy, not only
    filename regexes." Neither signal alone is a complete test-artifact
    detector; this function is the single, reused place both signals are
    combined, so every caller that needs to know "is this a test artifact,
    never a runtime application target" asks the same question the same
    way."""
    norm = (rel_path or "").replace("\\", "/").lstrip("./")
    if is_runnable_test_file(norm):
        return True
    parent_dirs = norm.split("/")[:-1]
    return any(part.lower() in ("test", "tests") for part in parent_dirs)


def _python_dotted_module_to_path(module: str) -> str:
    return module.replace(".", "/") + ".py"


def _extract_python_command_target(cmd: List[str]) -> Optional[Tuple[int, str, bool]]:
    """Structural-only: locates the argv token (or, for a `-m` invocation,
    the dotted module name converted to its file-path shape) that WOULD be
    the target of a python-interpreter command - independent of whether it
    corresponds to a real repository file. Returns
    (index_of_that_token, workspace-relative-path-shaped string, is_module_
    form) or None when cmd isn't a python-interpreter invocation at all, or
    names nothing file-shaped (`python -c "..."` inline code, or a bare
    `python`/`python -m` with no argument).

    Deliberately handles the bare-script (`["python", "tests/test_x.py"]`)
    and module (`["python", "-m", "tests.test_x"]`) shapes identically -
    RunVerifierAgent.judge()'s own system prompt never asks it to use `-m`
    today, but nothing prevents a future/creative model response from doing
    so, and a test MODULE run this way is exactly the same invariant
    violation as a test FILE run as a bare script. Whether the resolved
    path/module actually exists as a real repository file is a SEPARATE
    question this function does not answer (see ground_python_runtime_
    target()'s own grounding check below) - `python -m http.server` or
    `python -m some_installed_package` name a real, legitimate stdlib/
    third-party module that is never a repository file at all, and this
    function alone cannot and must not distinguish that case from a
    genuine (broken) repository-module reference; callers needing that
    distinction check the returned path against real repository facts."""
    if not cmd or not _is_python_interpreter_token(cmd[0]):
        return None
    i = 1
    while i < len(cmd):
        tok = cmd[i]
        if tok == "-m":
            if i + 1 >= len(cmd) or not cmd[i + 1]:
                return None
            return i + 1, _python_dotted_module_to_path(cmd[i + 1]), True
        if tok == "-c":
            return None
        if tok.startswith("-"):
            i += 1
            continue
        return i, tok.replace("\\", "/").lstrip("./"), False
    return None


def python_command_targets_test_path(cmd: List[str]) -> bool:
    """True when a python-interpreter command's own target (bare-script or
    `-m` form, existing or not) is test-shaped - used to reject a test
    artifact from ever being launched as a MANAGED_SERVICE (a long-running
    application/daemon), where no deterministic substitute target exists to
    fall back to (unlike the FINITE_COMMAND path's own ground_python_
    runtime_target(), a service has no safe "run this other real file
    instead" substitution - the only safe action is refusing to start it at
    all, at the same pre-process-launch admission-check boundary
    _validate_and_convert_managed_service_contract already enforces every
    other managed_service field at, kriya/workflow/attempt.py)."""
    extraction = _extract_python_command_target(cmd)
    if extraction is None:
        return False
    return python_target_path_is_test_shaped(extraction[1])


def _grounded_python_invocation(
    rel_path: str,
    package_dirs: FrozenSet[str],
    leading_args: List[str],
    trailing_args: List[str],
    interpreter: str,
) -> List[str]:
    """Deterministic Python invocation-POLICY decision (Task 4): a grounded
    target is run as a MODULE (`python -m pkg.sub.mod`) rather than a bare
    script (`python pkg/sub/mod.py`) whenever every directory from the
    workspace root down to (but not including) the target file is a real
    Python package (contains __init__.py) - exactly the condition under
    which Python's own `-m` machinery puts the CURRENT WORKING DIRECTORY on
    sys.path[0] instead of the script's own containing directory, which is
    the root-cause mechanism the VER-005 E4 campaign traced
    (docs/assurance/KRIYA_VER005_RECV002_LIVE_EVIDENCE.md): a bare `python
    <path>` invocation only ever puts the SCRIPT's own directory on
    sys.path[0], never the repository root, so a script that imports a
    sibling top-level package fails with ModuleNotFoundError regardless of
    candidate correctness. cwd is already always the workspace root
    (PolymorphicValidator.run_app_sequence/run_app both hardcode
    cwd=self.workspace_path) - this function relies on that existing,
    unchanged invariant rather than introducing a second one.

    A workspace-root script (no directory component) or a script under a
    directory with no __init__.py anywhere in its chain is NOT converted -
    bare `python <path>` from the workspace root is already correct for
    that shape and must not change (zero behavior change for the common
    flat-script/single-package case)."""
    if "/" in rel_path:
        dirs = rel_path.rsplit("/", 1)[0].split("/")
        module_name = rel_path.rsplit("/", 1)[1]
        if module_name.endswith(".py"):
            module_name = module_name[:-3]
        if module_name and all(
            "/".join(dirs[:i]) in package_dirs for i in range(1, len(dirs) + 1)
        ):
            module = ".".join(dirs + [module_name])
            return [interpreter] + leading_args + ["-m", module] + trailing_args
    return [interpreter] + leading_args + [rel_path] + trailing_args


def ground_python_runtime_target(
    run_commands: Optional[List[List[str]]],
    command_source: str,
    all_python_files: FrozenSet[str],
    package_dirs: FrozenSet[str],
    entrypoint_files: List[str],
) -> Optional[List[List[str]]]:
    """VER-005 implementation (2026-09-13) - the Python sibling of
    ground_java_entrypoint_in_no_build_file_projects() above: deterministically
    validates and, where possible, corrects RunVerifierAgent.judge()'s own
    Python run-command guess against REAL repository evidence, instead of
    trusting it. Built for the exact E4 live defect this risk's own campaign
    reproduced twice (docs/assurance/KRIYA_VER005_RECV002_LIVE_EVIDENCE.md):
    judge() selected a test file (tests/test_email_rules.py) as a
    finite_command runtime-verification target for a pure-library goal with
    no runnable entrypoint at all - contrary to its own system prompt's
    explicit instruction - and Kriya executed it as a bare `python
    <test-file-path>` application command, which fails with
    ModuleNotFoundError against a sibling top-level package regardless of
    whether the candidate itself is correct. The prompt already told the
    model not to do this; that did not prevent the defect (Task 6) - this
    is the deterministic, POST-model-output enforcement layer the
    architectural rule requires (LLM verification intent -> deterministic
    target validation -> deterministic invocation policy -> controlled
    execution), applied the same way Java's own entrypoint grounding already
    is: a free-form LLM guess is never directly executed unchecked.

    all_python_files/package_dirs/entrypoint_files are REAL, REPOSITORY-WIDE
    facts the caller resolves fresh from disk every attempt (kriya/workflow/
    attempt.py's _build_python_runtime_grounding) - deliberately NOT scoped
    to this run's own state.all_files_written the way Java's java_main_
    classes map is, because Python entrypoint/package structure routinely
    PREDATES the current run entirely in a brownfield repository (a
    pre-existing top-level main.py never touched this attempt, a
    pre-existing validation/__init__.py from before Kriya ever ran) - VER-005
    is scoped to exactly this brownfield case, so scoping repository facts
    to run-local writes would silently reintroduce a false-negative version
    of the same defect (a genuinely valid, real, untouched entrypoint
    rejected as "nonexistent" because it wasn't written this attempt).

    Returns run_commands UNCHANGED for every case this correctly leaves
    alone:
    - command_source == "goal_explicit" - a goal-stated command is
      authoritative and must never be silently replaced (same rule Java's
      own grounding function applies).
    - A command whose target already resolves to a REAL, non-test,
      main()-guarded repository file - Kriya still applies the deterministic
      module-vs-script invocation-POLICY correction to it (Task 4), which is
      itself a no-op unless the bare-script form actually needs converting
      to `-m` form for correct sys.path resolution.
    - A command with no python-interpreter target at all (a Maven/`java`
      command, `python -c "..."` inline code, an already-`-m`-invoked
      stdlib/third-party module that doesn't correspond to any repository
      file - e.g. `python -m http.server` - out of scope: there is no
      repository file to validate, and rejecting a legitimate stdlib/
      third-party module invocation would be a false-positive regression).

    Returns a CORRECTED run_commands (never the original object) when a
    command's target is test-shaped, nonexistent, a directory, `__init__.py`,
    or a real non-test file with no main() guard, AND exactly ONE real
    grounded entrypoint exists elsewhere in the repository to substitute -
    "target rejected and a grounded runtime target used" (matches this
    task's own Task 8 acceptance shape).

    Returns None - a distinct signal from "unchanged", meaning the caller
    should force should_run to False (runtime verification genuinely not
    applicable) rather than execute anything - when a command's target is
    invalid AND there is not exactly one unambiguous real entrypoint to
    substitute (zero: a genuine library/no-runnable-target repository,
    exactly this campaign's own reproduced case; more than one: genuinely
    ambiguous which application should run, and Kriya never guesses which).
    Mirrors Java's own zero-match `None` sentinel exactly - one consistent
    meaning across both languages."""
    if not run_commands or command_source == "goal_explicit":
        return run_commands

    changed = False
    corrected: List[List[str]] = []
    for cmd in run_commands:
        extraction = _extract_python_command_target(cmd)
        if extraction is None:
            corrected.append(cmd)
            continue
        target_idx, rel_path, is_module = extraction
        is_test_shaped = python_target_path_is_test_shaped(rel_path)
        exists_in_repo = rel_path in all_python_files
        if is_module and not exists_in_repo and not is_test_shaped:
            # `-m` naming something that isn't a repository file at all AND
            # isn't test-shaped either (e.g. `python -m http.server`, a real
            # stdlib module) - nothing here to validate or correct against
            # repository facts; leave it alone (see docstring's own "out of
            # scope" case). A genuinely hallucinated repo-relative `-m`
            # reference (neither a real file nor test-shaped) is likewise
            # left alone here - indistinguishable from a legitimate stdlib/
            # third-party module without a package registry this function
            # doesn't have - and still fails safely via the EXISTING
            # ModuleNotFoundError infrastructure-failure classification
            # (kriya/workflow/acceptance.py) if actually executed, unchanged
            # from today's behavior.
            corrected.append(cmd)
            continue
        grounded = (
            not is_test_shaped
            and exists_in_repo
            and os.path.basename(rel_path) != "__init__.py"
            and rel_path in entrypoint_files
        )
        if grounded:
            if is_module:
                # Already correctly using -m form and resolves to a real,
                # non-test, main()-guarded file - nothing to correct.
                corrected.append(cmd)
                continue
            leading = list(cmd[1:target_idx])
            trailing = list(cmd[target_idx + 1:])
            new_cmd = _grounded_python_invocation(rel_path, package_dirs, leading, trailing, cmd[0])
            if new_cmd != cmd:
                changed = True
            corrected.append(new_cmd)
            continue
        # Invalid/rejectable target (test-shaped, nonexistent, a directory,
        # __init__.py, or a real file with no main() guard) - never executed
        # as-is regardless of which of those it is.
        changed = True
        if len(entrypoint_files) == 1:
            trailing = list(cmd[target_idx + 1:])
            corrected.append(
                _grounded_python_invocation(entrypoint_files[0], package_dirs, [], trailing, cmd[0])
            )
        else:
            return None
    if not changed:
        return run_commands
    return corrected


def _resolve_run_command(command: List[str], workspace_path: Optional[str] = None) -> List[str]:
    """Substitutes Kriya's own interpreter for a bare 'python' the Runtime
    Verification judge inferred, if 'python' isn't actually resolvable on PATH - a
    real, reproducible failure observed live: many systems (Homebrew installs,
    Debian/Ubuntu without python-is-python3) only ship 'python3', not a bare
    'python', and running Kriya without an activated venv means the subprocess's
    inherited PATH may not resolve 'python' either. Without this, subprocess.run
    raises FileNotFoundError immediately and the run never gets a chance to prove
    anything - all 4 retry attempts fail the same way regardless of the generated
    code's actual correctness. sys.executable is guaranteed to exist and be a valid
    interpreter, unlike a guessed command name."""
    if command and command[0] == "python" and shutil.which("python") is None:
        command = [sys.executable] + list(command[1:])
    # Force Maven's -e (full stack traces on failure) onto every runtime-verification
    # invocation, regardless of what the goal's own "Runnable via" text says. Confirmed
    # live: a goal-explicit command like "mvn -q compile exec:java ..." (many skills
    # recommend -q so System.out.println output isn't buried in build noise) makes any
    # runtime exception surface only as exec-maven-plugin's generic wrapper message
    # ("An exception occurred while executing the Java class... [Help 1] ... re-run
    # with -e to see the full stack trace") with the actual cause completely invisible -
    # -q suppresses it too. Every subsequent retry attempt then has zero diagnostic
    # signal to work from, and just guesses (observed burning an entire 5-attempt retry
    # budget re-editing pom.xml because that was the only plausible-looking target).
    # -e adds no output on a successful run, so this is safe to always apply.
    if command and os.path.basename(command[0]) == "mvn" and "-e" not in command:
        command = [command[0], "-e"] + list(command[1:])
    # Correct an exec:java/exec:exec goal mismatch against the actual pom.xml on
    # disk, when workspace_path is given. RunVerifierAgent.judge() only ever sees
    # the Architect's own already-minimized design text (just a file list by
    # convention - see extract_expected_files above), never the matched skill's
    # rules or the file actually written, so a goal needing exec:exec (JVM
    # startup flags, which exec:java can never apply - it runs inside Maven's
    # own already-started JVM) can get judged as exec:java anyway. A bare,
    # self-closing <classpath/> element inside exec-maven-plugin's <arguments>
    # list is exec:exec's own recognized placeholder for the resolved project
    # classpath - exec:java's "arguments" parameter is a plain String[] and
    # cannot parse that element at all, crashing immediately and identically on
    # every retry regardless of the generated code's correctness ("Cannot store
    # value into array: ... cannot cast ... to ... String", confirmed live).
    # The pom.xml itself is ground truth for which goal will actually work,
    # more reliable than hoping skill guidance survives intact through the
    # pipeline to judge(). Deliberately one-directional - only the confirmed,
    # observed failure (exec:java chosen against an exec:exec-shaped pom) is
    # corrected, not a speculative, unobserved reverse case.
    if workspace_path and command and os.path.basename(command[0]) == "mvn" and "exec:java" in command:
        pom_path = os.path.join(workspace_path, "pom.xml")
        try:
            with open(pom_path, "r", encoding="utf-8") as f:
                pom_content = f.read()
        except Exception:
            pom_content = ""
        if re.search(r"<classpath\s*/>", pom_content):
            command = [tok if tok != "exec:java" else "exec:exec" for tok in command]
    # Deterministically override exec:java's mainClass with ground truth from
    # the real generated source tree, rather than trusting whatever pom.xml
    # happens to say - see _resolve_maven_main_class's own docstring for the
    # two confirmed-live failure modes this closes (a completely missing
    # mainClass, and a stale one pointing at a class that was never actually
    # generated that attempt). -Dexec.mainClass on the command line takes
    # precedence over pom.xml's <configuration><mainClass> per exec-maven-
    # plugin's own documented user-property binding, so this is a safe,
    # additive override - never edits pom.xml itself, and is a no-op
    # (same value) on the common case where the pom's own mainClass was
    # already correct. Only applied when exactly one real entry point is
    # found (see the function's own docstring for why an ambiguous result
    # never guesses); exec:exec is deliberately out of scope here - its
    # main class is one positional element inside <arguments>, not a
    # separately overridable parameter the same way.
    if workspace_path and command and os.path.basename(command[0]) == "mvn" and "exec:java" in command:
        resolved_main_class = _resolve_maven_main_class(workspace_path)
        if resolved_main_class and not any(tok.startswith("-Dexec.mainClass=") for tok in command):
            command = list(command) + [f"-Dexec.mainClass={resolved_main_class}"]
    # Confirmed live (2026-08-04 eval harness batch): RunVerifierAgent.judge() can
    # infer a bare `rspec`/`rake` run command for a Ruby goal - these are Bundler-
    # installed executables, never on a bare system PATH, so the run fails
    # immediately with "No such file or directory: 'rspec'" regardless of whether
    # the generated code is correct. A Gemfile's presence is ground truth that this
    # project's gems are Bundler-managed - same class of correction as the mvn
    # exec:java/exec:exec fix above, just for a different toolchain.
    if (
        workspace_path and command and command[0] in ("rspec", "rake")
        and os.path.exists(os.path.join(workspace_path, "Gemfile"))
    ):
        command = ["bundle", "exec"] + list(command)
    # EFFECTIVE ARGV (owner ruling 2026-11-07, RUNTIME-APPROVED-ARGV-VS-EXECUTED-INTERPRETER-001): in a Python workspace a bare python/python3 (or the Kriya interpreter the first step above
    # substituted) IS the project interpreter, so the argv returned here - the one a human approves, the one fingerprinted and the one executed - already names it. Pure: nothing is created or
    # checked; a command with no workspace to ask about is unchanged.
    if workspace_path and command:
        from kriya.tools.validate import effective_command

        command = effective_command(command, workspace_path)
    return command


# Coarse "did the Planner call clearly fail" bar - not a quality check, a
# cheap sanity gate applied to the whole plan. Real, reproduced
# twice this session (SME review of PlannerAgent + spikes/model_speed_poc/
# planner_reasoning_poc.py, a real ignite_qpid_protocol run): a thinking-
# capable model can burn its entire token budget on invisible reasoning and
# return empty content, or run out of budget mid-response leaving an
# unclosed fenced code block - and PlannerAgent had ZERO check of any kind
# before this (unlike ArchitectAgent's run_with_file_list(), which at least
# validates its JSON block). A truncated plan flowed silently into
# Architect's prompt with nothing anywhere detecting or explaining why.
#
# Deliberately NOT a minimum-length threshold, despite that being the first
# version tried: a real regression run against the existing test suite
# found 103 of 121 first-call (Planner-position) mock strings across
# tests/test_workflow.py are under 20 chars ("Step 1: Write code" and
# similar terse placeholders - those tests are exercising OTHER stages, not
# plan content, and were never meant to look like a real plan). Any length
# floor anywhere near a real plan's actual size is fundamentally
# incompatible with how this whole suite mocks LLM responses. The two
# checks below are both things actually observed in a real incident (true
# empty content; an unclosed fence from running out of budget mid-response)
# and neither can plausibly collide with a short hand-written test string.
#
# VAL-001 G1-R3 (2026-09-18): a real live run proved the raw
# `count("```") % 2` parity check alone is a FALSE-POSITIVE-PRONE proxy for
# "truncated" - a genuinely complete Planner response (valid, schema-
# complete structured JSON, cleanly closed) was rejected purely because the
# model wrapped its own prose in an extra, unrequested ```markdown fence
# without also closing it before starting the required ```json block,
# pushing the raw marker count to 3 (odd). Two PRIOR same-goal/model/config
# live runs (g1_rerun/g1_rerun2) both show the model's own normal,
# correctly-paired 4-marker shape for the exact same content - this was a
# one-off formatting lapse in THAT response, not evidence the content was
# cut off (667 output tokens against a 16384 configured ceiling; the
# extracted JSON parses as fully valid, complete, schema-shaped data).
#
# classify_plan_completeness() (below) is the real fix: STRUCTURED evidence
# (parse_planner_structured_output(), MA6.3 Stage A's own extractor -
# already validates JSON syntax AND schema, including PlannedFile's
# existing path-authority rule) is now the PRIMARY signal whenever it's
# available - a cosmetic surrounding-fence mismatch can never block a
# response whose structured payload is genuinely complete and valid, and a
# structured payload that's genuinely invalid (bad JSON, wrong schema, an
# unauthorized path) is never silently waved through just because it LOOKS
# long enough. The raw fence-parity count survives as a NARROWER fallback,
# used only for the one case structured extraction is structurally unable
# to disambiguate on its own: no JSON-shaped block was found/attempted at
# all. That is also the exact shape roughly a hundred short, terse test-
# mock Planner strings across this codebase already rely on passing (no
# JSON block, zero fenced code, even count by construction) - preserved
# byte-for-byte by construction, not merely by intent, since that's the
# literal branch selected for exactly that input.
#
# check_plan_completeness() itself is kept, as a thin, byte-for-byte
# backward-compatible wrapper - every existing caller (workflow.py's
# import, tests/test_workflow.py's own direct unit tests) keeps working
# unchanged; new code should call classify_plan_completeness() directly for
# the additional classification detail this wrapper collapses away.
def check_plan_completeness(plan_text: str) -> Optional[str]:
    """Returns a human-readable reason string if the Planner's raw plan text
    looks empty, truncated, or otherwise fails PlanCompletenessResult's own
    "complete" classification; None if it looks complete enough to proceed.
    See classify_plan_completeness() for the real logic and its own,
    more detailed classification."""
    result = classify_plan_completeness(plan_text)
    return None if result.classification == "complete" else result.reason


# The one label _non_blank_relative_path() (kriya/workflow/plan_schema.py)
# always uses for PlannedFile.path - unique to that single field/call site
# (confirmed: the only `_non_blank_relative_path(..., label=...)` call
# anywhere in this codebase), so a plain substring match against it
# reliably identifies "this schema-validation failure is specifically a
# path-authority violation" without needing parse_planner_structured_output()
# to expose pydantic's own raw ValidationError object (a contract change
# every existing caller of that function would otherwise have to absorb).
_PLANNED_FILE_PATH_AUTHORITY_MARKER = "planned file path"


@dataclass(frozen=True)
class PlanCompletenessResult:
    """VAL-001 G1-R3 (2026-09-18): structural, evidence-based replacement
    for the old bare `Optional[str]` fence-parity result - see
    classify_plan_completeness()'s own docstring for the full incident and
    design rationale this exists to close.

    `classification` is exactly one of:
      "complete"             - proceed. Either a structured plan parsed AND
                                passed PlannerStructuredOutput's own schema
                                (the authoritative case - a cosmetic
                                surrounding-fence mismatch never blocks
                                this), or no structured block was
                                found/attempted at all and the raw text's
                                own fence count is balanced (the pre-
                                existing behavior for a prose-only or
                                short/terse plan, preserved unchanged).
      "incomplete_truncated" - fail closed. Empty text; a JSON-shaped block
                                that was FOUND but did not parse (direct
                                evidence of a cut-off structure); or no
                                structured block was found AND the raw
                                text's own fence count is unbalanced (the
                                original heuristic, now used ONLY as a
                                corroborating signal for this one
                                structurally-ambiguous case).
      "unauthorized_path"    - fail closed. The structured plan parsed as
                                JSON but failed schema validation
                                specifically because a planned_files[].path
                                entry violates PlannedFile's own EXISTING
                                path-authority rule (absolute, path-
                                traversal, directory-shaped, or glob/
                                wildcard - kriya/workflow/plan_schema.py::
                                _non_blank_relative_path, unchanged, reused
                                as-is - never a second, parallel path-
                                authority rule invented here, and never
                                silently rewritten to something "safe").
      "schema_invalid"       - fail closed. The structured plan parsed as
                                JSON but failed schema validation for any
                                OTHER reason (missing required field, wrong
                                enum value, etc.) - genuinely invalid
                                content is never silently accepted merely
                                because it is long/well-formatted-looking.
                                PLANNER-ROBUST-001 (2026-09-19): also
                                reused for a structurally-valid plan (full
                                Pydantic schema validation passes) that
                                nonetheless references an unregistered
                                tool_name - see available_tool_names below.
                                This is a SEMANTIC failure, not a schema
                                one (nothing in PlannerStructuredOutput's
                                own schema can know what's registered at
                                runtime), but it shares this classification
                                rather than introducing a new terminal
                                status string, since both are "structurally
                                parseable, not yet authorized to execute as
                                given" - never a security/authority
                                concern like unauthorized_path, which stays
                                separately, permanently hard-terminal.

    `structured_plan` is populated only when classification=="complete" AND
    a structured plan actually parsed (may still be None on a "complete"
    prose-only plan with no JSON block at all) - the already-parsed,
    already-validated object, so a caller doesn't need a second parse to
    use it as real evidence downstream.

    `reason_codes` (PLANNER-ROBUST-001, additive, default None): populated
    ONLY for the one failure this module can classify with a real typed
    code at the source, rather than by a caller later string-matching
    `reason` - currently just ["UNREGISTERED_TOOL_NAME"]. None means "no
    typed code available for this classification" - a caller (kriya/
    workflow/planner_repair.py::classify_structured_plan_parse_issue)
    falls back to its own existing substring inference over `reason` in
    that case, exactly as it always has; this field never narrows or
    replaces that fallback, only bypasses it when a typed code already
    exists."""

    classification: str
    reason: Optional[str]
    structured_plan: Optional[Any]
    reason_codes: Optional[List[str]] = None


def classify_plan_completeness(
    plan_text: str, *, available_tool_names: Optional[Iterable[str]] = None,
    plannable_tool_names: Optional[Iterable[str]] = None,
) -> PlanCompletenessResult:
    """The real completeness/authority classification MA6.3 Stage A's own
    parse_planner_structured_output() now feeds as PRIMARY evidence (VAL-001
    G1-R3) - see PlanCompletenessResult's own docstring for what each
    classification means and this module's own header comment above for the
    live incident (a real, complete, valid Planner response rejected purely
    for a cosmetic extra fence marker) this replaces the old bare
    count("```") % 2 heuristic to close, without losing that heuristic's own
    real detection power for the one case structured extraction genuinely
    cannot disambiguate alone (no JSON-shaped block attempted at all).

    available_tool_names (PLANNER-ROBUST-001, 2026-09-19, additive,
    default None): the caller's own already-resolved
    kernel.registry.list_components("tool") snapshot - None SKIPS the
    tool-capability membership check entirely (mirrors plan_validation.py
    ::validate_plan()'s own identical, pre-existing convention for the
    same parameter), an empty collection runs the check for real and
    correctly fails every execution_method=tool subtask (an empty
    registry authorizes nothing - see
    kriya/workflow/planner_validation.py's own docstring). This check
    only ever runs AFTER parse_planner_structured_output() has already
    fully succeeded (path authority and every other schema-level
    invariant, enforced inside Pydantic, take precedence and are
    unaffected by this parameter) - the SAME shared semantic validator
    (kriya/workflow/planner_validation.py::validate_tool_capability_
    membership) plan_validation.py::validate_plan() also calls, so the
    legacy and WorkflowController paths can never disagree on tool
    membership."""
    # Deferred import: kriya.agents.contracts -> kriya.agents.agent (package
    # __init__ side effect) does not import this module, so there is no
    # real cycle - deferred anyway, matching this module's own existing
    # convention of keeping its top-level import list free of the agents
    # package (file_resolution.py is imported very early, by kriya.workflow.
    # workflow itself, before agents are necessarily set up).
    from kriya.agents.contracts import parse_planner_structured_output
    from kriya.workflow.planner_validation import validate_tool_capability_membership

    structured, structured_issue = parse_planner_structured_output(plan_text)
    if structured is not None:
        capability_result = validate_tool_capability_membership(
            structured, available_tool_names=available_tool_names, plannable_tool_names=plannable_tool_names,
        )
        if not capability_result.valid:
            reason = (
                "structured plan references unregistered tool_name(s): "
                + "; ".join(capability_result.errors)
            )
            return PlanCompletenessResult(
                "schema_invalid", reason, None, reason_codes=list(capability_result.reason_codes),
            )
        return PlanCompletenessResult("complete", None, structured)

    issue = structured_issue or ""
    if issue == "text is empty":
        return PlanCompletenessResult(
            "incomplete_truncated",
            "plan is empty - the model may have run out of token budget before producing "
            "any real content (e.g. spent it all on reasoning/thinking)",
            None,
        )

    if issue.startswith("structured plan JSON block failed schema validation"):
        classification = (
            "unauthorized_path" if _PLANNED_FILE_PATH_AUTHORITY_MARKER in issue else "schema_invalid"
        )
        return PlanCompletenessResult(classification, issue, None)

    if issue.startswith("structured plan JSON object did not parse"):
        return PlanCompletenessResult(
            "incomplete_truncated",
            f"{issue} - a fenced JSON block was found but its content is not valid JSON, consistent "
            "with the response being cut off mid-structure",
            None,
        )

    # issue == "no complete structured plan JSON object found in the text" -
    # no structured block was found or attempted at all. Structured
    # evidence is structurally unable to disambiguate this shape (nothing
    # to validate), so fall back to the original raw fence-parity signal,
    # preserved EXACTLY for this one case - the common shape for every
    # short/terse test-mock Planner string across this codebase's own test
    # suite (zero fenced code, even count by construction) and for any
    # genuinely prose-only real plan that never attempted the required JSON
    # block at all.
    if plan_text.count("```") % 2 != 0:
        return PlanCompletenessResult(
            "incomplete_truncated",
            "plan contains an unclosed fenced code block (odd number of ``` markers) and no "
            "complete structured plan JSON object could be found - looks truncated mid-response, "
            "likely ran out of token budget",
            None,
        )
    return PlanCompletenessResult("complete", None, None)


EXPECTED_FILE_EXTENSIONS = ("java", "xml", "properties", "ya?ml", "json", "gradle", "py", "rb")


def extract_expected_files(design: str) -> set:
    """Extracts basenames of files the Architect's design calls for (directory trees,
    bullet lists, or prose mentions all match), so the Developer Agent's actual output
    can be checked for completeness - not just whether what it did write compiles.

    FALLBACK ONLY as of the Architect file-list contract (kriya/agents/contracts.py,
    ArchitectAgent.run_with_file_list): the mainline path now uses the Architect's own
    validated, structured JSON file list, which has no way to distinguish a real
    requirement from an incidental filename mention elsewhere in the design's prose
    (e.g. "similar to Foo.java elsewhere in the codebase" would match here) and only
    ever returns bare basenames requiring a second, separately fragile regex pass
    (_resolve_file_paths_from_design) to recover a real path. Kept specifically for
    when structured extraction fails twice (main response + one corrective retry) and
    the run needs to degrade to something rather than fail outright - not removed."""
    if not design:
        return set()
    pattern = r'\b[\w\-]+\.(?:' + "|".join(EXPECTED_FILE_EXTENSIONS) + r')\b'
    return {m.group(0) for m in re.finditer(pattern, design)}


TEST_OR_DOC_REQUEST_PHRASES = (
    "unit test", "test case", "test coverage", "test suite", "junit",
    "with tests", "including tests", "documentation", "readme"
)


def _is_test_or_doc_file(filename: str) -> bool:
    lower = filename.lower()
    return "test" in lower or "spec" in lower or lower.endswith(".md") or lower == "readme"


def _goal_requests_tests_or_docs(goal: str) -> bool:
    lower = (goal or "").lower()
    return any(phrase in lower for phrase in TEST_OR_DOC_REQUEST_PHRASES)


class IncompleteGenerationError(ValueError):
    """Raised when the completeness check finds design-required files the Developer
    never wrote. A distinct type (not a bare ValueError) so the retry loop's except
    block can recognize this specific failure and route to a missing-file recovery
    retry - asking the Developer for exactly the missing file(s) - instead of either
    a full-file-set regeneration or a compile/test-error-style targeted retry, neither
    of which addresses "the model just didn't write this file" at all.

    Stays a ValueError subclass (not QualityGateFailure) for backward compatibility
    with existing isinstance(err, ValueError) callers/tests, but carries a `.failure`
    Failure object the same way every QualityGateFailure does - the except block
    reads `.failure` off either via getattr, so this is the one failure source that
    was already structured end-to-end (missing_files as a real attribute, no string
    round-trip) before this module existed, now folded into the same shape."""

    def __init__(self, missing_files: List[str], message: str) -> None:
        super().__init__(message)
        self.missing_files = missing_files
        self.failure = Failure(
            type="incomplete_generation",
            message=message,
            raw_output=message,
            likely_files=list(missing_files),
        )


def find_missing_expected_files(expected_files: set, written_files: set, goal: str = "") -> List[str]:
    """Compares expected basenames (from the design) against actually-written filepaths
    (matched by basename, since the design typically doesn't list full paths).

    Test/doc files (e.g. FooTest.java, README.md) that the Architect volunteered on its
    own initiative are excluded unless the goal explicitly asked for tests or docs -
    mirroring ReviewerAgent's existing pragmatism principle ("if the user goal does not
    explicitly request unit tests, test files, or documentation, do not reject the
    submission solely for their absence"). Otherwise a self-volunteered test file can
    burn through the entire retry budget on something the user never asked for, while
    the actual application code the user did ask for is otherwise complete.
    """
    if not expected_files:
        return []
    written_basenames = {os.path.basename(f) for f in written_files}
    missing = expected_files - written_basenames
    if not _goal_requests_tests_or_docs(goal):
        missing = {f for f in missing if not _is_test_or_doc_file(f)}
    return sorted(missing)


def _resolve_file_paths_from_design(basenames: List[str], design: str) -> List[str]:
    """Resolves each bare basename to a real directory path by searching the
    Architect's design text for a fuller path mention ending in that basename (e.g. a
    bullet list line literally saying "src/main/resources/foo.xml" resolves "foo.xml"
    -> "src/main/resources/foo.xml"). Falls back to the bare basename (correct for
    root-level files like pom.xml) when no path mention is found - e.g. a
    directory-tree diagram line like "|-- foo.xml" has no real path separator
    immediately before the name and won't match, which is fine since a bullet-list or
    prose mention of the same file elsewhere in the design usually does.

    FALLBACK ONLY as of the Architect file-list contract (kriya/agents/contracts.py):
    the mainline path resolves basenames via a direct lookup against the Architect's
    own structured, already-resolved file list (_architect_basename_to_path, built
    once where architect_files is finalized) instead of re-scanning prose with a
    regex every time. This function's only remaining caller is the one place that
    lookup can't be built at all - when structured extraction itself failed twice and
    extract_expected_files()'s basename-only regex is the only file list available in
    the first place. Kept, not removed, for exactly that case."""
    resolved = []
    for basename in basenames:
        pattern = re.compile(r'(?<![\w/.-])[\w][\w./-]*/' + re.escape(basename) + r'(?![\w.])')
        matches = pattern.findall(design)
        resolved.append(max(matches, key=len) if matches else basename)
    return resolved


TOOL_MANIFEST_BASENAMES = {
    "maven": {"pom.xml"}, "mvn": {"pom.xml"},
    "gradle": {"build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"},
    "node": {"package.json"}, "nodejs": {"package.json"}, "npm": {"package.json"},
    "yarn": {"package.json"}, "pnpm": {"package.json"},
    "python": {"pyproject.toml", "requirements.txt", "setup.py", "setup.cfg"},
    "pip": {"pyproject.toml", "requirements.txt", "setup.py", "setup.cfg"},
    "pytest": {"pyproject.toml", "requirements.txt", "setup.cfg", "tox.ini"},
    "ruby": {"gemfile"}, "bundler": {"gemfile"}, "go": {"go.mod"},
    "cargo": {"cargo.toml"}, "rustc": {"cargo.toml"},
}
def build_manifest_order_rule() -> str:
    """PLANNER-BUILD-MANIFEST-ORDER-001: the Planner-facing statement of the ordering plan_validation ``_planned_artifact_prerequisite_evidence`` enforces, rendered
    from ``TOOL_MANIFEST_BASENAMES`` itself so the request and the check can never name different tools or manifests. Advisory request text:
    it decides nothing; ``validate_plan`` stays the one authority (measured 2026-12-11: 29 first-attempt refusals in this family, run
    20261211T095325-cf961d66 planned pom.xml in the last subtask, after every file that declared maven)."""
    by_manifests: Dict[Tuple[str, ...], List[str]] = {}
    for tool, manifests in TOOL_MANIFEST_BASENAMES.items():
        by_manifests.setdefault(tuple(sorted(manifests)), []).append(tool)
    mapping = "; ".join(f"{'/'.join(tools)}: {', '.join(manifests)}" for manifests, tools in by_manifests.items())
    return (
        "BUILD FILE ORDER (checked by validation): a planned file whose environment_requirements name one of these build tools needs that "
        f"tool's build manifest to exist before it (file names compared case-insensitively) - {mapping}. When a DIFFERENT subtask plans that "
        "manifest, the manifest's subtask comes FIRST: give it exactly one provides value naming the build configuration, and every subtask "
        "with such a file lists the manifest subtask in depends_on and that provides value in its own requires and in the file's "
        "requires_capabilities. Never plan the manifest in a subtask that depends, directly or transitively, on a subtask whose files need "
        "it: that ordering is a dependency cycle and is rejected. Files whose environment_requirements name none of these tools are not "
        "ordered by this rule."
    )

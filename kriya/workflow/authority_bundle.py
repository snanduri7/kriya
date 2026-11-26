"""VERIFICATION-CONTRACT-003: the operator's sealed external verification
authority (closer ``external_acceptance_command``; owner decision D2,
containment-first only).

An operator who holds an oracle Kriya cannot express as a B2 acceptance file
(a fresh-install test, a hidden upstream suite, a signature baseline, a
tamper check) registers it as a bundle: a JSON manifest OUTSIDE the
workspace (SEC-009's rule for operator authority), the oracle's assets by
digest, a ``prepare`` command (optional acquisition phase) and a ``verify``
command, a bounded timeout, the toolchain it needs, and - per requirement -
what it covers and with what strength. Loaded, validated and stored
content-addressed under ``<state>/verification-authority/<digest>/`` before
any model call, bound to the goal, the requirement set (ids and exact text),
the base revision and the project's language; bound to the engine by the
CLI only (``--verification-authority``). Its digest joins the verification
contract, so a changed manifest or asset changes the contract and never
reuses a candidate.

Execution never happens on the host and never inside the workspace: the
candidate is copied to a Kriya-owned scratch under the state root, the
assets are staged read-only beside it (digests checked before and after),
and both phases run through ``PolymorphicValidator._run_cmd_with_timeout``
- the one production containment boundary (OCI, the candidate's toolchain
identity, SEC-007 resource authority): ``prepare`` with
``DEPENDENCY_REGISTRY_ONLY`` (the SEC-006 scoped registry proxy, a managed
dependency cache mounted writable), ``verify`` with ``NetworkAuthority.DENIED``.
Without ``contained_execution_required`` the bundle cannot run
(AUTHORITY_EXECUTION_UNAVAILABLE); a containment or toolchain refusal is the
same typed outcome. Nothing broadens network or host authority.

Verdict protocol: ``verify`` exit 0 is PASS, exit 1 is FAIL (the oracle
contradicted the candidate), any other exit, a timeout, a failed ``prepare``,
a changed asset or a candidate changed during the run is INDETERMINATE. An
optional ``verdict.json`` the command writes beside the staged assets must
agree with the exit code, else INDETERMINATE (AUTHORITY_VERDICT_INCONSISTENT).

Closure: PASS records the covered claim SATISFIED with method
``external_acceptance_command`` - operator sufficiency (HUMAN_ACCEPTED class,
never "verified"), bound to the requirement's exact text like a B3
approval; FAIL is deterministic counter-evidence (VIOLATED); INDETERMINATE
closes nothing. The bundle's bytes are never in a prompt; its visibility is
``hidden`` and recorded on the contract.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import stat
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from kriya.repository.bound_tree import BoundTreeError, copy_bound_tree
from kriya.tools.containment import (
    ContainmentSetupError,
    NetworkAuthority,
    declare_execution_copy,
)
from kriya.workflow.contract_compilation import (
    AUTHORITY_EXTERNAL_COMMAND,
    VISIBILITY_HIDDEN,
    ExternalAuthority,
    VerificationContract,
)
from kriya.workflow.obligations import ObligationLedger, ObligationStatus
from kriya.workflow.requirements import (
    API_PRESERVATION,
    BEHAVIOR,
    BEHAVIOR_EXACT,
    BEHAVIOR_GENERAL,
    DOCUMENTATION_CLAIM,
    EXTERNAL_ACCEPTANCE_METHOD,
    REGRESSION_PRESERVATION,
    RequirementOutcome,
    RequirementSet,
    goal_identity,
    judge_gave_no_verdict,
    record_requirement_claim,
    requirement_obligation_id,
    requirement_outcomes,
)
from kriya.workflow.requirements import (
    AUTHORITY_NOT_BOUND as AUTHORITY_NOT_BOUND,
)

AUTHORITY_FORMAT = "kriya.verification_authority/1"
AUTHORITY_TYPE = "external_acceptance_command"
AUTHORITY_STORE_DIR = "verification-authority"
AUTHORITY_RUNS_DIR = "authority-runs"
STAGE_RELATIVE = os.path.join(".kriya", "authority")
VERDICT_FILE = "verdict.json"
MAX_TIMEOUT_SECONDS = 3600
_MANIFEST_FIELDS = frozenset({"format", "authority_id", "type", "goal_sha256", "requirement_set_sha256", "base_revision",
                              "assets", "prepare", "verify", "timeout_seconds", "toolchain", "verdict_protocol",
                              "visibility", "covers"})
_OPTIONAL_FIELDS = frozenset({"original_oracle", "notes"})
_COVER_FIELDS = frozenset({"requirement_id", "requirement_text_sha256", "claim", "accepted_strength",
                           "accept_as_sufficient", "why"})
# BACKEND-READINESS-004 (AUTHORITY-REGRESSION-CLAIM-COVERAGE-001): coverage is declared per (requirement, claim) -
# several entries for one requirement, one per claim it proves - and REGRESSION_PRESERVATION is coverable (the oracle
# executes the named tests in its own environment). A /1 manifest with one entry per requirement is the one-claim case.
_COVERABLE_CLAIMS = frozenset({BEHAVIOR, API_PRESERVATION, DOCUMENTATION_CLAIM, REGRESSION_PRESERVATION})
_LANGUAGES = frozenset({"python", "java"})
_BUILD_TOOLS = frozenset({"maven", "gradle", "pip", "none"})
# GREENFIELD-AUTHORITY-BASE-001 (owner ruling 2026-11-18): the TYPED identity of "no existing base" - the literal an operator writes in the manifest's existing
# ``base_revision`` field to declare that the authority was made for a project that does not exist yet. It is never inferred: a missing HEAD, ``None``, an empty
# string or a failed detection is NOT greenfield (those keep refusing AUTHORITY_BASE_MISMATCH). It is not a commit id, so the manifest's bytes - the bundle digest -
# differ from every concrete-base manifest's. A greenfield manifest binds only a workspace the repository layer proves is an empty non-Git folder
# (``_workspace_is_proven_greenfield``), declares the EXPECTED language in its sealed ``toolchain`` (an empty folder has none to detect), is never executed at
# baseline (there is no project to judge) and closes a requirement only after the run's base is proven to be Kriya's own empty bootstrap commit and the
# generated candidate's detected language equals the declared one (``close_requirements_with_authority_bundle``).
GREENFIELD_BASE_REVISION = "GREENFIELD_NO_BASE_REVISION"

AUTHORITY_INVALID = "AUTHORITY_INVALID"
AUTHORITY_DIGEST_MISMATCH = "AUTHORITY_DIGEST_MISMATCH"
AUTHORITY_GOAL_MISMATCH = "AUTHORITY_GOAL_MISMATCH"
AUTHORITY_REQUIREMENT_SET_MISMATCH = "AUTHORITY_REQUIREMENT_SET_MISMATCH"
AUTHORITY_BASE_MISMATCH = "AUTHORITY_BASE_MISMATCH"
AUTHORITY_TOOLCHAIN_MISMATCH = "AUTHORITY_TOOLCHAIN_MISMATCH"
AUTHORITY_EXECUTION_UNAVAILABLE = "AUTHORITY_EXECUTION_UNAVAILABLE"
AUTHORITY_PREPARE_FAILED = "AUTHORITY_PREPARE_FAILED"
AUTHORITY_TIMEOUT = "AUTHORITY_TIMEOUT"
AUTHORITY_ASSETS_CHANGED = "AUTHORITY_ASSETS_CHANGED"
AUTHORITY_CANDIDATE_CHANGED_DURING_RUN = "AUTHORITY_CANDIDATE_CHANGED_DURING_RUN"
AUTHORITY_VERDICT_INCONSISTENT = "AUTHORITY_VERDICT_INCONSISTENT"
# MR-2 run 4: AUTHORITY_NOT_BOUND (the sealed contract binds a requirement to an external authority, yet none is bound to the run that
# must execute it) is imported above from kriya.workflow.requirements and re-exported here beside its siblings, so the closer that
# reports it never imports this non-public AUTHORITY module.


MEMBERSHIP_EVENT_MAX_ENTRY_NAMES = 5
MEMBERSHIP_EVENT_MAX_NAME_LENGTH = 120


def membership_stop_event_details(error: BoundTreeError, *, stage: str) -> Dict[str, Any]:
    """The details of the ``membership_authority.unavailable`` run event: the stop's own typed code, the repository layer's reason code, the stage - and the NAMES (never paths) of the
    entries that blocked, bounded (``BoundTreeError.paths`` are top-level entry names of the workspace root, already capped at 10 by the producer). The desktop UI reads these to say
    which files are in the way without parsing the message text."""
    names = [name[:MEMBERSHIP_EVENT_MAX_NAME_LENGTH] for name in list(error.paths)[:MEMBERSHIP_EVENT_MAX_ENTRY_NAMES]]
    return {"reason_code": AUTHORITY_EXECUTION_UNAVAILABLE, "membership_reason_code": error.reason_code, "stage": stage, "paths": names}


def membership_authority_unavailable_result(error: BoundTreeError) -> Dict[str, Any]:
    """W3-3 (D-001): the typed outcome of a run whose repository-membership authority could not decide which files belong to its workspace (a ``BoundTreeError`` at
    a result-truth guard, the Architect's owner resolution or any bound-tree consumer): the existing ``AUTHORITY_EXECUTION_UNAVAILABLE`` environment outcome in the
    existing authority-unavailable result shape (``contract_baseline.VerificationAuthorityUnavailable.result``) - no new reason code, no new failure category. The
    detail and the repository layer's own reason code travel with it; the run stops, it is never retried, continued or read as "no such file"."""
    message = (f"{AUTHORITY_EXECUTION_UNAVAILABLE}: the repository membership authority could not decide which files belong to this workspace, so no candidate "
               f"could be judged - {error}")
    return {"status": "failure", "quality_gates_passed": False, "files": [], "failure_category": "verification_authority_unavailable",
            "reason_codes": [AUTHORITY_EXECUTION_UNAVAILABLE], "error": message, "environment_failure": message,
            "membership_authority": {"reason_code": error.reason_code, "detail": error.detail, "paths": list(error.paths)}}
AUTHORITY_PASSED = "AUTHORITY_PASSED"
AUTHORITY_FAILED = "AUTHORITY_FAILED"
AUTHORITY_INDETERMINATE = "AUTHORITY_INDETERMINATE"

VERDICT_PASS = "PASS"
VERDICT_FAIL = "FAIL"
VERDICT_INDETERMINATE = "INDETERMINATE"


class AuthorityBundleError(Exception):
    def __init__(self, reason_code: str, message: str) -> None:
        self.reason_code = reason_code
        super().__init__(f"{reason_code}: {message}")


@dataclass(frozen=True)
class CoverageEntry:
    requirement_id: str
    requirement_text_sha256: str
    claim: str
    accepted_strength: Optional[str]
    why: str

    def to_dict(self) -> Dict[str, Any]:
        return {"requirement_id": self.requirement_id, "requirement_text_sha256": self.requirement_text_sha256,
                "claim": self.claim, "accepted_strength": self.accepted_strength, "why": self.why,
                "accept_as_sufficient": True}


@dataclass(frozen=True)
class AuthorityBundle:
    digest: str
    stored_dir: str
    source_path: str
    authority_id: str
    goal_sha256: str
    requirement_set_sha256: str
    base_revision: str
    assets: Mapping[str, str]  # relative path -> sha256
    prepare: Optional[Tuple[str, ...]]
    verify: Tuple[str, ...]
    timeout_seconds: int
    language: str
    build_tool: str
    visibility: str
    covers: Mapping[str, Tuple[CoverageEntry, ...]]  # requirement id -> its coverage entries, one per claim
    original_oracle: Mapping[str, Any] = field(default_factory=dict)

    @property
    def is_greenfield(self) -> bool:
        """Whether the operator declared this authority for a project that does not exist yet (GREENFIELD-AUTHORITY-BASE-001)."""
        return self.base_revision == GREENFIELD_BASE_REVISION

    def coverage_entry(self, requirement_id: str, claim: str) -> Optional[CoverageEntry]:
        return next((c for c in self.covers.get(requirement_id, ()) if c.claim == claim), None)

    def authority(self) -> ExternalAuthority:
        coverage = {rid: {c.claim: {"accepted_strength": c.accepted_strength, "why": c.why} for c in entries}
                    for rid, entries in self.covers.items()}
        return ExternalAuthority(AUTHORITY_EXTERNAL_COMMAND, self.digest, coverage, visibility=self.visibility,
                                 provenance={"authority_id": self.authority_id, "format": AUTHORITY_FORMAT,
                                             "assets": dict(self.assets), "stored_dir": self.stored_dir,
                                             "toolchain": {"language": self.language, "build_tool": self.build_tool},
                                             "prepare": list(self.prepare or ()), "verify": list(self.verify),
                                             "timeout_seconds": self.timeout_seconds,
                                             "original_oracle": dict(self.original_oracle)})

    def to_dict(self) -> Dict[str, Any]:
        return {**self.authority().to_dict(), "base_revision": self.base_revision,
                "requirement_set_sha256": self.requirement_set_sha256, "goal_sha256": self.goal_sha256}


def _refuse(code: str, message: str) -> AuthorityBundleError:
    return AuthorityBundleError(code, message)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _text_sha256(text: str) -> str:
    return _sha256((text or "").encode("utf-8"))


# The project's own build launchers: a ``prepare`` starting with one of them
# runs through the validator's two-phase Maven/Gradle path (offline first,
# one registry-scoped acquisition with the JVM proxy plumbing and the
# identity-verified Gradle distribution seed, offline again) - the supported
# containment mechanism, never a raw launcher with its own network.
_PROJECT_LAUNCHERS = frozenset({"./gradlew", "gradlew", "mvn", "./mvnw", "mvnw"})


def _argv(value: Any, name: str, assets: Mapping[str, str]) -> Tuple[str, ...]:
    if not isinstance(value, list) or not value or not all(isinstance(t, str) and t for t in value):
        raise _refuse(AUTHORITY_INVALID, f"{name} must be a non-empty list of strings (argv)")
    for token in value:
        if token.startswith("/") or token.startswith("~") or ".." in token.split("/"):
            raise _refuse(AUTHORITY_INVALID, f"{name}: {token!r} is an absolute, home or parent path; only program "
                                             "names and bundle-relative asset paths are allowed")
    if "/" in value[0] and value[0] not in assets and value[0] not in _PROJECT_LAUNCHERS:
        raise _refuse(AUTHORITY_INVALID, f"{name}: {value[0]!r} is not a declared asset or project launcher")
    return tuple(value)


def _run_prepare(validator: Any, bundle: AuthorityBundle, export: str, cache: Optional[str]) -> Dict[str, Any]:
    """The acquisition phase: a Gradle or Maven launcher goes through the
    validator's own two-phase runner (the gates' mechanism); anything else
    is one registry-scoped contained command."""
    argv = _rewrite_argv(bundle.prepare or (), bundle.assets)
    if bundle.build_tool == "gradle" and argv and argv[0] in ("./gradlew", "gradlew"):
        return validator._run_gradle_cmd(argv[0], argv[1:], cwd=export, timeout=bundle.timeout_seconds)  # pylint: disable=protected-access
    if bundle.build_tool == "maven" and argv and argv[0] in ("mvn", "./mvnw", "mvnw"):
        return validator._run_maven_cmd(argv[1:], cwd=export, timeout=bundle.timeout_seconds)  # pylint: disable=protected-access
    return validator._run_cmd_with_timeout(  # pylint: disable=protected-access
        argv, cwd=export, timeout=bundle.timeout_seconds, network=NetworkAuthority.DEPENDENCY_REGISTRY_ONLY,
        acquisition=True, dependency_cache_path=cache, dependency_cache_writable=cache is not None, workspace_path=export,
    )


def _workspace_is_proven_greenfield(workspace: str) -> bool:
    """GREENFIELD-AUTHORITY-BASE-001: the repository layer's own facts prove ``workspace`` is a greenfield - a directory with NO Git repository
    (``workspace_root_class`` answers ``NO_GIT_REPOSITORY``; a repository of any kind, with or without a commit, is not one) that holds no user entry
    (``admit_workspace_for_mutation``: nothing but Kriya's own ``.kriya``, the canonical ``kriya.yaml`` and a desktop shell's metadata files). Anything the
    repository layer cannot answer (``BoundTreeError``) is False: a failed detection is never greenfield."""
    from kriya.repository.bound_tree import NO_GIT_REPOSITORY, admit_workspace_for_mutation, workspace_root_class

    try:
        if not os.path.isdir(workspace) or workspace_root_class(workspace) != NO_GIT_REPOSITORY:
            return False
        admit_workspace_for_mutation(workspace)
    except BoundTreeError:
        return False
    return True


def greenfield_baseline_run() -> AuthorityRun:
    """GREENFIELD-AUTHORITY-BASE-001: the baseline "run" of a greenfield authority. There is no existing project to judge, so nothing is executed and nothing
    is established: INDETERMINATE (never PASS, never FAIL, never an environment outcome) - every covered claim stays unsatisfied at baseline and the run goes on
    to generate the project the authority will judge."""
    return AuthorityRun(verdict=VERDICT_INDETERMINATE, reason_code=AUTHORITY_INDETERMINATE,
                        reason="greenfield authority: no project exists at baseline, so the oracle was not executed and established nothing")


def load_authority_bundle(
    path: str, requirement_set: RequirementSet, goal: str, *, state_root: str, workspace: str,
    base_revision: Optional[str], project_language: Optional[str], expected_sha256: Optional[str] = None,
) -> AuthorityBundle:
    """Read, validate, store and bind the operator's bundle before any model
    call. Raises AuthorityBundleError (typed) for anything that does not bind
    exactly: the goal, the requirement set and each covered requirement's
    text, the base revision, the project language, every asset digest.
    ``expected_sha256`` (the operator-approved ``verification_authority.sha256``)
    must be the sha256 of the manifest's exact bytes - the SAME bytes that are
    parsed, stored and digested below (one read) - else AUTHORITY_DIGEST_MISMATCH."""
    from kriya.platform.filesystem_semantics import PathRelation, path_relation

    real = os.path.realpath(path)
    if path_relation(os.path.realpath(workspace), real) is not PathRelation.OUTSIDE:
        raise _refuse(AUTHORITY_INVALID, "the verification authority must live outside the workspace (a repository "
                                         "can never ship its own oracle)")
    try:
        with open(real, "rb") as handle:
            data = handle.read()
    except OSError as error:
        raise _refuse(AUTHORITY_INVALID, f"unreadable manifest: {error}") from error
    if expected_sha256 is not None and _sha256(data) != expected_sha256:
        raise _refuse(AUTHORITY_DIGEST_MISMATCH, f"the manifest's sha256 is {_sha256(data)}, the approved configuration names "
                                                 f"{expected_sha256} (verification_authority.sha256)")
    try:
        manifest = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise _refuse(AUTHORITY_INVALID, f"unreadable manifest: {error}") from error
    if not isinstance(manifest, dict):
        raise _refuse(AUTHORITY_INVALID, "the manifest must be a JSON object")
    fields = set(manifest)
    if not _MANIFEST_FIELDS <= fields or fields - _MANIFEST_FIELDS - _OPTIONAL_FIELDS:
        raise _refuse(AUTHORITY_INVALID, f"the manifest must have exactly the fields {sorted(_MANIFEST_FIELDS)} "
                                         f"(optional: {sorted(_OPTIONAL_FIELDS)}); got {sorted(fields)}")
    if manifest["format"] != AUTHORITY_FORMAT or manifest["type"] != AUTHORITY_TYPE:
        raise _refuse(AUTHORITY_INVALID, f"format must be {AUTHORITY_FORMAT!r} and type {AUTHORITY_TYPE!r}")
    if not isinstance(manifest["authority_id"], str) or not manifest["authority_id"].strip():
        raise _refuse(AUTHORITY_INVALID, "authority_id must be a non-empty string")
    if manifest["goal_sha256"] != goal_identity(goal) or manifest["goal_sha256"] != requirement_set.goal_digest:
        raise _refuse(AUTHORITY_GOAL_MISMATCH, "the authority was made for another goal")
    if manifest["requirement_set_sha256"] != requirement_set.digest:
        raise _refuse(AUTHORITY_REQUIREMENT_SET_MISMATCH, "the authority was made for another requirement set")
    greenfield = manifest["base_revision"] == GREENFIELD_BASE_REVISION
    if greenfield:
        # GREENFIELD-AUTHORITY-BASE-001: the manifest DECLARES "no existing base"; it binds only when the workspace is proven to have none - no revision, no
        # detected project and the repository layer's own empty-non-Git-folder fact. A greenfield manifest never authorizes a brownfield workspace.
        if base_revision or project_language or not _workspace_is_proven_greenfield(workspace):
            raise _refuse(AUTHORITY_BASE_MISMATCH, f"the authority declares a greenfield project ({GREENFIELD_BASE_REVISION}: no existing base), but the "
                                                   f"workspace is not a proven empty folder without a Git repository (base revision {base_revision!r}, "
                                                   f"project language {project_language!r})")
    elif not base_revision or manifest["base_revision"] != base_revision:
        raise _refuse(AUTHORITY_BASE_MISMATCH, f"the authority binds base revision {manifest['base_revision']!r}, the "
                                               f"workspace is at {base_revision!r}")
    toolchain = manifest["toolchain"]
    if (not isinstance(toolchain, dict) or set(toolchain) != {"language", "build_tool"}
            or toolchain["language"] not in _LANGUAGES or toolchain["build_tool"] not in _BUILD_TOOLS):
        raise _refuse(AUTHORITY_INVALID, "toolchain must be {language: python|java, build_tool: maven|gradle|pip|none}")
    # A greenfield manifest's toolchain is the EXPECTED project identity (nothing exists to detect); the generated candidate is checked against it before any closure.
    if not greenfield and toolchain["language"] != project_language:
        raise _refuse(AUTHORITY_TOOLCHAIN_MISMATCH, f"the authority needs a {toolchain['language']} toolchain, the "
                                                    f"project is {project_language or 'of unknown language'}")
    if manifest["verdict_protocol"] != "exit_code" or manifest["visibility"] != VISIBILITY_HIDDEN:
        raise _refuse(AUTHORITY_INVALID, "verdict_protocol must be 'exit_code' and visibility 'hidden'")
    timeout = manifest["timeout_seconds"]
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 0 < timeout <= MAX_TIMEOUT_SECONDS:
        raise _refuse(AUTHORITY_INVALID, f"timeout_seconds must be an integer in (0, {MAX_TIMEOUT_SECONDS}]")
    assets = manifest["assets"]
    if not isinstance(assets, dict) or not assets:
        raise _refuse(AUTHORITY_INVALID, "assets must map at least one bundle-relative path to its sha256")
    bundle_dir = os.path.dirname(real)
    asset_bytes: Dict[str, bytes] = {}
    for rel, digest in assets.items():
        if (not isinstance(rel, str) or rel.startswith("/") or ".." in rel.split("/") or not rel
                or not isinstance(digest, str) or len(digest) != 64):
            raise _refuse(AUTHORITY_INVALID, f"asset {rel!r}: a bundle-relative path and a sha256 are required")
        full = os.path.realpath(os.path.join(bundle_dir, rel))
        if path_relation(bundle_dir, full) is not PathRelation.WITHIN:
            raise _refuse(AUTHORITY_INVALID, f"asset {rel!r} escapes the bundle directory")
        try:
            with open(full, "rb") as handle:
                content = handle.read()
        except OSError as error:
            raise _refuse(AUTHORITY_INVALID, f"asset {rel!r} unreadable: {error}") from error
        if _sha256(content) != digest:
            raise _refuse(AUTHORITY_INVALID, f"asset {rel!r} does not match its declared sha256")
        asset_bytes[rel] = content
    prepare = _argv(manifest["prepare"], "prepare", assets) if manifest["prepare"] is not None else None
    verify = _argv(manifest["verify"], "verify", assets)
    covers_raw = manifest["covers"]
    if not isinstance(covers_raw, list) or not covers_raw:
        raise _refuse(AUTHORITY_INVALID, "covers must list at least one requirement")
    covers: Dict[str, List[CoverageEntry]] = {}
    for raw in covers_raw:
        if not isinstance(raw, dict) or set(raw) != _COVER_FIELDS:
            raise _refuse(AUTHORITY_INVALID, f"every coverage entry has exactly the fields {sorted(_COVER_FIELDS)}")
        rid = raw["requirement_id"]
        requirement = requirement_set.get(rid) if isinstance(rid, str) else None
        if requirement is None:
            raise _refuse(AUTHORITY_INVALID, f"coverage names a requirement outside the set: {rid!r}")
        if raw["requirement_text_sha256"] != _text_sha256(requirement.text):
            raise _refuse(AUTHORITY_INVALID, f"{rid}: requirement_text_sha256 does not match the requirement's exact text")
        if raw["claim"] not in _COVERABLE_CLAIMS:
            raise _refuse(AUTHORITY_INVALID, f"{rid}: claim must be one of {sorted(_COVERABLE_CLAIMS)}")
        if any(existing.claim == raw["claim"] for existing in covers.get(rid, ())):
            raise _refuse(AUTHORITY_INVALID, f"duplicate coverage for {rid} claim {raw['claim']}")
        strength = raw["accepted_strength"]
        if raw["claim"] == BEHAVIOR and strength not in (BEHAVIOR_EXACT, BEHAVIOR_GENERAL):
            raise _refuse(AUTHORITY_INVALID, f"{rid}: accepted_strength must be EXACT or GENERAL for a behaviour claim")
        if raw["claim"] != BEHAVIOR and strength is not None:
            raise _refuse(AUTHORITY_INVALID, f"{rid}: accepted_strength applies to behaviour claims only")
        if raw["accept_as_sufficient"] is not True:
            raise _refuse(AUTHORITY_INVALID, f"{rid}: accept_as_sufficient must be the literal true")
        if not isinstance(raw["why"], str) or not raw["why"].strip():
            raise _refuse(AUTHORITY_INVALID, f"{rid}: why must say what the oracle proves for this requirement")
        covers.setdefault(rid, []).append(CoverageEntry(rid, raw["requirement_text_sha256"], raw["claim"], strength, raw["why"]))
    digest = _sha256(data)
    stored_dir = os.path.join(state_root, AUTHORITY_STORE_DIR, digest)
    if not os.path.isdir(stored_dir):
        temporary = f"{stored_dir}.{uuid.uuid4().hex}.tmp"
        os.makedirs(temporary)
        with open(os.path.join(temporary, "manifest.json"), "wb") as handle:
            handle.write(data)
        for rel, content in asset_bytes.items():
            target = os.path.join(temporary, "assets", rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as handle:
                handle.write(content)
        os.replace(temporary, stored_dir)
    original = manifest.get("original_oracle") or {}
    return AuthorityBundle(
        digest=digest, stored_dir=stored_dir, source_path=real, authority_id=manifest["authority_id"],
        goal_sha256=manifest["goal_sha256"], requirement_set_sha256=manifest["requirement_set_sha256"],
        base_revision=manifest["base_revision"], assets=dict(assets), prepare=prepare, verify=verify,
        timeout_seconds=timeout, language=toolchain["language"], build_tool=toolchain["build_tool"],
        visibility=manifest["visibility"], covers={rid: tuple(entries) for rid, entries in covers.items()},
        original_oracle=dict(original) if isinstance(original, dict) else {},
    )


def bound_authority_bundle(engine: Any) -> Optional[AuthorityBundle]:
    """The bundle bound to ``engine`` for this run (the CLI sets
    ``WorkflowEngine.verification_authority_bundle``), or None."""
    bundle = getattr(engine, "verification_authority_bundle", None)
    return bundle if isinstance(bundle, AuthorityBundle) else None


# ------------------------------------------------------------ execution

@dataclass
class AuthorityRun:
    verdict: str = VERDICT_INDETERMINATE
    reason_code: str = AUTHORITY_INDETERMINATE
    reason: str = ""
    prepare_result: Optional[Dict[str, Any]] = None
    verify_result: Optional[Dict[str, Any]] = None
    verdict_file: Optional[Dict[str, Any]] = None
    candidate_digest: Optional[str] = None
    scratch: Optional[str] = None
    egress: Dict[str, Any] = field(default_factory=dict)

    def evidence(self) -> Dict[str, Any]:
        def summary(result: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
            if result is None:
                return None
            return {"returncode": result.get("returncode"), "timeout": result.get("timeout"),
                    "stdout_tail": str(result.get("stdout") or "")[-2000:],
                    "stderr_tail": str(result.get("stderr") or "")[-2000:], "egress": result.get("egress"),
                    "toolchain_identity": result.get("toolchain_identity"),
                    # GRADLE-ACQUISITION-EVIDENCE-001: what the acquisition phase ran and where it reached
                    "acquisition_evidence": result.get("acquisition_evidence")}
        return {"verdict": self.verdict, "reason_code": self.reason_code, "reason": self.reason,
                "prepare": summary(self.prepare_result), "verify": summary(self.verify_result),
                "verdict_file": self.verdict_file, "candidate_digest": self.candidate_digest}



def actionable_authority_failures(attempts: Iterable[Mapping[str, Any]]) -> Tuple[Dict[str, str], List[Dict[str, Any]]]:
    """MR-2 run 7 (final-authority repair): split a final gate's closure attempts by what a source repair can answer.

    Returns (requirement id -> the authority's own diagnostic output, the failing attempts no source repair may answer). A failure is
    ACTIONABLE only when the sealed authority ran to its FAIL verdict (AUTHORITY_FAILED) on an identified candidate (its tree digest) and
    the claim was recorded VIOLATED for that candidate: the candidate's code is what the authority refused. Everything else that did not
    close - no authority bound, base or toolchain mismatch, timeout, prepare failure, an indeterminate or inconsistent verdict, a coverage
    or evidence-id refusal - is about the authority or the run, never the code: it is returned as blocking, never as repairable. The
    diagnostic is the authority's stdout/stderr tail: untrusted data that may describe a defect and can never widen anything."""
    actionable: Dict[str, str] = {}
    blocking: List[Dict[str, Any]] = []
    for attempt in attempts:
        if attempt.get("kind") != EXTERNAL_ACCEPTANCE_METHOD or attempt.get("closed"):
            continue
        verify = attempt.get("verify") or {}
        if (attempt.get("verdict") == VERDICT_FAIL and attempt.get("reason_code") == AUTHORITY_FAILED
                and attempt.get("violated") is True and attempt.get("candidate_digest")):
            output = "\n".join(part for part in (str(verify.get("stdout_tail") or ""), str(verify.get("stderr_tail") or "")) if part.strip())
            actionable[str(attempt["requirement"])] = output
        else:
            blocking.append(dict(attempt))
    return actionable, blocking

def _tree_digest(root: str, bound: Iterable[str]) -> str:
    """The digest of exactly the bound tree under ``root`` (R5): the paths ``copy_bound_tree`` returned, never a directory walk - so a legitimate ``build/Util.java``
    is covered, and output the run generates beside the bound set (``target/classes``) is outside by construction."""
    digests: Dict[str, str] = {}
    for rel in sorted(set(bound)):
        full = os.path.join(root, rel)
        if os.path.islink(full):
            digests[rel] = "link:" + os.readlink(full)
        elif not os.path.lexists(full):
            continue            # a tracked path deleted in the origin: no entry (one that appears during the run changes the digest by appearing)
        elif os.path.isdir(full):
            continue            # a submodule's directory entry: no content of its own
        else:
            try:
                with open(full, "rb") as handle:
                    digests[rel] = _sha256(handle.read())
            except OSError:
                digests[rel] = "unreadable"
    return _sha256(json.dumps(digests, sort_keys=True).encode("utf-8"))


def _stage_assets(bundle: AuthorityBundle, workspace: str) -> str:
    stage = os.path.join(workspace, STAGE_RELATIVE)
    os.makedirs(stage)
    for rel in bundle.assets:
        source = os.path.join(bundle.stored_dir, "assets", rel)
        target = os.path.join(stage, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copyfile(source, target)
        os.chmod(target, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return stage


def _assets_intact(bundle: AuthorityBundle, stage: str) -> Optional[str]:
    for rel, digest in bundle.assets.items():
        try:
            with open(os.path.join(stage, rel), "rb") as handle:
                if _sha256(handle.read()) != digest:
                    return rel
        except OSError:
            return rel
    return None


def _rewrite_argv(argv: Sequence[str], assets: Mapping[str, str]) -> List[str]:
    """Asset paths in the argv become their staged, workspace-relative paths."""
    return [os.path.join(STAGE_RELATIVE, token) if token in assets else token for token in argv]


def _cache_for(validator: Any, build_tool: str) -> Optional[str]:
    """The Kriya-managed dependency cache the validator mounts for the build
    tool (the same path its own gates use), None for pip/none."""
    if build_tool in ("maven", "gradle"):
        return validator._dependency_cache_dir(build_tool)  # pylint: disable=protected-access
    return None


def run_authority_bundle(
    bundle: AuthorityBundle, candidate_root: str, *, state_root: str,
    validator_factory: Callable[[str], Any],
) -> AuthorityRun:
    """Execute the bundle once against a Kriya-owned copy of ``candidate_root``
    through the validator's containment boundary. ``validator_factory(root)``
    builds the production PolymorphicValidator for the copy."""
    run = AuthorityRun()
    scratch = os.path.join(state_root, AUTHORITY_RUNS_DIR, uuid.uuid4().hex)
    export = os.path.join(scratch, "workspace")
    run.scratch = scratch
    scopes = contextlib.ExitStack()  # R3: the run's ephemeral dependency layer, shared by its prepare and verify phases and removed with the scratch
    try:
        os.makedirs(scratch)
        try:
            bound = copy_bound_tree(candidate_root, export)   # R5: exactly the canonical bound tree, never a name-filtered approximation
        except BoundTreeError as error:
            run.reason_code, run.reason = AUTHORITY_EXECUTION_UNAVAILABLE, f"the bound tree could not be copied: {error}"
            return run
        run.candidate_digest = _tree_digest(export, bound)
        try:
            validator = validator_factory(export)
            declare_execution_copy(validator, export)   # D2 S3 (creator provenance): THIS function made the git-less copy, so it, not the factory, declares it
            # SO-1R (owner ruling A, 2026-11-26): the run's private Maven head (``_cache_for`` below) starts from a byte-verified copy of the sealed
            # seed of the committed base of the factory's original workspace (every production factory binds it: requirement_closers / workflow
            # ``validator_for``). The head is this run's alone: its prepare and verify phases share it (MR-2 run 8: the verify phase reads
            # /kriya/cache/m2) and it dies with the run. The verdict is still produced fresh, offline, on the exact candidate bytes.
        except ContainmentSetupError as error:
            run.reason_code, run.reason = AUTHORITY_EXECUTION_UNAVAILABLE, f"containment refused: {error}"
            return run
        stage = _stage_assets(bundle, export)
        scopes.enter_context(validator.dependency_cache_scope())
        cache = _cache_for(validator, bundle.build_tool)
        try:
            if bundle.prepare is not None:
                run.prepare_result = _run_prepare(validator, bundle, export, cache)
                if run.prepare_result.get("timeout") or run.prepare_result.get("returncode") != 0:
                    run.reason_code = AUTHORITY_PREPARE_FAILED
                    run.reason = "the acquisition phase did not complete (environment outcome, never a verdict)"
                    return run
            # GRADLE-VERIFY-PHASE-CACHE-READONLY-001 (BACKEND-FINAL-CLOSURE-005, measured on the T3 baseline once
            # OD-1 let Gradle configure): the Kriya-managed build cache is mounted the way the gates' own offline
            # runs mount it - writable, network denied. The Gradle wrapper writes its distribution lock file and
            # the daemon registry into the Gradle user home before any task runs; read-only, every `./gradlew` in
            # the oracle died with "gradle-8.10.1-bin.zip.lck (Read-only file system)" and the verdict was never
            # produced (ORACLE_ENVIRONMENT_PROBLEM). The cache is Kriya's per-workspace scratch, never the
            # candidate, so writing to it grants the oracle nothing new; the network stays denied.
            run.verify_result = validator._run_cmd_with_timeout(  # pylint: disable=protected-access
                _rewrite_argv(bundle.verify, bundle.assets), cwd=export, timeout=bundle.timeout_seconds,
                network=NetworkAuthority.DENIED, dependency_cache_path=cache, dependency_cache_writable=cache is not None,
                workspace_path=export,
            )
        except ContainmentSetupError as error:
            run.reason_code, run.reason = AUTHORITY_EXECUTION_UNAVAILABLE, f"containment refused: {error}"
            return run
        changed = _assets_intact(bundle, stage)
        if changed is not None:
            run.reason_code, run.reason = AUTHORITY_ASSETS_CHANGED, f"asset {changed} changed during the run"
            return run
        if _tree_digest(export, bound) != run.candidate_digest:
            run.reason_code = AUTHORITY_CANDIDATE_CHANGED_DURING_RUN
            run.reason = "candidate files changed while the authority ran"
            return run
        result = run.verify_result
        if result.get("timeout"):
            run.reason_code, run.reason = AUTHORITY_TIMEOUT, f"verify exceeded {bundle.timeout_seconds}s"
            return run
        if result.get("target_started") is False:
            # FINITE-START-FACT-UNCONSUMED-001: a verifier that never started has no exit status of its own to read as PASS/FAIL, whatever number the launcher or the runtime answered.
            run.reason_code, run.reason = AUTHORITY_EXECUTION_UNAVAILABLE, "the contained verify command did not start (an environment outcome, never a verdict)"
            return run
        verdict_path = os.path.join(stage, VERDICT_FILE)
        if os.path.isfile(verdict_path):
            try:
                with open(verdict_path, "rb") as handle:
                    run.verdict_file = json.loads(handle.read().decode("utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                run.reason_code, run.reason = AUTHORITY_VERDICT_INCONSISTENT, "verdict.json is unreadable"
                return run
        code = result.get("returncode")
        exit_verdict = VERDICT_PASS if code == 0 else VERDICT_FAIL if code == 1 else VERDICT_INDETERMINATE
        declared = (run.verdict_file or {}).get("verdict") if isinstance(run.verdict_file, dict) else None
        if run.verdict_file is not None and declared != exit_verdict:
            run.reason_code = AUTHORITY_VERDICT_INCONSISTENT
            run.reason = f"verdict.json says {declared!r}, the exit code {code} says {exit_verdict}"
            return run
        run.verdict = exit_verdict
        run.reason_code = {VERDICT_PASS: AUTHORITY_PASSED, VERDICT_FAIL: AUTHORITY_FAILED}.get(exit_verdict, AUTHORITY_INDETERMINATE)
        run.reason = f"verify exited {code}"
        return run
    finally:
        scopes.close()
        shutil.rmtree(scratch, ignore_errors=True)


# ------------------------------------------------------------ closure

def close_requirements_with_authority_bundle(
    ledger: ObligationLedger, requirements: RequirementSet, bundle: AuthorityBundle, contract: VerificationContract, *,
    execute: Callable[[], AuthorityRun], source: str, revision: Any, base_revision: Optional[str] = None,
    greenfield_base_proven: Optional[Callable[[], bool]] = None, candidate_language: Optional[Callable[[], Optional[str]]] = None,
) -> List[Dict[str, Any]]:
    """Judge every requirement the contract bound to this bundle, from one
    run (``execute()``, lazily, only when a bound requirement is open):
    PASS -> the covered claim SATISFIED (operator sufficiency, HUMAN_ACCEPTED
    class, bound to the exact requirement text like a B3 approval); FAIL ->
    VIOLATED counter-evidence; anything else -> INDETERMINATE (nothing closes).
    Open means UNVERIFIED, PENDING, or UNKNOWN from a typed advisory-judge
    no-verdict (``requirements.judge_gave_no_verdict``).
    The record carries the contract's required claims."""
    from kriya.workflow.contract_compilation import CLOSER_EXTERNAL_ACCEPTANCE

    bound = [(rid, binding) for rid, binding in contract.binding_closers(CLOSER_EXTERNAL_ACCEPTANCE)
             if binding.authority_digest == bundle.digest]
    outcomes = requirement_outcomes(ledger, requirements)
    # TERMINAL-UNKNOWN-ORACLE-DISPATCH-001 (owner mandate 2026-11-25; B1 replay11 stopped REQUIREMENTS_UNRESOLVED with the
    # oracle never run): an advisory judge that gave no verdict for a typed reason never suppresses the stronger sealed oracle
    # the contract bound to the requirement. Any other UNKNOWN (and VIOLATED, and every closed outcome) is not dispatched.
    pending = [(rid, binding) for rid, binding in bound
               if outcomes.get(rid) in (RequirementOutcome.UNVERIFIED, RequirementOutcome.PENDING)
               or (outcomes.get(rid) is RequirementOutcome.UNKNOWN and judge_gave_no_verdict(ledger, rid))]
    if not pending:
        return []
    if bundle.is_greenfield:
        # GREENFIELD-AUTHORITY-BASE-001: a greenfield authority judges only the project generated from nothing. Both facts are proven by the caller's
        # repository evidence, never assumed: the run's base is Kriya's own empty bootstrap commit (``greenfield_base_proven``; absent or False refuses), and the
        # candidate's DETECTED language is the one the manifest declared (``candidate_language``; absent, unknown or different refuses). Neither runs the oracle.
        if greenfield_base_proven is None or greenfield_base_proven() is not True:
            return [{"requirement": rid, "kind": EXTERNAL_ACCEPTANCE_METHOD, "closed": False,
                     "authority_digest": bundle.digest, "reason_code": AUTHORITY_BASE_MISMATCH,
                     "reason": f"the authority binds a greenfield base ({GREENFIELD_BASE_REVISION}); the run's base "
                               f"({str(base_revision)[:12]}) is not proven to be an empty bootstrap commit"}
                    for rid, _binding in pending]
        detected = candidate_language() if candidate_language is not None else None
        if detected != bundle.language:
            return [{"requirement": rid, "kind": EXTERNAL_ACCEPTANCE_METHOD, "closed": False,
                     "authority_digest": bundle.digest, "reason_code": AUTHORITY_TOOLCHAIN_MISMATCH,
                     "reason": f"the authority declares a {bundle.language} project; the generated candidate is "
                               f"{detected or 'of unknown language'}"}
                    for rid, _binding in pending]
    elif base_revision is not None and base_revision != bundle.base_revision:
        # The bundle binds the workspace revision it was made for (review: a
        # milestone's later units move HEAD); another base never consumes it.
        return [{"requirement": rid, "kind": EXTERNAL_ACCEPTANCE_METHOD, "closed": False,
                 "authority_digest": bundle.digest, "reason_code": AUTHORITY_BASE_MISMATCH,
                 "reason": f"the authority binds base {bundle.base_revision[:12]}, the run's base is {base_revision[:12]}"}
                for rid, _binding in pending]
    run = execute()
    claims_map = contract.required_claims_by_requirement()
    attempts: List[Dict[str, Any]] = []
    for rid, binding in pending:
        # One run, one verdict, applied to every (requirement, claim) the contract bound to this bundle.
        coverage = bundle.coverage_entry(rid, binding.claim)
        requirement = requirements.get(rid)
        record = ledger.current(requirement_obligation_id(rid))
        evidence_id = (record.evidence or {}).get("evidence_id") if record is not None else None
        entry: Dict[str, Any] = {"requirement": rid, "claim": binding.claim, "kind": EXTERNAL_ACCEPTANCE_METHOD,
                                 "closed": False, "authority_digest": bundle.digest, "authority_id": bundle.authority_id,
                                 **run.evidence()}
        if coverage is None or requirement is None:
            entry["reason"] = "the bundle declares no coverage for this requirement and claim"
        elif not evidence_id:
            entry["reason"] = "the verdict has no evidence id to bind to"
        elif coverage.requirement_text_sha256 != _text_sha256(requirement.text):
            entry["reason"] = "the coverage was declared for other words"
        else:
            status = (ObligationStatus.SATISFIED if run.verdict == VERDICT_PASS
                      else ObligationStatus.VIOLATED if run.verdict == VERDICT_FAIL else ObligationStatus.INDETERMINATE)
            detail = {**run.evidence(), "required_claims": list(claims_map.get(rid) or (coverage.claim,)),
                      "approval_digest": bundle.digest, "closure_method": EXTERNAL_ACCEPTANCE_METHOD,
                      "approval": {"requirement_id": rid, "requirement_text_sha256": coverage.requirement_text_sha256,
                                   "accepted_strength": coverage.accepted_strength, "why": coverage.why},
                      "authority_id": bundle.authority_id, "visibility": bundle.visibility}
            record_requirement_claim(ledger, requirements, rid, coverage.claim, evidence_id=evidence_id,
                                     method=EXTERNAL_ACCEPTANCE_METHOD, detail=detail, source=source,
                                     revision=revision, status=status)
            entry.update({"status": status.value, "recorded": True})
        attempts.append(entry)
    # The requirement's outcome is read once every covered claim is recorded (a compound statement closes only
    # when all of them are), then reported on each of its entries.
    after_all = requirement_outcomes(ledger, requirements)
    for entry in attempts:
        if entry.pop("recorded", False):
            after = after_all[entry["requirement"]]
            entry.update({"outcome": after.value,
                          "closed": after in (RequirementOutcome.HUMAN_ACCEPTED, RequirementOutcome.CLOSED_BY_EVIDENCE),
                          "violated": after is RequirementOutcome.VIOLATED})
    return attempts


def authority_template(bundle_dir: str, requirement_set: RequirementSet, goal: str, *, base_revision: str,
                       language: str, build_tool: str, verify: Sequence[str], prepare: Optional[Sequence[str]],
                       covers: Iterable[Tuple[str, str, Optional[str], str]], authority_id: str,
                       timeout_seconds: int = 900, original_oracle: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """An operator's manifest skeleton for the assets present under
    ``bundle_dir`` (digests computed) and the given coverage tuples
    (requirement id, claim, accepted strength, why); the operator reviews and
    saves it beside the assets. Kriya never authors coverage itself."""
    assets: Dict[str, str] = {}
    for current, _dirs, files in os.walk(bundle_dir):
        for name in sorted(files):
            full = os.path.join(current, name)
            rel = os.path.relpath(full, bundle_dir)
            if rel == "manifest.json" or rel.endswith(".json") and rel.startswith("manifest"):
                continue
            with open(full, "rb") as handle:
                assets[rel] = _sha256(handle.read())
    return {"format": AUTHORITY_FORMAT, "authority_id": authority_id, "type": AUTHORITY_TYPE,
            "goal_sha256": goal_identity(goal), "requirement_set_sha256": requirement_set.digest,
            "base_revision": base_revision, "assets": assets, "prepare": list(prepare) if prepare else None,
            "verify": list(verify), "timeout_seconds": timeout_seconds,
            "toolchain": {"language": language, "build_tool": build_tool}, "verdict_protocol": "exit_code",
            "visibility": VISIBILITY_HIDDEN,
            "covers": [{"requirement_id": rid, "requirement_text_sha256": _text_sha256(requirement_set.get(rid).text),
                        "claim": claim, "accepted_strength": strength, "accept_as_sufficient": True, "why": why}
                       for rid, claim, strength, why in covers],
            **({"original_oracle": dict(original_oracle)} if original_oracle else {})}

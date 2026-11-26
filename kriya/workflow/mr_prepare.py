"""MR-2 step C: durable prepare-without-apply and model-free apply of ONE repository of a multi-repository change.

Two modes of the existing enforce run (``mr_mode``), nothing else:

* **prepare** - the plan runs normally (Planner, Developer, every unit gate, every terminal gate) in the plan sandbox. When the complete
  candidate is commit-eligible, the run persists the prepared record (``.kriya/control/prepared_candidate.json``) and returns
  READY_TO_APPLY BEFORE the canonical mutation path, whatever the approval triggers or autonomy say. Nothing reaches the real workspace.
  Generated-but-unverified work is never READY_TO_APPLY: no record is written unless the terminal gates passed, and only when every unit's
  accepted work is in the durable accepted-candidate snapshot (S8), so apply can replay all of it.
* **apply** - a new process, the existing resume. The Planner is NOT called: the frozen planning artifact (the exact Planner response the
  prepare run admitted, after any repair) enters at the Planner boundary and goes through the canonical parse/normalize/reconcile/validate
  path; a plan that would need repair, or whose raw or effective hash differs, is refused. Every unit is REPLAYED from the snapshot through
  its own gates (no Developer: any other invocation is refused), the terminal gates run fresh (no gate verdict is reused), the re-derived
  candidate subject must equal the prepared subject, and only then is the authentic exact-set human approval (kriya/config/mr_approval.py)
  consulted. The mutation stays with ``commit_verified_candidate``, unchanged, which re-binds the bytes it writes.

The record is evidence, not authority: it holds identities, never a verdict anything trusts. Its digest is part of the approved member.
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from kriya.config.mr_approval import (
    APPLIED,
    APPLYING,
    FAILED,
    MR_APPROVAL_REASON_CODES,
    PENDING,
    RECOVERY_REQUIRED,
    MRApprovalRefused,
    authorize_member_apply,
    load_journal,
    record_member_outcome,
)
from kriya.context.workspace_identity import workspace_identity
from kriya.control.checkpoint import compute_registry_hash
from kriya.control.persistence import load_contract_registry
from kriya.policy.approval import (
    APPROVAL_GRANTED,
    ApprovalDecision,
    ApprovalOutcome,
    MutationApproval,
    mutation_approval_id,
)
from kriya.tools.protected_artifacts import binding_identity, load_protected_artifacts, verify_store

MR_MODE_PREPARE = "prepare"
MR_MODE_PREFLIGHT = "preflight"     # R3: model-free first-pass re-admission + full-replay eligibility; promotes VERIFIED -> READY_TO_APPLY
MR_MODE_APPLY = "apply"
MR_MODES = (MR_MODE_PREPARE, MR_MODE_PREFLIGHT, MR_MODE_APPLY)
MODEL_FREE_MODES = (MR_MODE_PREFLIGHT, MR_MODE_APPLY)
MR_KWARGS = ("mr_mode", "mr_set_digest", "mr_write_paths")   # run options of the enforce loop only; never forwarded to a unit's run_generation_workflow

PREPARED_SCHEMA = "kriya.mr.prepared_candidate/1"
VERIFIED = "VERIFIED"               # prepare: every gate passed on exactly this candidate; not yet shown to reproduce model-free
READY_TO_APPLY = "READY_TO_APPLY"   # preflight: the frozen artifact re-admits first-pass and every unit is replay-eligible
TRIGGER_MR_GLOBAL_APPROVAL = "mr_global_approval"

PREPARED_CANDIDATE_NOT_REPRODUCIBLE = "PREPARED_CANDIDATE_NOT_REPRODUCIBLE"    # a unit cannot be replayed exactly / a regeneration was attempted
PREPARED_RECORD_MISSING = "PREPARED_RECORD_MISSING"
PREPARED_RECORD_INVALID = "PREPARED_RECORD_INVALID"
PREPARED_WORKSPACE_CHANGED = "PREPARED_WORKSPACE_CHANGED"                    # another repository / workspace identity
PREPARED_BASE_CHANGED = "PREPARED_BASE_CHANGED"                              # HEAD commit/tree or a touched file's base moved
PREPARED_PLAN_NOT_REPRODUCIBLE = "PREPARED_PLAN_NOT_REPRODUCIBLE"            # the frozen artifact needs repair or yields another plan
PREPARED_AUTHORITY_CHANGED = "PREPARED_AUTHORITY_CHANGED"                    # goal, requirement contract, acceptance approval, verification contract
PREPARED_UPSTREAM_ARTIFACT_CHANGED = "PREPARED_UPSTREAM_ARTIFACT_CHANGED"    # the protected upstream artifacts (step D) are not the prepared ones
PREPARED_SUBJECT_CHANGED = "PREPARED_SUBJECT_CHANGED"                        # the re-verified candidate is not the prepared subject
PREPARED_VERIFICATION_FAILED = "PREPARED_VERIFICATION_FAILED"                # the fresh terminal gates did not pass in the apply run
PREPARE_REQUIRES_ISOLATED_CANDIDATE = "PREPARE_REQUIRES_ISOLATED_CANDIDATE"
PREPARE_CANDIDATE_NOT_CAPTURED = "PREPARE_CANDIDATE_NOT_CAPTURED"            # some unit's work is not in the durable snapshot
MR_MODEL_BACKED_GATE_ENABLED = "MR_MODEL_BACKED_GATE_ENABLED"                # a gate that asks a model is on: an apply could not run it model-free
PREPARED_CONTRACT_REGISTRY_CHANGED = "PREPARED_CONTRACT_REGISTRY_CHANGED"
MR_MODE_REQUIRES_ENFORCE = "MR_MODE_REQUIRES_ENFORCE"                        # prepare/apply exist only on the structured enforce path
MR_MODE_INVALID = "MR_MODE_INVALID"
PREPARED_REASON_CODES = frozenset({
    PREPARED_CANDIDATE_NOT_REPRODUCIBLE, PREPARED_RECORD_MISSING, PREPARED_RECORD_INVALID, PREPARED_WORKSPACE_CHANGED, PREPARED_BASE_CHANGED,
    PREPARED_PLAN_NOT_REPRODUCIBLE, PREPARED_AUTHORITY_CHANGED, PREPARED_UPSTREAM_ARTIFACT_CHANGED, PREPARED_SUBJECT_CHANGED,
    PREPARED_VERIFICATION_FAILED, MR_MODEL_BACKED_GATE_ENABLED, PREPARED_CONTRACT_REGISTRY_CHANGED, MR_MODE_REQUIRES_ENFORCE, PREPARE_REQUIRES_ISOLATED_CANDIDATE, PREPARE_CANDIDATE_NOT_CAPTURED, MR_MODE_INVALID,
})

# A resume branch that refused reuse -> the apply refusal it means.
_RESUME_REASON_REFUSAL = {
    "REQUIREMENT_CONTRACT_CHANGED": PREPARED_AUTHORITY_CHANGED, "ACCEPTANCE_APPROVAL_CHANGED": PREPARED_AUTHORITY_CHANGED,
    "VERIFICATION_CONTRACT_CHANGED": PREPARED_AUTHORITY_CHANGED, "PLAN_CHANGED": PREPARED_PLAN_NOT_REPRODUCIBLE,
}


class PreparedPreflightPassed(Exception):
    """The preflight's only success exit (before any unit invocation or gate): ``record`` is now READY_TO_APPLY."""

    def __init__(self, record: Mapping[str, Any]) -> None:
        super().__init__("READY_TO_APPLY")
        self.record = dict(record)


class PreparedApplyRefused(Exception):
    """A prepare or apply that must stop with nothing applied (``reason_code`` in PREPARED_REASON_CODES or MR_APPROVAL_REASON_CODES)."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


def mr_mode_of(legacy_kwargs: Mapping[str, Any]) -> Optional[str]:
    mode = legacy_kwargs.get("mr_mode")
    if mode is not None and mode not in MR_MODES:
        raise PreparedApplyRefused(MR_MODE_INVALID, f"mr_mode must be one of {MR_MODES}, got {mode!r}")
    if mode == MR_MODE_APPLY and not isinstance(legacy_kwargs.get("mr_set_digest"), str):
        raise PreparedApplyRefused(MR_MODE_INVALID, "an apply names the approved set digest (mr_set_digest)")
    return mode


def mr_write_scope_of(legacy_kwargs: Mapping[str, Any]) -> Optional[Tuple[str, ...]]:
    """The operator-authorized write scope of this repository's part of an MR change (the manifest's write_paths, handed to the run by the
    coordinator as ``mr_write_paths``), or None outside MR / when none was handed. Plan validation refuses planned files outside it
    (PLAN_WRITE_SCOPE_EXCEEDED); the Planner can never set or widen it. A malformed scope is a typed refusal, never ignored."""
    scope = legacy_kwargs.get("mr_write_paths")
    if scope is None:
        return None
    if (legacy_kwargs.get("mr_mode") is None or not isinstance(scope, (list, tuple)) or not scope
            or any(not isinstance(p, str) or not p or os.path.isabs(p) or ".." in p.replace("\\", "/").split("/") for p in scope)):
        raise PreparedApplyRefused(MR_MODE_INVALID, f"mr_write_paths must be a non-empty list of repository-relative paths of an MR run, got {scope!r}")
    return tuple(scope)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")).hexdigest()


def review_digest(review: Optional[str]) -> Optional[str]:
    return hashlib.sha256(review.encode("utf-8")).hexdigest() if isinstance(review, str) else None


def goal_digest(goal: str) -> str:
    return hashlib.sha256(goal.encode("utf-8")).hexdigest()


def contract_registry_identity(workspace_path: str) -> str:
    """The PRD-029 ContractRegistry the commit transition is built on (an unreadable registry raises: never read as empty)."""
    return compute_registry_hash(load_contract_registry(workspace_path).to_dict())


def model_backed_gates(autonomy: Any) -> Tuple[str, ...]:
    """The enabled gates that ask a model for their verdict: run verification (its judge and grader) and the spec-compliance requirement
    judge, each enabled by its own autonomy flag (the flags the gates themselves read: gate_orchestrator / terminal_gate_service). An apply is
    model-free and no verdict is carried, so neither a prepare nor an apply runs with one on (MR_MODEL_BACKED_GATE_ENABLED). An absent autonomy
    section counts as enabled for run verification (its default is True): fail closed."""
    if autonomy is None:
        return ("autonomy.run_verification_enabled",)
    gates = []
    if getattr(autonomy, "run_verification_enabled", False) is not False:
        gates.append("autonomy.run_verification_enabled")
    if getattr(autonomy, "spec_compliance_enabled", False) is not False:
        gates.append("autonomy.spec_compliance_enabled")
    return tuple(gates)


def refuse_model_backed_gates(autonomy: Any) -> None:
    gates = model_backed_gates(autonomy)
    if gates:
        raise PreparedApplyRefused(MR_MODEL_BACKED_GATE_ENABLED,
                                   f"a multi-repository change is prepared and applied only without model-judged gates; enabled: {list(gates)}")


def upstream_artifact_identity(workspace_path: str) -> Optional[str]:
    """The identity of the protected upstream artifacts this repository's verification consumes (MR-2 step D), None when it consumes none.
    An invalid binding raises (ProtectedArtifactError): it is never read as 'none'."""
    return binding_identity(load_protected_artifacts(workspace_path))


def build_prepared_record(
    *, workspace_path: str, run_id: str, goal: str, plan_text: str, repair_attempts: int, plan_hash: str, effective_plan_hash: str,
    requirement_contract_digest: Optional[str], acceptance_approval_digest: Optional[str], verification_contract_digest: str,
    base_commit: Optional[str], tree_hash: Optional[str], accepted_units: Mapping[str, str], unit_reviews: Mapping[str, str], subject_digest: str,
) -> Dict[str, Any]:
    return {
        "schema": PREPARED_SCHEMA, "state": VERIFIED, "run_id": run_id,
        "root": os.path.realpath(workspace_path), "workspace_id": workspace_identity(workspace_path),
        "base_commit": base_commit, "tree_hash": tree_hash, "goal_digest": goal_digest(goal),
        # The exact Planner response the run ADMITTED (after any bounded repair): the apply run's plan is re-derived from these bytes.
        "planning_artifact": {"plan_text": plan_text, "repair_attempts": repair_attempts},
        "plan_hash": plan_hash, "effective_plan_hash": effective_plan_hash,
        "requirement_contract_digest": requirement_contract_digest, "acceptance_approval_digest": acceptance_approval_digest,
        "verification_contract_digest": verification_contract_digest,
        "upstream_artifacts": upstream_artifact_identity(workspace_path),
        "contract_registry": contract_registry_identity(workspace_path),
        "accepted_units": dict(sorted(accepted_units.items())), "unit_reviews": dict(sorted(unit_reviews.items())), "subject_digest": subject_digest,
        "verification": {"terminal_gates": "COMMIT_ELIGIBLE", "run_id": run_id},   # audit only: an apply runs every gate again
    }


def applied_record(record: Mapping[str, Any], run_id: str) -> Dict[str, Any]:
    return {**{key: value for key, value in record.items() if not key.startswith("_")}, "state": APPLIED, "applied_by_run": run_id}


def superseded_record(run_id: str) -> Dict[str, Any]:
    return {"schema": PREPARED_SCHEMA, "state": "SUPERSEDED", "run_id": run_id}


def prepared_digest(record: Mapping[str, Any]) -> str:
    # The record's own content; the persistence owner's stamps (``_workspace``, ``_run_record``) are excluded.
    return _digest({key: record[key] for key in sorted(record) if not key.startswith("_")})


def ready_record(record: Mapping[str, Any], run_id: str) -> Dict[str, Any]:
    return {**{key: value for key, value in record.items() if not key.startswith("_")}, "state": READY_TO_APPLY, "preflight_run": run_id}


def load_valid_prepared(workspace_path: str, load: Any, *, state: str = READY_TO_APPLY) -> Dict[str, Any]:
    try:
        record = load(workspace_path)
    except Exception as error:      # another workspace's document, an unreadable store
        raise PreparedApplyRefused(PREPARED_RECORD_INVALID, f"the prepared record cannot be read: {error}") from error
    if record is None:
        raise PreparedApplyRefused(PREPARED_RECORD_MISSING, "this repository has no prepared candidate")
    required = ("schema", "state", "root", "workspace_id", "planning_artifact", "plan_hash", "effective_plan_hash", "subject_digest",
                "accepted_units", "goal_digest", "base_commit", "tree_hash", "upstream_artifacts", "verification_contract_digest",
                "contract_registry")
    artifact = record.get("planning_artifact") if isinstance(record, Mapping) else None
    if (not isinstance(record, Mapping) or any(key not in record for key in required) or record["schema"] != PREPARED_SCHEMA
            or record["state"] != state or not isinstance(artifact, Mapping) or not isinstance(artifact.get("plan_text"), str)
            or not isinstance(record["accepted_units"], Mapping) or not record["accepted_units"]):
        raise PreparedApplyRefused(PREPARED_RECORD_INVALID, f"the prepared record is not a {state} record")
    return dict(record)


def prepared_member(workspace_path: str, load: Any) -> Dict[str, Any]:
    """This repository's member of a global approval set, from its prepared record (the coordinator and ``kriya mr approve`` build sets from it)."""
    return member_of_record(load_valid_prepared(workspace_path, load))


def member_of_record(record: Mapping[str, Any]) -> Dict[str, Any]:
    return {"contract_registry": record["contract_registry"], "root": record["root"], "workspace_id": record["workspace_id"], "base_commit": record["base_commit"],
            "tree_hash": record["tree_hash"], "plan_hash": record["plan_hash"], "effective_plan_hash": record["effective_plan_hash"],
            "subject_digest": record["subject_digest"], "prepared_digest": prepared_digest(record),
            "upstream_artifacts": record["upstream_artifacts"]}


def check_apply_preconditions(
    record: Mapping[str, Any], *, workspace_path: str, goal: str, base_commit: Optional[str], tree_hash: Optional[str],
) -> None:
    """Before planning: the record is this repository's, at the same base, for the same goal and the same upstream artifacts."""
    if record["root"] != os.path.realpath(workspace_path) or record["workspace_id"] != workspace_identity(workspace_path):
        raise PreparedApplyRefused(PREPARED_WORKSPACE_CHANGED, f"the prepared record belongs to {record['root']}")
    if record["base_commit"] != base_commit or record["tree_hash"] != tree_hash:
        raise PreparedApplyRefused(PREPARED_BASE_CHANGED, "the repository HEAD commit/tree is not the prepared base")
    if record["goal_digest"] != goal_digest(goal):
        raise PreparedApplyRefused(PREPARED_AUTHORITY_CHANGED, "the goal is not the prepared goal")
    try:
        current_upstream = upstream_artifact_identity(workspace_path)
        for artifact in load_protected_artifacts(workspace_path):
            verify_store(artifact)      # the bound bytes are still the stored bytes (a substituted jar keeps the binding's digests)
    except Exception as error:
        raise PreparedApplyRefused(PREPARED_UPSTREAM_ARTIFACT_CHANGED, f"the upstream artifact binding is invalid: {error}") from error
    if record["upstream_artifacts"] != current_upstream:
        raise PreparedApplyRefused(PREPARED_UPSTREAM_ARTIFACT_CHANGED, "the protected upstream artifacts are not the prepared ones")
    try:
        current_registry = contract_registry_identity(workspace_path)
    except Exception as error:
        raise PreparedApplyRefused(PREPARED_CONTRACT_REGISTRY_CHANGED, f"the contract registry cannot be read: {error}") from error
    if record["contract_registry"] != current_registry:
        raise PreparedApplyRefused(PREPARED_CONTRACT_REGISTRY_CHANGED, "the contract registry is not the prepared one")


def check_admitted_plan(record: Mapping[str, Any], *, plan_hash: str, effective_plan_hash: str, repair_attempts: int) -> None:
    if repair_attempts or plan_hash != record["plan_hash"] or effective_plan_hash != record["effective_plan_hash"]:
        raise PreparedApplyRefused(PREPARED_PLAN_NOT_REPRODUCIBLE, "the frozen planning artifact does not reproduce the admitted plan")


def check_authorities(record: Mapping[str, Any], *, requirement_contract_digest: Optional[str], acceptance_approval_digest: Optional[str],
                      verification_contract_digest: str) -> None:
    if (record.get("requirement_contract_digest") != requirement_contract_digest
            or record.get("acceptance_approval_digest") != acceptance_approval_digest
            or record["verification_contract_digest"] != verification_contract_digest):
        raise PreparedApplyRefused(PREPARED_AUTHORITY_CHANGED, "a requirement/acceptance/verification authority is not the prepared one")


def check_full_replay(record: Mapping[str, Any], *, resume_decision: Optional[Mapping[str, Any]], replayable: Mapping[str, Any],
                      plan_unit_ids: Sequence[str]) -> None:
    """Every unit of the plan is replayed from the prepared snapshot, nothing is generated."""
    decision = dict(resume_decision or {})
    reason = decision.get("reason")
    if reason in _RESUME_REASON_REFUSAL:
        raise PreparedApplyRefused(_RESUME_REASON_REFUSAL[reason], f"the resume refused reuse: {reason}")
    refused = decision.get("replay_refused") or {}
    if any(code == "ACCEPTED_SNAPSHOT_BASE_CHANGED" for code in refused.values()):
        raise PreparedApplyRefused(PREPARED_BASE_CHANGED, f"a prepared unit's base moved: {sorted(refused)}")
    if (reason != "ACCEPTED_CANDIDATE_REPLAY" or refused or set(replayable) != set(plan_unit_ids)
            or {unit: getattr(replayable[unit], "binding_digest", None) for unit in replayable} != dict(record["accepted_units"])
            or {unit: review_digest(getattr(replayable[unit], "carried_review", None)) for unit in replayable} != dict(record.get("unit_reviews") or {})):
        raise PreparedApplyRefused(PREPARED_CANDIDATE_NOT_REPRODUCIBLE,
                                   f"not every unit replays from the prepared snapshot (reason {reason}, refused {refused})")


def apply_terminal_approval(record: Mapping[str, Any], *, set_digest: str, workspace_path: str, run_id: str,
                            subject_digest: str) -> MutationApproval:
    """The approval the canonical commit is handed in apply mode: the re-verified subject is the prepared one, and the authentic global
    approval authorizes exactly it, now (kriya/config/mr_approval.authorize_member_apply marks the member APPLYING)."""
    if subject_digest != record["subject_digest"]:
        raise PreparedApplyRefused(PREPARED_SUBJECT_CHANGED, "the re-verified candidate is not the prepared subject")
    try:
        authorize_member_apply(set_digest, member=member_of_record(record), run_id=run_id)
    except MRApprovalRefused as refusal:
        raise PreparedApplyRefused(refusal.reason_code, refusal.detail) from refusal
    return MutationApproval(subject_digest=subject_digest, root=os.path.realpath(workspace_path), run_id=run_id, required=True,
                            triggers=(TRIGGER_MR_GLOBAL_APPROVAL,), outcome=ApprovalOutcome(ApprovalDecision.APPROVED, APPROVAL_GRANTED),
                            approval_id=mutation_approval_id(subject_digest))


def record_apply_outcome(workspace_path: str, *, set_digest: Optional[str], run_id: str, state: str, reason_code: Optional[str],
                         detail: Optional[str], save: Any) -> Tuple[Optional[str], Optional[str]]:
    """The precise per-repository outcome (workspace document) and its journal entry. -> (global state, error). Best effort on each half,
    and never raises: the workspace outcome was already decided. A refusal before the set was ever validated leaves no journal entry."""
    errors = []
    try:
        save(workspace_path, {"schema": "kriya.mr.apply_outcome/1", "run_id": run_id, "set_digest": set_digest, "state": state,
                              "reason_code": reason_code, "detail": detail})
    except Exception as error:
        errors.append(f"apply outcome: {type(error).__name__}: {error}")
    global_state = None
    if set_digest and reason_code in MR_APPROVAL_REASON_CODES:
        # An authorization refusal (no approval, an unvalidated set, out of order, not pending, not a member) means this apply was never
        # entitled to touch the set: the journal is left exactly as it was.
        set_digest_for_journal = None
    else:
        set_digest_for_journal = set_digest
    if set_digest_for_journal:
        try:
            journal = load_journal(set_digest)
            entry = next((e for e in (journal or {}).get("members", ()) if e.get("root") == os.path.realpath(workspace_path)), None)
            # Only a member this apply was entitled to attempt gets an outcome: a refused re-apply of an APPLIED member, an out-of-order
            # or foreign apply never rewrites the journal.
            if entry is not None and entry.get("state") in (PENDING, APPLYING):
                global_state = record_member_outcome(set_digest, root=os.path.realpath(workspace_path), state=state,
                                                     detail=reason_code)["global_state"]
            elif journal is not None:
                global_state = journal.get("global_state")
        except Exception as error:
            errors.append(f"journal: {type(error).__name__}: {error}")
    return global_state, "; ".join(errors) or None


def commit_outcome_state(completed: bool, failure: Optional[Mapping[str, Any]]) -> str:
    if completed:
        return APPLIED
    return FAILED if (failure or {}).get("workspace_state") == "UNCHANGED" else RECOVERY_REQUIRED


def candidate_paths(snapshot: Mapping[str, Any]) -> Tuple[str, ...]:
    """Every repository-relative path the accepted candidate writes (the S8 snapshot's files)."""
    units = snapshot.get("units") if isinstance(snapshot, Mapping) else None
    return tuple(sorted({item["path"] for entry in (units or {}).values() for item in entry.get("files", ())}))


def candidate_overlay(snapshot: Mapping[str, Any], record: Mapping[str, Any], workspace_path: str) -> Dict[str, str]:
    """path -> exact candidate text, for promotion builds: derived ONLY from the snapshot units the validated prepared ``record`` names, each re-bound
    to its recorded digest (the bytes the prepared subject binds). The snapshot names exactly those units; a path two units write with different
    text has no single exact content (the result would depend on replay order) - refused, never resolved by iteration order."""
    from kriya.workflow.accepted_candidate import bound_entry_files

    units, accepted = (snapshot.get("units") if isinstance(snapshot, Mapping) else None), dict(record["accepted_units"])
    if not isinstance(units, Mapping) or set(units) != set(accepted):
        raise PreparedApplyRefused(PREPARED_CANDIDATE_NOT_REPRODUCIBLE, "the accepted snapshot does not hold exactly the prepared units")
    overlay: Dict[str, str] = {}
    for unit, digest in sorted(accepted.items()):
        try:
            files = bound_entry_files(units[unit], workspace_path, digest)
        except (KeyError, TypeError, ValueError) as error:
            raise PreparedApplyRefused(PREPARED_CANDIDATE_NOT_REPRODUCIBLE, f"unit {unit}: {error}") from error
        for path, content in files:
            if overlay.get(path, content) != content:
                raise PreparedApplyRefused(PREPARED_CANDIDATE_NOT_REPRODUCIBLE, f"{path} is written by more than one unit with different text")
            overlay[path] = content
    return overlay

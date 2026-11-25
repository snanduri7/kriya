"""MR-2 step C: the ONE human approval of a multi-repository change and its durable application journal.

What one approval binds. The complete, ORDERED repository set of the change: for every member its real root, workspace identity, base
commit and tree, admitted plan hashes, prepared candidate subject digest, prepared-record digest and the identity of the upstream artifacts
its verification consumed (MR-2 step D). The set is digested canonically; the approval names that digest. Nothing is approved per
repository: membership of one repository in some approval authorizes nothing (``begin_set_application`` validates the WHOLE set first).

Provenance (the SEC-009 P2 model, kriya/config/authority_approval.py, reused - not a stronger one):
* the store is the Kriya-owned authority home (``KRIYA_AUTHORITY_HOME``, else ``~/.kriya/authority``), subdirectory ``mr/``, OUTSIDE every
  member workspace (checked by filesystem identity on every load), so repository content can never ship an approval;
* an approval is looked up ONLY by its set digest in that store: no caller-supplied path, file or digest is ever accepted as one;
* the only writer is ``grant_set_approval``, called only by the interactive ``kriya mr approve`` command after a person typed the set
  digest's prefix (tests/test_mr2_prepared_apply.py pins that nothing else in ``kriya/`` references it - the coordinator may request or deny,
  never grant);
* each artifact carries an integrity digest over its own content and a random nonce.
Honest limit (the same as SEC-009's): this is not a cryptographic signature. A process running as the same OS user, outside Kriya's
containment, can write that directory; the contained model and repository content cannot.

The journal (``<set digest>.journal.json``, same directory) is coordination state, not authority: it can never grant. It records that the
complete set was validated against the approval before the first apply, which member is applying, and each member's precise outcome, so
a later apply accounts for earlier legitimate applies without permitting drift or set substitution. Global states never claim distributed
atomicity: one APPLIED member followed by a failed one is RECOVERY_REQUIRED, never success, and nothing here rolls a member back.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from kriya.config.environment import authority_home
from kriya.platform.filesystem_semantics import PathRelation, path_relation
from kriya.platform.private_store import ensure_private_directory, ensure_private_file

APPROVAL_SCHEMA = "kriya.mr.global_approval/1"
SET_SCHEMA = "kriya.mr.approval_set/1"
JOURNAL_SCHEMA = "kriya.mr.apply_journal/1"
PROVENANCE_INTERACTIVE_CLI = "kriya_mr_approve_interactive"

# The fields of one member; every one is bound by the set digest.
MEMBER_FIELDS = ("root", "workspace_id", "base_commit", "tree_hash", "plan_hash", "effective_plan_hash", "subject_digest",
                 "prepared_digest", "upstream_artifacts", "contract_registry")

MR_APPROVAL_MISSING = "MR_APPROVAL_MISSING"                   # no approval for this set digest in the store
MR_APPROVAL_INVALID = "MR_APPROVAL_INVALID"                   # not an approval, integrity or set digest does not verify, wrong provenance
MR_APPROVAL_STORE_INSIDE_WORKSPACE = "MR_APPROVAL_STORE_INSIDE_WORKSPACE"
MR_APPROVAL_SET_MISMATCH = "MR_APPROVAL_SET_MISMATCH"         # the current repository set is not exactly the approved one
MR_APPROVAL_NOT_A_MEMBER = "MR_APPROVAL_NOT_A_MEMBER"         # this repository / subject is not in the approved set
MR_JOURNAL_NOT_VALIDATED = "MR_JOURNAL_NOT_VALIDATED"         # the complete set was never validated before this apply
MR_JOURNAL_INVALID = "MR_JOURNAL_INVALID"
MR_APPLY_OUT_OF_ORDER = "MR_APPLY_OUT_OF_ORDER"               # an earlier member of the order is not APPLIED
MR_APPLY_NOT_PENDING = "MR_APPLY_NOT_PENDING"                 # this member already applied, failed or is in doubt
MR_SET_NOT_APPLICABLE = "MR_SET_NOT_APPLICABLE"               # the set already ended FAILED / RECOVERY_REQUIRED
MR_APPROVAL_REASON_CODES = frozenset({
    MR_APPROVAL_MISSING, MR_APPROVAL_INVALID, MR_APPROVAL_STORE_INSIDE_WORKSPACE, MR_APPROVAL_SET_MISMATCH, MR_APPROVAL_NOT_A_MEMBER,
    MR_JOURNAL_NOT_VALIDATED, MR_JOURNAL_INVALID, MR_APPLY_OUT_OF_ORDER, MR_APPLY_NOT_PENDING, MR_SET_NOT_APPLICABLE,
})

PENDING, APPLYING, APPLIED, FAILED, RECOVERY_REQUIRED = "PENDING", "APPLYING", "APPLIED", "FAILED", "RECOVERY_REQUIRED"
VALIDATED = "VALIDATED"
MEMBER_OUTCOMES = frozenset({APPLIED, FAILED, RECOVERY_REQUIRED})


class MRApprovalRefused(Exception):
    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def store_directory() -> str:
    return os.path.join(os.path.realpath(authority_home()), "mr")


def _approval_path(set_digest: str) -> str:
    if not isinstance(set_digest, str) or len(set_digest) != 64 or any(c not in "0123456789abcdef" for c in set_digest):
        raise MRApprovalRefused(MR_APPROVAL_INVALID, "a set digest is 64 lowercase hex characters")
    return os.path.join(store_directory(), f"{set_digest}.json")


def _journal_path(set_digest: str) -> str:
    return _approval_path(set_digest)[:-len(".json")] + ".journal.json"


def _write_private(path: str, payload: Dict[str, Any]) -> None:
    ensure_private_directory(os.path.dirname(path))     # the declared private-store owner: this user's own 0700 directory, never a symlink
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _read(path: str) -> Optional[Any]:
    try:
        if not ensure_private_file(path):      # raises for a symlink, a non-regular file or another owner's file
            return None
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RuntimeError):     # RuntimeError: PrivateStoreUnsafeError - an unsafe file is never read as an approval
        return "unreadable"


def canonical_member(member: Mapping[str, Any]) -> Dict[str, Any]:
    if not isinstance(member, Mapping) or set(member) != set(MEMBER_FIELDS):
        raise MRApprovalRefused(MR_APPROVAL_INVALID, f"a member names exactly {MEMBER_FIELDS}")
    return {field: member[field] for field in MEMBER_FIELDS}


def approval_set(members: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """The ordered set one approval binds (application order = list order)."""
    canonical = [canonical_member(member) for member in members]
    roots = [member["root"] for member in canonical]
    if not canonical or len(set(roots)) != len(roots):
        raise MRApprovalRefused(MR_APPROVAL_INVALID, "a set is a non-empty ordered list of distinct repositories")
    return {"schema": SET_SCHEMA, "members": canonical}


def set_digest_of(members: Sequence[Mapping[str, Any]]) -> str:
    return _sha256(approval_set(members))


def grant_set_approval(members: Sequence[Mapping[str, Any]]) -> str:
    """THE writer of a global approval. Called only by the interactive ``kriya mr approve`` after a person confirmed exactly this set."""
    the_set = approval_set(members)
    digest = _sha256(the_set)
    _check_store_outside(the_set)
    body = {"schema": APPROVAL_SCHEMA, "set": the_set, "set_digest": digest, "granted_at": _now(),
            "provenance": PROVENANCE_INTERACTIVE_CLI, "nonce": secrets.token_hex(16)}
    _write_private(_approval_path(digest), {**body, "artifact_digest": _sha256(body)})
    return digest


def _check_store_outside(the_set: Mapping[str, Any]) -> None:
    store = store_directory()
    for member in the_set["members"]:
        if path_relation(member["root"], store) is not PathRelation.OUTSIDE:
            raise MRApprovalRefused(MR_APPROVAL_STORE_INSIDE_WORKSPACE, f"the approval store {store} is inside {member['root']}")


def load_set_approval(set_digest: str) -> Dict[str, Any]:
    """The verified approval of ``set_digest`` from the Kriya-owned store, or MRApprovalRefused. Every check is on the stored bytes."""
    document = _read(_approval_path(set_digest))
    if document is None:
        raise MRApprovalRefused(MR_APPROVAL_MISSING, f"no global approval exists for set {set_digest[:12]}")
    try:
        body = {key: document[key] for key in ("schema", "set", "set_digest", "granted_at", "provenance", "nonce")}
        valid = (set(document) == set(body) | {"artifact_digest"} and body["schema"] == APPROVAL_SCHEMA
                 and body["provenance"] == PROVENANCE_INTERACTIVE_CLI and document["artifact_digest"] == _sha256(body)
                 and body["set_digest"] == set_digest and _sha256(approval_set(body["set"]["members"])) == set_digest
                 and body["set"]["schema"] == SET_SCHEMA)
    except (KeyError, TypeError, MRApprovalRefused):
        valid = False
    if not valid:
        raise MRApprovalRefused(MR_APPROVAL_INVALID, f"the stored approval of set {set_digest[:12]} does not verify")
    _check_store_outside(document["set"])
    return document


def _load_journal(set_digest: str) -> Optional[Dict[str, Any]]:
    journal = _read(_journal_path(set_digest))
    if journal is None:
        return None
    if (not isinstance(journal, dict) or journal.get("schema") != JOURNAL_SCHEMA or journal.get("set_digest") != set_digest
            or not isinstance(journal.get("members"), list)):
        raise MRApprovalRefused(MR_JOURNAL_INVALID, f"the application journal of set {set_digest[:12]} is not a journal")
    return journal


def _global_state(states: List[str]) -> str:
    if all(state == APPLIED for state in states):
        return APPLIED
    if RECOVERY_REQUIRED in states or (APPLIED in states and FAILED in states):
        return RECOVERY_REQUIRED
    if FAILED in states:
        return FAILED
    return APPLYING if (APPLYING in states or APPLIED in states) else VALIDATED


def begin_set_application(set_digest: str, current_members: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Validate the COMPLETE set before an apply: every member as it stands now must equal the approved member, except a member the journal
    already records APPLIED (its prepared record is consumed; its journal entry, bound to the same approved member, stands for it). Creates
    the journal on the first call. Raises MRApprovalRefused on any drift, a different set, or a set that already ended."""
    approval = load_set_approval(set_digest)
    approved = approval["set"]["members"]
    journal = _load_journal(set_digest)
    if journal is not None and journal.get("global_state") in (FAILED, RECOVERY_REQUIRED):
        raise MRApprovalRefused(MR_SET_NOT_APPLICABLE, f"set {set_digest[:12]} ended {journal['global_state']}")
    states = {entry["root"]: entry["state"] for entry in journal["members"]} if journal is not None else {}
    current = list(current_members)
    if [member.get("root") for member in current] != [member["root"] for member in approved]:
        raise MRApprovalRefused(MR_APPROVAL_SET_MISMATCH, "the repository set or its order is not the approved one")
    for now, granted in zip(current, approved, strict=True):
        if states.get(granted["root"]) == APPLIED:
            continue
        if canonical_member(now) != granted:
            changed = sorted(field for field in MEMBER_FIELDS if now.get(field) != granted[field])
            raise MRApprovalRefused(MR_APPROVAL_SET_MISMATCH, f"{granted['root']} changed since approval: {', '.join(changed)}")
    if journal is None:
        journal = {"schema": JOURNAL_SCHEMA, "set_digest": set_digest, "validated_at": _now(), "global_state": VALIDATED,
                   "members": [{"root": m["root"], "subject_digest": m["subject_digest"], "state": PENDING, "detail": None} for m in approved]}
    else:
        journal["revalidated_at"] = _now()
    _write_private(_journal_path(set_digest), journal)
    return journal


def authorize_member_apply(set_digest: str, *, member: Mapping[str, Any], run_id: str) -> Dict[str, Any]:
    """Immediately before the canonical commit of ONE member: the human approval verifies, the complete set was validated (the journal),
    the member AS IT STANDS NOW (every field: base, plans, subject, prepared record, upstream artifacts, contract registry) is exactly the
    approved member - a re-prepared or drifted member is never covered by its old subject - every earlier member is APPLIED and this one
    is PENDING. Marks it APPLYING durably (an interrupted apply is then in doubt, never silently retried) and returns the approval."""
    current = canonical_member(member)
    root, subject_digest = current["root"], current["subject_digest"]
    approval = load_set_approval(set_digest)
    journal = _load_journal(set_digest)
    if journal is None:
        raise MRApprovalRefused(MR_JOURNAL_NOT_VALIDATED, "the complete repository set was not validated before this apply")
    if journal.get("global_state") in (FAILED, RECOVERY_REQUIRED):
        raise MRApprovalRefused(MR_SET_NOT_APPLICABLE, f"set {set_digest[:12]} ended {journal['global_state']}")
    entries = journal["members"]
    approved = approval["set"]["members"]
    if [e["root"] for e in entries] != [m["root"] for m in approved]:
        raise MRApprovalRefused(MR_JOURNAL_INVALID, "the journal does not follow the approved set")
    position = next((i for i, member in enumerate(approved) if member["root"] == root), None)
    if position is None or approved[position]["subject_digest"] != subject_digest:
        raise MRApprovalRefused(MR_APPROVAL_NOT_A_MEMBER, f"{root} with subject {subject_digest[:12]} is not an approved member")
    if current != approved[position]:
        changed = sorted(field for field in MEMBER_FIELDS if current[field] != approved[position][field])
        raise MRApprovalRefused(MR_APPROVAL_SET_MISMATCH, f"{root} changed since approval: {', '.join(changed)}")
    if any(entry["state"] != APPLIED for entry in entries[:position]):
        raise MRApprovalRefused(MR_APPLY_OUT_OF_ORDER, "an earlier repository of the approved order is not applied")
    if entries[position]["state"] != PENDING:
        raise MRApprovalRefused(MR_APPLY_NOT_PENDING, f"{root} is {entries[position]['state']}, not pending")
    entries[position]["state"] = APPLYING
    entries[position]["apply_run_id"] = run_id      # the run whose commit transactions settle this member if its own report is lost
    journal["global_state"] = _global_state([e["state"] for e in entries])
    _write_private(_journal_path(set_digest), journal)
    return approval


def record_member_outcome(set_digest: str, *, root: str, state: str, detail: Optional[str] = None) -> Dict[str, Any]:
    """The precise outcome of one member's apply (APPLIED, FAILED = workspace unchanged, RECOVERY_REQUIRED = the commit's workspace state
    is uncertain), and the global state it implies. A journal that does not exist yet (the set was never validated) is left absent."""
    if state not in MEMBER_OUTCOMES:
        raise ValueError(f"not a member outcome: {state!r}")
    journal = _load_journal(set_digest)
    if journal is None:
        raise MRApprovalRefused(MR_JOURNAL_NOT_VALIDATED, "no journal to record the outcome in")
    entry = next((e for e in journal["members"] if e["root"] == root), None)
    if entry is None:
        raise MRApprovalRefused(MR_APPROVAL_NOT_A_MEMBER, f"{root} is not a member of set {set_digest[:12]}")
    entry["state"], entry["detail"] = state, detail
    journal["global_state"] = _global_state([e["state"] for e in journal["members"]])
    _write_private(_journal_path(set_digest), journal)
    return journal


def load_journal(set_digest: str) -> Optional[Dict[str, Any]]:
    return _load_journal(set_digest)


# ----------------------------------------------------------------------------- MR-2 step E: the coordinator's own global state (coordination, never authority)


def _coordination_path(mr_id: str) -> str:
    if not isinstance(mr_id, str) or len(mr_id) != 64 or any(c not in "0123456789abcdef" for c in mr_id):
        raise MRApprovalRefused(MR_APPROVAL_INVALID, "an MR id is 64 lowercase hex characters")
    return os.path.join(store_directory(), "coordination", f"{mr_id}.json")


def save_coordination_state(mr_id: str, payload: Dict[str, Any]) -> None:
    """The coordinator's durable global record of one MR change (sequencing and result truth). It grants nothing."""
    _write_private(_coordination_path(mr_id), payload)


def load_coordination_state(mr_id: str) -> Optional[Dict[str, Any]]:
    document = _read(_coordination_path(mr_id))
    return document if isinstance(document, dict) else None

"""MR cockpit (sprint workstream A, 2026-11-26): the read-only projection of a multi-repository change for the GUI.

The ONE source of truth is the coordinator's durable record (``kriya.config.mr_approval.load_coordination_state``, written only by
``kriya.application.mr_coordinator.MRCoordinator``) plus the approval store's own verification of the set approval
(``mr_approval.load_set_approval``). This module decides nothing: it copies the backend's states, digests, reason codes and results into a
bounded, path-light shape, and names the operator actions the backend's own state machine allows next (``ACTIONS``, one closed table keyed on
the coordinator's global state). The GUI renders exactly this; it never infers readiness, approval, recovery or success.

Nothing here writes, starts a process, or reads repository content. Model prompts recorded in a run result (``refused_model_calls``) are never
copied.
"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Mapping, Optional

from kriya.application.mr_coordinator import APPLIED, APPLYING, FAILED, PREPARING, READY_FOR_APPROVAL, RECOVERY_REQUIRED
from kriya.config import mr_approval

GLOBAL_STATES = (PREPARING, READY_FOR_APPROVAL, APPLYING, APPLIED, FAILED, RECOVERY_REQUIRED)
TERMINAL_STATES = (APPLIED, FAILED, RECOVERY_REQUIRED)
LIST_LIMIT = 50
EVENTS_LIMIT = 200
FILES_LIMIT = 200
_TEXT_MAX = 500

APPROVAL_APPROVED, APPROVAL_MISSING, APPROVAL_INVALID, APPROVAL_NOT_REQUESTED = "APPROVED", "MISSING", "INVALID", "NOT_REQUESTED"

# What the operator may do next, per global state. ``requires_approval``: the action IS the one human approval of the complete set (or needs
# it recorded first). The commands are the existing CLI; nothing here runs them.
ACTIONS: Dict[str, List[Dict[str, Any]]] = {
    PREPARING: [{"id": "wait", "label": "Preparation is running", "requires_approval": False, "command": None,
                 "why": "each repository is prepared and preflighted in order; nothing is written to any repository"}],
    READY_FOR_APPROVAL: [
        {"id": "approve", "label": "Approve the complete repository set", "requires_approval": True,
         "command": "kriya mr approve <repository> <repository> ...",
         "why": "interactive only: a person reviews every prepared change and types the set digest prefix; nothing is applied"},
        {"id": "apply", "label": "Apply the approved set", "requires_approval": True,
         "command": "kriya mr apply <manifest> --set-digest <set digest>",
         "why": "model-free replay through each repository's own writer, in order; refused unless the exact set is approved"},
    ],
    APPLYING: [{"id": "wait", "label": "Application is running", "requires_approval": False, "command": None,
                "why": "repositories are applied one at a time in order; the apply journal records each outcome"}],
    APPLIED: [],
    FAILED: [{"id": "prepare_again", "label": "Prepare the change again", "requires_approval": False, "command": "kriya mr prepare <manifest>",
              "why": "no repository was changed by this attempt (the coordinator reports FAILED only then)"}],
    RECOVERY_REQUIRED: [{"id": "inspect", "label": "Inspect each repository", "requires_approval": False, "command": None,
                         "why": "some repositories may be applied and others not: Kriya never claims cross-repository atomicity and takes "
                                "no automatic action; the per-repository states below are the apply journal's"}],
}
assert set(ACTIONS) == set(GLOBAL_STATES)


def _text(value: Any) -> Optional[str]:
    return None if value is None else str(value)[:_TEXT_MAX]


def _codes(value: Any) -> List[str]:
    return [str(code)[:_TEXT_MAX] for code in value][:50] if isinstance(value, (list, tuple)) else []


def _phase(result: Any, run_id: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(result, Mapping):
        return None
    nested = next((result[key] for key in ("mr_apply", "mr_prepare") if isinstance(result.get(key), Mapping)), {})
    gates = result.get("quality_gates_passed")
    return {"run_id": _text(run_id or result.get("run_id")), "status": _text(result.get("status")),
            "failure_category": _text(result.get("failure_category")),
            "reason_codes": _codes(result.get("reason_codes")) or ([_text(nested["reason_code"])] if nested.get("reason_code") else []),
            "quality_gates_passed": gates if isinstance(gates, bool) else None}


def _files(result: Any) -> List[str]:
    if not isinstance(result, Mapping):
        return []
    files = result.get("delivered_files") or result.get("files") or []
    return sorted({str(f) for f in files if isinstance(f, str)})[:FILES_LIMIT] if isinstance(files, (list, tuple)) else []


def _event(event: Mapping[str, Any]) -> Dict[str, Any]:
    detail = {key: _text(value) for key, value in event.items()
              if key not in ("at", "event", "repository") and isinstance(value, (str, int, float, bool)) and value is not None}
    return {"at": _text(event.get("at")), "event": _text(event.get("event")), "repository": _text(event.get("repository")), "detail": detail}


def _order(record: Mapping[str, Any]) -> List[str]:
    """Repository names in the coordinator's processing order (dependency order: upstream first) - the order its events name them."""
    names = list(record.get("repositories") or {})
    seen: List[str] = []
    for event in record.get("events") or ():
        name = event.get("repository") if isinstance(event, Mapping) else None
        if name in names and name not in seen:
            seen.append(name)
    return seen + [name for name in names if name not in seen]


def _approval(record: Mapping[str, Any]) -> Dict[str, Any]:
    digest = record.get("set_digest")
    if not isinstance(digest, str):
        return {"status": APPROVAL_NOT_REQUESTED, "set_digest": None, "reason_code": None}
    try:
        mr_approval.load_set_approval(digest)
    except mr_approval.MRApprovalRefused as refused:
        missing = refused.reason_code == mr_approval.MR_APPROVAL_MISSING
        return {"status": APPROVAL_MISSING if missing else APPROVAL_INVALID, "set_digest": digest, "reason_code": refused.reason_code}
    return {"status": APPROVAL_APPROVED, "set_digest": digest, "reason_code": None}


def describe(record: Mapping[str, Any]) -> Dict[str, Any]:
    """One change, projected. Unknown global states are shown as recorded, with no action (fail closed: never a guessed next step)."""
    global_state = str(record.get("global_state") or "")
    repositories = record.get("repositories") or {}
    events = [e for e in record.get("events") or () if isinstance(e, Mapping)]
    rows = []
    for index, name in enumerate(_order(record)):
        entry = repositories.get(name) if isinstance(repositories.get(name), Mapping) else {}
        member = entry.get("member") if isinstance(entry.get("member"), Mapping) else {}
        latest = next((_event(e) for e in reversed(events) if e.get("repository") == name), None)
        rows.append({
            "name": str(name), "order": index, "state": _text(entry.get("state")), "root": _text(member.get("root")),
            "base_commit": _text(member.get("base_commit")), "tree_hash": _text(member.get("tree_hash")),
            "subject_digest": _text(member.get("subject_digest")), "prepared_digest": _text(member.get("prepared_digest")),
            "prepare": _phase(entry.get("prepare_result"), entry.get("prepare_run_id")),
            "preflight": _phase(entry.get("preflight_result"), entry.get("preflight_run_id")),
            "apply": _phase(entry.get("apply_result"), entry.get("apply_run_id")),
            "changed_files": _files(entry.get("prepare_result")), "latest_event": latest,
        })
    promotion = record.get("promotion") if isinstance(record.get("promotion"), Mapping) else None
    artifact = promotion.get("artifact") if promotion and isinstance(promotion.get("artifact"), Mapping) else None
    return {
        "mr_id": _text(record.get("mr_id")), "schema": _text(record.get("schema")), "global_state": global_state,
        "known_state": global_state in GLOBAL_STATES, "terminal": global_state in TERMINAL_STATES,
        "set_approval": _approval(record), "repositories": rows,
        "promotion": None if artifact is None else {
            "gav": f"{artifact.get('group_id')}:{artifact.get('artifact_id')}:{artifact.get('version')}",
            "files": [{"name": str(n), "sha256": str(d)} for n, d in sorted((artifact.get("files") or {}).items())]},
        "events": [_event(e) for e in events[-EVENTS_LIMIT:]], "events_total": len(events),
        "actions": [dict(action) for action in ACTIONS.get(global_state, [])],
    }


def _summary(record: Mapping[str, Any]) -> Dict[str, Any]:
    events = [e for e in record.get("events") or () if isinstance(e, Mapping)]
    return {"mr_id": _text(record.get("mr_id")), "global_state": _text(record.get("global_state")), "repositories": _order(record),
            "updated_at": _text(events[-1].get("at")) if events else None, "set_digest": _text(record.get("set_digest"))}


def coordination_directory() -> str:
    return os.path.join(mr_approval.store_directory(), "coordination")


def list_changes() -> Dict[str, Any]:
    """Every recorded change, most recently updated first (bounded). A missing store is an empty, available list."""
    directory = coordination_directory()
    try:
        names = sorted(n for n in os.listdir(directory) if n.endswith(".json") and len(n) == 69)
    except FileNotFoundError:
        names = []
    except OSError as error:
        return {"available": False, "unavailable_reason": f"{type(error).__name__}: {error}"[:_TEXT_MAX], "items": [], "total": 0, "truncated": False}
    items = []
    for name in names:
        try:
            record = mr_approval.load_coordination_state(name[:-5])
        except mr_approval.MRApprovalRefused:
            record = None
        if isinstance(record, Mapping):
            items.append(_summary(record))
    items.sort(key=lambda item: item["updated_at"] or "", reverse=True)
    return {"available": True, "unavailable_reason": None, "items": items[:LIST_LIMIT], "total": len(items), "truncated": len(items) > LIST_LIMIT}


def status(mr_id: str) -> Dict[str, Any]:
    """One change by id; an unknown id is a normal answer (``found: false``)."""
    record = mr_approval.load_coordination_state(mr_id)   # validates the id (64 lowercase hex) or refuses typed
    return {"found": isinstance(record, Mapping), "mr_id": mr_id, "change": describe(record) if isinstance(record, Mapping) else None}


class MultiRepositoryStatusService:
    """The ``mr`` service of ``ApplicationServices`` (KUP ``mr.list`` / ``mr.status``): read-only, no configuration, no workspace."""

    def list(self, ctx: Any) -> Dict[str, Any]:
        del ctx
        return list_changes()

    def status(self, ctx: Any, mr_id: str) -> Dict[str, Any]:
        del ctx
        return status(mr_id)

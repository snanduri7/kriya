"""MR-2 step C: what the interactive ``kriya mr approve`` command shows a person, and the one call that records their approval.

The CLI reaches the prepared-record contract (kriya/workflow/mr_prepare.py) and the approval authority (kriya/config/mr_approval.py) only
through this APPLICATION service. ``approve_confirmed_set`` is the only caller of ``grant_set_approval``, and only ``kriya mr approve`` calls it
(tests/test_mr2_prepared_apply.py pins both): the coordinator may request or deny an approval, never grant one.
"""
from __future__ import annotations

import difflib
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Sequence, Tuple

# MRApprovalRefused is re-exported: adapters (the CLI) catch the approval store's refusal through this public module, never the authority module.
from kriya.config.mr_approval import MRApprovalRefused as MRApprovalRefused
from kriya.config.mr_approval import grant_set_approval, set_digest_of
from kriya.control.persistence import load_accepted_candidate, load_prepared_candidate
from kriya.workflow.mr_prepare import PreparedApplyRefused, prepared_member


class SetNotApprovable(Exception):
    """The repositories cannot be offered for approval (a missing/invalid prepared record, a set that is not a set)."""


@dataclass(frozen=True)
class ApprovalRequest:
    members: Tuple[Dict[str, Any], ...]
    set_digest: str
    diffs: Tuple[Tuple[str, str], ...]     # (repository root, unified diff of its prepared change against the current workspace)
    reviews: Tuple[Tuple[str, str, str], ...] = ()   # (repository root, unit, the prepare-time advisory Reviewer text bound to that unit's work)


def _prepared_diff(root: str) -> str:
    snapshot = load_accepted_candidate(root) or {}
    parts: List[str] = []
    for unit in sorted(snapshot.get("units") or {}):
        for item in snapshot["units"][unit].get("files", ()):
            target = os.path.join(root, item["path"])
            before = ""
            if item.get("expected_base_exists") and os.path.isfile(target):
                with open(target, encoding="utf-8") as handle:
                    before = handle.read()
            parts.append("".join(difflib.unified_diff(before.splitlines(keepends=True), item["content"].splitlines(keepends=True),
                                                      f"a/{item['path']}", f"b/{item['path']}")))
    return "".join(parts)


def approval_request(repositories: Sequence[str]) -> ApprovalRequest:
    """The complete ordered set (application order = argument order) as a person must see it before approving."""
    roots = [os.path.realpath(path) for path in repositories]
    try:
        members = tuple(prepared_member(root, load_prepared_candidate) for root in roots)
        digest = set_digest_of(members)
    except (PreparedApplyRefused, MRApprovalRefused) as refusal:
        raise SetNotApprovable(str(refusal)) from refusal
    return ApprovalRequest(members=members, set_digest=digest, diffs=tuple((root, _prepared_diff(root)) for root in roots),
                           reviews=tuple(review for root in roots for review in _prepared_reviews(root)))


def _prepared_reviews(root: str) -> List[Tuple[str, str, str]]:
    units = (load_accepted_candidate(root) or {}).get("units") or {}
    return [(root, unit, units[unit]["review"]) for unit in sorted(units) if isinstance(units[unit].get("review"), str)]


def approve_confirmed_set(request: ApprovalRequest, typed_confirmation: str) -> str:
    """Record the approval of exactly ``request``'s set, only when the person typed its digest's first 12 characters. -> the set digest."""
    if typed_confirmation.strip() != request.set_digest[:12]:
        raise SetNotApprovable("the confirmation does not match the set digest: nothing was approved")
    if set_digest_of(request.members) != request.set_digest:      # the members are what the person saw; another digest is not their approval
        raise SetNotApprovable("the set to record is not the set that was shown")
    return grant_set_approval(request.members)

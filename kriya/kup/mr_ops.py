"""KUP ``mr.list`` and ``mr.status``: the GUI's read-only view of multi-repository changes (sprint workstream A, 2026-11-26).

Thin adapters over the client's ``mr`` service (``kriya.application.mr_status``: the projection of the coordinator's durable record and the approval store's own verdict).
They load no configuration (the coordination store is the authority home's, like ``kriya mr``), start nothing, write nothing.

  mr.list    {}          -> available, unavailable_reason, items (MrSummary), total, truncated
  mr.status  {mr_id}     -> found, mr_id, change (MrChange | null)
"""
from __future__ import annotations

import re
from typing import Any, Dict

from kriya.kup import policy
from kriya.kup.inspect import envelope, live_consistency
from kriya.kup.store import SnapshotError

OPERATIONS = ("mr.list", "mr.status")
_MR_ID = re.compile(r"^[0-9a-f]{64}$")


def mr_list(cfg, request: Dict[str, Any], request_id: str, client) -> Dict[str, Any]:
    del cfg, request
    data = client.mr.list(client.context(workspace_root=None, request_id=request_id))
    return envelope("mr.list", request_id, data=data, source=None, consistency=live_consistency())


def mr_status_op(cfg, request: Dict[str, Any], request_id: str, client) -> Dict[str, Any]:
    del cfg
    mr_id = request.get("mr_id")
    if not isinstance(mr_id, str) or not _MR_ID.match(mr_id):
        raise SnapshotError(policy.INVALID_REQUEST, "mr_id must be 64 lowercase hexadecimal characters")
    return envelope("mr.status", request_id, data=client.mr.status(client.context(workspace_root=None, request_id=request_id), mr_id), source=None, consistency=live_consistency())


HANDLERS = {"mr.list": mr_list, "mr.status": mr_status_op}

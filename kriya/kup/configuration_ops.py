"""KUP ``configuration.document``, ``configuration.update`` and ``models.list`` (DESKTOP-CONFIG-001): transport only.

Argument validation and the envelope; the use case is ``client.configuration`` (``kriya.application.ConfigurationService``), whose body is
``kriya/application/configuration_edit.py``. ``configuration.update`` takes ``{workspace, base_digest}`` plus exactly one of ``changes_json`` (a JSON
list of ``{path, value}``) or ``document`` (the whole file), and optionally ``validate_only: true``. It never approves, qualifies or starts anything.
"""
from __future__ import annotations

import json
from typing import Any, Dict

from kriya.kup import policy
from kriya.kup.inspect import envelope, live_consistency
from kriya.kup.store import SnapshotError
from kriya.kup.workspace_ops import validated_workspace

MAX_CHANGES_JSON = 65536
MAX_DOCUMENT_CHARS = 262144


def document(cfg, request: Dict[str, Any], request_id: str, client) -> Dict[str, Any]:  # noqa: ARG001 - the operation table passes the configuration to every handler
    _requested, workspace = validated_workspace(request)
    data = client.configuration.document(client.context(workspace_root=workspace, request_id=request_id), workspace)
    return envelope("configuration.document", request_id, data=data, source=None, consistency=live_consistency())


def update(cfg, request: Dict[str, Any], request_id: str, client) -> Dict[str, Any]:  # noqa: ARG001 - as above
    _requested, workspace = validated_workspace(request)
    raw_changes, text, validate_only = request.get("changes_json"), request.get("document"), request.get("validate_only", False)
    if (raw_changes is None) == (text is None):
        raise SnapshotError(policy.INVALID_REQUEST, "send exactly one of changes_json or document", reason="invalid_request")
    if validate_only is not False and validate_only is not True:
        raise SnapshotError(policy.INVALID_REQUEST, "validate_only must be true or false", reason="invalid_request")
    changes = None
    if raw_changes is not None:
        if not isinstance(raw_changes, str) or len(raw_changes) > MAX_CHANGES_JSON:
            raise SnapshotError(policy.INVALID_REQUEST, f"changes_json must be a JSON list of at most {MAX_CHANGES_JSON} characters", reason="invalid_changes")
        try:
            changes = json.loads(raw_changes)
        except ValueError as error:
            raise SnapshotError(policy.INVALID_REQUEST, f"changes_json is not JSON ({error})", reason="invalid_changes") from error
    if text is not None and (not isinstance(text, str) or len(text) > MAX_DOCUMENT_CHARS):
        raise SnapshotError(policy.INVALID_REQUEST, "document must be the configuration text (at most 256 KiB)", reason="too_large")
    data = client.configuration.update(client.context(workspace_root=workspace, request_id=request_id), workspace, request.get("base_digest"),
                                       changes=changes, text=text, validate_only=validate_only)
    return envelope("configuration.update", request_id, data=data, source=None, consistency=live_consistency())


def models_list(cfg, request: Dict[str, Any], request_id: str, client) -> Dict[str, Any]:  # noqa: ARG001 - as above
    _requested, workspace = validated_workspace(request)
    data = client.configuration.models(client.context(workspace_root=workspace, request_id=request_id), workspace)
    return envelope("models.list", request_id, data=data, source=None, consistency=live_consistency())


HANDLERS = {"configuration.document": document, "configuration.update": update, "models.list": models_list}

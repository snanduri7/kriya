"""KUP ``clarification.status``, ``clarification.pending`` and ``clarification.answer`` (GOAL-CLARIFICATION-001): the desktop as one more client of goal clarification.

Transport only: argument validation and the envelope. Every rule - which questions were asked, what an acceptable answer set is, the exclusive
once-only write, the persisted location (the human-decision store, outside the repository) - is ``kriya.workflow.goal_clarification``'s, exactly
as for ``kriya clarify show|answer``.

* ``status`` takes ``{workspace, run_id}`` and returns the persisted question set of a run that stopped with GOAL_CLARIFICATION_REQUIRED and,
  once submitted, its answers. Read-only.
* ``pending`` takes ``{workspace}`` and lists this workspace's stopped runs still waiting on the person (open questions, no continuation
  started), newest first: how a restarted desktop finds them again. Read-only.
* ``answer`` takes ``{workspace, run_id, answers_json}`` - the person's answers as a JSON list of ``{question_id, option_id | text}`` (KUP
  arguments are scalars, so the list travels as one JSON string). It writes them once; it approves nothing, starts nothing and is never a
  security approval. The continuation run is started by the host's own launch (``kriya generate --continue-clarification <run_id>``).
"""
from __future__ import annotations

import json
from typing import Any, Dict

from kriya.kup import policy
from kriya.kup.inspect import envelope, error_envelope, live_consistency
from kriya.kup.store import SnapshotError
from kriya.kup.workspace_ops import validated_workspace

MAX_ANSWERS_JSON = 32 * 1024


def _refused(operation: str, request_id: str, error) -> Dict[str, Any]:
    """A goal-clarification refusal in KUP's CLOSED error vocabulary; the clarification's own code travels as ``reason`` (the desktop words it)."""
    from kriya.workflow import goal_clarification as gc

    code = {gc.QUESTIONS_NOT_FOUND: policy.REVIEW_NOT_FOUND, gc.ANSWERS_NOT_FOUND: policy.REVIEW_NOT_FOUND,
            gc.RECORD_UNTRUSTED: policy.APPROVAL_UNAVAILABLE}.get(error.code, policy.INVALID_REQUEST)
    return error_envelope(operation, request_id, code, error.message, reason=error.code)


def _run_id(request: Dict[str, Any]) -> str:
    from kriya.workflow.goal_clarification import _RUN_ID

    run_id = request.get("run_id")
    if not isinstance(run_id, str) or not _RUN_ID.match(run_id):
        raise SnapshotError(policy.INVALID_REQUEST, "run_id must be a run id (letters, digits, '-' or '_')", reason="invalid_run_id")
    return run_id


def status(cfg, request: Dict[str, Any], request_id: str, client) -> Dict[str, Any]:  # noqa: ARG001 - the operation table passes these to every handler
    from kriya.workflow.goal_clarification import ClarificationError, clarification_status

    _requested, workspace = validated_workspace(request)
    try:
        data = clarification_status(workspace, _run_id(request))
    except ClarificationError as error:
        return _refused("clarification.status", request_id, error)
    return envelope("clarification.status", request_id, data=data, source=None, consistency=live_consistency())


def pending(cfg, request: Dict[str, Any], request_id: str, client) -> Dict[str, Any]:  # noqa: ARG001 - the operation table passes these to every handler
    from kriya.workflow.goal_clarification import pending_clarifications

    _requested, workspace = validated_workspace(request)
    return envelope("clarification.pending", request_id, data={"pending": pending_clarifications(workspace)}, source=None,
                    consistency=live_consistency())


def answer(cfg, request: Dict[str, Any], request_id: str, client) -> Dict[str, Any]:  # noqa: ARG001 - the operation table passes these to every handler
    from kriya.workflow.goal_clarification import ClarificationError, submit_answers

    _requested, workspace = validated_workspace(request)
    run_id = _run_id(request)
    raw = request.get("answers_json")
    if not isinstance(raw, str) or not raw or len(raw) > MAX_ANSWERS_JSON:
        raise SnapshotError(policy.INVALID_REQUEST, f"answers_json must be a JSON list of at most {MAX_ANSWERS_JSON} characters", reason="invalid_answers")
    try:
        answers = json.loads(raw)
    except ValueError as error:
        raise SnapshotError(policy.INVALID_REQUEST, f"answers_json is not JSON ({error})", reason="invalid_answers") from error
    try:
        data = submit_answers(workspace, run_id, answers)
    except ClarificationError as error:
        return _refused("clarification.answer", request_id, error)
    return envelope("clarification.answer", request_id, data={k: v for k, v in data.items() if k != "_workspace"}, source=None,
                    consistency=live_consistency())

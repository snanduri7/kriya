"""Launch records: the durable, workspace-bound identity of a run the desktop host started (GUI M6).

A desktop launch needs three things the terminal path never had to provide: an identity the cockpit can follow from the instant it clicks
Start Run, a deterministic link from that identity to the workspace the person opened (including a run that fails before any evidence
exists), and a terminal record that does not depend on the host noticing a process exit. This module is that, and nothing more:

- the launch id IS the run id: ``begin_mutating_run`` accepts a caller-supplied id (``acquire_run_lock(run_id=...)``), so the RunRecord, the
  attempt-evidence store and the launch record share one name from the first write. The id is validated here (a fixed shape, never a path) and
  claimed exactly once, by the first top-level run that starts in the launch's own workspace.
- the record lives in the operator's authority home (``<authority home>/launches/<workspace identity>/<id>.json``, D2 M1a: outside the repository, see
  kriya/control/human_decision_store.py), written through the ownership-stamped, fsynced private writer; the old workspace location is never read. It holds identities, digests and a phase - never the goal text, never model or tool content.
- it adds NO second success authority: ``ended`` copies what the workflow itself returned (status, failure category) and says so; the
  RunRecord lifecycle, the evidence store and the trace row remain the sources the cockpit shows as the outcome.

Nothing here decides whether a run may start. The preflight (kriya/application/run.py, served by kriya/kup/execution.py) reports; the workflow's own gates (KnowledgeGuard,
planning, verification, SEC-009, the workspace lock, commit-state assessment) decide, unchanged.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Awaitable, Dict, List, Optional

from kriya.control.persistence import load_launch_record, save_launch_record
from kriya.foundation.redaction import redact_text, redact_value
from kriya.policy.approval import ApprovalOutcome

logger = logging.getLogger(__name__)

LAUNCH_SCHEMA = 1
LAUNCH_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}-[0-9a-f]{8}$")  # the shape of kriya.control.run_ownership._new_run_id()
GOAL_MAX_CHARS = 16000

PHASE_STARTING = "STARTING"   # record written; the run has not claimed the workspace yet
PHASE_RUNNING = "RUNNING"     # the RunRecord exists (the workspace lock is held by this launch)
PHASE_ENDED = "ENDED"         # the launching process finished (any outcome - see ``ended``)
PHASES = (PHASE_STARTING, PHASE_RUNNING, PHASE_ENDED)


class LaunchRefused(Exception):
    """A launch that cannot start. ``code`` is a closed reason; ``message`` is for the person."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def valid_launch_id(value: Any) -> bool:
    return isinstance(value, str) and LAUNCH_ID_RE.match(value) is not None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# The most diff text one review can hold (UTF-8 bytes). A larger change is not offered for approval: an unreviewable change is never approved.
REVIEW_DIFF_MAX_BYTES = 2_000_000


def goal_digest(goal: str) -> Dict[str, Any]:
    return {"sha256": hashlib.sha256(goal.encode("utf-8")).hexdigest(), "chars": len(goal)}


def validate_goal(goal: Any) -> str:
    if not isinstance(goal, str) or not goal.strip():
        raise LaunchRefused("GOAL_MISSING", "an engineering goal is required")
    if len(goal) > GOAL_MAX_CHARS:
        raise LaunchRefused("GOAL_TOO_LONG", f"the goal is {len(goal)} characters; the limit is {GOAL_MAX_CHARS}")
    if "\x00" in goal:
        raise LaunchRefused("GOAL_INVALID", "the goal contains a NUL character")
    return goal


class LaunchSession:
    """One launch: the record and its phase transitions. Every write is best effort ONLY after the first (a launch whose record cannot be
    written is refused, so a run can never exist without its workspace link)."""

    def __init__(self, workspace: str, workspace_identity: str, launch_id: str, goal: str, preflight: Dict[str, Any], options: Dict[str, Any]) -> None:
        if not valid_launch_id(launch_id):
            raise LaunchRefused("LAUNCH_ID_INVALID", "the launch id must have the shape YYYYMMDDTHHMMSS-xxxxxxxx")
        self.workspace = workspace
        self.launch_id = launch_id
        self._claimed = False
        self._trace_run_id: Optional[str] = None
        self._record: Dict[str, Any] = {
            "schema": LAUNCH_SCHEMA, "kind": "kriya.launch", "launch_id": launch_id,
            "workspace": {"path": workspace, "identity": workspace_identity},
            "requested_at": _now(), "goal": goal_digest(goal), "options": options, "preflight": preflight,
            "process": {"pid": os.getpid()}, "phase": PHASE_STARTING, "run": None, "ended": None,
            "history": [{"phase": PHASE_STARTING, "at": _now()}],
            "approval_required": None, "declined_decisions": [], "pending_approval": None, "approval_history": [],
        }
        self._review_sequence = 0
        self.review_channel: Optional[Any] = None  # D2 M2: the waiter's end of the private review channel (kriya/control/review_channel.py); None = no review can be answered
        self.parent_pid = os.getppid()  # the host this process started under: a review whose host is gone ends UNAVAILABLE (kriya/control/launch_approval.py)

    @property
    def record(self) -> Dict[str, Any]:
        return self._record

    def attach_review_channel(self, channel: Optional[Any]) -> None:
        self.review_channel = channel

    def open(self) -> None:
        if load_launch_record(self.workspace, self.launch_id) is not None:
            raise LaunchRefused("LAUNCH_ID_IN_USE", f"launch {self.launch_id} already exists")
        try:
            save_launch_record(self.workspace, self.launch_id, self._record)
        except OSError as error:
            raise LaunchRefused("LAUNCH_RECORD_UNAVAILABLE", f"the launch record could not be written: {error}") from error
        activate(self)

    def _transition(self, phase: str, **fields: Any) -> None:
        self._record.update(fields)
        self._record["phase"] = phase
        self._record["history"].append({"phase": phase, "at": _now()})
        try:
            save_launch_record(self.workspace, self.launch_id, self._record)
        except Exception as error:  # the run is already underway: say so loudly, never alter it
            logger.error("Launch %s: record not updated to %s (%s: %s)", self.launch_id, phase, type(error).__name__, error)

    def note_approval_required(self, kind: str, reason: str, details: Dict[str, Any]) -> None:
        """A step that needs a human decision was reached. The desktop has no approval action (owner decision: never auto-approved), so the run stops;
        this records WHICH decision and why. The CALLER then answers ApprovalOutcome.unavailable_because(APPROVAL_LAUNCH_CANNOT_ASK) without prompting, so the workflow stops cleanly
        with the existing approval_required outcome - nobody was asked and nobody declined, so it is NOT a human rejection; a prompt with no terminal raises click.Abort, which the
        workflow counts as a failed attempt and RETRIES (MEASURED in the second live smoke).
        The first one is kept (it is the one that stopped the run)."""
        if self._record.get("approval_required") is not None:
            return
        # S20r (OBS-003, I-9): the note is stored through the ONE redactor, redacted BEFORE it is cut (display text: no identity is
        # computed from it; S2d's refusal already passes the redacted commands and the fingerprint of the exact bytes).
        self._record["approval_required"] = {"kind": kind, "reason": redact_text(reason)[:400], "details": redact_value(details), "noted_at": _now()}
        try:
            save_launch_record(self.workspace, self.launch_id, self._record)
        except Exception as error:
            logger.error("Launch %s: approval requirement not recorded (%s: %s)", self.launch_id, type(error).__name__, error)

    def decline_decision(self, kind: str, reason: str, details: Dict[str, Any]) -> None:
        """A decision the workflow can proceed WITHOUT (a skill gap, a skill conflict, a live-lookup review or query): the desktop declines it - nothing is
        approved, the run continues exactly as it would on a prompt that found no answer - and says so in the record. Informational: it never makes the
        run's outcome 'approval required' (only a decision that stops the run does)."""
        declined = self._record.setdefault("declined_decisions", [])
        if len(declined) >= 20:
            return
        declined.append({"kind": kind, "reason": redact_text(reason)[:300], "details": redact_value(details), "noted_at": _now()})  # S20r: redact, then cut
        try:
            save_launch_record(self.workspace, self.launch_id, self._record)
        except Exception as error:
            logger.error("Launch %s: declined decision not recorded (%s: %s)", self.launch_id, type(error).__name__, error)

    def note_trace_row(self, trace_run_id: str, run_events: Any) -> None:
        """A traces.db row was written. It belongs to THIS launch only if its recorded ``evidence.attempt_store`` event names the launch's run id - the same
        link the read side resolves (evidence.manifest from_trace). The workflow result's own ``run_id`` is not that id on every path (MEASURED: a checkpoint id)."""
        for event in run_events if isinstance(run_events, list) else []:
            details = event.get("details") if isinstance(event, dict) and event.get("kind") == "evidence.attempt_store" else None
            if isinstance(details, dict) and details.get("run_id") == self.launch_id:
                self._trace_run_id = trace_run_id

    def request_change_approval(self, files: List[Dict[str, str]], reason: str) -> Optional[Awaitable[ApprovalOutcome]]:
        """The change gate asked for a human decision. Record the exact pending review durably (bound to this launch, workspace and candidate) and return the
        awaitable that resolves to the human's ApprovalOutcome (see kriya/control/launch_approval.py). None = no review could be recorded: the caller answers UNAVAILABLE, never a decline."""
        from kriya.control.launch_approval import await_decision, build_pending

        if not files or self.review_channel is None:  # D2 M2: with no private channel nothing could ever answer the review, so it is not offered (UNAVAILABLE, never a file fallback)
            return None
        self._review_sequence += 1
        pending = build_pending(self.launch_id, self._record["workspace"]["identity"], self._review_sequence, files, reason)
        # The exact diff text the person will be asked to approve is stored (approval-scoped, digest-bound) BEFORE the review becomes pending. If it cannot be stored
        # the review cannot be inspected, so it is not offered: no review means the caller answers UNAVAILABLE (never an approval of an unreviewable change).
        if not self._store_review_diff(pending, files):
            self._review_sequence -= 1
            return None
        if not self._install_pending(pending):
            return None
        return await_decision(self, pending["review_id"], pending["candidate_digest"])

    def request_runtime_command_approval(self, subject: Any) -> Optional[Awaitable[Any]]:
        """The runtime executor asked for a human decision on the exact commands it is about to run. Records the pending RUNTIME-COMMAND review (a subject distinct from a change
        review) and returns the awaitable that resolves to a RuntimeCommandDecision. None - the caller declines - when no review could be recorded or the commands cannot be shown."""
        from kriya.control.launch_approval import await_runtime_decision, build_pending_runtime

        if self.review_channel is None:  # D2 M2: see request_change_approval
            return None
        self._review_sequence += 1
        pending = build_pending_runtime(self.launch_id, self._record["workspace"]["identity"], self._review_sequence, subject)
        if pending is None or not self._install_pending(pending):
            self._review_sequence -= 1
            return None
        return await_runtime_decision(self, pending["review_id"], pending["candidate_digest"])

    def request_verifier_repair_authorization(self, subject: Any) -> Optional[Awaitable[Any]]:
        """The enforce loop asked for the operator's SEMANTIC decision on one exact verifier (kriya/workflow/verifier_repair.py). Records the pending
        VERIFIER-DEFECT REPAIR AUTHORIZATION review (a third subject) and returns the awaitable that resolves to a VerifierRepairDecision. None - nothing is
        authorized - when no review could be recorded or the subject cannot be shown exactly."""
        from kriya.control.launch_approval import await_verifier_repair_decision, build_pending_verifier_repair

        if self.review_channel is None:  # D2 M2: see request_change_approval
            return None
        self._review_sequence += 1
        pending = build_pending_verifier_repair(self.launch_id, self._record["workspace"]["identity"], self._review_sequence, subject)
        if pending is None or not self._install_pending(pending):
            self._review_sequence -= 1
            return None
        return await_verifier_repair_decision(self, pending["review_id"], pending["candidate_digest"])

    def request_verifier_semantic_review(self, subject: Any) -> Optional[Awaitable[Any]]:
        """The workflow asked for the operator's SEMANTIC decision on one exact initial verifier (VERIFIER-SEMANTIC-REVIEW-001). Records the pending VERIFIER
        SEMANTIC REVIEW (a fourth subject, the same pending-review record and waiter) and returns the awaitable that resolves to a VerifierSemanticDecision.
        None - no semantic authority - when no review could be recorded or the subject cannot be shown exactly."""
        from kriya.control.launch_approval import await_verifier_semantic_decision, build_pending_verifier_semantic

        if self.review_channel is None:  # D2 M2: see request_change_approval
            return None
        self._review_sequence += 1
        pending = build_pending_verifier_semantic(self.launch_id, self._record["workspace"]["identity"], self._review_sequence, subject)
        if pending is None or not self._install_pending(pending):
            self._review_sequence -= 1
            return None
        return await_verifier_semantic_decision(self, pending["review_id"], pending["candidate_digest"])

    def request_plan_review(self, subject: Any) -> Optional[Awaitable[Any]]:
        """PLAN-REVIEW-001: the workflow asks the person to confirm the validated plan before any Developer generation. Records the pending PLAN REVIEW (a fifth
        subject, the same pending-review record and waiter) and returns the awaitable that resolves to a PlanReviewDecision. None when no review could be recorded."""
        from kriya.control.launch_approval import await_plan_review_decision, build_pending_plan_review

        if self.review_channel is None:  # D2 M2: see request_change_approval
            return None
        self._review_sequence += 1
        pending = build_pending_plan_review(self.launch_id, self._record["workspace"]["identity"], self._review_sequence, subject)
        if not self._install_pending(pending):
            self._review_sequence -= 1
            return None
        return await_plan_review_decision(self, pending["review_id"], pending["candidate_digest"], subject.changes_allowed)

    def _install_pending(self, pending: Dict[str, Any]) -> bool:
        """Make ``pending`` THE pending review (the previous one, if undecided, is expired into the history) and persist it; False - with the record unchanged - when it cannot be saved."""
        from kriya.control.launch_approval import HISTORY_MAX, STATUS_EXPIRED, STATUS_PENDING

        previous = self._record.get("pending_approval")
        history = list(self._record.get("approval_history") or [])
        if isinstance(previous, dict):
            history.append({**previous, "status": STATUS_EXPIRED if previous.get("status") == STATUS_PENDING else previous.get("status")})
        self._record["approval_history"] = history[-HISTORY_MAX:]
        self._record["pending_approval"] = pending
        try:
            save_launch_record(self.workspace, self.launch_id, self._record)
        except Exception as error:  # no durable pending review means nothing can be approved against it
            logger.error("Launch %s: pending review not recorded (%s: %s)", self.launch_id, type(error).__name__, error)
            self._record["pending_approval"], self._record["approval_history"] = previous, history[:-1] if isinstance(previous, dict) else history
            return False
        return True

    def _store_review_diff(self, pending: Dict[str, Any], files: List[Dict[str, str]]) -> bool:
        from kriya.control.persistence import save_launch_review_diff

        documents = [{"filepath": str(f.get("filepath", "")), "diff": str(f.get("content", ""))} for f in files]
        if sum(len(d["diff"].encode("utf-8", errors="replace")) for d in documents) > REVIEW_DIFF_MAX_BYTES:
            logger.error("Launch %s: the change is larger than the %d bytes a review can hold; it is not offered for approval", self.launch_id, REVIEW_DIFF_MAX_BYTES)
            return False
        payload = {"schema": 1, "launch_id": self.launch_id, "review_id": pending["review_id"], "workspace_identity": self._record["workspace"]["identity"],
                   "candidate_digest": pending["candidate_digest"], "files": documents}
        try:
            save_launch_review_diff(self.workspace, self.launch_id, pending["review_id"], payload)
        except Exception as error:
            logger.error("Launch %s: review diff not stored (%s: %s)", self.launch_id, type(error).__name__, error)
            return False
        return True

    def resolve_review(self, review_id: str, status: str, decision: Dict[str, Any]) -> bool:
        """Record how the pending review ended BEFORE the workflow is told. False (nothing recorded, so the caller must not approve) when the review is
        no longer the pending one or the record cannot be written."""
        from kriya.control.launch_approval import STATUS_PENDING

        pending = self._record.get("pending_approval")
        if not isinstance(pending, dict) or pending.get("review_id") != review_id or pending.get("status") != STATUS_PENDING:
            return False
        updated = {**pending, "status": status, "decision": decision}
        self._record["pending_approval"] = updated
        try:
            save_launch_record(self.workspace, self.launch_id, self._record)
        except Exception as error:
            logger.error("Launch %s: review decision not recorded (%s: %s)", self.launch_id, type(error).__name__, error)
            self._record["pending_approval"] = pending
            return False
        return True

    def claim_run_id(self, workspace: str) -> Optional[str]:
        """The id the first top-level run in this launch's workspace must use (once)."""
        if self._claimed or workspace != self.workspace:
            return None
        self._claimed = True
        return self.launch_id

    def run_started(self, run_id: str, base_revision: Optional[str]) -> None:
        if run_id == self.launch_id:
            self._transition(PHASE_RUNNING, run={"run_id": run_id, "started_at": _now(), "base_revision": base_revision})

    def finish(self, exit_code: int, result: Optional[Dict[str, Any]], error: Optional[str]) -> None:
        """Seal the record with what the launching process ended with. ``workflow_*`` are the workflow's own returned words, copied, not judged."""
        result = result if isinstance(result, dict) else {}
        from kriya.control.launch_approval import STATUS_EXPIRED, STATUS_PENDING

        pending = self._record.get("pending_approval")
        if isinstance(pending, dict) and pending.get("status") == STATUS_PENDING:
            # the launch ends with a review nobody decided (interrupted before the wait began, a crash): the record must not keep claiming it is waiting
            self._record["pending_approval"] = {**pending, "status": STATUS_EXPIRED, "decision": {"decision": None, "decided_at": _now(), "source": "launch-ended"}}
        if result.get("status") == "knowledge_gap":
            # strict KnowledgeGuard stop in a run with no plan review (KNOWLEDGE-GUARD-NOVELTY-001: with one, the limitation is decided there - Continue
            # with Limitation or Cancel - and never ends the run here). The way forward is the review, so the reason names it.
            gaps = [g for g in (result.get("gap_report") or {}).get("gaps", []) if isinstance(g, dict)]
            self.note_approval_required("knowledge_gap_acknowledgement", "Kriya has no verified knowledge for these libraries, and this run had no plan review in which you "
                                        "could decide. Turn on 'Confirm plan before implementation' in Settings and start a new run (not a resume): the plan review lists "
                                        "each limitation and lets you Continue with Limitation or Cancel.",
                                        {"libraries": [_gap_label(g) for g in gaps][:20]})
        trace_id = self._trace_run_id
        message = error or _text(result.get("error"))
        self._transition(PHASE_ENDED, ended={
            "at": _now(), "exit_code": exit_code, "workflow_status": _text(result.get("status")),
            "quality_gates_passed": result.get("quality_gates_passed") if isinstance(result.get("quality_gates_passed"), bool) else None,
            "failure_category": _text(result.get("failure_category")), "trace_run_id": trace_id,
            "error": redact_text(message)[:400] if message else None,  # S20r: redacted, then cut
            "note": "copied from the workflow's own result; the RunRecord, evidence store and trace row are the outcome authority",
            **_membership_stop_field(result),
            **_run_recipe_field(result),
            **_requirement_truth_field(result),
            **_runtime_observation_field(result),
            **_goal_clarification_field(result),
        })
        if self.review_channel is not None:
            self.review_channel.close()
        deactivate(self)


def _text(value: Any) -> Optional[str]:
    return value if isinstance(value, str) else None


MEMBERSHIP_STOP_MAX_NAMES = 5
MEMBERSHIP_STOP_MAX_NAME_LENGTH = 120


def _gap_label(gap: Dict[str, Any]) -> str:
    """A knowledge gap as the acknowledgement card names it: ``<library> <version>``, leaving out a part the gap does not carry (an unknown
    version is absent, never the word ``None``). Display only: which gaps are listed is unchanged."""
    return " ".join(str(part).strip() for part in (gap.get("library"), gap.get("version")) if part is not None and str(part).strip())


def _membership_stop_field(result: Dict[str, Any]) -> Dict[str, Any]:
    """The TYPED reason a run was refused because the repository layer could not tell which files belong to the project (``membership_authority_unavailable_result``): its own reason code and the
    bounded NAMES of the workspace entries in the way (top-level names, never paths, redacted, never the message text). A run that stopped before it had a trace row (the folder was already not empty
    when it started) leaves no other typed record of this, and the desktop must not read the cause out of the ``error`` sentence. ``{}`` when the result carries no such stop. The launch record's
    ``ended`` allows additional properties, so this is additive (older readers ignore it)."""
    stop = result.get("membership_authority")
    if not isinstance(stop, dict) or not isinstance(stop.get("reason_code"), str):
        return {}
    raw = stop.get("paths")
    names = [redact_text(name)[:MEMBERSHIP_STOP_MAX_NAME_LENGTH] for name in (raw if isinstance(raw, list) else []) if isinstance(name, str)][:MEMBERSHIP_STOP_MAX_NAMES]
    return {"membership_authority": {"reason_code": stop["reason_code"], "paths": names}}


RUN_RECIPE_MAX_STEPS = 8
RUN_RECIPE_MAX_TEXT = 400


def _run_recipe_field(result: Dict[str, Any]) -> Dict[str, Any]:
    """The run's VERIFIED RUN RECIPE (kriya/workflow/run_recipe.py), copied typed and bounded: the user-facing steps ({kind: setup|run, command}), the entrypoint, the optional environment note and the
    evidence statement - every text redacted, then cut. The desktop reads this and nothing else to tell the user how to run what Kriya built; it never derives a command from the run's internals.
    ``{}`` when the result carries none (no application runtime check passed). Additive on the launch record's ``ended`` (``additionalProperties`` is allowed)."""
    recipe = result.get("verified_run_recipe")
    if not isinstance(recipe, dict) or not isinstance(recipe.get("steps"), list):
        return {}
    steps = [{"kind": step["kind"], "command": redact_text(step["command"])[:RUN_RECIPE_MAX_TEXT]} for step in recipe["steps"][:RUN_RECIPE_MAX_STEPS]
             if isinstance(step, dict) and step.get("kind") in ("setup", "run") and isinstance(step.get("command"), str) and step["command"]]
    if not steps:
        return {}
    evidence = recipe.get("evidence") if isinstance(recipe.get("evidence"), dict) else {}
    return {"verified_run_recipe": {
        "steps": steps,
        "entrypoint": redact_text(recipe["entrypoint"])[:RUN_RECIPE_MAX_TEXT] if isinstance(recipe.get("entrypoint"), str) else None,
        "environment_note": redact_text(recipe["environment_note"])[:RUN_RECIPE_MAX_TEXT] if isinstance(recipe.get("environment_note"), str) else None,
        "statement": redact_text(evidence["statement"])[:RUN_RECIPE_MAX_TEXT] if isinstance(evidence.get("statement"), str) else None,
        "attempt": evidence.get("attempt") if isinstance(evidence.get("attempt"), int) else None,
    }}


REQUIREMENT_TRUTH_STATUSES = ("ALL_VERIFIED", "RESOLVED_WITH_OPERATOR_ACCEPTANCE", "OPEN_REQUIREMENTS", "CONTRADICTED")
REQUIREMENT_TRUTH_MAX_ROWS = 8
REQUIREMENT_TRUTH_MAX_TEXT = 240


def _requirement_truth_field(result: Dict[str, Any]) -> Dict[str, Any]:
    """The run's typed REQUIREMENT TRUTH (kriya/workflow/requirements.py::requirement_truth), copied bounded and redacted: the status, the verified and total counts and the unresolved requirements (id, text, outcome). The desktop shows
    exactly this and never recomputes it. ``{}`` when the result carries none (a stop before requirements, a malformed value). Additive on ``ended``."""
    truth = result.get("requirement_truth")
    if not isinstance(truth, dict) or truth.get("status") not in REQUIREMENT_TRUTH_STATUSES:
        return {}
    verified, total, accepted = truth.get("verified"), truth.get("total"), truth.get("accepted", 0)
    if any(not isinstance(n, int) or isinstance(n, bool) for n in (verified, total, accepted)):
        return {}
    rows = [{"id": redact_text(str(row["id"]))[:40], "text": redact_text(row["text"])[:REQUIREMENT_TRUTH_MAX_TEXT],
             "outcome": str(row.get("outcome") or "unverified")[:40]}
            for row in (truth.get("unresolved") if isinstance(truth.get("unresolved"), list) else [])[:REQUIREMENT_TRUTH_MAX_ROWS]
            if isinstance(row, dict) and isinstance(row.get("id"), str) and isinstance(row.get("text"), str)]
    return {"requirement_truth": {"status": truth["status"], "verified": verified, "accepted": accepted, "total": total, "unresolved": rows}}


GOAL_CLARIFICATION_STATUSES = ("GOAL_CLARIFICATION_REQUIRED", "GOAL_CLARIFICATION_ROUND_LIMIT", "CLARIFICATION_RECORD_UNTRUSTED", "ANSWERED", "UNDERSTOOD")


def _goal_clarification_field(result: Dict[str, Any]) -> Dict[str, Any]:
    """GOAL-CLARIFICATION-001: the run's typed goal-clarification state, identities and counts only (the questions themselves are in the human-decision
    store, served by ``clarification.status``): what the desktop reads to show the Clarification Required view, after a restart too. Plus the run this
    one continues. ``{}`` when the result carries neither. Additive on ``ended``."""
    info = result.get("goal_clarification")
    field: Dict[str, Any] = {}
    if isinstance(result.get("continues_from"), str):
        field["continues_from"] = result["continues_from"][:128]
    if isinstance(info, dict) and info.get("status") in GOAL_CLARIFICATION_STATUSES:
        count = info.get("question_count")
        field["goal_clarification"] = {
            "status": info["status"], "run_id": _text(info.get("run_id")), "round": info.get("round") if isinstance(info.get("round"), int) else None,
            "question_count": count if isinstance(count, int) and not isinstance(count, bool) else len(info.get("asked") or []),
            "questions_digest": _text(info.get("questions_digest")),
            "assumptions": len(info.get("assumptions") or []), "rejected": len(info.get("rejected") or []),
        }
    return field


def _runtime_observation_field(result: Dict[str, Any]) -> Dict[str, Any]:
    """The application run's OBSERVED OUTPUT (kriya/workflow/runtime_observation.py::observed_run_output): command, exit status and stdout - redacted again here, then cut - with the truncated / lost flags. ``{}`` when absent."""
    seen = result.get("runtime_observation")
    if not isinstance(seen, dict) or not isinstance(seen.get("command"), str) or not isinstance(seen.get("stdout"), str):
        return {}
    code = seen.get("exit_status")
    return {"runtime_observation": {
        "command": redact_text(seen["command"])[:RUN_RECIPE_MAX_TEXT], "exit_status": code if isinstance(code, int) and not isinstance(code, bool) else None,
        "stdout": redact_text(seen["stdout"])[:2000], "truncated": seen.get("truncated") is True or len(seen["stdout"]) > 2000,
        "stdout_lost": seen.get("stdout_lost") is True, "attempt": seen.get("attempt") if isinstance(seen.get("attempt"), int) else None}}


# -- the one active launch of this process ----------------------------------------------------------------------------------------------

_ACTIVE: Optional[LaunchSession] = None


def activate(session: LaunchSession) -> None:
    global _ACTIVE
    _ACTIVE = session


def deactivate(session: LaunchSession) -> None:
    global _ACTIVE
    if _ACTIVE is session:
        _ACTIVE = None


def claim_run_id(workspace: str) -> Optional[str]:
    """Called by ``begin_mutating_run`` for a top-level run with no explicit id."""
    return _ACTIVE.claim_run_id(workspace) if _ACTIVE is not None else None


def note_approval_required(kind: str, reason: str, details: Dict[str, Any]) -> bool:
    """Called by the interactive callbacks of `kriya generate` before they would prompt. Inside a desktop launch: record the decision and return True (the
    caller then answers without prompting - for a change or other approval ApprovalOutcome UNAVAILABLE, so nothing is approved and nobody declined). Outside a launch: return False and change nothing. Never raises."""
    try:
        if _ACTIVE is None:
            return False
        _ACTIVE.note_approval_required(kind, reason, details)
        return True
    except Exception as error:  # observational
        logger.error("Launch: approval requirement not recorded (%s: %s)", type(error).__name__, error)
        return True


def request_change_approval(files: List[Dict[str, str]], reason: str) -> Optional[Awaitable[ApprovalOutcome]]:
    """For the change gate's callback in `kriya generate`: inside a desktop launch with a non-empty change set, the awaitable that resolves to the human
    ApprovalOutcome (the callback returns it; the change gate awaits it). None outside a launch, for an empty change set, or when no review could be recorded."""
    try:
        return _ACTIVE.request_change_approval(files, reason) if _ACTIVE is not None else None
    except Exception as error:  # observational: a failure to record means the caller answers UNAVAILABLE
        logger.error("Launch: change review not requested (%s: %s)", type(error).__name__, error)
        return None


def request_runtime_command_approval(subject: Any) -> Optional[Awaitable[Any]]:
    """For the runtime-command channel of `kriya generate`: inside a desktop launch, the awaitable that resolves to a RuntimeCommandDecision (the executor awaits it). None outside a
    launch or when no review could be recorded."""
    try:
        return _ACTIVE.request_runtime_command_approval(subject) if _ACTIVE is not None else None
    except Exception as error:  # observational: a failure to record means the caller declines
        logger.error("Launch: runtime-command review not requested (%s: %s)", type(error).__name__, error)
        return None


def launch_active() -> bool:
    """Whether this process is a desktop launch (it then never prompts on a terminal: a decision it cannot hold as a review is simply not available)."""
    return _ACTIVE is not None


def request_verifier_repair_authorization(subject: Any) -> Optional[Awaitable[Any]]:
    """For the verifier-repair channel of `kriya generate`: inside a desktop launch, the awaitable that resolves to a VerifierRepairDecision (the enforce loop awaits
    it). None outside a launch or when no review could be recorded."""
    try:
        return _ACTIVE.request_verifier_repair_authorization(subject) if _ACTIVE is not None else None
    except Exception as error:  # observational: a failure to record means nothing is authorized
        logger.error("Launch: verifier-repair authorization not requested (%s: %s)", type(error).__name__, error)
        return None


def request_verifier_semantic_review(subject: Any) -> Optional[Awaitable[Any]]:
    """For the verifier-semantic channel of `kriya generate`: inside a desktop launch, the awaitable that resolves to a VerifierSemanticDecision. None outside a
    launch or when no review could be recorded."""
    try:
        return _ACTIVE.request_verifier_semantic_review(subject) if _ACTIVE is not None else None
    except Exception as error:  # observational: a failure to record means no semantic authority
        logger.error("Launch: verifier semantic review not requested (%s: %s)", type(error).__name__, error)
        return None


def request_plan_review(subject: Any) -> Optional[Awaitable[Any]]:
    """For the plan-review channel of `kriya generate` (PLAN-REVIEW-001): inside a desktop launch, the awaitable that resolves to a PlanReviewDecision. None outside
    a launch or when no review could be recorded."""
    try:
        return _ACTIVE.request_plan_review(subject) if _ACTIVE is not None else None
    except Exception as error:  # observational: a failure to record means nobody confirmed the plan
        logger.error("Launch: plan review not requested (%s: %s)", type(error).__name__, error)
        return None


def note_trace_row(trace_run_id: str, run_events: Any) -> None:
    """Called by TraceLogger.log_run after a row is written. A no-op outside a desktop launch. Never raises."""
    try:
        if _ACTIVE is not None:
            _ACTIVE.note_trace_row(trace_run_id, run_events)
    except Exception as error:  # observational
        logger.error("Launch: trace row not linked (%s: %s)", type(error).__name__, error)


def decline_decision(kind: str, reason: str, details: Dict[str, Any]) -> bool:
    """For the callbacks of `kriya generate` whose decision the run can proceed without: inside a desktop launch, record that it was declined and return True
    (the caller then returns its declining value WITHOUT prompting); outside a launch return False and change nothing. Never raises."""
    try:
        if _ACTIVE is None:
            return False
        _ACTIVE.decline_decision(kind, reason, details)
        return True
    except Exception as error:  # observational
        logger.error("Launch: declined decision not recorded (%s: %s)", type(error).__name__, error)
        return True


def note_run_started(workspace: str, run_id: str, base_revision: Optional[str]) -> None:
    """Called by ``begin_mutating_run`` once the RunRecord exists. Never raises."""
    try:
        if _ACTIVE is not None and workspace == _ACTIVE.workspace:
            _ACTIVE.run_started(run_id, base_revision)
    except Exception as error:  # observational
        logger.error("Launch: run start not recorded (%s: %s)", type(error).__name__, error)


def read_launch(workspace: str, launch_id: str) -> Optional[Dict[str, Any]]:
    return load_launch_record(workspace, launch_id)


def recorded_phases(record: Dict[str, Any]) -> List[str]:
    return [str(h.get("phase")) for h in record.get("history", []) if isinstance(h, dict)]

"""Canonical, content-free lifecycle record for one mutating Kriya run.

A ``RunRecord`` owns lifecycle identity only: which run, against which base,
under which configuration, what it was approved to do, what it committed,
and how it ended. It references the specialized evidence stores (see
``STORE_CLASSIFICATION``) by hash/ID and never copies their payloads, raw
prompts, or source contents.

Commits are modelled explicitly as ``commits`` cycles because one run can
make several real-workspace commits (a milestone sequence commits once per
milestone). Each cycle is ``{transaction_id, intent, candidate_hash,
result}``; a cycle whose ``result`` is still ``None`` is an unsettled commit
- a crash there means the workspace state is unknown, never "not started".

Schema 3 (PRD-008) adds the RECOVERED terminal lifecycle and its ``recovery``
provenance. RECOVERED says only HOW the record ended - explicit, evidence-based
``kriya runs recover`` - never that the run succeeded: ``commit_result`` still
says what reached the workspace and ``terminal_status`` is NEEDS_REVIEW or
FAILURE, because the run's post-commit steps never ran.

Schema 4 (ENTRYPOINT-BASELINE-RUN-START-001, owner GO 2026-12-04) adds ``architectural_baseline``: the Java entrypoints (paths and byte digests, never content)
the project held when the LOGICAL run started, captured under the run lock before the run's first workspace mutation and carried, unchanged, by every resume
that continues the run's work ledger. A schema-3 record has none: UNKNOWN, never empty.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional, Tuple

RUN_RECORD_SCHEMA_VERSION = 4

# ENTRYPOINT-BASELINE-RUN-START-001: the run-start architectural baseline (``RunRecord.architectural_baseline``). CAPTURED by the run that started the logical run,
# ADOPTED by a run that continues its work ledger (a resume), UNKNOWN when neither could be established - the guard then keeps its strict working-copy check.
ARCHITECTURAL_BASELINE_SCHEMA = 1
BASELINE_CAPTURED = "CAPTURED"
BASELINE_ADOPTED = "ADOPTED"
BASELINE_UNKNOWN = "UNKNOWN"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RunLifecycle(str, Enum):
    NEW = "NEW"
    RUNNING = "RUNNING"
    PLANNING = "PLANNING"
    CANDIDATE = "CANDIDATE"
    VERIFYING = "VERIFYING"
    COMMIT_ELIGIBLE = "COMMIT_ELIGIBLE"
    COMMITTED = "COMMITTED"
    SUCCESS = "SUCCESS"
    FAILURE = "FAILURE"
    UNCERTAIN = "UNCERTAIN"
    # Settled by `kriya runs recover` (recover()); never SUCCESS.
    RECOVERED = "RECOVERED"


TERMINAL_LIFECYCLES = frozenset({
    RunLifecycle.SUCCESS, RunLifecycle.FAILURE, RunLifecycle.UNCERTAIN, RunLifecycle.RECOVERED,
})
# Records recover() may settle: a run that died (non-terminal, which is only
# provable while the caller holds the workspace lock) or one that ended with
# its commit state unknown. SUCCESS/FAILURE are already settled.
_RECOVERABLE_TERMINALS = frozenset({RunLifecycle.UNCERTAIN})
TERMINAL_STATUS_NEEDS_REVIEW = "NEEDS_REVIEW"

# W2-02: the lifecycle of a direct `kriya tools execute` execution as RunRecord.tool_execution["state"]. A CLOSED set: only the states in TOOL_EXECUTION_RESOLVED
# resolve an execution; "started" and anything else (an unknown or malformed value) is UNRESOLVED and blocks, never a silent pass.
TOOL_EXECUTION_STARTED = "started"
TOOL_EXECUTION_COMPLETED = "completed"
TOOL_EXECUTION_FAILED = "failed"
TOOL_EXECUTION_ABANDONED = "abandoned"
TOOL_EXECUTION_RESOLVED = frozenset({TOOL_EXECUTION_COMPLETED, TOOL_EXECUTION_FAILED, TOOL_EXECUTION_ABANDONED})
UNNAMED_TOOL = "<unnamed tool>"
# Same word an ordinary failed run records (its lifecycle value).
TERMINAL_STATUS_FAILURE = RunLifecycle.FAILURE.value

# C-02 (S6, owner rulings 3 and 2026-11-16): the run's FINAL requirement truth is a fact of the record, and SUCCESS is refused without it.
# The four semantic statuses are the closed vocabulary of kriya/workflow/requirements.py::requirement_truth (control never imports
# workflow; tests/test_s6_result_contract.py pins the two spellings equal). NO_REQUIREMENT_SET is the one status of a run whose PRODUCT
# CONTRACT has no semantic requirement set: it is valid only together with a ``shape`` of REQUIREMENTS_FREE_SHAPES (a closed table; a
# shape outside it, or a missing truth anywhere else, is never success).
REQUIREMENT_TRUTH_ALL_VERIFIED = "ALL_VERIFIED"
REQUIREMENT_TRUTH_RESOLVED_WITH_ACCEPTANCE = "RESOLVED_WITH_OPERATOR_ACCEPTANCE"
REQUIREMENT_TRUTH_OPEN = "OPEN_REQUIREMENTS"
REQUIREMENT_TRUTH_CONTRADICTED = "CONTRADICTED"
REQUIREMENT_TRUTH_NO_REQUIREMENT_SET = "NO_REQUIREMENT_SET"
REQUIREMENT_TRUTH_STATUSES = (REQUIREMENT_TRUTH_ALL_VERIFIED, REQUIREMENT_TRUTH_RESOLVED_WITH_ACCEPTANCE, REQUIREMENT_TRUTH_OPEN,
                              REQUIREMENT_TRUTH_CONTRADICTED, REQUIREMENT_TRUTH_NO_REQUIREMENT_SET)
REQUIREMENT_TRUTH_RESOLVED = frozenset({REQUIREMENT_TRUTH_ALL_VERIFIED, REQUIREMENT_TRUTH_RESOLVED_WITH_ACCEPTANCE})
# `kriya tools execute`: an operator names one tool and its arguments; nothing is generated and no goal statement exists to verify. Its
# success is its own durable tool lifecycle (``tool_execution``). `kriya fix` is NOT here: it has its repair requirement (INT-05).
SHAPE_DIRECT_TOOL_EXECUTION = "direct_tool_execution"
REQUIREMENTS_FREE_SHAPES = frozenset({SHAPE_DIRECT_TOOL_EXECUTION})
NO_REQUIREMENT_SET_TRUTH_OF_TOOL_EXECUTION: Dict[str, Any] = {"status": REQUIREMENT_TRUTH_NO_REQUIREMENT_SET, "shape": SHAPE_DIRECT_TOOL_EXECUTION}
# The typed terminal word of a run whose change is committed while its requirement truth is not resolved: lifecycle FAILURE (no new
# lifecycle state: recovery and the commit-state assessment read the lifecycle and are untouched), commit_result COMMITTED.
TERMINAL_STATUS_APPLIED_REQUIREMENTS_OPEN = "APPLIED_REQUIREMENTS_OPEN"
_TRUTH_UNRESOLVED_LIMIT = 8


def normalized_requirement_truth(value: Any) -> Optional[Dict[str, Any]]:
    """``value`` as the record's requirement truth, or None when it is not one (a missing or malformed truth is never guessed, and never
    resolved): a closed status; for a semantic status the three non-negative counts and the bounded unresolved list (id and outcome only:
    the record references requirements, it does not copy their text); for NO_REQUIREMENT_SET a shape of the closed table."""
    if not isinstance(value, dict) or value.get("status") not in REQUIREMENT_TRUTH_STATUSES:
        return None
    status = value["status"]
    if status == REQUIREMENT_TRUTH_NO_REQUIREMENT_SET:
        shape = value.get("shape")
        return {"status": status, "shape": shape} if shape in REQUIREMENTS_FREE_SHAPES else None
    counts = {key: value.get(key) for key in ("verified", "accepted", "total")}
    if any(isinstance(count, bool) or not isinstance(count, int) or count < 0 for count in counts.values()):
        return None
    if status in REQUIREMENT_TRUTH_RESOLVED and (counts["total"] < 1 or counts["verified"] + counts["accepted"] != counts["total"]):
        return None            # a "resolved" truth whose own counts do not say so is malformed
    unresolved = [{"id": str(item.get("id")), "outcome": str(item.get("outcome"))}
                  for item in (value.get("unresolved") or []) if isinstance(item, dict)][:_TRUTH_UNRESOLVED_LIMIT]
    truth: Dict[str, Any] = {"status": status, **counts, "unresolved": unresolved}
    for key in ("contract_digest", "requirement_set_digest"):
        if isinstance(value.get(key), str):
            truth[key] = value[key]
    return truth


def requirement_truth_gap(truth: Any) -> Optional[str]:
    """None when ``truth`` permits SUCCESS (every mandatory requirement resolved, or an explicitly requirements-free shape); otherwise
    WHY it does not. The one reading of the record's requirement truth: the record's own SUCCESS transition and the coordinator's
    result contract both call it."""
    normal = normalized_requirement_truth(truth)
    if normal is None:
        return "no valid requirement truth is recorded for this run"
    if normal["status"] in REQUIREMENT_TRUTH_RESOLVED or normal["status"] == REQUIREMENT_TRUTH_NO_REQUIREMENT_SET:
        return None
    return f"requirement truth is {normal['status']}"

# Settled results of one commit cycle.
COMMIT_COMMITTED = "COMMITTED"
COMMIT_ROLLED_BACK = "ROLLED_BACK"
COMMIT_NOT_COMMITTED = "NOT_COMMITTED"
COMMIT_UNCERTAIN = "UNCERTAIN"
_CYCLE_RESULTS = frozenset({
    COMMIT_COMMITTED, COMMIT_ROLLED_BACK, COMMIT_NOT_COMMITTED, COMMIT_UNCERTAIN,
})
# Run-level summaries that only exist without/over commit cycles.
COMMIT_NONE = "NO_COMMIT"  # no Kriya commit transaction was made by this run
COMMIT_PARTIAL = "PARTIALLY_COMMITTED"  # some cycles committed, a later one did not

# Forward stage progress plus the always-available fail-closed exits. Stage
# markers are progress evidence; COMMIT_ELIGIBLE/COMMITTED are reachable only
# through begin_commit()/settle_commit(), which carry the commit invariants.
_FAIL_EXITS = {RunLifecycle.FAILURE, RunLifecycle.UNCERTAIN}
_STAGE_TRANSITIONS = {
    RunLifecycle.NEW: {RunLifecycle.RUNNING},
    RunLifecycle.RUNNING: {RunLifecycle.PLANNING, RunLifecycle.CANDIDATE, RunLifecycle.SUCCESS},
    RunLifecycle.PLANNING: {RunLifecycle.CANDIDATE, RunLifecycle.SUCCESS},
    RunLifecycle.CANDIDATE: {RunLifecycle.VERIFYING, RunLifecycle.SUCCESS},
    RunLifecycle.VERIFYING: {RunLifecycle.CANDIDATE, RunLifecycle.SUCCESS},
    RunLifecycle.COMMIT_ELIGIBLE: set(),
    # A later milestone/subtask may plan and build another candidate.
    RunLifecycle.COMMITTED: {RunLifecycle.PLANNING, RunLifecycle.CANDIDATE, RunLifecycle.SUCCESS},
}
_COMMIT_SOURCES = frozenset({
    RunLifecycle.RUNNING, RunLifecycle.PLANNING, RunLifecycle.CANDIDATE,
    RunLifecycle.VERIFYING, RunLifecycle.COMMITTED,
})

# Fields a same-state annotate() may set: evidence references only, never
# lifecycle or commit state.
_ANNOTATABLE_FIELDS = frozenset({
    "effective_config_fingerprint", "model_runtime_fingerprint_ids", "goal_hash",
    "approved_plan_hash", "obligation_ledger_revision", "obligation_ledger_hash",
    "candidate_hash", "verification_evidence_ids", "retry_state_reference",
    "retry_counters", "resume_decision", "milestone_reuse", "active_work_unit",
    "execution_plan", "work_unit_states",
    # S6 (C-02): the run's final requirement truth (the result contract's input) and, C-09, the model admission the run was
    # admitted under (a reference to the S1 decision: digests and status, never the qualification record itself).
    "requirement_truth", "model_admission",
    # S8 (C-08): the work ledger the run worked under (kriya/control/work_ledger.py::WorkLedger.reference): derived, written with the terminal transition.
    "work_ledger",
})

# Requirement 2: every persistent store is authoritative for its own content,
# derived from a RunRecord revision, or independent of run lifecycle (never
# consulted for lifecycle/commit truth, so not stamped). Derived stores stamp
# ``_run_record: {classification, run_id, revision}`` on every write
# (kriya/control/persistence.py, kriya/control/decisions.py,
# kriya/workflow/checkpoint.py), so each identifies the revision it derives from.
STORE_CLASSIFICATION: Dict[str, str] = {
    "run_record": "authoritative (run lifecycle, commit intent/result)",
    "commit_evidence": "authoritative (per-transaction commit state, edit_safety.py)",
    "control_state": "derived",
    "approved_plan": "derived",
    "contract_registry": "derived",
    "artifact_registry": "derived",
    "decision_ledger": "derived",
    "checkpoint": "derived",
    # Not stamped with a RunRecord revision, and never consulted for run
    # lifecycle or commit truth:
    "trace": "independent observability (traces.db, keyed by trace run_id)",
    "milestone_run_state": "independent (milestone plan progress, .kriya/milestones)",
    "proposal_store": "independent (review proposals, outside run lifecycle)",
    "knowledge_staging": "independent (staged lessons/skills awaiting approval)",
}


class IllegalRunTransitionError(RuntimeError):
    """The requested lifecycle transition is not permitted."""


class UnsupportedRunRecordError(ValueError):
    """A persisted record's schema is unknown or malformed (fail closed)."""


def summarize_commit_result(commits: List[Dict[str, Any]]) -> str:
    """One run-level commit result derived from the recorded cycles."""
    if not commits:
        return COMMIT_NONE
    results = [cycle.get("result") for cycle in commits]
    if any(result is None or result == COMMIT_UNCERTAIN for result in results):
        return COMMIT_UNCERTAIN
    # A cycle that did not commit left the workspace unchanged, so a later
    # successful retry makes the run COMMITTED; committed work followed by a
    # final cycle that did not commit is PARTIALLY_COMMITTED.
    if results[-1] == COMMIT_COMMITTED:
        return COMMIT_COMMITTED
    if COMMIT_COMMITTED in results:
        return COMMIT_PARTIAL
    return results[-1]


@dataclass(frozen=True)
class RunRecord:
    schema_version: int
    revision: int
    run_id: str
    workspace_identity: str
    base_source_revision: Optional[str]
    base_tree_hash: Optional[str]
    lifecycle_state: RunLifecycle
    # Same fingerprint the resume checkpoint stores (checkpoint.py's
    # compute_config_fingerprint over kernel.config.model_dump()).
    effective_config_fingerprint: Optional[str] = None
    # Runtime model digests are owned by PRD-013/014; until then this stays
    # empty and consumers must treat empty as UNVERIFIED, never as a match.
    model_runtime_fingerprint_ids: List[str] = field(default_factory=list)
    goal_hash: Optional[str] = None
    approved_plan_hash: Optional[str] = None
    obligation_ledger_revision: Optional[int] = None
    obligation_ledger_hash: Optional[str] = None
    # Digest of the exact candidate (path, bytes revision, mode, delete) most
    # recently made commit-eligible.
    candidate_hash: Optional[str] = None
    verification_evidence_ids: List[str] = field(default_factory=list)
    retry_state_reference: Optional[str] = None
    retry_counters: Dict[str, int] = field(default_factory=dict)
    # PRD-008: what this run reused from a checkpoint (ResumePlan.to_dict()),
    # when it was asked to resume. Optional, so v2 records without it load.
    resume_decision: Optional[Dict[str, Any]] = None
    # PRD-008 S4b: why each already-completed milestone was skipped or rerun
    # (kriya/workflow/milestone_completion.py). Optional, like resume_decision.
    milestone_reuse: Optional[Dict[str, Any]] = None
    # PRD-008 S4c: the unit of work (milestone group/id/definition digest,
    # or the integration pass) currently executing. begin_commit copies it
    # into each cycle, so a commit is attributable to its milestone from the
    # moment its intent is durable - before any workspace byte changes.
    active_work_unit: Optional[Dict[str, Any]] = None
    # PRD-008A: the ExecutionPlan this run executes (ExecutionPlan.to_dict())
    # and each WorkUnit's lifecycle (unit id -> WorkUnitState.to_dict()).
    # Evidence only; optional, like resume_decision.
    execution_plan: Optional[Dict[str, Any]] = None
    work_unit_states: Optional[Dict[str, Any]] = None
    # Schema 3: provenance of an explicit `kriya runs recover` settlement.
    recovery: Optional[Dict[str, Any]] = None
    # D1: the lifecycle of the ONE externally side-effecting direct tool execution this run owns (`kriya tools execute`): {"tool": name, "state": "started" | "completed" | "failed"}.
    # "started" is written durably BEFORE the effect and replaced only by a durable terminal state; a record that still says "started" (whatever its lifecycle) is an unresolved
    # execution: the effect may or may not have happened. Optional, like resume_decision (earlier records load unchanged).
    tool_execution: Optional[Dict[str, Any]] = None
    # S6 (C-02): the run's FINAL requirement truth (``normalized_requirement_truth``), written by the coordinator before the terminal
    # transition. Optional (earlier records load unchanged); a record without it can never end SUCCESS.
    requirement_truth: Optional[Dict[str, Any]] = None
    # C-09 / S6: the model admission decision of this run (``ModelAdmissionDecision.event_details()``); evidence only.
    model_admission: Optional[Dict[str, Any]] = None
    # S8 (C-08): {"ledger_id", "resumed_from", "unit_invocations", "developer_attempts"} of the work ledger this run worked under, written with the terminal
    # transition. Derived: the ledger document is the authority. Optional (earlier records load unchanged; a run that granted no work has none).
    work_ledger: Optional[Dict[str, Any]] = None
    # Schema 4 (ENTRYPOINT-BASELINE-RUN-START-001): the sealed run-start architectural baseline (see ``verified_architectural_baseline``). Set by ``new`` and
    # replaced at most once, by ``replace_architectural_baseline`` (a resume's adoption or its UNKNOWN); never annotatable. None (a schema-3 record): UNKNOWN.
    architectural_baseline: Optional[Dict[str, Any]] = None
    commits: List[Dict[str, Any]] = field(default_factory=list)
    # The CURRENT commit cycle (reset by each begin_commit); run-level
    # commit_result is the summary over ``commits`` once terminal.
    commit_intent: Optional[str] = None
    commit_transaction_id: Optional[str] = None
    commit_result: Optional[str] = None
    terminal_status: Optional[str] = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)

    @classmethod
    def new(
        cls, run_id: str, workspace_identity: str,
        base_source_revision: Optional[str], base_tree_hash: Optional[str],
        architectural_baseline: Optional[Dict[str, Any]] = None,
    ) -> "RunRecord":
        return cls(
            schema_version=RUN_RECORD_SCHEMA_VERSION,
            revision=1,
            run_id=run_id,
            workspace_identity=workspace_identity,
            base_source_revision=base_source_revision,
            base_tree_hash=base_tree_hash,
            lifecycle_state=RunLifecycle.NEW,
            architectural_baseline=architectural_baseline,
        )

    def replace_architectural_baseline(self, baseline: Dict[str, Any]) -> "RunRecord":
        """The run's ONE baseline replacement: a resume adopts the logical run's baseline (ADOPTED, sealed, this workspace) or, when it cannot, records UNKNOWN. It never
        replaces an adopted baseline and is never available to ``annotate``: the baseline a run works under cannot drift after its resume decision."""
        if self.terminal:
            raise IllegalRunTransitionError("cannot replace the architectural baseline of a terminal record")
        current = self.architectural_baseline or {}
        if current.get("status") == BASELINE_ADOPTED or current.get("replaced"):
            raise IllegalRunTransitionError("the architectural baseline was already replaced once")
        status = baseline.get("status") if isinstance(baseline, dict) else None
        if status == BASELINE_ADOPTED and verified_architectural_baseline(baseline, workspace_identity=self.workspace_identity) is None:
            raise IllegalRunTransitionError("an adopted architectural baseline must be sealed and belong to this workspace")
        if status not in (BASELINE_ADOPTED, BASELINE_UNKNOWN):
            raise IllegalRunTransitionError(f"a replaced architectural baseline is ADOPTED or UNKNOWN, not {status!r}")
        return replace(self, revision=self.revision + 1, updated_at=_now(), architectural_baseline={**baseline, "replaced": True})

    @property
    def terminal(self) -> bool:
        return self.lifecycle_state in TERMINAL_LIFECYCLES

    @property
    def unresolved_tool_execution(self) -> Optional[str]:
        """D1 / W2-02: the tool name (never empty) of a direct tool execution that was durably STARTED and never durably resolved, else None. The set of resolving states is
        closed (TOOL_EXECUTION_RESOLVED): an unknown or malformed ``tool_execution`` is unresolved too, so it blocks rather than passing."""
        execution = self.tool_execution
        if execution is None:
            return None
        if not isinstance(execution, dict):
            return UNNAMED_TOOL
        if execution.get("state") in TOOL_EXECUTION_RESOLVED:
            return None
        return str(execution.get("tool") or UNNAMED_TOOL)

    @property
    def tool_execution_clears_gate(self) -> bool:
        """True when ``tool_execution`` is in a RESOLVING state (completed / failed / abandoned), i.e. this record lets the mutating-run gate pass. A reader that is about to rely on it
        must first confirm the record's durability (kriya.control.persistence, DURABLE-DISPOSITION-DIRECTORY-FSYNC-VISIBLE-BEFORE-DURABLE-001). The exact complement of
        ``unresolved_tool_execution`` for a record that has a tool_execution at all; a STARTED, unknown or malformed one is False (it blocks and needs no confirmation)."""
        return isinstance(self.tool_execution, dict) and self.tool_execution.get("state") in TOOL_EXECUTION_RESOLVED

    def abandon_tool_execution(self, disposition: Dict[str, Any]) -> "RunRecord":
        """W2-02: the operator intentionally stops recovery of an UNRESOLVED direct tool execution (``state == "started"``, whatever the lifecycle). It does NOT mean the effect
        never started, failed or completed. The lifecycle is left exactly as it is (no edge to SUCCESS, nothing is settled or retried); ``tool_execution`` becomes ``abandoned``
        and keeps the original STARTED evidence and the prior lifecycle/outcome/revision. An unknown or malformed state is not abandonable (a person inspects it)."""
        execution = self.tool_execution
        if not (isinstance(execution, dict) and execution.get("state") == TOOL_EXECUTION_STARTED):
            raise IllegalRunTransitionError(f"record {self.run_id!r} has no STARTED direct tool execution to abandon")
        if self.lifecycle_state == RunLifecycle.SUCCESS:
            raise IllegalRunTransitionError(f"record {self.run_id!r} is SUCCESS yet its tool execution is STARTED: contradictory evidence, not disposed here")
        abandoned = {
            "tool": execution.get("tool"), "state": TOOL_EXECUTION_ABANDONED, "started_evidence": dict(execution),
            "prior_lifecycle_state": self.lifecycle_state.value, "prior_commit_result": self.commit_result, "prior_terminal_status": self.terminal_status,
            "prior_revision": self.revision, "prior_updated_at": self.updated_at, "run_created_at": self.created_at, "disposition": dict(disposition),
        }
        return self._advance(self.lifecycle_state, tool_execution=abandoned)

    @property
    def unsettled_commits(self) -> Tuple[Dict[str, Any], ...]:
        return tuple(cycle for cycle in self.commits if cycle.get("result") is None)

    @property
    def commit_state_unknown(self) -> bool:
        """True when the workspace may hold a partial commit from this run."""
        return (
            self.lifecycle_state == RunLifecycle.UNCERTAIN
            or bool(self.unsettled_commits)
            or any(cycle.get("result") == COMMIT_UNCERTAIN for cycle in self.commits)
        )

    def _advance(self, state: RunLifecycle, **updates: Any) -> "RunRecord":
        return replace(
            self, lifecycle_state=state, revision=self.revision + 1,
            updated_at=_now(), **updates,
        )

    def _refuse(self, state: RunLifecycle, why: str = "") -> IllegalRunTransitionError:
        suffix = f": {why}" if why else ""
        return IllegalRunTransitionError(
            f"illegal run transition {self.lifecycle_state.value}->{state.value}{suffix}"
        )

    def transition(self, state: RunLifecycle, **updates: Any) -> "RunRecord":
        """A stage marker or terminal transition (commits use begin/settle)."""
        if self.terminal:
            raise self._refuse(state, "record is terminal")
        unknown = set(updates) - _ANNOTATABLE_FIELDS - {"commit_result", "terminal_status", "tool_execution"}
        if unknown:
            raise IllegalRunTransitionError(f"transition cannot set {sorted(unknown)}")
        if state in (RunLifecycle.COMMIT_ELIGIBLE, RunLifecycle.COMMITTED):
            raise self._refuse(state, "use begin_commit()/settle_commit()")
        if state in _FAIL_EXITS:
            return self._terminate(state, **updates)
        if state not in _STAGE_TRANSITIONS.get(self.lifecycle_state, set()):
            raise self._refuse(state)
        if state == RunLifecycle.SUCCESS:
            return self._terminate(state, **updates)
        if {"commit_result", "terminal_status"} & set(updates):
            raise IllegalRunTransitionError("a stage marker cannot set commit_result/terminal_status")
        return self._advance(state, **updates)

    def _terminate(self, state: RunLifecycle, **updates: Any) -> "RunRecord":
        derived = summarize_commit_result(self.commits)
        explicit = updates.pop("commit_result", None)
        terminal_status = updates.pop("terminal_status", None) or state.value
        if state == RunLifecycle.SUCCESS:
            # C-02 (S6): SUCCESS implies requirement truth resolved - a fact of the record itself, so no caller can end a run SUCCESS
            # on a payload's word. A missing, malformed, open or contradicted truth refuses the transition.
            gap = requirement_truth_gap(updates.get("requirement_truth", self.requirement_truth))
            if gap is not None:
                raise self._refuse(state, gap)
            # Stage markers may move the record past COMMITTED (a later
            # milestone that changed nothing); what matters is that the LAST
            # cycle committed, which the derived summary already proves.
            if self.unsettled_commits or derived not in (COMMIT_COMMITTED, COMMIT_NONE):
                raise self._refuse(state, f"commit result is {derived}")
            # Without any commit cycle the caller may say precisely why
            # (e.g. a direct tool write); it can never claim COMMITTED.
            result = explicit if (explicit and not self.commits) else derived
            if result == COMMIT_COMMITTED and not self.commits:
                raise self._refuse(state, "COMMITTED claimed without a commit cycle")
        elif state == RunLifecycle.FAILURE and self.commit_state_unknown:
            # An unsettled/uncertain commit can never be downgraded to failure.
            raise self._refuse(state, "a commit cycle is unsettled or uncertain")
        elif state == RunLifecycle.FAILURE and terminal_status == TERMINAL_STATUS_APPLIED_REQUIREMENTS_OPEN and derived != COMMIT_COMMITTED:
            raise self._refuse(state, f"{TERMINAL_STATUS_APPLIED_REQUIREMENTS_OPEN} needs a settled COMMITTED cycle, commit result is {derived}")
        elif state == RunLifecycle.UNCERTAIN:
            result = COMMIT_UNCERTAIN
        else:
            result = derived if self.commits else (explicit or COMMIT_NOT_COMMITTED)
        if state == RunLifecycle.UNCERTAIN:
            commits = [
                cycle if cycle.get("result") is not None else {**cycle, "result": COMMIT_UNCERTAIN}
                for cycle in self.commits
            ]
            updates["commits"] = commits
        return self._advance(state, commit_result=result, terminal_status=terminal_status, **updates)

    def annotate(self, **updates: Any) -> "RunRecord":
        """Record evidence references without changing lifecycle state."""
        if self.terminal:
            raise IllegalRunTransitionError("cannot annotate a terminal record")
        unknown = set(updates) - _ANNOTATABLE_FIELDS
        if unknown:
            raise IllegalRunTransitionError(f"annotate cannot set {sorted(unknown)}")
        if "requirement_truth" in updates and normalized_requirement_truth(updates["requirement_truth"]) != updates["requirement_truth"]:
            raise IllegalRunTransitionError("requirement_truth is not a normalized requirement truth")
        return replace(self, revision=self.revision + 1, updated_at=_now(), **updates)

    def begin_commit(
        self, transaction_id: str, *, intent: str, candidate_hash: Optional[str],
        contract_registry: Optional[Dict[str, Any]] = None, approval: Optional[Dict[str, Any]] = None, **evidence: Any,
    ) -> "RunRecord":
        """Durable commit intent: must precede the first workspace byte.

        S7 (C-03): ``approval`` is the approval decision this exact candidate is applied under (subject digest, required, decision, scope,
        triggers, id), kept on the cycle beside the candidate hash it authorized.

        PRD-029: ``contract_registry`` is the cycle's ContractRegistry
        transition (before/after digests, pending payload, delta). It is part
        of the same durable intent, so recovery can complete or discard it
        exactly with the source commit it belongs to."""
        if self.unsettled_commits:
            raise self._refuse(RunLifecycle.COMMIT_ELIGIBLE, "a previous commit is unsettled")
        if self.terminal or self.lifecycle_state not in _COMMIT_SOURCES:
            raise self._refuse(RunLifecycle.COMMIT_ELIGIBLE)
        if not transaction_id or not intent:
            raise self._refuse(RunLifecycle.COMMIT_ELIGIBLE, "intent and transaction id are required")
        if any(cycle["transaction_id"] == transaction_id for cycle in self.commits):
            raise self._refuse(RunLifecycle.COMMIT_ELIGIBLE, f"transaction {transaction_id!r} reused")
        unknown = set(evidence) - _ANNOTATABLE_FIELDS
        if unknown:
            raise IllegalRunTransitionError(f"begin_commit cannot set {sorted(unknown)}")
        cycle = {
            "transaction_id": transaction_id, "intent": intent,
            "candidate_hash": candidate_hash, "result": None,
        }
        if self.active_work_unit is not None:
            cycle["work_unit"] = dict(self.active_work_unit)
        if contract_registry is not None:
            cycle["contract_registry"] = dict(contract_registry)
        if approval is not None:
            cycle["approval"] = dict(approval)
        return self._advance(
            RunLifecycle.COMMIT_ELIGIBLE,
            commits=[*self.commits, cycle], commit_intent=intent,
            commit_transaction_id=transaction_id, commit_result=None,
            candidate_hash=candidate_hash, **evidence,
        )

    def settle_commit(self, result: str) -> "RunRecord":
        """Settle the current cycle. COMMITTED -> COMMITTED; a cycle that left
        the workspace unchanged returns to CANDIDATE (a caller may retry);
        UNCERTAIN is terminal."""
        if self.lifecycle_state != RunLifecycle.COMMIT_ELIGIBLE or not self.unsettled_commits:
            raise IllegalRunTransitionError(
                f"no unsettled commit to settle in {self.lifecycle_state.value}"
            )
        if result not in _CYCLE_RESULTS:
            raise IllegalRunTransitionError(f"unknown commit result {result!r}")
        commits = [*self.commits[:-1], {**self.commits[-1], "result": result}]
        if result == COMMIT_UNCERTAIN:
            return replace(self, commits=commits)._terminate(RunLifecycle.UNCERTAIN)
        next_state = RunLifecycle.COMMITTED if result == COMMIT_COMMITTED else RunLifecycle.CANDIDATE
        return self._advance(next_state, commits=commits, commit_result=result)

    @property
    def committed_contract_registry(self) -> Optional[Dict[str, Any]]:
        """PRD-029: the ContractRegistry identity (after-digest, revision,
        source revision) of the latest COMMITTED cycle that transitioned it,
        or None when no commit of this run touched the registry."""
        for cycle in reversed(self.commits):
            transition = cycle.get("contract_registry")
            if transition and cycle.get("result") == COMMIT_COMMITTED:
                return {key: transition.get(key) for key in ("after_digest", "revision", "source_revision")}
        return None

    @property
    def open_commit_cycles(self) -> Tuple[Dict[str, Any], ...]:
        """Cycles whose result recovery must prove: unsettled or UNCERTAIN."""
        return tuple(
            cycle for cycle in self.commits
            if cycle.get("result") is None or cycle.get("result") == COMMIT_UNCERTAIN
        )

    @property
    def needs_recovery(self) -> bool:
        return (not self.terminal) or self.lifecycle_state in _RECOVERABLE_TERMINALS

    def recover(
        self, cycle_results: Mapping[str, str], provenance: Mapping[str, Any],
    ) -> "RunRecord":
        """Settle a crashed or UNCERTAIN run from proven evidence.

        ``cycle_results`` must give every open cycle (unsettled or UNCERTAIN)
        a result the caller PROVED - COMMITTED, ROLLED_BACK or NOT_COMMITTED,
        never UNCERTAIN - and nothing else; settled cycles never change. The
        caller must hold the workspace lock (only then is a non-terminal
        record provably dead). Never produces SUCCESS."""
        if not self.needs_recovery:
            raise IllegalRunTransitionError(
                f"record {self.run_id!r} is {self.lifecycle_state.value}; nothing to recover"
            )
        open_ids = [cycle["transaction_id"] for cycle in self.open_commit_cycles]
        if sorted(cycle_results) != sorted(open_ids):
            raise IllegalRunTransitionError(
                f"recovery must settle exactly the open cycles {sorted(open_ids)}, "
                f"got {sorted(cycle_results)}"
            )
        proven = {COMMIT_COMMITTED, COMMIT_ROLLED_BACK, COMMIT_NOT_COMMITTED}
        unproven = {txid: result for txid, result in cycle_results.items() if result not in proven}
        if unproven:
            raise IllegalRunTransitionError(f"recovery results must be proven, got {unproven}")
        commits = [
            {**cycle, "result": cycle_results[cycle["transaction_id"]]}
            if cycle["transaction_id"] in cycle_results else cycle
            for cycle in self.commits
        ]
        # The workspace changed (post-commit steps never ran), or the run was
        # UNCERTAIN for a reason no commit cycle accounts for: a human looks.
        needs_review = any(cycle.get("result") == COMMIT_COMMITTED for cycle in commits) or (
            self.lifecycle_state == RunLifecycle.UNCERTAIN and not open_ids
        ) or (isinstance(self.tool_execution, dict) and self.tool_execution.get("state") == TOOL_EXECUTION_ABANDONED)  # W2-02: an abandoned effect is never labelled FAILURE
        recovery = {
            **dict(provenance),
            "prior_lifecycle_state": self.lifecycle_state.value,
            "prior_commit_result": self.commit_result,
            "prior_terminal_status": self.terminal_status,
            "settled_cycles": dict(cycle_results),
        }
        return self._advance(
            RunLifecycle.RECOVERED, commits=commits,
            commit_result=summarize_commit_result(commits),
            terminal_status=TERMINAL_STATUS_NEEDS_REVIEW if needs_review else TERMINAL_STATUS_FAILURE,
            recovery=recovery,
        )

    def committed_work_units(self) -> List[str]:
        """The work units whose changes this run committed to the workspace,
        in commit order - derived from ``commits`` (each cycle carries its
        ``work_unit`` from the moment its intent was durable, and its
        settled ``result``). A plan that fails after earlier units committed
        keeps those changes: nothing here or anywhere rolls them back."""
        units: List[str] = []
        for cycle in self.commits:
            unit = cycle.get("work_unit") or {}
            name = unit.get("work_unit_id") or unit.get("milestone_id") or unit.get("kind")
            if cycle.get("result") == COMMIT_COMMITTED and name and name not in units:
                units.append(name)
        return units

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["lifecycle_state"] = self.lifecycle_state.value
        return payload

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "RunRecord":
        """Strict load: v1 migrates deterministically, anything else raises
        UnsupportedRunRecordError so callers can fail closed."""
        if not isinstance(payload, dict):
            raise UnsupportedRunRecordError("RunRecord payload is not an object")
        data = dict(payload)
        data.pop("_workspace", None)
        version = data.get("schema_version")
        if version == 1:
            data = _migrate_v1(data)
        if data.get("schema_version") in (2, 3):
            # v2 -> v3 only adds the optional recovery field; v3 -> v4 only adds architectural_baseline, absent (UNKNOWN) on every earlier record.
            if data.get("architectural_baseline") is not None:
                raise UnsupportedRunRecordError(f"a schema {version} RunRecord cannot carry an architectural_baseline")
            data["schema_version"] = RUN_RECORD_SCHEMA_VERSION
        elif data.get("schema_version") != RUN_RECORD_SCHEMA_VERSION:
            raise UnsupportedRunRecordError(f"unsupported RunRecord schema_version {version!r}")
        known = {item.name for item in fields(cls)}
        unknown = set(data) - known
        if unknown:
            raise UnsupportedRunRecordError(f"unknown RunRecord fields {sorted(unknown)}")
        try:
            data["lifecycle_state"] = RunLifecycle(data["lifecycle_state"])
            record = cls(**data)
        except (KeyError, TypeError, ValueError) as error:
            raise UnsupportedRunRecordError(f"malformed RunRecord: {error}") from error
        if not isinstance(record.revision, int) or record.revision < 1:
            raise UnsupportedRunRecordError(f"malformed RunRecord revision {record.revision!r}")
        return record


def _baseline_seal(baseline: Mapping[str, Any]) -> str:
    body = {key: value for key, value in baseline.items() if key not in ("seal", "replaced")}
    return "sha256:" + hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def sealed_architectural_baseline(baseline: Mapping[str, Any]) -> Dict[str, Any]:
    """``baseline`` with its seal: the digest of every other field, so a record whose baseline was edited, truncated or mixed from two captures is refused."""
    body = {key: value for key, value in baseline.items() if key not in ("seal", "replaced")}
    return {**body, "seal": _baseline_seal(body)}


def unknown_architectural_baseline(run_id: str, workspace_identity: str, reason: str) -> Dict[str, Any]:
    """The UNKNOWN baseline: no run-start baseline could be established (``reason``); the guard keeps its strict working-copy check."""
    return sealed_architectural_baseline({"schema": ARCHITECTURAL_BASELINE_SCHEMA, "status": BASELINE_UNKNOWN, "recorded_by_run": run_id,
                                          "workspace_identity": workspace_identity, "reason": reason})


def verified_architectural_baseline(value: Any, *, workspace_identity: str) -> Optional[Dict[str, Any]]:
    """``value`` when it is a usable run-start baseline of ``workspace_identity``: schema 1, CAPTURED or ADOPTED, sealed, an origin and the run that captured it,
    and well-formed entrypoints (relative paths with a SHA-256 each). Anything else - absent (a schema-3 record), UNKNOWN, unsealed, another workspace's, malformed - is
    None: the caller must treat the baseline as UNKNOWN, never as empty."""
    if not isinstance(value, dict) or value.get("schema") != ARCHITECTURAL_BASELINE_SCHEMA:
        return None
    if value.get("status") not in (BASELINE_CAPTURED, BASELINE_ADOPTED) or value.get("workspace_identity") != workspace_identity:
        return None
    if not isinstance(value.get("seal"), str) or value["seal"] != _baseline_seal(value):
        return None
    if not isinstance(value.get("origin"), str) or not isinstance(value.get("captured_by_run"), str) or not isinstance(value.get("content_identity"), str):
        return None
    if value["status"] == BASELINE_ADOPTED and not isinstance(value.get("adopted_from_run"), str):
        return None
    entrypoints = value.get("entrypoints")
    if not isinstance(entrypoints, list):
        return None
    for entry in entrypoints:
        if not isinstance(entry, dict) or set(entry) != {"path", "sha256"}:
            return None
        path, digest = entry["path"], entry["sha256"]
        if not isinstance(path, str) or not path or path.startswith("/") or ".." in path.split("/"):
            return None
        if not isinstance(digest, str) or len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            return None
    return value


def _migrate_v1(data: Dict[str, Any]) -> Dict[str, Any]:
    """v1 -> v2: v1 had one implicit commit cycle and two unused fields."""
    migrated = dict(data)
    migrated.pop("store_revisions", None)
    migrated.pop("candidate_revision", None)
    commits: List[Dict[str, Any]] = []
    result = migrated.get("commit_result")
    if result == "NO_CHANGES":
        # v1 wrote a fabricated intent+NO_CHANGES cycle when nothing changed.
        migrated["commit_intent"] = None
        migrated["commit_result"] = COMMIT_NONE
    elif migrated.get("commit_intent"):
        commits.append({
            "transaction_id": migrated.get("commit_transaction_id") or migrated.get("run_id"),
            "intent": migrated["commit_intent"],
            "candidate_hash": migrated.get("candidate_hash"),
            "result": result,
        })
    migrated["commits"] = commits
    migrated["schema_version"] = 2
    return migrated

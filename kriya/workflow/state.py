"""Explicit state for run_generation_workflow()'s Developer + Quality Gates
retry loop - replaces ~25 mutable local variables previously threaded through
the loop via closures. Extracted 2026-08-11 (Opportunity 2, Slice 1): the
loop's control flow and every read/write site are unchanged, only the
storage moved from bare names to attributes on this object - this is what
makes the next slices (an isolable attempt executor and retry-decision
function) possible to unit-test without invoking the whole method.
"""
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Set, Tuple

from kriya.core.attempt_evidence import scope as attempt_evidence_scope
from kriya.workflow.architectural_choice import CandidateArchitecturalChange
from kriya.workflow.context_package import ContextItem
from kriya.workflow.diagnosis_codes import StopReasonEvidence
from kriya.workflow.edit_safety import content_revision
from kriya.workflow.evidence import EvidenceRecord
from kriya.workflow.process_profile import ProcessProfile
from kriya.workflow.repair_contract import RepairContract
from kriya.workflow.run_events import EventAuthority, FailureLedger, RunEvent
from kriya.workflow.triage import EngineeringRoute
from kriya.workflow.untrusted_context import ExternalReference


class APIContractRecoveryPhase(str, Enum):
    DETECTED = "DETECTED"
    RESTORE_PUBLIC_CONTRACT = "RESTORE_PUBLIC_CONTRACT"
    REPAIR_BEHAVIOR = "REPAIR_BEHAVIOR"
    AWAIT_TERMINAL_SUCCESS = "AWAIT_TERMINAL_SUCCESS"
    COMPLETE = "COMPLETE"


class RecoveryPhaseAdvanced(Exception):
    """Internal non-failure control flow for a verified recovery transition."""

    def __init__(self, source: str, target: str) -> None:
        self.source = source
        self.target = target
        super().__init__(f"{source} -> {target}")


@dataclass
class APIContractRecovery:
    """Authoritative brownfield API recovery lifecycle.

    This object—not retry prompts or the latest failure—owns recovery scope
    and legal transitions. Diagnostics may be serialized and rehydrated, but
    callers cannot silently skip owner restoration or terminal verification.
    """

    violations: List[Dict[str, Any]]
    protected_evidence_files: Tuple[str, ...]
    file_roles: Dict[str, str]
    phase: APIContractRecoveryPhase = APIContractRecoveryPhase.DETECTED
    transition_history: List[str] = field(
        default_factory=lambda: [APIContractRecoveryPhase.DETECTED.value]
    )

    @classmethod
    def detected(
        cls, violations: List[Dict[str, Any]], protected_evidence_files,
        file_roles: Dict[str, str],
    ) -> "APIContractRecovery":
        return cls(
            violations=list(violations),
            protected_evidence_files=tuple(sorted(set(protected_evidence_files))),
            file_roles=dict(file_roles),
        )

    @classmethod
    def from_diagnostics(cls, value: Dict[str, Any]) -> "APIContractRecovery":
        recovery = cls.detected(
            list(value.get("violations", [])),
            value.get("protected_evidence_files", []),
            value.get("file_roles", {}),
        )
        phase = APIContractRecoveryPhase(
            value.get("phase", APIContractRecoveryPhase.DETECTED.value)
        )
        recovery.phase = phase
        recovery.transition_history = list(
            value.get("transition_history", [phase.value])
        )
        return recovery

    @property
    def owner_files(self) -> List[str]:
        return sorted({item["owner"] for item in self.violations})

    @property
    def contract_restored(self) -> bool:
        """Whether the owner contract was verified restored: the phase leaves
        RESTORE_PUBLIC_CONTRACT only through owner_contract_restored(), after
        find_unrestored_public_api_contracts() passes."""
        return self.phase in (
            APIContractRecoveryPhase.REPAIR_BEHAVIOR,
            APIContractRecoveryPhase.AWAIT_TERMINAL_SUCCESS,
            APIContractRecoveryPhase.COMPLETE,
        )

    def _transition(
        self, expected: APIContractRecoveryPhase, target: APIContractRecoveryPhase,
    ) -> None:
        if self.phase is not expected:
            raise ValueError(
                f"illegal API contract recovery transition: {self.phase.value} -> "
                f"{target.value}; expected {expected.value}"
            )
        self.phase = target
        self.transition_history.append(target.value)

    def begin_restoration(self) -> None:
        self._transition(
            APIContractRecoveryPhase.DETECTED,
            APIContractRecoveryPhase.RESTORE_PUBLIC_CONTRACT,
        )

    def owner_contract_restored(self) -> None:
        self._transition(
            APIContractRecoveryPhase.RESTORE_PUBLIC_CONTRACT,
            APIContractRecoveryPhase.REPAIR_BEHAVIOR,
        )

    def candidate_gates_passed(self) -> None:
        if self.phase is APIContractRecoveryPhase.REPAIR_BEHAVIOR:
            self._transition(
                APIContractRecoveryPhase.REPAIR_BEHAVIOR,
                APIContractRecoveryPhase.AWAIT_TERMINAL_SUCCESS,
            )

    def terminal_succeeded(self) -> None:
        if self.phase is APIContractRecoveryPhase.REPAIR_BEHAVIOR:
            self.candidate_gates_passed()
        self._transition(
            APIContractRecoveryPhase.AWAIT_TERMINAL_SUCCESS,
            APIContractRecoveryPhase.COMPLETE,
        )

    def to_diagnostics(self) -> Dict[str, Any]:
        return {
            "mode": "API_CONTRACT_RECOVERY",
            "phase": self.phase.value,
            "violations": self.violations,
            "protected_evidence_files": list(self.protected_evidence_files),
            "file_roles": self.file_roles,
            "transition_history": list(self.transition_history),
        }

    # Read-only mapping compatibility for deterministic inspection helpers.
    def get(self, key: str, default=None):
        return self.to_diagnostics().get(key, default)

    def __getitem__(self, key: str):
        return self.to_diagnostics()[key]


@dataclass
class RetryBudgets:
    """The counters that govern which attempt mode comes next - grouped
    separately because they're read/written together as a unit by the
    retry-decision logic, unlike the rest of GenerationState's fields."""

    # Full-set retry attempt counter, bounded by max_retries (max(4, 1+len(chain))).
    retry_count: int = 0
    # Failure-scoped budget for targeted (single/few-file) retries. It resets
    # when authoritative validator evidence identifies a genuinely different
    # failure family, while attempt_number supplies the run-wide ceiling. It is
    # deliberately
    # NOT folded into retry_count, which governs the full-file-set path and its
    # model-escalation chain. Targeted attempts always use the primary model
    # (never escalate - a measured 19-43s Ollama model-swap cost made "swap on
    # every targeted attempt" a bad trade). Exhausting this scoped budget falls
    # through to the full-set path's own budget/escalation, unchanged.
    targeted_retry_count: int = 0
    # API contract restoration is an authoritative state machine, not an
    # ordinary targeted compiler/test repair.  Keep its budget separate so
    # logs and exhaustion never produce nonsensical values such as 4/3.
    api_contract_recovery_count: int = 0
    # A single, one-shot opportunity per authoritative failure family to try a
    # TARGETED fix on the fallback model
    # before escalating all the way to a full-set regeneration (found live,
    # 2026-08-10, ignite_qpid_protocol): a full-set escalation already pays a
    # model-swap cost, so trying one targeted fix on that same fallback model
    # first spends a swap cost that was coming anyway on a much cheaper shot.
    # Deliberately its own flag, not folded into targeted_retry_count (primary
    # model only, never escalate) or retry_count (the full-set path's own
    # counter). A new failure family clears it; the global attempt ceiling still
    # bounds the run.
    fallback_targeted_attempted: bool = False
    # Attempts this run actually sent to a fallback model (fallback-targeted
    # or an escalated full-set). Never reset: it is what tells the retry
    # policy whether the fallback's allowance in the global ceiling is still
    # unused (STATE-RESERVED-FALLBACK-001).
    fallback_attempts_used: int = 0
    # Set when a primary-model targeted response returns advisory NO CHANGE
    # against a target backed by a deterministic file:line locator.  The
    # authoritative locator remains the scope, but retrying the same model's
    # rejected opinion is low-value; consume the existing one-shot fallback
    # targeted attempt next.  This is evidence-based and stack-neutral (no
    # filenames/failure-type allowlist), and is cleared as that attempt starts.
    fallback_targeted_requested: bool = False
    # Failure signature for which a dependency-closure-scoped full-set repair
    # has already been attempted. A different validator failure receives its
    # own one narrow closure attempt even when earlier failures consumed global
    # full-set retries; the same failure broadens after that one shot.
    scoped_full_set_failure_signature: Optional[Tuple[str, Any]] = None
    # (fail_type, signature) of the previous attempt's failure, so a REPEATED
    # failure (the model isn't self-correcting) can be distinguished from a
    # normal first-time failure - only a repeat is eligible for error-triggered
    # live lookup.
    last_failure_signature: Optional[Tuple[str, Any]] = None
    # Every failure signature this candidate has produced. A family is new
    # (fresh scoped budgets, an uncharged exposing attempt) only the first
    # time it appears; returning to one seen earlier (A -> B -> A, fixing one
    # defect by re-breaking another) is charged like a repeat
    # (STATE-FAILURE-FAMILY-CYCLE-001).
    seen_failure_signatures: Set[Tuple[str, Any]] = field(default_factory=set)
    # S8 (C-07): the unit's earlier invocations recorded a scoped allowance that could not be read back exactly
    # (retry_policy.continue_scoped_allowance): this invocation has no targeted allowance and no failure counts as a
    # new family. Never set on a readable record or a first invocation.
    scoped_allowance_unaccounted: bool = False
    # S8 (C-07): the failure family the unit's EARLIER invocations ended on (from the work ledger). The first failure of
    # this invocation is compared with it, so the same family is charged against the allowance already used instead of
    # starting a new one. Deliberately not last_failure_signature (which means "this invocation's previous attempt").
    inherited_failure_signature: Optional[Tuple[str, Any]] = None
    # How many independent candidates kriya/workflow/best_of_n.py discarded before
    # this run's winning (or final) attempt. Unlike retry_count, this is NEVER reset
    # between candidates - it's a running total across the whole run, since it exists
    # specifically to answer "was this actually hard-won" for the heuristics in
    # workflow.py that read retry_count for that purpose, after best_of_n.py resets
    # retry_count back to 0 for each fresh independent candidate.
    best_of_n_candidates_tried: int = 0
    # {filepath: consecutive diagnosis_mismatch rejections for that file},
    # added 2026-08-17 for the bounded-veto policy (attempt.py's
    # _diagnosis_mismatch_bypass_reason): find_edits_ignoring_own_diagnosis
    # is a fuzzy prose-vs-diff heuristic, proven repeatedly this session to
    # have real false-positive shapes (5 found and closed via signals, a 6th
    # via a bypass, see docs/design.md §7.29/§7.31) - no matter how many more
    # are found and fixed, the heuristic can never be proven complete. This
    # counter is the safety net UNDERNEATH all of that: once a file's edit
    # has been rejected by this specific check once, it is NEVER rejected by
    # it again in the same run, regardless of fail_type or whether a cheap
    # re-check exists - the real downstream compile/test/verification gates
    # decide instead. Reset to 0 whenever an attempt writes that file WITHOUT
    # this check flagging it, so an unrelated, later mismatch on the same
    # file still gets its own first (bounded) veto.
    diagnosis_mismatch_veto_counts: Dict[str, int] = field(default_factory=dict)
    # Consecutive anchor mismatches per authorized file. After the first
    # mismatch, the next attempt changes only the edit protocol—never the file
    # scope—to a full-file repair, avoiding repeated skeleton/anchor failures.
    anchor_failure_counts: Dict[str, int] = field(default_factory=dict)
    # VAL-001 G1-R3 (run 0c18ac70) no-progress gate: the retry-evidence
    # fingerprint (see attempt.py's _compute_retry_evidence_fingerprint) that
    # the immediately-preceding targeted/fallback_targeted/full_set attempt
    # actually presented to the Developer - mode, active model, and, per
    # implicated target path, the real known_target_context_items provenance
    # (revision/tier/is_exact/member_id/omitted_regions) plus any newly
    # grounded member hint. Compared, not merged, against each new attempt's
    # own freshly-computed fingerprint in _prepare_retry_context() - an exact
    # match means Kriya is about to show the model literally the same
    # evidence it already failed against in the same mode/model, so that
    # attempt is turned into an immediate (zero-LLM-cost) Failure instead of
    # a real Developer call, reusing retry_strategy.py's own existing
    # consecutive-no-progress/strategy-forcing/termination machinery for
    # everything downstream of that Failure. None before the first retry
    # (attempt 1 never compares) and left unset (not cleared) when a no-
    # progress Failure is raised, so a same-mode repeat is still detected
    # against the last REAL attempt's evidence, not the skipped one's.
    last_retry_evidence_fingerprint: Optional[Tuple[Any, ...]] = None


@dataclass
class GenerationState:
    """Everything the Developer + Quality Gates retry loop reads or writes
    across iterations. Constructed once per run_generation_workflow() call,
    right before the loop starts."""

    # Unified attempt counter for gate_outcomes/logging only - retry_count and
    # targeted_retry_count are the actual budget counters, but a single
    # chronological attempt number reads far more sensibly in the trace than
    # two counters that don't both advance on every iteration.
    attempt_number: int = 0
    generation_started_monotonic: float = field(default_factory=time.monotonic)
    # PROVIDER-CONTRACT-001A: the run's generation-budget clock
    # (run_coordinator.claim_run_generation_clock), shared by every work unit
    # and retry of one run; generation_started_monotonic stays this
    # invocation's own start (its wall-time metrics).
    budget_started_monotonic: float = field(default_factory=time.monotonic)
    # S8 (C-07, C-08): the work-ledger unit this invocation works for (run_coordinator.begin_generation_invocation) and,
    # when the ledger refused the invocation, the typed refusal: no Developer work starts (attempt.py's budget check).
    work_unit_key: Optional[str] = None
    work_refusal: Optional[str] = None
    # Completed/failed Developer calls used to refine the conservative configured
    # per-file estimate without persisting prompt or proprietary source content.
    # R1 Deliverable 5 (2026-09-08): each dict also carries prompt_tokens/
    # completion_tokens/tokens_estimated when the Developer's own LLM call
    # exposed them (see _run_developer_generation's own capture site,
    # kriya/workflow/attempt.py) - additive keys, nothing existing removed or
    # renamed, so any prior reader of this list (there were none outside
    # generation_metrics() itself) is unaffected.
    generation_timings: List[Dict[str, Any]] = field(default_factory=list)
    # R1 Deliverable 5 - observational only, never read by the retry loop
    # itself (same posture as generation_timings above). One entry per
    # deterministic validator/build/test invocation this run
    # (PolymorphicValidator.run_compile_check/run_tests/run_app_sequence),
    # captured by the same try/finally timing pattern _run_developer_
    # generation already uses for Developer calls - kind ("compile"/"test"/
    # "run_verification"/"managed_service_verification"), duration_seconds,
    # success - never the raw compiler/test output blob (that already lives
    # in gate_outcomes/logs); this list exists purely for timing/count
    # aggregation. Covers only the PRIMARY compile gate and the two main
    # runtime-verification call sites in attempt.py - see docs/assurance/
    # KRIYA_PERFORMANCE_TELEMETRY.md for the exact coverage boundary
    # (several secondary/fallback validator call sites are not separately
    # timed, a documented limitation rather than a silent gap).
    validator_timings: List[Dict[str, Any]] = field(default_factory=list)
    # R1 Deliverable 5 - Planner/Architect/Reviewer LLM-call telemetry.
    # These three stages run their own single-shot agent calls (not the
    # Developer retry loop's own per-attempt generation_timings above).
    # GenerationState is constructed BEFORE the Planner/Architect calls in
    # run_generation_workflow (state = GenerationState(...) precedes both),
    # so these fields are simply incremented directly at each call site -
    # no local-variable-then-backfill indirection needed. Never read or
    # branched on by the retry loop itself - observational only, same
    # posture as every other field in this comment block.
    planner_llm_seconds: float = 0.0
    planner_calls: int = 0
    architect_llm_seconds: float = 0.0
    architect_calls: int = 0
    reviewer_llm_seconds: float = 0.0
    reviewer_calls: int = 0
    # R1 Deliverable 5 - retry-amplification observability (the P7 attempt-1
    # efficiency-finding class of question). Incremented at the exact call
    # site in handle_attempt_failure() (kriya/workflow/retry_strategy.py)
    # that consults evaluate_candidate_independent_failure() -
    # candidate_independent_diagnostic_invocations counts every consultation
    # (cache hit or not); baseline_replay_count counts only the subset that
    # actually reached a real baseline replay subprocess call (proven, not
    # assumed: every code path in evaluate_candidate_independent_failure()
    # that calls store.record() necessarily called replay_deterministic_
    # verification_against_baseline() first, and every path that does NOT
    # call replay returns before ever calling store.record() - so comparing
    # the store's own record count before/after each call is an exact count,
    # not a heuristic).
    candidate_independent_diagnostic_invocations: int = 0
    baseline_replay_count: int = 0
    # Validator and Kriya text only. Text fetched during the run is never
    # joined to it (C-10): ten readers take this string as validator evidence.
    error_context: str = ""
    # What the live lookup fetched for the failure in error_context: typed
    # untrusted data, replaced with every failure, shown only to the next
    # Developer request and only inside the untrusted fence
    # (untrusted_context.with_external_references). Not an error, not a
    # routing or selection input, not review or lesson evidence.
    external_references: Tuple[ExternalReference, ...] = ()
    # MA1.3/MA1.4 of the control-plane implementation plan (kriya/workflow/
    # triage.py) - the shadow-mode classification computed once, before this
    # object is even constructed (see run_generation_workflow's own MA1.3
    # comment), carried here purely so generation_metrics() below has one
    # place to serialize it into telemetry. Nothing in the retry loop reads
    # or writes this - it is NOT becoming the general control-plane state
    # object (see triage.py's own module docstring); it is one optional,
    # write-once field, same shape as last_failure being carried for
    # downstream reporting rather than loop control.
    engineering_route: Optional[EngineeringRoute] = None
    # MA2.6b - the ProcessProfile resolved alongside engineering_route (see
    # WorkflowControlContext, kriya/workflow/control_context.py), carried
    # here purely for generation_metrics() to serialize - same
    # telemetry-only, write-once posture as engineering_route above. Kept
    # as its own field rather than storing the whole WorkflowControlContext
    # object, so this stays a plain, JSON-serializable value like every
    # other GenerationState field, not a second copy of engineering_route
    # nested inside a wrapper.
    process_profile: Optional[ProcessProfile] = None
    # The active canonical typed failure behind repair prompts. Advisory and
    # auxiliary events remain in run_events/gate_outcomes but cannot replace an
    # existing authoritative failure here. Retry prompts project this object
    # into bounded, revision-labelled evidence instead of relying on an
    # unbounded string concatenation of errors and complete files.
    last_failure: Optional[Any] = None
    # OWNER-RECOVERY-PERMITTED-SCOPE-001: the latest attempt's failure when it did not become last_failure (advisory feedback),
    # else None - rendered beside the unresolved failure in the next repair request (retry_package.RetryPackage.latest_feedback).
    latest_attempt_feedback: Optional[Any] = None
    # OWNER-RECOVERY-PERMITTED-SCOPE-001 (owner ruling 3): (attempt number, {file: request digest}) of the Developer requests last sent
    developer_request_digests: Optional[Any] = None
    # D1: validator findings about the candidate that are still unresolved (kriya/workflow/open_findings.py). Unlike
    # last_failure, a response-shape failure never replaces them.
    open_findings: List[Any] = field(default_factory=list)
    # REPAIR-DELIVERY-FEEDBACK-001: every answer of this invocation refused before it touched the candidate (a DELIVERY_FAILURE_TYPES
    # failure), as (attempt, type, files, bounded reason) - reported after the open findings and before a model-route stop, so a terminal
    # that stopped on the route still says the application finding was open and which repairs were refused (retry_strategy.settle_active_failure).
    refused_repairs: List[Dict[str, Any]] = field(default_factory=list)
    files_written: List[Dict[str, str]] = field(default_factory=list)
    all_files_written: Set[str] = field(default_factory=set)
    # ENFORCE-IDENTICAL-WRITE-COMPLETION-001: candidate paths whose latest
    # staged bytes equal the captured original bytes (an identical rewrite,
    # or a later attempt restoring the baseline). The bytes reach the sandbox
    # through the same commit batch, but the path is not a mutation: never
    # in all_files_written, nothing to apply; a planned one settles through
    # the verified no-change contract (kriya/workflow/verified_no_change.py).
    identical_rewrites: Set[str] = field(default_factory=set)
    all_original_contents: Dict[str, str] = field(default_factory=dict)
    # FILE-INTEGRITY-CONTRACT-001: the exact workspace bytes behind each
    # all_original_contents entry (None = the file did not exist). Their raw
    # digest is the commit base revision, and restorations write them back.
    all_original_raw: Dict[str, Optional[bytes]] = field(default_factory=dict)
    # FILE-INTEGRITY-CONTRACT-001: the raw digest of the bytes the authorized
    # writer last staged for each candidate path (None = deleted); checked
    # against the sandbox before every verification gate.
    candidate_digests: Dict[str, Optional[str]] = field(default_factory=dict)
    # FILE-INTEGRITY-CONTRACT-001: the whole tree the current attempt's
    # gates verify (file_integrity.VerificationTreeBinding); None before the
    # first gate. Checked after every gate command and before the terminal
    # verified-candidate binding.
    verification_tree_binding: Optional[Any] = None
    # Test-obligation preservation (2026-09-20): populated once, in
    # workflow.py's own Architect-stage prefer_existing_artifact_owners()
    # call, whenever a PLANNED-BUT-NONEXISTENT test file (is_runnable_
    # test_file()==True, no prior file at that path) gets redirected onto
    # an already-existing owner file - keyed by the RESOLVED owner path,
    # valued by the ORIGINAL planned path the Planner/Architect actually
    # intended to satisfy the goal's own test-coverage intent with.
    # kriya/workflow/attempt.py's own run_attempt() consults this on every
    # attempt (not just the first) to refuse a bare NO CHANGE NEEDED
    # response for that owner - a redirect may relocate the acceptance
    # obligation the goal's test-coverage intent created, but must never
    # let file/semantic similarity alone discharge it. Generic across every
    # language is_runnable_test_file() already recognizes - no G1/C#-
    # specific logic anywhere in this mechanism.
    redirected_test_obligations: Dict[str, str] = field(default_factory=dict)
    # P9-R1 (P9/PRV-08, 2026-09-08): the most recent content `files` (this
    # attempt's own Developer/deterministic-restore response) carried for
    # each path, updated on EVERY attempt regardless of that attempt's own
    # gate outcome - a real, legitimate edit to one file must survive even
    # when the SAME batch is rejected for an unrelated reason in a
    # different file. Consumed while state.api_contract_recovery is
    # active (kriya/workflow/attempt.py's own run_attempt(), just before the
    # brownfield ownership check; the one other reader is the S1-SIBLING-
    # REUSE-001 fold-in beside it, under the stamps below) to fold an untouched-this-round expected
    # file's own last real content back into a recovery attempt's narrowed
    # `files` list, so the generic completeness check doesn't mistake a
    # deliberately narrowed recovery round for the Developer silently
    # under-delivering. Never read to fabricate content for a file that was
    # never actually generated in any attempt (get() returns None; the
    # caller does not fall back to baseline).
    last_candidate_contents: Dict[str, str] = field(default_factory=dict)
    # S1-SIBLING-REUSE-001 (Stage C run 20261119T200403-218cbbf6, unit s1):
    # path -> the attempt whose operation-contract loop cleared the content
    # last_candidate_contents holds for it, and the last attempt that loop
    # refused (before anything was written). Together they say "this content
    # cleared the contract in the attempt just refused for ANOTHER file, and
    # nothing has been written since" - the only case in which run_attempt()
    # hands a planned, still absent file's content back to the next attempt
    # (see the fold-in there). An older stamp is never reused.
    candidate_contents_cleared_at: Dict[str, int] = field(default_factory=dict)
    pre_write_refused_attempt: int = 0
    # RETRY-CONTINUITY-001 (Run 9 s3, MEASURED: two well-formed answers for existing files were discarded with the
    # attempt another file's answer refused, and the targeted retry then failed INCOMPLETE GENERATION): path -> the
    # anchored-edit answer for an EXISTING file that cleared the operation contract, as (attempt, edits, the file's
    # revision then, the EditCapability and the exact requests that answer was given under). Carried into the next
    # attempt only by candidate_transaction.carried_sibling_edits, never as authority of its own.
    last_candidate_edits: Dict[str, Tuple[int, Tuple[Dict[str, str], ...], Optional[str], Any, Tuple[str, ...]]] = field(
        default_factory=dict)
    # RETRY-NO-CHANGE-CONTINUITY-001 (live run 20261214T131814-e5da0edc, MEASURED: attempt 1's NO_CHANGE answers for two existing files were
    # dropped when another file's answer refused the attempt; the targeted retry then failed INCOMPLETE GENERATION for them): path -> the
    # NO_CHANGE answer for an EXISTING file that cleared the operation contract, as (attempt, the file's revision then). Carried into the
    # next attempt only by candidate_transaction.carried_sibling_no_change, never as authority of its own: an assessment, not an edit.
    last_no_change_answers: Dict[str, Tuple[int, Optional[str]]] = field(default_factory=dict)
    # VAL-001 G1 D1 (2026-09-18): path -> the ContextItem actually shown to the
    # Developer for that file THIS attempt, whenever it was built through
    # build_known_target_context() (attempt.py's own known_target_package/
    # retry_member_package call sites - see each site's own comment for why
    # the OTHER known-target producer, API_CONTRACT_RECOVERY's baseline_owners
    # text block, is a separate, non-ContextItem mechanism and does not
    # populate this dict). Consulted only by _completeness_gated_operation()
    # (attempt.py) to decide whether a whole-file replacement of an EXISTING
    # file is authorized: real evidence of what representation (tier/
    # is_exact/member_id/revision) the model actually saw, never inferred
    # from file size. Absence of an entry for a path is not evidence of
    # exactness - see that function's own docstring for the fail-closed
    # default. Reset is unnecessary (a fresh GenerationState is built per
    # run start, not reused across `generate` invocations; a later attempt's
    # own build_known_target_context() call overwrites/adds entries as it
    # goes, so a prior attempt's now-stale item for the same path is always
    # replaced before it could be re-read for a later attempt on that file).
    known_target_context_items: Dict[str, "ContextItem"] = field(default_factory=dict)
    # Every member_exact unit the latest known-target/retry package rendered
    # for a path, in rank order (known_target_context_items keeps one record
    # per path - the highest-ranked member). Edit authority reads them all.
    known_target_member_items: Dict[str, List["ContextItem"]] = field(default_factory=dict)
    # CONTEXT-EDIT-PROTOCOL-LARGE-FILE-001: path -> (start_line, end_line,
    # revision) of every grounded member the latest known-target/retry package
    # could not show (its body exceeded T0's room). An edit locus while the
    # revision is current; replaced per package build like the items above.
    known_target_omitted_members: Dict[str, List[Tuple[int, int, str]]] = field(default_factory=dict)
    # DEV-INV-001 (2026-09-19): attempt_number -> investigation turns already
    # consumed THIS attempt, across every _run_developer_generation call
    # within it - a coordinated-repair attempt calls that function once per
    # contract participant (kriya/workflow/attempt.py's own
    # _run_coordinated_repair_generation), and this dict is what stops each
    # participant getting its own full autonomy.developer_investigation_
    # max_turns budget (see attempt.py's own _maybe_run_developer_
    # investigation). Keyed by attempt_number rather than a single running
    # counter so a later attempt always starts fresh without needing an
    # explicit reset call anywhere.
    investigation_turns_used_by_attempt: Dict[int, int] = field(default_factory=dict)
    # CONTEXT-EDIT-PROTOCOL-001 (kriya/workflow/edit_capability.py): path ->
    # the EditCapability of the latest Developer invocation, read by both
    # the operation contract and the response validators; path -> real
    # lines an anchor matched outside the authoritative context (loci for
    # the next window); path -> (failure family, capability digest,
    # (model, requested operation)) of the last edit-protocol failure, so
    # retrying it on the same model with the same contract and an unchanged
    # capability is not progress.
    edit_capabilities: Dict[str, Any] = field(default_factory=dict)
    edit_capabilities_attempt: int = 0
    # P3-A: per target, the user prompts the invocation that decided its
    # current capability actually dispatched (as fitted); read only together
    # with that capability (_current_edit_capability), so never across attempts.
    edit_capability_sent: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    edit_anchor_loci: Dict[str, List[int]] = field(default_factory=dict)
    edit_failure_capability: Dict[str, Tuple[str, str, Any]] = field(default_factory=dict)
    # GR-R0 (RETRY-NO-INFORMATION-GAIN): every (path, capability digest, (model,
    # requested operation)) already refused as ANCHOR_CONTEXT_NOT_ESCALATED. The
    # same key refused again means no strategy change altered the request, so
    # no further attempt can either.
    edit_refused_capabilities: Set[Tuple[str, str, Any]] = field(default_factory=set)
    edit_capability_models: Dict[str, Tuple[str, Optional[str]]] = field(default_factory=dict)
    # PRD-017: the request profile (kriya/workflow/model_transition.py) of the
    # last Developer call, so a model change between attempts is recorded
    # field by field as a model.transition run event.
    last_developer_request_profile: Optional[Any] = None
    # PRD-018: the attempt in which the Developer last sent a request, so an
    # attempt's gate outcome is charged to the runtime that generated it
    # (never to one it did not call, e.g. a refused fallback).
    last_developer_call_attempt: Optional[int] = None
    # PRD-017: llm_chain fallbacks proven unable to serve this run whatever
    # the attempt (a failed Developer qualification case, the production
    # profile without QUALIFIED, no prompt room) -> their reasons. Fallback
    # selection skips them in configured order (attribution.resolve_fallback_model).
    incompatible_fallbacks: Dict[str, List[str]] = field(default_factory=dict)
    # MODEL-CANDIDATE-UNAVAILABLE-001 (Stage B run 4, F3): model candidates refused BEFORE any provider request in
    # this unit invocation (production admission, a prompt that cannot fit) -> the refusal's reason code. A candidate
    # here is never offered the same request again: the attempt advances once to another eligible candidate or the
    # unit stops with the typed reason. A refused llm_chain entry is also in incompatible_fallbacks (the one skip list
    # fallback selection, triage and routing read); the primary has its own flag because nothing else can skip it.
    unavailable_candidates: Dict[str, str] = field(default_factory=dict)
    primary_candidate_unavailable: Optional[str] = None
    # OWNER-RECOVERY-REPEATED-FAILURE-ESCALATION-001: the invocation's initial escalation position was a preference no fallback could
    # serve; the selection (fallback_decision, its one writer) stayed on the primary and the position is the retry count again.
    initial_escalation_declined: bool = False
    # PRD-021: grounded ownership findings for this run's planned new files
    # (kriya/workflow/ownership_findings.py) - advisory evidence for the
    # Developer and the Reviewer, never a gate.
    ownership_findings: List[Any] = field(default_factory=list)
    # PRD-022: a deterministic brownfield ownership violation's evidence,
    # sticky for the run - {"redirected_tests": [...], "abandoned_candidates":
    # [...], "owners": [...]}. The next attempts restore each redirected test
    # to its baseline and remove the run-created parallel file unless the
    # Developer writes them again (attempt.py), so a retry that fixes the
    # owner is not rejected for evidence it had no authority to repair.
    ownership_redirect_recovery: Dict[str, List[str]] = field(default_factory=dict)
    # PRD-024: the terminal full-suite regression result of this run's
    # accepted candidate (raw validator result), kept so that after the
    # candidate is applied it can serve as the next run's baseline.
    terminal_full_suite_result: Optional[Dict[str, Any]] = None
    # PRD-023: human-approved, revision-bound contract change authorizations
    # created during this run (contract_classification.human_authorization).
    human_contract_authorizations: List[Any] = field(default_factory=list)
    # PRD-018: whether this run's model.role_metrics event has been recorded.
    role_metrics_recorded: bool = False
    # VAL-001 brownfield validation baselining (2026-09-18, kriya/workflow/
    # validation_baseline.py) - the PRE-candidate authoritative record(s),
    # captured against workspace_path (never worktree_path/sandbox) before
    # the first Developer call, when configured
    # (autonomy.brownfield_baseline_target_test / brownfield_full_
    # regression_baseline_policy). Two independent fields, not one, since
    # the targeted (relevant-test) and full-regression baselines are
    # captured under independently-configured policies and compared at two
    # different gate points. None for every run that doesn't opt in - zero
    # behavior change by default. Plain Any (not the dataclass type itself)
    # to avoid this module importing validation_baseline.py at class-
    # definition time - same "avoid an import cycle for a cross-module type
    # used only by reference" pattern already used elsewhere in this file
    # (e.g. "ContextItem" as a forward-ref string).
    validation_baseline_targeted: Optional[Any] = None
    validation_baseline_full_regression: Optional[Any] = None
    # SUITE-PRESERVATION-DIRECT-BASELINE-POLICY-001: the run's EFFECTIVE full-
    # regression baseline policy ("required" / "disabled", after `auto`
    # resolution), recorded at run start so the direct terminal boundary can
    # state why no baseline exists instead of inferring it from None.
    validation_baseline_policy: Optional[str] = None
    # REG-R1: untouched-baseline field stability (binding digest -> measurement),
    # kriya/workflow/pytest_stability.py; checkpointed with the baselines.
    pytest_stability_cache: Dict[str, Any] = field(default_factory=dict)
    # Revisions that passed the real compile gate. A later candidate invalidates
    # only changed files and their manifest dependents; unrelated validated files
    # remain stable across targeted/dependency-scoped retries.
    validated_file_revisions: Dict[str, str] = field(default_factory=dict)
    # Captures the last attempt's file contents before worktree cleanup, so the
    # Reviewer stage has something to review even when quality gates never
    # passed (those files never get copied to workspace_path - only ever lived
    # in the worktree, which gets git-clean'd on failure).
    final_attempt_contents: Dict[str, str] = field(default_factory=dict)
    # ENFORCE-OWNER-RECOVERY-DEPENDENT-VERIFIER-REGENERATED-001: the stopping unit's exact staged candidate
    # (verifier_replay.RefusedCandidate), captured with final_attempt_contents when the caller asked for it
    # (capture_refused_candidate). In memory only: never persisted, never part of a trace or a checkpoint.
    refused_candidate: Optional[Any] = None
    # Which retry mode the most recent run_attempt() call actually used -
    # "targeted"/"missing_files"/"fallback_targeted"/"full_set". Set at the
    # very start of run_attempt(), from the same derivation the caller needs
    # afterward (for logging and retry-budget accounting) - recomputing the
    # same booleans from state AFTER the attempt returns/raises would be
    # wrong, since fallback_targeted_attempted is deliberately flipped True
    # as the first action inside the fallback_targeted branch itself.
    last_attempt_mode: Optional[str] = None
    # The model/endpoint override the most recent run_attempt() call actually
    # used (None means the primary model) - the caller needs these afterward
    # to gate lesson extraction on "this successful attempt used a non-primary
    # model" and to run that extraction on the SAME model that resolved the
    # issue, not whatever the primary model is.
    last_model_override: Optional[str] = None
    last_base_url_override: Optional[str] = None
    last_api_key_override: Optional[str] = None
    last_extra_body_override: Optional[Dict[str, Any]] = None
    # The file(s) extract_implicated_files() found in the MOST RECENT failure -
    # re-evaluated after every failure, not fixed at the first one, so a
    # targeted attempt against a different file (a new error surfaced by fixing
    # the last one) is still eligible. None whenever the last failure named no
    # known file, or scoping is disabled (goes to the full-set path).
    last_implicated_files: Optional[List[str]] = None
    # Correctness Continuity Part B (PRV-06, 2026-08-29): filepaths dropped
    # from a generation/edit attempt because they fell outside
    # ctx.allowed_write_relpaths under WriteScopeMode.ALLOWLIST - recorded
    # by retry_strategy.py (pre-prompt narrowing of last_implicated_files)
    # and attempt.py (pre-apply_anchored_edits rejection in the per-file
    # write loop). Pure observability/diagnostics, accumulates across the
    # whole run - never read or branched on by the retry loop itself.
    rejected_generation_targets: List[str] = field(default_factory=list)
    # PRV-17 (2026-09-03): counts attempts aborted by a PolicyDeniedError
    # (FILE_OUTSIDE_VALIDATED_SUBTASK_SCOPE) that
    # _failure_from_validated_scope_denial() (kriya/workflow/retry_strategy.py)
    # could NOT convert into a plan_scope_conflict, because the target names
    # no real existing production owner to hand recovery off to (a
    # hallucinated new path, or a test file) - unlike
    # rejected_generation_targets above, this one IS read and branched on:
    # a live incident burned 4 full generation cycles because each such
    # denial was treated as an ordinary retryable failure and the Developer
    # was simply asked to try again, proposing a DIFFERENT illegal target
    # each time. handle_attempt_failure() gives the first occurrence a
    # normal retry chance, then stops the subtask deterministically
    # (state.environment_failure) the second time - there is no legitimate
    # owner for retrying to discover, so continuing cannot produce a
    # different, legal outcome.
    unrecoverable_scope_denial_count: int = 0
    # Developer attempts actually started this run, by mode (attempt.py, at
    # attempt.started). Never reset: the reported retry counts come from
    # here, not from the scoped budget counters, which reset per failure
    # family and are forced to their bound by the no-progress transition
    # (STATE-ATTEMPT-METRICS-001).
    attempts_by_mode: Dict[str, int] = field(default_factory=dict)
    # Failed Developer attempts this run, by the mode they ran in
    # (retry_strategy._record_attempt_failure). Never reset: the reported
    # full-set/targeted retry counts - the retries those failures caused, so
    # a first-pass success is 0/0 (STATE-ATTEMPT-METRICS-002).
    failed_attempts_by_mode: Dict[str, int] = field(default_factory=dict)
    # The file(s) the completeness check (extract_expected_files vs. what got
    # written) found missing after the MOST RECENT attempt. Mutually exclusive
    # with last_implicated_files - an IncompleteGenerationError sets this and
    # clears last_implicated_files (nothing to implicate: the file was never
    # written), any other failure clears this and re-evaluates
    # last_implicated_files as before.
    last_missing_files: Optional[List[str]] = None
    # The full AttributionResult (kriya/workflow/attribution.py) behind the
    # MOST RECENT last_implicated_files - which tier produced it
    # ("locator"/"judge"/"triage"/"full_set") and how confident that tier
    # was. last_implicated_files/last_missing_files stay the source of truth
    # for retry-mode decisions (unchanged downstream contract); this is
    # purely for observability (persisted onto the Failure that triggered it,
    # see attribution_tier/attribution_confidence/attribution_reasoning in
    # kriya/workflow/failure.py) and for a future caller that wants the
    # ranking/reasoning, not just the winning file list.
    last_attribution: Optional[Any] = None
    # (failure_signature, files, attempt_number) from the MOST RECENT
    # attempt's own FIX ANALYSIS text, when it named a DIFFERENT known file
    # than the one it was attached to (extract_self_diagnosed_files(),
    # kriya/workflow/attribution.py) - paired with the failure signature
    # that attempt was RESPONDING to AND the attempt number that produced
    # it, so retry_strategy.py only trusts it as the explanation for THAT
    # SAME attempt's own outcome (both signature and attempt number must
    # match - see retry_strategy.py's consumption site and attempt.py's
    # capture site for the PRV-05 run 7, 2026-08-28 incident this attempt-
    # number gate closes: signature equality alone let a stale, several-
    # attempts-old diagnosis get replayed against unrelated later failures
    # that merely collapsed to the same signature). None whenever the most
    # recent attempt produced no analysis text, or its analysis didn't
    # diverge from what it was asked to fix.
    last_self_diagnosis: Optional[Any] = None
    # {filepath: source-line snippet} for the MOST RECENT failure's error
    # location(s) - empty whenever the last failure's error text named no
    # javac-style file:[line,col] locator, or before any failure has happened.
    last_error_source_context: Dict[str, str] = field(default_factory=dict)
    # The fingerprint (kriya/workflow/runtime_command_approval.py) of the exact runtime command set a human approved for judgment-triggered (not goal-text-explicit)
    # runtime verification: the same command set is not re-asked on a retry, a DIFFERENT one is (it used to be a bare boolean, so a retry that re-judged different
    # commands ran them with no review).
    run_verification_approved_fingerprint: Optional[str] = None
    run_verification_declined: bool = False
    # Caches RunVerifierAgent.judge()'s result across retry attempts within
    # this run - the goal/design driving "should we run this, and how" don't
    # change between retries, so repeating the LLM call only bought wasted
    # latency, not a different answer.
    cached_run_verification_judgment: Optional[Dict[str, Any]] = None
    cached_run_verification_basis_hash: Optional[str] = None
    # CONVERGENCE-LOOP-001: a convergence replay's judgment is the one the unit's first invocation decided; it is not re-decided when a
    # repair changes the files (every repair of one failure is judged by the same command).
    run_verification_judgment_frozen: bool = False
    last_failed_workspace_hash: Optional[str] = None
    last_progress_failure_signature: Optional[Tuple[str, Any]] = None
    last_progress_stage: Optional[str] = None
    last_progress_files: Tuple[str, ...] = ()
    last_progress_action: Optional[str] = None
    last_progress_classification: Optional[str] = None
    consecutive_no_progress_attempts: int = 0
    no_progress_terminated: bool = False
    # PRD-026 (kriya/workflow/retry_progress.py): every progress-vector digest
    # this run produced (digest -> first attempt number), never erased, so a
    # return to an earlier state (A -> B -> A) is recognized; the last vector
    # for changed-dimension telemetry; identical-evidence retries spent on
    # stochastic variation; and the retry-evidence fingerprints already shown
    # to the Developer (hash -> first attempt number).
    progress_vector_digests: Dict[str, int] = field(default_factory=dict)
    last_progress_vector: Optional[Any] = None
    sampling_resamples: int = 0
    retry_evidence_seen: Dict[str, int] = field(default_factory=dict)
    no_progress_reason: Optional[str] = None
    # LR-R1-P4: the inputs digest of this invocation's last verification-only
    # attempt (retry_strategy.verification_inputs_digest) and its attempt
    # number - what a later retry would have to change to be worth running.
    verification_only_inputs: Optional[str] = None
    verification_only_inputs_attempt: Optional[int] = None
    # CLI-LIVE2-DUPLICATE-SUITE-001: the whole-suite result of this invocation's verification-only attempt, bound to its
    # identity and tree (verification_coordinator.RecordedSuiteRun); the unit's terminal regression is its only reader.
    verification_only_suite: Any = None
    # PRD-028 (kriya/workflow/authority_escalation.py): every member-authority
    # expansion decision this run, GRANTED or INDETERMINATE.
    authority_expansions: List[Any] = field(default_factory=list)
    # PRD-029: the ContractRegistry transition committed with this run's
    # source (RunRecord cycle intent), when a contract changed.
    contract_registry_transition: Optional[Dict[str, Any]] = None
    # PRD-032: the terminal commit's failure payload (TerminalCommitOutcome.
    # failure_payload()) when the verified candidate was not committed.
    terminal_commit_failure: Optional[Dict[str, Any]] = None
    # RDCG-B-001: RunRecord persistence failures AFTER the workspace outcome was decided (TerminalCommitOutcome.record_errors), the same payload the enforce site reports.
    post_commit_persistence_errors: List[Dict[str, str]] = field(default_factory=list)
    # P-B: skill verifications earned by a passing Runtime Verification run of the CURRENT attempt's candidate (skill name ->
    # kriya.skills.skill.HeldSkillVerification). Workflow-local bookkeeping only: nothing is written and no repository HEAD moves
    # while the candidate is being verified. begin_attempt drops them; run_generation_workflow hands them to the skill engine only
    # after the terminal apply succeeded.
    pending_skill_verifications: Dict[str, Any] = field(default_factory=dict)
    # Current attempt's three distinct verification/application boundaries.
    candidate_gates_succeeded: bool = False
    terminal_regression_succeeded: bool = False
    overall_attempt_succeeded: bool = False
    # Set True only right before the success-path `break` - retry_count alone
    # can no longer indicate success/failure now that a run can succeed via a
    # targeted attempt after the full-set budget was already exhausted.
    quality_gates_succeeded: bool = False
    # Set from classify_environment_failure() on the most recent failed
    # attempt - a non-None value short-circuits the retry loop, since no amount
    # of code regeneration can ever fix a JVM crashing during its own startup
    # or a missing build/run tool binary.
    environment_failure: Optional[str] = None
    # LR-R1-M1 D7: evidence-only typed code of a text-only stop
    # (kriya/workflow/diagnosis_codes.py). Read only by the evidence recorder;
    # never a decision input (structural test).
    stop_reason_evidence: Optional[StopReasonEvidence] = None
    # toolchain_checked: the run's goal-stated JDK (java_home_override below) is
    # resolved at most once per generation run, the first time a
    # PolymorphicValidator confirms the stack is 'java'. toolchain_warning: the
    # notes of deterministic JVM corrections of the candidate's pom (judged
    # against the CONTAINED toolchain identity); it persists into the final
    # result regardless of pass/fail. Neither carries a host java/mvn check
    # (TOOLCHAIN-HOST-PROBE-AUTHORITY-001).
    toolchain_checked: bool = False
    toolchain_warning: Optional[str] = None
    # See _resolve_java_home_override - threaded into every PolymorphicValidator
    # construction, where the canonical toolchain owner (and its conflict
    # rules) receives it.
    java_home_override: Optional[str] = None
    # One jdtls process for this whole generation run (lazily started on first
    # real need, kept alive across retries, shut down at run end) - None until
    # first used, and stays None permanently (no repeated start attempts) if
    # jdtls isn't found or fails to start.
    jdtls_client: Optional[Any] = None
    # Set once, the first time jdtls is found on PATH but fails to start -
    # distinct from jdtls simply not being installed (expected, silent).
    jdtls_unavailable: bool = False
    lsp_warning: Optional[str] = None
    gate_outcomes: List[Dict[str, Any]] = field(default_factory=list)
    # Canonical append-only runtime facts. gate_outcomes stays as a backwards-
    # compatible trace projection while callers migrate to this event stream.
    run_events: List[RunEvent] = field(default_factory=list)
    failure_ledger: FailureLedger = field(default_factory=FailureLedger)
    evidence_records: List[EvidenceRecord] = field(default_factory=list)
    model_hops: List[Dict[str, Any]] = field(default_factory=list)
    budgets: RetryBudgets = field(default_factory=RetryBudgets)
    # Set when the Pre-Apply Human Approval Gate runs the Reviewer early (so its
    # verdict can inform the human's actual approve/reject decision, instead of
    # only appearing afterward when the decision - and the file copy - are
    # already final) - the later "5. Reviewer" stage reuses this instead of
    # running a second, redundant LLM call against identical content. None
    # whenever no human-approval escalation happened this run (the common
    # autonomous-mode path), or the run never reached that gate at all.
    pre_approval_review: Optional[str] = None
    # PROMPT-BUDGET-FIT-001C: set when PRD-016 refused the final Reviewer
    # request before inference (reason_code, detail). The run is then not
    # successful, whatever its gates and application did.
    final_review_refusal: Optional[Dict[str, Any]] = None
    # PRD-031A: the static-analysis gate's result for the current candidate
    # (kriya/static_analysis/service.py). The terminal commit's guard reads
    # it; None when the gate has not run.
    static_analysis_result: Optional[Any] = None
    # Gate F: the digest of the artifact-registry derivation the milestone pre-commit gate validated on the candidate
    # (kriya.control.artifacts.registry_digest); None when the unit is not a milestone unit or the gate did not run.
    candidate_artifact_registry_digest: Optional[str] = None
    # CANDIDATE-VERIFIED-DIGEST-BINDING-001: the binding of the terminal batch
    # taken when the current attempt's candidate gates passed
    # (kriya/workflow/verification_binding.py). The terminal commit refuses
    # a batch that no longer matches it; None until the gates pass.
    verified_candidate_binding: Optional[Any] = None
    # S7 (C-03): the approval decision the pre-apply gate bound to this attempt's exact terminal batch
    # (kriya/policy/approval.py::MutationApproval). The terminal commit refuses a batch it does not cover; None until the gate decided.
    mutation_approval: Optional[Any] = None
    # ENFORCE-VERIFIED-NO-CHANGE-001: the planned paths this attempt's
    # Developer answered NO CHANGE for, in an enforce unit that wrote
    # nothing - a REQUEST for Kriya to verify the current candidate, settled
    # after the terminal regression (kriya/workflow/verified_no_change.py).
    # Reset at every attempt start.
    no_change_proposal: List[str] = field(default_factory=list)
    # EO15 bounded exception (owner ruling 2026-12-05): the current attempt's planned files the Developer answered EXPLICITLY unchanged
    # (a NO_CHANGE answer, a change-set all-no-op edit or a byte-identical rewrite - a result entry, never an absent one) while the SAME
    # attempt changed other files (``answered_no_change_beside``). Reset every attempt. Evidence of an explicit answer, never of a repair.
    answered_no_change: List[str] = field(default_factory=list)
    answered_no_change_beside: List[str] = field(default_factory=list)
    # "VERIFIED_NO_CHANGE" once that verification succeeded; None otherwise.
    completion_kind: Optional[str] = None
    # Set when grounded failure attribution identifies a required repair
    # file outside an authoritative caller-provided write allowlist. This
    # is a plan/scope conflict, not another code-generation retry target.
    plan_scope_conflict: Optional[Dict[str, Any]] = None
    # Sticky authoritative recovery contract established by the deterministic
    # brownfield API gate. Unlike last_failure/error_context, this survives
    # later compiler/test failures until every removed signature is restored.
    api_contract_recovery: Optional[APIContractRecovery] = None
    # MA8 (spec §35-38): every occurrence, this run, of an EXISTING
    # brownfield/duplicate-ownership detector (find_brownfield_test_
    # redirections/find_brownfield_public_api_changes) flagging the same
    # candidate-introduced file - see kriya/workflow/architectural_choice.py.
    # A single occurrence is ordinary quality-gate failure/retry; recurrence
    # is what confirms the underlying architectural choice itself is wrong.
    architectural_changes: List[CandidateArchitecturalChange] = field(default_factory=list)
    # MA9 (2026-08-29, PRV-06 Bucket A forensic finding): the run's current
    # coordinated-repair transaction, if any - see kriya/workflow/
    # repair_contract.py's own module docstring for why this exists and why
    # it's deliberately in-memory/per-run-sticky only, not checkpointed.
    # None (the default) means no coordinated repair is active - every
    # existing single-file targeted-retry call site is completely unchanged
    # whenever this stays None, which is every run except one with a live,
    # unambiguously-evidenced PROCESS_BOUNDARY_COMPATIBILITY violation.
    repair_contract: Optional[RepairContract] = None

    def record_event(self, event: RunEvent) -> None:
        self.run_events.append(event)
        if event.failure_type:
            self.failure_ledger.record(event)
        attempt_evidence_scope.mirror_event(event)

    def record_evidence(self, record: EvidenceRecord) -> None:
        self.evidence_records.append(record)
        attempt_evidence_scope.mirror_evidence(record)

    def record_gate_outcome(self, outcome: Dict[str, Any]) -> None:
        """The one way a gate outcome is added (LR-R1-M1 §5.2): appended exactly
        as before, then mirrored once into the attempt evidence store. A
        direct ``gate_outcomes`` mutation outside this module is a tripwire
        failure (tests/test_lr_r1_m1_mirroring.py)."""
        self.gate_outcomes.append(outcome)
        attempt_evidence_scope.mirror_gate_outcome(len(self.gate_outcomes) - 1, outcome)

    def restore_gate_outcomes(self, outcomes: List[Dict[str, Any]], *, source: str) -> None:
        """Replace the outcomes with a checkpoint's (resume), recorded once."""
        self.gate_outcomes = list(outcomes)
        attempt_evidence_scope.mirror_gate_outcomes_restored(self.gate_outcomes, source)

    def record_developer_attempt_outcome(self, client: Any, *, passed: bool) -> None:
        """PRD-018: charge this attempt's deterministic gate outcome to the
        Developer runtime that generated its candidate (only when the
        Developer sent a request in this attempt)."""
        from kriya.core.role_metrics import RoleMetrics

        profile = self.last_developer_request_profile
        metrics = getattr(client, "role_metrics", None)
        if (profile is None or not isinstance(metrics, RoleMetrics)
                or self.last_developer_call_attempt != self.attempt_number):
            return
        metrics.record_attempt(
            role="developer", model=profile.model, runtime_digest=profile.runtime_digest,
            runtime_exact=profile.runtime_exact, attempt_number=self.attempt_number, passed=passed,
        )

    def drain_budget_expansions(self, *clients: Any) -> None:
        """PRD-016: move each client's recorded automatic budget adjustments
        (LLMClient.budget_expansions: expansions, and optional-context
        reductions tagged with their own ``event_kind``) into this run's
        events, which the run trace persists. A client is drained once per
        entry, whichever caller gets there first."""
        seen = set()
        for client in clients:
            expansions = getattr(client, "budget_expansions", None)
            if not isinstance(expansions, list) or id(expansions) in seen:
                continue
            seen.add(id(expansions))
            while expansions:
                expansion = dict(expansions.pop(0))
                kind = str(expansion.pop("event_kind", None) or "model.budget_expansion")
                if kind == "model.budget_expansion":
                    message = (
                        f"{expansion.get('model')}: context {expansion.get('preferred_context_window')} -> "
                        f"{expansion.get('selected_context_window')}, output {expansion.get('preferred_output_tokens')}"
                        f" -> {expansion.get('selected_output_tokens')} ({expansion.get('reason')})"
                    )
                else:
                    message = f"{expansion.get('file')}: optional context reduced ({expansion.get('reason')})"
                self.record_event(RunEvent(
                    kind=kind, attempt=self.attempt_number, source="llm.adaptive_budget",
                    authority=EventAuthority.AUXILIARY, message=message, details=expansion,
                ))

    def final_workflow_quality_passed(self) -> bool:
        """Return terminal workflow truth, never historical-attempt truth."""
        return bool(
            self.candidate_gates_succeeded
            and self.terminal_regression_succeeded
            and self.overall_attempt_succeeded
            and self.quality_gates_succeeded
            and self.api_contract_recovery is None
            # S6 (C-02 truth 5, owner ruling 2): the final review is ADVISORY on every executor. A refused or failed review is
            # recorded and shown (``final_review_refusal``); it is not a term of the terminal quality verdict.
        )

    def retry_progress_summary(self) -> Dict[str, Any]:
        """PRD-026 result/trace contract: how the retry-progress invariant
        ended this run. Content-free (digests and counts only)."""
        last = self.last_progress_vector
        return {
            "classification": self.last_progress_classification,
            "consecutive_no_progress_attempts": self.consecutive_no_progress_attempts,
            "no_progress_terminated": self.no_progress_terminated,
            "terminal_reason": self.no_progress_reason,
            "distinct_vectors": len(self.progress_vector_digests),
            "last_vector_digest": last.digest() if last is not None else None,
            "sampling_resamples": self.sampling_resamples,
        }

    def generation_metrics(self, total_wall_seconds: Optional[float] = None) -> Dict[str, Any]:
        """Content-free operational telemetry safe to persist in local traces.

        total_wall_seconds (R1 Deliverable 5, 2026-09-08): the caller's own
        time.monotonic() - self.generation_started_monotonic measurement,
        threaded in rather than computed here - this method must stay a pure
        read of already-recorded fields (called more than once per run in
        some paths, e.g. mid-run checkpoint logging), never a fresh "now"
        sample of its own that would disagree between two calls.

        See docs/assurance/KRIYA_PERFORMANCE_TELEMETRY.md for the full field
        reference, units, and inclusive/exclusive timing semantics - the
        summary here: llm_wall_seconds/validator_wall_seconds/
        total_wall_seconds are INCLUSIVE of each other (a validator call can
        happen while wall-clock time that also counts toward total_wall_
        seconds elapses) - they do not sum exactly to total_wall_seconds,
        and must never be presented as though they do.
        """
        # timing.get(key, 0) would NOT catch a present key whose value is
        # None (dict.get's default only ever applies to a MISSING key) -
        # prompt_tokens/completion_tokens are deliberately set to None (not
        # omitted) when unavailable (see _run_developer_generation's own
        # capture site), so `or 0` is required here, not a defensive
        # nicety. developer_tokens_available reports how many attempts
        # actually had real data, so a low/zero sum is never misread as
        # "no tokens used" when it may really mean "not measured".
        developer_prompt_tokens = sum(
            int(timing.get("prompt_tokens") or 0) for timing in self.generation_timings
        )
        developer_completion_tokens = sum(
            int(timing.get("completion_tokens") or 0) for timing in self.generation_timings
        )
        developer_tokens_available = sum(
            1 for timing in self.generation_timings if timing.get("prompt_tokens") is not None
        )
        developer_llm_seconds = sum(
            float(timing.get("duration_seconds") or 0) for timing in self.generation_timings
        )
        llm_calls = (
            len(self.generation_timings) + self.planner_calls
            + self.architect_calls + self.reviewer_calls
        )
        llm_wall_seconds = (
            developer_llm_seconds + self.planner_llm_seconds
            + self.architect_llm_seconds + self.reviewer_llm_seconds
        )
        metrics: Dict[str, Any] = {
            "calls": len(self.generation_timings),
            "successful_calls": sum(
                1 for timing in self.generation_timings if timing.get("succeeded")
            ),
            "duration_seconds": developer_llm_seconds,
            "files_requested": sum(
                int(timing.get("file_count", 0)) for timing in self.generation_timings
            ),
            "operation_fallbacks": sum(
                1 for event in self.run_events if event.kind == "operation.fallback"
            ),
            "validation_invalidations": sum(
                1 for event in self.run_events if event.kind == "validation.invalidated"
            ),
            "validated_files": len(self.validated_file_revisions),
            # --- R1 Deliverable 5 additions below - all additive, nothing
            # above this line changed in name, meaning, or value. ---
            "total_wall_seconds": total_wall_seconds,
            "terminal_status": (
                "success" if self.final_workflow_quality_passed()
                else ("environment_failure" if self.environment_failure else "failed")
            ),
            "llm": {
                "calls": llm_calls,
                "wall_seconds": llm_wall_seconds,
                "developer_calls": len(self.generation_timings),
                "developer_wall_seconds": developer_llm_seconds,
                "developer_prompt_tokens": developer_prompt_tokens,
                "developer_completion_tokens": developer_completion_tokens,
                "developer_tokens_available_for": developer_tokens_available,
                "planner_calls": self.planner_calls,
                "planner_wall_seconds": self.planner_llm_seconds,
                "architect_calls": self.architect_calls,
                "architect_wall_seconds": self.architect_llm_seconds,
                "reviewer_calls": self.reviewer_calls,
                "reviewer_wall_seconds": self.reviewer_llm_seconds,
            },
            "validators": {
                "invocations": len(self.validator_timings),
                "wall_seconds": sum(
                    float(t.get("duration_seconds", 0)) for t in self.validator_timings
                ),
                "by_kind": {
                    kind: sum(1 for t in self.validator_timings if t.get("kind") == kind)
                    for kind in sorted({t.get("kind") for t in self.validator_timings if t.get("kind")})
                },
            },
            "retry": {
                "full_set_attempts": self.failed_attempts_by_mode.get("full_set", 0),
                "targeted_attempts": (
                    self.failed_attempts_by_mode.get("targeted", 0)
                    + self.failed_attempts_by_mode.get("missing_files", 0)
                ),
                "attempts_by_mode": dict(self.attempts_by_mode),
                "unrecoverable_scope_denials": self.unrecoverable_scope_denial_count,
                "candidate_independent_diagnostic_invocations": (
                    self.candidate_independent_diagnostic_invocations
                ),
                "baseline_replay_count": self.baseline_replay_count,
            },
        }
        if self.engineering_route is not None:
            # MA1.4 - fold the shadow classification into the SAME dict
            # (generation_metrics) that already flows to every
            # trace_logger.log_run() call site, rather than adding a new
            # column/parameter to each one individually - see this field's
            # own comment above and the control-plane plan's own "extend
            # generation_metrics first, not ten SQL columns" guidance.
            metrics["engineering_route"] = self.engineering_route.to_dict()
        if self.process_profile is not None:
            # MA2.6b - observational only. Recording this tells a human/future
            # analysis what tier WOULD have applied and, for HEAVY, that its
            # extended checks aren't real yet - it does NOT mean any of
            # PolymorphicValidator/Quality Gates actually ran differently for
            # this attempt. See ProcessProfile.to_dict()'s own docstring.
            metrics["process_profile"] = self.process_profile.to_dict()
        return metrics

    def record_failure(self, failure: Any, *, operation: Optional[str] = None, diagnosis: bool = True) -> RunEvent:
        """The failure's run event and evidence; ``diagnosis=False`` leaves the
        LR-R1-M1 ``diagnosis`` record to a caller that writes it once the
        failure's attribution is known (retry_strategy, P2)."""
        try:
            authority = EventAuthority(failure.authority)
        except (ValueError, TypeError):
            authority = EventAuthority.AUTHORITATIVE
        event = RunEvent(
            kind="failure.recorded",
            attempt=failure.attempt or self.attempt_number,
            source=failure.source,
            authority=authority,
            message=failure.message,
            failure_type=failure.type,
            operation=operation,
            details={"likely_files": list(failure.likely_files)},
        )
        self.record_event(event)
        self.record_evidence(EvidenceRecord(
            kind="failure",
            source=failure.source,
            attempt=failure.attempt or self.attempt_number,
            payload={
                "type": failure.type,
                "message": failure.message,
                "raw_output": failure.raw_output,
                "likely_files": list(failure.likely_files),
                # Full failed source already exists once in the compatibility
                # gate outcome. Store revisions here to avoid doubling trace DB
                # size while preserving a canonical identity link.
                "failed_content_revisions": {
                    path: content_revision(content)
                    for path, content in failure.failed_content.items()
                },
                "attempted_edits": list(failure.attempted_edits),
            },
        ))
        if diagnosis:
            attempt_evidence_scope.record_diagnosis(failure, operation)
        return event

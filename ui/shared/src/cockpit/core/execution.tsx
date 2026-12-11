/**
 * Start Run, UI core (GUI M6): the goal, Kriya's execution preflight, the one launch this window started, and what Kriya's DURABLE records say about it.
 *
 * Authority. Nothing here decides whether a run may start (Kriya's preflight reports; the launched process re-resolves it and refuses), runs a model,
 * starts a process or infers an outcome. The host's `startRun` launches the one allowlisted Kriya command; this file then FOLLOWS the launch by reading
 * Kriya: `launch.status` (launch record + RunRecord + evidence store + workspace lock) and `evidence.records` (the live, verified chain). A process exit is
 * shown as a process exit - never as the result of the run. Phase information is the recorded record kinds, counted verbatim; no stage is predicted,
 * no pending step is invented. Elapsed time is presentation-only, derived from the launch record's own timestamps.
 *
 * Polling is the whole live mechanism (no listener, no stream): a short interval while the window is visible, a long one while it is hidden, none once
 * the outcome is durable. When it is, the Runs/Timeline/Overview/... modules are refreshed through the ordinary snapshot path - they never see a special case.
 */
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import type { ExecutionHostPort, NotifyKind } from '../../host/HostAdapter';
import { APPLIED_REQUIREMENTS_OPEN_TERMINAL_STATUS, requirementTruthOf } from './presentation';
import type { StartRunRequest, ApproveConfigurationResult, InitializeProjectResult, DecideApprovalResult, DecideRuntimeCommandResult, ExecutionPreflight, ExecutionState, LaunchStatus } from '../../model/kup';
import type { ProviderError, UIProvider } from './provider';
import { useWorkspace } from './workspace';
import type { SelectionStore } from './selectionStore';

export interface BriefRecord { seq: number; kind: string; unit: string | null; attempt: number | null; role: string | null; /** The recorder's own phase field, verbatim (null when the record carries none). */ phase: string | null; at: string }
export interface RunProgress {
  /** The highest evidence seq read so far (0 = none). */
  lastSeq: number;
  /** Records seen per recorded kind, verbatim. */
  kinds: Record<string, number>;
  recent: BriefRecord[];
  /** A typed reason the live records could not be read this time (the launch itself is still followed). */
  error: string | null;
}
export const NO_PROGRESS: RunProgress = { lastSeq: 0, kinds: {}, recent: [], error: null };

export type OutcomeKind = 'success' | 'failure' | 'needs_review' | 'refused' | 'interrupted' | 'not_recorded' | 'approval_required' | 'rejected' | 'review_expired' | 'clarification_required';
/** GOAL-CLARIFICATION-001: the launch record's typed status for a run that stopped, before planning, for decisions only the person can make. */
export const GOAL_CLARIFICATION_REQUIRED = 'GOAL_CLARIFICATION_REQUIRED';
/** What a run can be waiting on, exactly as Kriya's launch record holds it: a CHANGE review or a RUNTIME-COMMAND review, discriminated by `kind` (two distinct subjects). */
export type AnyPendingReview = NonNullable<LaunchStatus['launch']['pending_approval']>;
/** The CHANGE review a run is waiting on. */
export type PendingReview = Extract<AnyPendingReview, { kind: 'change_approval' }>;
/** The RUNTIME-COMMAND review a run is waiting on: the exact commands Kriya asks to run (never files). */
export type PendingRuntimeCommandReview = Extract<AnyPendingReview, { kind: 'runtime_command' }>;
/** The VERIFIER-REPAIR AUTHORIZATION review a run is waiting on: the person's semantic decision about one exact verifier (never files to apply, never commands). */
export type PendingVerifierRepairReview = Extract<AnyPendingReview, { kind: 'verifier_defect_repair_authorization' }>;
/** The VERIFIER SEMANTIC review a run is waiting on (VERIFIER-SEMANTIC-REVIEW-001): whether one INITIAL generated verifier expects the right thing. A fourth subject with its own words. */
export type PendingVerifierSemanticReview = Extract<AnyPendingReview, { kind: 'verifier_semantic_review' }>;
/** The only decision words of a verifier semantic review. Never approve/reject: on the repair card "approve" means the verifier is WRONG, the opposite polarity. */
export const VERIFIER_SEMANTIC_WORDS = ['expectation_valid', 'expectation_invalid', 'cannot_decide'] as const;
export type VerifierSemanticWord = (typeof VERIFIER_SEMANTIC_WORDS)[number];
/** The PLAN REVIEW a run is waiting on (PLAN-REVIEW-001): the person confirms Kriya's validated plan before any generation. A fifth subject with its own words. */
export type PendingPlanReviewView = Extract<AnyPendingReview, { kind: 'plan_review' }>;
export const PLAN_REVIEW_WORDS = ['approve', 'request_changes', 'cancel'] as const;
export type PlanReviewWord = (typeof PLAN_REVIEW_WORDS)[number];
export type PlanDecisionState =
  | { state: 'idle' }
  | { state: 'submitting'; reviewId: string; decision: PlanReviewWord }
  | { state: 'refused'; reviewId: string; decision: PlanReviewWord; code: string; message: string }
  | { state: 'accepted'; reviewId: string; decision: PlanReviewWord };
export type SemanticDecisionState =
  | { state: 'idle' }
  | { state: 'submitting'; reviewId: string; decision: VerifierSemanticWord }
  /** The person pressed Cancel on the NATIVE confirmation: nothing was sent and NO decision exists (this is not `cannot_decide`); the review is still waiting. */
  | { state: 'declined'; reviewId: string }
  | { state: 'refused'; reviewId: string; decision: VerifierSemanticWord; code: string; message: string }
  | { state: 'accepted'; reviewId: string; decision: VerifierSemanticWord };
export interface RunOutcome {
  kind: OutcomeKind;
  label: string;
  detail: string;
  /** The words of the authority this outcome was read from. */
  source: string;
  /** The trace row id of the finished run, when the process sealed one (to select it in Runs). */
  traceRunId: string | null;
  workflowStatus: string | null;
  /** For approval_required: what Kriya recorded about the decision it reached (never an invented explanation). */
  approval?: { kind: string; reason: string; details: Record<string, unknown> };
  /** Decisions the run could proceed without that the desktop declined (nothing approved); informational, whatever the outcome. */
  declined: Array<{ kind: string; reason: string }>;
  /** The error text Kriya itself recorded when the launch ended (bounded by Kriya at 400 characters); null when none was recorded. */
  recordedError: string | null;
  /** The RunRecord's own commit result (e.g. COMMITTED), verbatim; null when none was recorded. */
  commitResult?: string | null;
}

export interface RunTiming { clickedAt: number; acknowledgedAt: number | null; recordSeenAt: number | null; terminalAt: number | null; refreshedAt: number | null }
export type RunStage = 'starting' | 'running' | 'finished';
export interface RunView {
  launchId: string;
  workspace: string;
  host: ExecutionState | null;
  status: LaunchStatus | null;
  /** A read failure other than "not recorded yet" (which is the normal first moment of a launch). */
  statusError: ProviderError | null;
  progress: RunProgress;
  stage: RunStage;
  outcome: RunOutcome | null;
  /** The change review the run is WAITING on right now (Kriya's record: PENDING, the run live) - the only state in which a decision can be taken. */
  review: PendingReview | null;
  /** The RUNTIME-COMMAND review the run is waiting on right now (a distinct subject: allowing Kriya to run exact commands). At most one of `review` / `runtimeReview` is set. */
  runtimeReview: PendingRuntimeCommandReview | null;
  /** The VERIFIER-REPAIR AUTHORIZATION review the run is waiting on right now (a third distinct subject). At most one of `review` / `runtimeReview` / `verifierReview` is set. */
  verifierReview: PendingVerifierRepairReview | null;
  /** The VERIFIER SEMANTIC review the run is waiting on right now (a fourth distinct subject). Absent or null when none; never set together with another review. */
  semanticReview?: PendingVerifierSemanticReview | null;
  /** The PLAN REVIEW the run is waiting on right now (PLAN-REVIEW-001). Absent or null when none. */
  planReview?: PendingPlanReviewView | null;
  timing: RunTiming;
}

/**
 * What Cancel Run leaves behind, in KRIYA's words: read from `workspace.status` (Kriya's own recovery assessment) AFTER the process has ended - never assumed from the host stopping a process.
 * `clean` only when Kriya reports CLEAN; any other recovery status is `recovery`; a status that cannot be read, or that still says a run is active after a bounded wait, is `unconfirmed`
 * (the cockpit then says the folder state is NOT confirmed - it never says Clean).
 */
export type FolderAfterCancel = { kind: 'clean' } | { kind: 'recovery'; status: string } | { kind: 'unconfirmed'; reason: string };
export type CancelState =
  | { phase: 'idle' }
  | { phase: 'cancelling'; launchId: string }
  | { phase: 'settled'; launchId: string; folder: FolderAfterCancel };
/** Recover Project's own state (used after a cancellation AND from a failed run's card): running, and what Kriya/the host said when it ended. */
export interface RecoverState { running: boolean; note: string | null }
/** The recovery-status reads after a cancellation: how many (the process has exited, but Kriya's lock and records may need a moment); the gap is half the poll interval. */
export const CANCEL_SETTLE_READS = 12;

export interface StartRefusal { code: string; message: string; blockers: Array<{ code: string; message: string }> }
export type PreflightState =
  | { state: 'unavailable'; reason: string }
  | { state: 'idle' }
  | { state: 'loading' }
  | { state: 'ready'; data: ExecutionPreflight }
  | { state: 'error'; error: ProviderError };

export interface ExecutionApi {
  /** This host can start a run at all (a browser test host and the fixture stand-in cannot). */
  available: boolean;
  goal: string;
  setGoal(goal: string): void;
  preflight: PreflightState;
  refreshPreflight(): void;
  /** A re-check is in flight: `preflight` still shows the PREVIOUS answer until Kriya's new one arrives. */
  preflightStale: boolean;
  /** This host can record a configuration approval (the Project page offers Review & Approve only then). */
  canApproveConfiguration: boolean;
  /** Ask Kriya to record the approval for the configuration the person reviewed (its fingerprint, as Kriya gave it). Kriya re-resolves and refuses a changed
   * configuration; the preflight is ALWAYS asked again afterwards - readiness is never concluded from this answer. The typed goal is untouched. */
  approveConfiguration(fingerprint: string): Promise<ApproveConfigurationResult>;
  /** Whether this host can create the project's configuration (Project Setup). */
  canInitializeProject: boolean;
  /** Project Setup: asks the host to have Kriya create its recommended configuration in the open folder. Readiness and the folder's facts are always read again afterwards. */
  initializeProject(): Promise<InitializeProjectResult>;
  /** A Start Run request is in flight (preflight round trip + launch): the button is disabled and a second click is not sent. */
  starting: boolean;
  refusal: StartRefusal | null;
  start(): Promise<void>;
  run: RunView | null;
  /** A run is in progress (starting or running): the workspace must not change. */
  locked: boolean;
  /** Clear a finished run's banner. */
  dismiss(): void;
  /** A finished run's "New Goal": the goal box is cleared and ready (the earlier run stays in history). */
  newGoal(): void;
  /** A finished run's "Run again" / "Edit goal and retry": the SAME goal stays in the box, ready to run or edit. */
  runAgain(): void;
  /** "Run again": start a new run with the SAME goal now (a new run, never a resume). */
  rerun(): void;
  /** GOAL-CLARIFICATION-001: start the NEW run that continues `runId` (stopped for clarification) with the answers the person submitted; Kriya reads the goal and
   * the answers from its own store (nothing is sent from here but the run id). Refused like any start (busy, preflight, folder). */
  continueClarification(runId: string): Promise<void>;
  /** Stopped runs whose questions the person closed (Cancel) in this window: not offered again here until the window is opened again (nothing is written). */
  dismissedClarifications: ReadonlySet<string>;
  dismissClarification(runId: string): void;
  /** This host can cancel a run and the run is in progress (starting or running, including while it waits for a review). */
  canCancel: boolean;
  cancelState: CancelState;
  /** Cancel Run: the host stops the run it started; then Kriya's recovery status is read to say what the folder is. A new run cannot be started until that is settled. */
  cancelRun(): Promise<void>;
  /** This host can recover a project (native confirmation, then Kriya's own `runs recover`). */
  canRecover: boolean;
  /** Recover Project after a cancellation that left the folder not clean: the host confirms with the person, Kriya recovers, and the status is read again. */
  recoverProject(): Promise<void>;
  recoverState: RecoverState;
  /** The state of the decision being taken on the pending review (never more than one in flight). */
  decision: DecisionState;
  /** Approve or reject the review that is pending NOW, with the identities Kriya gave it; Kriya validates them and the waiting run - not this window - continues. */
  /** `displayedDigest` is the candidate digest of the change that was SHOWN to the person (from `change_approval.review`); an approval without it, or with a digest that is no longer the pending one, is refused locally. */
  decide(decision: 'approve' | 'reject', displayedReviewId: string, displayedDigest: string): Promise<void>;
  /** This host can take a runtime-command decision (it has the dedicated, natively-confirmed path). Without it the runtime review is shown but cannot be approved from here. */
  canDecideRuntimeCommand: boolean;
  /** The state of the decision being taken on the pending RUNTIME-COMMAND review. A native Cancel is `declined`: no decision exists and the review is still waiting. */
  runtimeDecision: RuntimeDecisionState;
  /** Allow (approve) or refuse (reject) the commands of the runtime review pending NOW. `displayedFingerprint` is the command fingerprint of the command set that was SHOWN (from `runtime_command.review`); an
   * approve without it, or with one that is no longer the pending review's, is refused locally. An approve then goes to the host, which re-proves the subject and asks the person in a NATIVE confirmation. */
  decideRuntimeCommand(decision: 'approve' | 'reject', displayedReviewId: string, displayedFingerprint: string): Promise<void>;
  /** This host can take a verifier-repair authorization (it has the dedicated, natively-confirmed path). Without it the review is shown but cannot be approved from here. */
  canDecideVerifierRepair: boolean;
  /** The state of the decision being taken on the pending VERIFIER-REPAIR AUTHORIZATION review. A native Cancel is `declined`: no decision exists and the review is still waiting. */
  verifierDecision: RuntimeDecisionState;
  /** Authorize (approve) or refuse (reject) ONE repair of the verifier of the review pending NOW. `displayedFingerprint` is the authorization fingerprint of the review that was SHOWN; an approve
   * without it, or with one that is no longer the pending review's, is refused locally. An approve then goes to the host, which re-proves the subject and asks the person in a NATIVE confirmation. */
  decideVerifierRepair(decision: 'approve' | 'reject', displayedReviewId: string, displayedFingerprint: string): Promise<void>;
  /** This host can take a verifier semantic review decision (the dedicated path with a native confirmation for the two words that carry authority). */
  canDecideVerifierSemantic: boolean;
  semanticDecision: SemanticDecisionState;
  /** Record ONE of the three semantic words for the review pending NOW. `displayedFingerprint` is the semantic fingerprint of the review that was SHOWN. */
  /** `rationale` (DESKTOP-VERIFIER-RATIONALE-001): required with `expectation_invalid`, the person's text; it is normalized (trimmed) here, once, and that exact value is what the
   * application confirms and Kriya records. */
  decideVerifierSemantic(decision: VerifierSemanticWord, displayedReviewId: string, displayedFingerprint: string, rationale?: string): Promise<void>;
  /** PLAN-REVIEW-001: this host can take a plan-review decision. */
  canDecidePlanReview: boolean;
  planDecision: PlanDecisionState;
  /** Record ONE plan-review word for the review pending NOW; with request_changes at least one of `corrections` ("Change what the software must do") and
   * `planCorrections` ("Change the plan", PLAN-CORRECTION-AUTHORITY-001) is required (each trimmed here, once; an empty box is not sent). */
  decidePlanReview(decision: PlanReviewWord, displayedReviewId: string, displayedFingerprint: string, corrections?: string, planCorrections?: string): Promise<void>;
}

export type DecisionState =
  | { state: 'idle' }
  | { state: 'submitting'; reviewId: string; decision: 'approve' | 'reject' }
  | { state: 'refused'; reviewId: string; decision: 'approve' | 'reject'; code: string; message: string }
  | { state: 'accepted'; reviewId: string; decision: 'approve' | 'reject' };

export type RuntimeDecisionState =
  | { state: 'idle' }
  | { state: 'submitting'; reviewId: string; decision: 'approve' | 'reject' }
  /** The person pressed Cancel on the NATIVE confirmation: nothing was sent, nothing was approved or rejected, and the review is still waiting. */
  | { state: 'declined'; reviewId: string }
  | { state: 'refused'; reviewId: string; decision: 'approve' | 'reject'; code: string; message: string }
  | { state: 'accepted'; reviewId: string; decision: 'approve' | 'reject' };

const ExecutionContext = createContext<ExecutionApi | null>(null);
export function useExecution(): ExecutionApi {
  const value = useContext(ExecutionContext);
  if (value === null) throw new Error('useExecution used outside the cockpit providers');
  return value;
}

export interface PollIntervals { visibleMs: number; slowMs: number; hiddenMs: number; slowAfterMs: number }
export const DEFAULT_INTERVALS: PollIntervals = { visibleMs: 1000, slowMs: 3000, hiddenMs: 5000, slowAfterMs: 60_000 };

const RECENT_MAX = 12;
const PROGRESS_COUNTS: Array<[string, string]> = [['unit.opened', 'Units opened'], ['attempt.opened', 'Attempts opened'], ['model.request', 'Model requests'], ['gate.result', 'Gate results']];
/** The recorded-record tallies the active-run banner shows, labelled. Kept in core: the shell shows facts, it never interprets a record kind. */
export function progressCounts(progress: RunProgress): Array<{ label: string; count: number }> {
  return PROGRESS_COUNTS.map(([kind, label]) => ({ label, count: progress.kinds[kind] ?? 0 }));
}
/** Consecutive unreadable status polls (with the process gone) after which a run is concluded as "could not be followed". */
export const UNREADABLE_POLLS = 4;
const PAGE = 200;

/** The notification a run state warrants, or null. Pure: a pending review (Kriya's record, the run live) is "approval_required"; a recorded success is
 * one of the completion kinds, chosen by the backend's requirement truth on the launch record (the same authority every surface reads; never recomputed here); any other recorded end except the person's own rejection is "run_unsuccessful". `key` makes each event ask once (a new review is a new event). */
export function notificationFor(run: RunView): { kind: NotifyKind; key: string } | null {
  if (run.stage !== 'finished' && run.review) return { kind: 'approval_required', key: `approval_required:${run.launchId}:${run.review.review_id}` };
  if (run.stage !== 'finished' && run.runtimeReview) return { kind: 'runtime_approval_required', key: `runtime_approval_required:${run.launchId}:${run.runtimeReview.review_id}` };
  if (run.stage !== 'finished' && run.verifierReview) return { kind: 'approval_required', key: `approval_required:${run.launchId}:${run.verifierReview.review_id}` };
  if (run.stage !== 'finished' && run.planReview) return { kind: 'approval_required', key: `approval_required:${run.launchId}:${run.planReview.review_id}` };
  if (run.stage !== 'finished' && run.semanticReview) return { kind: 'approval_required', key: `approval_required:${run.launchId}:${run.semanticReview.review_id}` };
  if (run.stage === 'finished' && run.outcome) {
    if (run.outcome.kind === 'rejected') return null; // the person just decided this themselves
    if (run.outcome.kind === 'clarification_required') return { kind: 'approval_required', key: `clarification_required:${run.launchId}` }; // Kriya needs the person's answers
    const truth = run.outcome.kind === 'success' ? requirementTruthOf(run.status?.launch.ended)?.status ?? null : null;
    const kind: NotifyKind = run.outcome.kind !== 'success' ? 'run_unsuccessful' : truth === 'ALL_VERIFIED' ? 'run_completed_verified' : truth === 'RESOLVED_WITH_OPERATOR_ACCEPTANCE' ? 'run_completed_resolved' : truth === 'OPEN_REQUIREMENTS' ? 'run_completed_unverified' : truth === 'CONTRADICTED' ? 'run_completed_contradicted' : 'run_completed';
    return { kind, key: `${kind}:${run.launchId}` };
  }
  return null;
}

/** The outcome, from DURABLE records only. null = not over (or not provably over). Pure: the tests drive it with every combination. */
export function deriveOutcome(status: LaunchStatus | null, notRecorded: boolean, host: ExecutionState | null, unreadable: string | null = null): RunOutcome | null {
  const outcome = deriveCore(status, notRecorded, host, unreadable);
  const declined = (status?.launch.declined_decisions ?? []).map((d) => ({ kind: d.kind, reason: d.reason }));
  const recordedError = status?.launch.ended?.error ?? null;
  return outcome === null ? null : { ...outcome, declined, recordedError, commitResult: status?.run_record.found ? status.run_record.commit_result ?? null : null };
}

function deriveCore(status: LaunchStatus | null, notRecorded: boolean, host: ExecutionState | null, unreadable: string | null): Omit<RunOutcome, 'declined' | 'recordedError' | 'commitResult'> | null {
  const exited = host?.phase === 'exited';
  const exitText = host?.exit ? (host.exit.signal ? `signal ${host.exit.signal}` : `exit code ${host.exit.code ?? 'unknown'}`) : 'exit not reported';
  if (status === null) {
    // The process is gone and Kriya's record has stayed unreadable for several polls (a typed error that is not "no such launch"): the run cannot be followed any
    // further. Conclude honestly - never hold the workspace locked forever on a record nobody can read (independent review P2-4).
    if (!notRecorded && unreadable !== null && exited) {
      return { kind: 'not_recorded', label: 'The run could not be followed', detail: `The execution process ended (${exitText}) and Kriya's launch record stayed unreadable (${unreadable}). What the run did is not known from here; check the folder and Kriya's records in a terminal before running again.`, source: 'Kriya launch record unreadable; the host reports the process exit', traceRunId: null, workflowStatus: null };
    }
    return notRecorded && exited
      ? { kind: 'not_recorded', label: 'No run was recorded', detail: `The execution process ended (${exitText}) before Kriya recorded a launch. Nothing ran and nothing was changed by Kriya.`, source: 'Kriya has no launch record for this id; the host reports the process exit', traceRunId: null, workflowStatus: null }
      : null;
  }
  const { launch, run_record: record } = status;
  if (launch.phase === 'ENDED') {
    const ended = launch.ended;
    const workflowStatus = ended?.workflow_status ?? null;
    const traceRunId = ended?.trace_run_id ?? null;
    const needed = launch.approval_required;
    // A verifier-repair authorization never ends a run by itself (a rejection or an expiry only means no repair was authorized; the run went on): it is never the run's outcome.
    const lastReview = launch.pending_approval ?? null;
    // Nor is a verifier semantic review: what the run did with the decision (or with none) is in the run's own record, never inferred from the review's status here.
    const review = lastReview && lastReview.kind !== 'verifier_defect_repair_authorization' && lastReview.kind !== 'verifier_semantic_review' && lastReview.kind !== 'plan_review' ? lastReview : null;
    const succeeded = record.found && record.terminal_status === 'SUCCESS';
    // The RunRecord is the authority: a run that reached SUCCESS was not stopped by any decision, whatever was noted along the way.
    if (review && !succeeded && review.status === 'REJECTED') {
      if (review.kind === 'runtime_command') return { kind: 'rejected', label: 'Commands not allowed', detail: 'You did not allow Kriya to run the verification commands, so the application could not be verified by running it.', source: "Kriya launch record (your recorded decision) and the run's own record", traceRunId, workflowStatus };
      return { kind: 'rejected', label: 'Changes rejected', detail: 'You rejected the proposed changes; Kriya applied nothing.', source: "Kriya launch record (your recorded decision) and the run's own record", traceRunId, workflowStatus };
    }
    if (review && !succeeded && review.status === 'EXPIRED' && review.kind === 'runtime_command') {
      return { kind: 'review_expired', label: 'Request expired', detail: review.decision?.source === 'host-gone' ? 'This window went away while the request to run the verification commands was waiting, so Kriya declined it.' : review.decision?.source === 'interrupted' ? 'The run was interrupted while the request to run the verification commands was waiting, so Kriya declined it.' : 'The request to run the verification commands was not decided in time, so Kriya declined it: the commands were not run.', source: 'Kriya launch record (the review expired undecided) and the run\'s own record', traceRunId, workflowStatus };
    }
    if (review && !succeeded && review.status === 'EXPIRED') {
      return { kind: 'review_expired', label: 'Review expired', detail: review.decision?.source === 'host-gone' ? 'This window went away while the review was waiting, so Kriya declined it: nothing was applied.' : review.decision?.source === 'interrupted' ? 'The run was interrupted while the review was waiting: nothing was applied.' : 'The review was not decided in time, so Kriya declined it: nothing was applied.', source: 'Kriya launch record (the review\'s recorded end)', traceRunId, workflowStatus };
    }
    // GOAL-CLARIFICATION-001: the run stopped before planning for decisions only the person can make (Kriya's typed status; nothing was generated).
    if (ended?.goal_clarification?.status === GOAL_CLARIFICATION_REQUIRED && !succeeded) {
      return { kind: 'clarification_required', label: 'needs your answers', detail: ended.error ?? 'Kriya needs decisions from you before it can plan this goal.', source: 'Kriya launch record (the goal clarification the run stopped for); nothing was generated', traceRunId, workflowStatus };
    }
    if (needed && !succeeded) {
      return { kind: 'approval_required', label: 'Approval required', detail: needed.reason, source: 'Kriya launch record (the decision the workflow reached)', traceRunId, workflowStatus,
        approval: { kind: needed.kind, reason: needed.reason, details: needed.details } };
    }
    if (!launch.run) {
      return { kind: 'refused', label: 'Refused before a run started', detail: ended?.error ?? 'Kriya refused the launch before starting a run.', source: 'Kriya launch record (sealed by the launching process)', traceRunId, workflowStatus };
    }
    if (record.found && record.terminal_status) {
      const kind: OutcomeKind = record.terminal_status === 'SUCCESS' ? 'success' : record.terminal_status === 'FAILURE' ? 'failure' : 'needs_review';
      // S6 (C-02): APPLIED_REQUIREMENTS_OPEN is the RunRecord's own terminal status (the change is applied, a requirement is open); it is worded, never shown as a raw code or as success.
      const word = kind === 'success' ? 'Run succeeded' : kind === 'failure' ? 'Run failed' : record.terminal_status === APPLIED_REQUIREMENTS_OPEN_TERMINAL_STATUS ? 'Change applied, requirements still open' : `Run ended: ${record.terminal_status}`;
      const extras = [review?.status === 'APPROVED' ? 'the change was approved by you' : null, ended?.failure_category ? `failure category ${ended.failure_category}` : null, record.commit_result ? `commit ${record.commit_result}` : null, ended && ended.exit_code !== 0 ? `process exit code ${ended.exit_code}` : null].filter(Boolean);
      return { kind, label: word, detail: extras.length ? extras.join(' · ') : 'Recorded by Kriya.', source: 'Kriya RunRecord (the run\'s own lifecycle authority)', traceRunId, workflowStatus };
    }
    return { kind: 'interrupted', label: 'The run did not finish', detail: ended?.error ?? 'The launching process ended and no terminal outcome is recorded in the run record.', source: 'Kriya launch record', traceRunId, workflowStatus };
  }
  if (launch.phase === 'STARTING' && status.liveness === 'starting' && exited) {
    return { kind: 'interrupted', label: 'The run did not finish', detail: `The execution process ended (${exitText}) before the run started: Kriya recorded the launch but never opened the run. Nothing ran.`, source: 'Kriya launch record (phase STARTING, workspace lock free; DERIVED); the host reports the process exit', traceRunId: null, workflowStatus: null };
  }
  if (status.liveness === 'interrupted' && exited) {
    return { kind: 'interrupted', label: 'The run did not finish', detail: `The execution process ended (${exitText}) without sealing its record. This is not a success; the evidence recorded so far is still inspectable.`, source: 'Kriya launch record + workspace run lock (DERIVED); the host reports the process exit', traceRunId: null, workflowStatus: null };
  }
  return null;
}

/** The change review a run is waiting on RIGHT NOW: a PENDING review in a RUNNING launch whose workspace lock this launch holds. Any other combination (decided, expired,
 * the launch ended or its process gone) is not actionable, so no decision control is offered for it. Pure: the tests drive it with every combination. */
export function activeReview(status: LaunchStatus | null): PendingReview | null {
  const pending = status?.launch.pending_approval ?? null;
  return status && pending && pending.kind === 'change_approval' && status.launch.phase === 'RUNNING' && status.liveness === 'live' && pending.status === 'PENDING' ? pending : null;
}

/** The RUNTIME-COMMAND review a run is waiting on RIGHT NOW (same liveness rules as `activeReview`; a change review is never returned here). */
export function activeRuntimeCommandReview(status: LaunchStatus | null): PendingRuntimeCommandReview | null {
  const pending = status?.launch.pending_approval ?? null;
  return status && pending && pending.kind === 'runtime_command' && status.launch.phase === 'RUNNING' && status.liveness === 'live' && pending.status === 'PENDING' ? pending : null;
}

/** The VERIFIER-REPAIR AUTHORIZATION review a run is waiting on RIGHT NOW (same liveness rules as `activeReview`; neither other kind is ever returned here). */
export function activeVerifierRepairReview(status: LaunchStatus | null): PendingVerifierRepairReview | null {
  const pending = status?.launch.pending_approval ?? null;
  return status && pending && pending.kind === 'verifier_defect_repair_authorization' && status.launch.phase === 'RUNNING' && status.liveness === 'live' && pending.status === 'PENDING' ? pending : null;
}

/** The VERIFIER SEMANTIC review a run is waiting on RIGHT NOW (same liveness rules as `activeReview`; no other kind is ever returned here). */
export function activeVerifierSemanticReview(status: LaunchStatus | null): PendingVerifierSemanticReview | null {
  const pending = status?.launch.pending_approval ?? null;
  return status && pending && pending.kind === 'verifier_semantic_review' && status.launch.phase === 'RUNNING' && status.liveness === 'live' && pending.status === 'PENDING' ? pending : null;
}

/** The PLAN REVIEW a run is waiting on RIGHT NOW (same liveness rules as `activeReview`). */
export function activePlanReview(status: LaunchStatus | null): PendingPlanReviewView | null {
  const pending = status?.launch.pending_approval ?? null;
  return status && pending && pending.kind === 'plan_review' && status.launch.phase === 'RUNNING' && status.liveness === 'live' && pending.status === 'PENDING' ? pending : null;
}

/** PLAN-REVIEW-001: Kriya's bound of plan corrections (kriya/policy/approval.py PLAN_REVIEW_CORRECTIONS_MAX_CHARS, code points). */
export const PLAN_CORRECTIONS_MAX_CHARS = 2000;
// eslint-disable-next-line no-control-regex -- control characters other than line break and tab are exactly what is refused
const CORRECTIONS_REFUSED = /[\u0000-\u0008\u000b-\u001f\u007f]/u;
export function planCorrectionsProblem(text: string): string | null {
  if (text.length === 0) return 'Say what Kriya should change in the plan.';
  if ([...text].length > PLAN_CORRECTIONS_MAX_CHARS) return `Keep the changes under ${PLAN_CORRECTIONS_MAX_CHARS} characters.`;
  if (CORRECTIONS_REFUSED.test(text)) return 'The changes contain a character that cannot be recorded.';
  return null;
}
/** PLAN-CORRECTION-AUTHORITY-001: why the two Request Changes boxes cannot be sent, or null. Either may be empty, not both; each is bounded like one text. */
export function planChangesProblem(product: string, plan: string): string | null {
  if (product.length === 0 && plan.length === 0) return 'Say what Kriya should change in the plan, in what the software must do, or both.';
  for (const text of [plan, product]) {
    const problem = text.length === 0 ? null : planCorrectionsProblem(text);
    if (problem !== null) return problem;
  }
  return null;
}

/** One plan-review decision at a time on the review pending NOW, for the fingerprint that was SHOWN. */
export function createPlanReviewDecider(deps: { port: ExecutionHostPort; run(): RunView | null; set(state: PlanDecisionState): void }): (choice: PlanReviewWord, displayedReviewId: string, displayedFingerprint: string, corrections?: string, planCorrections?: string) => Promise<void> {
  let busy = false;
  return async (choice, displayedReviewId, displayedFingerprint, corrections, planCorrections) => {
    const current = deps.run();
    const review = current?.planReview ?? null;
    const decide = deps.port.decidePlanReview?.bind(deps.port);
    if (!current || !review || busy || !decide || !PLAN_REVIEW_WORDS.includes(choice)) return;
    if (review.review_id !== displayedReviewId || review.candidate_digest !== displayedFingerprint) {
      deps.set({ state: 'refused', reviewId: review.review_id, decision: choice, code: 'STALE_REVIEW', message: 'The plan changed while you were reviewing it. Review the updated plan.' });
      return;
    }
    const changes = choice === 'request_changes';
    const product = changes ? (corrections ?? '').trim() : '';
    const plan = changes ? (planCorrections ?? '').trim() : '';
    const problem = changes ? planChangesProblem(product, plan) : null;
    if (problem !== null) {
      deps.set({ state: 'refused', reviewId: review.review_id, decision: choice, code: 'CORRECTIONS_REQUIRED', message: problem });
      return;
    }
    busy = true;
    deps.set({ state: 'submitting', reviewId: review.review_id, decision: choice });
    let answer: DecideRuntimeCommandResult;
    try {
      answer = await decide({ workspace: current.workspace, launch_id: current.launchId, review_id: review.review_id, plan_fingerprint: review.candidate_digest, decision: choice,
        ...(product !== '' ? { corrections: product } : {}), ...(plan !== '' ? { plan_corrections: plan } : {}) });
    } catch (error) {
      answer = { accepted: false, code: 'HOST_ERROR', message: error instanceof Error ? error.message : String(error), launch_id: null, review_id: null, decision: null, decided_at: null };
    } finally {
      busy = false;
    }
    if (answer.accepted) deps.set({ state: 'accepted', reviewId: review.review_id, decision: choice });
    else deps.set({ state: 'refused', reviewId: review.review_id, decision: choice, code: answer.code, message: answer.message });
  };
}

/** DESKTOP-VERIFIER-RATIONALE-001: Kriya's bound of an `expectation_invalid` rationale (kriya/policy/approval.py, counted in code points). */
export const SEMANTIC_RATIONALE_MAX_CHARS = 600;
// eslint-disable-next-line no-control-regex -- control characters are exactly what is refused
const RATIONALE_UNSHOWABLE = /[\u0000-\u001f\u007f-\u009f\u00ad\u061c\u180e\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]/u;
/** Why a NORMALIZED rationale cannot be sent, or null. The same rule as the application's own validator (standalone ipc_contract.semanticRationaleProblem), which decides;
 * this copy only lets the card say so before anything is sent. */
export function semanticRationaleProblem(text: string): string | null {
  if (text.length === 0) return 'Say what expectation is invalid and why.';
  if (text !== text.trim()) return 'The rationale must not start or end with spaces.';
  if ([...text].length > SEMANTIC_RATIONALE_MAX_CHARS) return `The rationale is longer than ${SEMANTIC_RATIONALE_MAX_CHARS} characters.`;
  if (RATIONALE_UNSHOWABLE.test(text)) return 'The rationale must be one line of visible text (no line break or invisible character).';
  return null;
}

/** One verifier semantic decision at a time on the review pending NOW. The identities travel exactly as Kriya gave them (review id, semantic fingerprint), never a file or a text. A word
 * that carries authority (`expectation_valid` / `expectation_invalid`) is only ever sent for the fingerprint that was SHOWN and for a review Kriya itself verified; `cannot_decide` carries
 * none and may always be sent for the pending review. A word outside the three is never sent. Native Cancel (`CONFIRMATION_DECLINED`) is its own state: no decision exists. */
export function createVerifierSemanticDecider(deps: { port: ExecutionHostPort; run(): RunView | null; set(state: SemanticDecisionState): void }): (choice: VerifierSemanticWord, displayedReviewId: string, displayedFingerprint: string, rationale?: string) => Promise<void> {
  let busy = false;
  return async (choice, displayedReviewId, displayedFingerprint, rationale) => {
    const current = deps.run();
    const review = current?.semanticReview ?? null;
    const decideSemantic = deps.port.decideVerifierSemantic?.bind(deps.port);
    if (!current || !review || busy || !decideSemantic || !VERIFIER_SEMANTIC_WORDS.includes(choice)) return;
    if (review.review_id !== displayedReviewId) {
      deps.set({ state: 'refused', reviewId: review.review_id, decision: choice, code: 'STALE_REVIEW', message: 'The request under review is no longer the one you were shown.' });
      return;
    }
    if (choice !== 'cannot_decide' && (displayedFingerprint !== review.semantic_fingerprint || review.verified !== true)) {
      deps.set({ state: 'refused', reviewId: review.review_id, decision: choice, code: 'STALE_REVIEW', message: 'The request changed while you were reviewing it. Review the updated evidence before deciding.' });
      return;
    }
    // DESKTOP-VERIFIER-RATIONALE-001: expectation_invalid is never sent without a rationale (the application refuses it again); the other words never carry one.
    const normalized = choice === 'expectation_invalid' ? (rationale ?? '').trim() : undefined;
    const problem = normalized === undefined ? null : semanticRationaleProblem(normalized);
    if (problem !== null) {
      deps.set({ state: 'refused', reviewId: review.review_id, decision: choice, code: 'RATIONALE_REQUIRED', message: problem });
      return;
    }
    busy = true;
    deps.set({ state: 'submitting', reviewId: review.review_id, decision: choice });
    let answer: DecideRuntimeCommandResult;
    try {
      answer = await decideSemantic({ workspace: current.workspace, launch_id: current.launchId, review_id: review.review_id, semantic_fingerprint: review.semantic_fingerprint, decision: choice,
        ...(normalized !== undefined ? { rationale: normalized } : {}) });
    } catch (error) {
      answer = { accepted: false, code: 'HOST_ERROR', message: error instanceof Error ? error.message : String(error), launch_id: null, review_id: null, decision: null, decided_at: null };
    } finally {
      busy = false;
    }
    if (answer.accepted) deps.set({ state: 'accepted', reviewId: review.review_id, decision: choice });
    else if (answer.code === 'CONFIRMATION_DECLINED') deps.set({ state: 'declined', reviewId: review.review_id });
    else deps.set({ state: 'refused', reviewId: review.review_id, decision: choice, code: answer.code, message: answer.message });
  };
}

/** One decision at a time on the review pending NOW. The identities travel exactly as Kriya gave them; Kriya refuses a stale or replayed one. The guard is synchronous:
 * a second call in the same tick never reaches the host. */
export function createDecider(deps: { port: ExecutionHostPort; run(): RunView | null; set(state: DecisionState): void }): (choice: 'approve' | 'reject', displayedReviewId: string, displayedDigest: string) => Promise<void> {
  let busy = false;
  return async (choice, displayedReviewId, displayedDigest) => {
    const current = deps.run();
    const review = current?.review ?? null;
    if (!current || !review || busy) return;
    // the person decided on the review they were SHOWN; if the pending review is a different one now, nothing is sent and they are told to look again
    if (review.review_id !== displayedReviewId) {
      deps.set({ state: 'refused', reviewId: review.review_id, decision: choice, code: 'STALE_REVIEW', message: 'The change under review is no longer the one you were shown.' });
      return;
    }
    // INFORMED CONSENT: an approval is only ever sent for the digest of the change that was shown. A different (or no) digest means what is pending is not what the person saw.
    if (choice === 'approve' && displayedDigest !== review.candidate_digest) {
      deps.set({ state: 'refused', reviewId: review.review_id, decision: choice, code: 'STALE_REVIEW', message: 'The proposed change changed while you were reviewing it. Review the updated change before approving.' });
      return;
    }
    busy = true;
    deps.set({ state: 'submitting', reviewId: review.review_id, decision: choice });
    let answer: DecideApprovalResult;
    try {
      answer = await deps.port.decideApproval({ workspace: current.workspace, launch_id: current.launchId, review_id: review.review_id, candidate_digest: review.candidate_digest, decision: choice });
    } catch (error) {
      answer = { accepted: false, code: 'HOST_ERROR', message: error instanceof Error ? error.message : String(error), launch_id: null, review_id: null, decision: null, decided_at: null };
    } finally {
      busy = false;
    }
    deps.set(answer.accepted ? { state: 'accepted', reviewId: review.review_id, decision: choice } : { state: 'refused', reviewId: review.review_id, decision: choice, code: answer.code, message: answer.message });
  };
}

/** One runtime-command decision at a time on the review pending NOW. Same shape as `createDecider`, for the OTHER subject: the identities travel exactly as Kriya gave them (review id, command fingerprint), never a
 * command; an approve needs the fingerprint of the command set that was SHOWN. Native Cancel (`CONFIRMATION_DECLINED`) is its own state - not a refusal, not a rejection. */
export function createRuntimeCommandDecider(deps: { port: ExecutionHostPort; run(): RunView | null; set(state: RuntimeDecisionState): void }): (choice: 'approve' | 'reject', displayedReviewId: string, displayedFingerprint: string) => Promise<void> {
  let busy = false;
  return async (choice, displayedReviewId, displayedFingerprint) => {
    const current = deps.run();
    const review = current?.runtimeReview ?? null;
    const decideRuntime = deps.port.decideRuntimeCommand?.bind(deps.port);
    if (!current || !review || busy || !decideRuntime) return;
    if (review.review_id !== displayedReviewId) {
      deps.set({ state: 'refused', reviewId: review.review_id, decision: choice, code: 'STALE_REVIEW', message: 'The commands under review are no longer the ones you were shown.' });
      return;
    }
    if (choice === 'approve' && displayedFingerprint !== review.command_fingerprint) {
      deps.set({ state: 'refused', reviewId: review.review_id, decision: choice, code: 'STALE_REVIEW', message: 'The commands changed while you were reviewing them. Review the updated commands before continuing.' });
      return;
    }
    busy = true;
    deps.set({ state: 'submitting', reviewId: review.review_id, decision: choice });
    let answer: DecideRuntimeCommandResult;
    try {
      answer = await decideRuntime({ workspace: current.workspace, launch_id: current.launchId, review_id: review.review_id, command_fingerprint: review.command_fingerprint, decision: choice });
    } catch (error) {
      answer = { accepted: false, code: 'HOST_ERROR', message: error instanceof Error ? error.message : String(error), launch_id: null, review_id: null, decision: null, decided_at: null };
    } finally {
      busy = false;
    }
    if (answer.accepted) deps.set({ state: 'accepted', reviewId: review.review_id, decision: choice });
    else if (answer.code === 'CONFIRMATION_DECLINED') deps.set({ state: 'declined', reviewId: review.review_id });
    else deps.set({ state: 'refused', reviewId: review.review_id, decision: choice, code: answer.code, message: answer.message });
  };
}

/** One verifier-repair authorization decision at a time on the review pending NOW. Same shape as `createRuntimeCommandDecider`, for the THIRD subject: the identities travel exactly as Kriya gave
 * them (review id, authorization fingerprint), never a file or a text; an approve needs the fingerprint of the review that was SHOWN. Native Cancel (`CONFIRMATION_DECLINED`) is its own state. */
export function createVerifierRepairDecider(deps: { port: ExecutionHostPort; run(): RunView | null; set(state: RuntimeDecisionState): void }): (choice: 'approve' | 'reject', displayedReviewId: string, displayedFingerprint: string) => Promise<void> {
  let busy = false;
  return async (choice, displayedReviewId, displayedFingerprint) => {
    const current = deps.run();
    const review = current?.verifierReview ?? null;
    const decideVerifier = deps.port.decideVerifierRepair?.bind(deps.port);
    if (!current || !review || busy || !decideVerifier) return;
    if (review.review_id !== displayedReviewId) {
      deps.set({ state: 'refused', reviewId: review.review_id, decision: choice, code: 'STALE_REVIEW', message: 'The request under review is no longer the one you were shown.' });
      return;
    }
    // INFORMED CONSENT: an authorization is only ever sent for the fingerprint that was shown, and only for a review Kriya itself verified.
    if (choice === 'approve' && (displayedFingerprint !== review.authorization_fingerprint || review.verified !== true)) {
      deps.set({ state: 'refused', reviewId: review.review_id, decision: choice, code: 'STALE_REVIEW', message: 'The request changed while you were reviewing it. Review the updated evidence before continuing.' });
      return;
    }
    busy = true;
    deps.set({ state: 'submitting', reviewId: review.review_id, decision: choice });
    let answer: DecideRuntimeCommandResult;
    try {
      answer = await decideVerifier({ workspace: current.workspace, launch_id: current.launchId, review_id: review.review_id, authorization_fingerprint: review.authorization_fingerprint, decision: choice });
    } catch (error) {
      answer = { accepted: false, code: 'HOST_ERROR', message: error instanceof Error ? error.message : String(error), launch_id: null, review_id: null, decision: null, decided_at: null };
    } finally {
      busy = false;
    }
    if (answer.accepted) deps.set({ state: 'accepted', reviewId: review.review_id, decision: choice });
    else if (answer.code === 'CONFIRMATION_DECLINED') deps.set({ state: 'declined', reviewId: review.review_id });
    else deps.set({ state: 'refused', reviewId: review.review_id, decision: choice, code: answer.code, message: answer.message });
  };
}

/** Add one page of verified evidence records to the tallies: counts per recorded kind, the highest seq, and the newest few records. Pure; the run-phase mapping reads only this. */
export function foldRecords(progress: RunProgress, raw: ReadonlyArray<Record<string, unknown>>): RunProgress {
  const records = raw.map(brief).filter((b) => Number.isFinite(b.seq));
  const kinds = { ...progress.kinds };
  for (const r of records) kinds[r.kind] = (kinds[r.kind] ?? 0) + 1;
  return { lastSeq: records.length ? Math.max(progress.lastSeq, ...records.map((r) => r.seq)) : progress.lastSeq, kinds, recent: [...progress.recent, ...records].slice(-RECENT_MAX), error: null };
}

function brief(record: Record<string, unknown>): BriefRecord {
  const text = (v: unknown) => (typeof v === 'string' ? v : null);
  const num = (v: unknown) => (typeof v === 'number' ? v : null);
  return { seq: Number(record.seq), kind: String(record.kind), unit: text(record.unit_id), attempt: num(record.attempt_number), role: text(record.role), phase: text(record.phase), at: String(record.t_wall ?? '') };
}

export function ExecutionProvider({ provider, selection, acquire, intervals = DEFAULT_INTERVALS, children }: { provider: UIProvider; selection: SelectionStore; /** The session's snapshot acquisition (the ordinary refresh path). */ acquire(workspace: string): Promise<void>; intervals?: PollIntervals; children: ReactNode }) {
  const port = provider.execution;
  const ws = useWorkspace();
  const workspace = ws.current?.path ?? null;
  const refreshWorkspaceRef = useRef(ws.refresh);
  const [goal, setGoal] = useState('');
  const [done, setDone] = useState<{ key: string; workspace: string; state: PreflightState } | null>(null);
  const [nonce, setNonce] = useState(0);
  const [starting, setStarting] = useState(false);
  const [refusal, setRefusal] = useState<StartRefusal | null>(null);
  const [run, setRun] = useState<RunView | null>(null);
  const [decision, setDecision] = useState<DecisionState>({ state: 'idle' });
  const [runtimeDecision, setRuntimeDecision] = useState<RuntimeDecisionState>({ state: 'idle' });
  const [verifierDecision, setVerifierDecision] = useState<RuntimeDecisionState>({ state: 'idle' });
  const [semanticDecision, setSemanticDecision] = useState<SemanticDecisionState>({ state: 'idle' });
  const [planDecision, setPlanDecision] = useState<PlanDecisionState>({ state: 'idle' });
  const [cancel, setCancel] = useState<CancelState>({ phase: 'idle' });
  const [recoverState, setRecoverState] = useState<RecoverState>({ running: false, note: null });
  const cancelRef = useRef(false);
  const settledRef = useRef<string | null>(null);   // the launch whose cancellation Kriya has settled: its process has ended, so it may be left even before the final records are read
  const startingRef = useRef(false);
  const runRef = useRef<RunView | null>(null);
  const acquireRef = useRef(acquire);
  useEffect(() => { runRef.current = run; acquireRef.current = acquire; refreshWorkspaceRef.current = ws.refresh; });

  // A different workspace: the goal and the preflight belonged to the previous one. (A run in progress prevents the switch; a finished run's banner is kept.)
  const previousWorkspace = useRef<string | null>(workspace);
  useEffect(() => {
    if (previousWorkspace.current === workspace) return;
    previousWorkspace.current = workspace;
    setGoal('');
    setRefusal(null);
    if (runRef.current && runRef.current.stage === 'finished') setRun(null);
  }, [workspace, port]);

  // The preflight is asked of Kriya whenever a workspace is open (and again on request) - never computed here, never cached across a refresh.
  const key = port && workspace !== null ? `${workspace}|${nonce}` : null;
  useEffect(() => {
    if (key === null || workspace === null) return undefined;
    const ac = new AbortController();
    void provider.executionPreflight(workspace, ac.signal).then((r) => {
      if (ac.signal.aborted) return;
      setDone({ key, workspace, state: r.ok ? { state: 'ready', data: r.data } : { state: 'error', error: r.error } });
    });
    return () => ac.abort();
  }, [provider, key, workspace]);
  const preflight = useMemo<PreflightState>(() => (!port ? { state: 'unavailable', reason: 'This host cannot start a run.' } : key === null ? { state: 'idle' } : done?.key === key ? done.state : done && done.workspace === workspace ? done.state : { state: 'loading' }), [port, key, done, workspace]);
  // (a re-check of the SAME folder keeps showing the last answer until Kriya's new one arrives; the host re-resolves it authoritatively at Start regardless)

  // A run this host started is still executing when the window (re)loads: follow it again instead of relying on this window's memory. The host knows its one
  // execution process; Kriya's records say everything else (a pending review included).
  useEffect(() => {
    if (!port || workspace === null) return undefined;
    let live = true;
    void port.state().then((host) => {
      if (!live || runRef.current !== null) return;
      if ((host.phase === 'starting' || host.phase === 'running') && host.launch_id !== null && host.workspace === workspace) {
        const at = performance.now();
        setRun({ launchId: host.launch_id, workspace, host, status: null, statusError: null, progress: NO_PROGRESS, stage: 'starting', outcome: null, review: null, runtimeReview: null, verifierReview: null, timing: { clickedAt: at, acknowledgedAt: at, recordSeenAt: null, terminalAt: null, refreshedAt: null } });
      }
    }).catch(() => undefined);
    return () => { live = false; };
  }, [port, workspace]);

  const refreshPreflight = useCallback(() => setNonce((n) => n + 1), []);
  const preflightStale = key !== null && done !== null && done.key !== key && done.workspace === workspace;
  const canApproveConfiguration = port?.approveConfiguration !== undefined;
  const approveConfiguration = useCallback(async (fingerprint: string): Promise<ApproveConfigurationResult> => {
    if (!port?.approveConfiguration || workspace === null) return { approved: false, outcome: null, code: 'EXECUTION_UNAVAILABLE', message: 'This host cannot record a configuration approval.', reason: null };
    let result: ApproveConfigurationResult;
    try {
      result = await port.approveConfiguration({ workspace, fingerprint });
    } catch (error) {
      result = { approved: false, outcome: null, code: 'HOST_ERROR', message: error instanceof Error ? error.message : String(error), reason: null };
    }
    refreshPreflight(); // whatever the answer, readiness is read from Kriya again
    return result;
  }, [port, workspace, refreshPreflight]);

  const canInitializeProject = port?.initializeProject !== undefined;
  const initializeProject = useCallback(async (): Promise<InitializeProjectResult> => {
    if (!port?.initializeProject || workspace === null) return { initialized: false, outcome: null, code: 'EXECUTION_UNAVAILABLE', message: 'This host cannot set a project up.', reason: null, summary: null };
    let result: InitializeProjectResult;
    try {
      result = await port.initializeProject({ workspace });
    } catch (error) {
      result = { initialized: false, outcome: null, code: 'HOST_ERROR', message: error instanceof Error ? error.message : String(error), reason: null, summary: null };
    }
    refreshPreflight(); // whatever the answer, readiness is read from Kriya again
    void refreshWorkspaceRef.current(); // the folder's own facts (it now has a configuration file)
    return result;
  }, [port, workspace, refreshPreflight]);

  const launch = useCallback(async (request: StartRunRequest) => {
    if (!port || workspace === null || startingRef.current) return;
    if (runRef.current && runRef.current.stage !== 'finished' && settledRef.current !== runRef.current.launchId) return;
    startingRef.current = true; // synchronous: a second click in the same tick never reaches the host
    setStarting(true);
    setRefusal(null);
    const clickedAt = performance.now();
    try {
      const result = await port.startRun(request);
      const acknowledgedAt = performance.now();
      if (!result.started || result.launch_id === null) {
        const r = result.refusal;
        setRefusal({ code: r?.code ?? 'HOST_ERROR', message: r?.message ?? 'The host did not start the run.', blockers: (r?.blockers ?? []) as StartRefusal['blockers'] });
        if (r?.code === 'PREFLIGHT_BLOCKED') refreshPreflight();
        return;
      }
      setCancel({ phase: 'idle' });
      setRun({ launchId: result.launch_id, workspace, host: null, status: null, statusError: null, progress: NO_PROGRESS, stage: 'starting', outcome: null, review: null, runtimeReview: null, verifierReview: null, timing: { clickedAt, acknowledgedAt, recordSeenAt: null, terminalAt: null, refreshedAt: null } });
    } catch (error) {
      setRefusal({ code: 'HOST_ERROR', message: error instanceof Error ? error.message : String(error), blockers: [] });
    } finally {
      startingRef.current = false;
      setStarting(false);
    }
  }, [port, workspace, refreshPreflight]);
  const start = useCallback(async () => { if (workspace !== null) await launch({ workspace, goal }); }, [launch, workspace, goal]);
  const [dismissedClarifications, setDismissedClarifications] = useState<ReadonlySet<string>>(new Set());
  const dismissClarification = useCallback((runId: string) => setDismissedClarifications((d) => new Set([...d, runId])), []);
  const continueClarification = useCallback(async (runId: string) => { if (workspace !== null) await launch({ workspace, continue_clarification: runId }); }, [launch, workspace]);

  // Follow the launch. One chain of timeouts per launch id; it ends the moment the outcome is durable.
  const launchId = run && run.stage !== 'finished' ? run.launchId : null;
  const runWorkspace = run?.workspace ?? null;
  useEffect(() => {
    if (!port || launchId === null || runWorkspace === null) return undefined;
    let live = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const began = performance.now();
    let errorStreak = 0;
    let pending: string | null = null; // a conclusion awaiting its confirming poll belongs to THIS launch's effect only: it cannot leak into the next launch (review P3-2)
    const tick = async () => {
      const [hostState, status] = await Promise.all([port.state().catch(() => null), provider.launchStatus(runWorkspace, launchId)]);
      if (!live) return;
      const notRecorded = !status.ok && status.error.code === 'LAUNCH_NOT_FOUND';
      const data = status.ok ? status.data : null;
      let progress = runRef.current?.progress ?? NO_PROGRESS;
      let more = false;
      const evidenceRunId = data?.launch.run?.run_id ?? null;
      if (data && evidenceRunId && data.evidence.state !== 'absent' && (data.evidence.line_count ?? 0) > progress.lastSeq) {
        const page = await provider.evidenceRecords(evidenceRunId, { fromSeq: progress.lastSeq + 1, limit: PAGE });
        if (!live) return;
        if (page.ok) {
          progress = foldRecords(progress, page.data.records as unknown as Array<Record<string, unknown>>);
          more = Boolean(page.data.next_cursor);
        } else {
          progress = { ...progress, error: `${page.error.code}: ${page.error.message}` };
        }
      }
      errorStreak = status.ok || notRecorded ? 0 : errorStreak + 1;
      let outcome = deriveOutcome(data, notRecorded, hostState, errorStreak >= UNREADABLE_POLLS && !status.ok ? `${status.error.code}` : null);
      // A conclusion drawn from silence (not sealed by the process itself) must be seen by two consecutive polls: a status read and a process-exit read that
      // straddle the process's own final write must never be taken as 'the run did not finish'.
      const uncertain = outcome !== null && (data === null || data.launch.phase !== 'ENDED');
      const signature = uncertain && outcome ? `${outcome.kind}|${hostState?.exit?.code ?? ''}|${hostState?.exit?.signal ?? ''}` : null;
      const confirmed = signature !== null && pending === signature;
      pending = uncertain ? signature : null;
      if (uncertain && !confirmed) outcome = null;
      const now = performance.now();
      setRun((prev) => {
        if (!prev || prev.launchId !== launchId) return prev;
        const stage: RunStage = outcome ? 'finished' : data && data.launch.phase === 'RUNNING' ? 'running' : 'starting';
        const review = outcome ? null : activeReview(data);
        const runtimeReview = outcome ? null : activeRuntimeCommandReview(data);
        const verifierReview = outcome ? null : activeVerifierRepairReview(data);
        const semanticReview = outcome ? null : activeVerifierSemanticReview(data);
        const planReview = outcome ? null : activePlanReview(data);
        return {
          ...prev, host: hostState ?? prev.host, status: data ?? prev.status, progress, stage, outcome, review, runtimeReview, verifierReview, semanticReview, planReview,
          statusError: status.ok || notRecorded ? null : status.error,
          timing: { ...prev.timing, recordSeenAt: prev.timing.recordSeenAt ?? (data ? now : null), terminalAt: outcome ? now : null },
        };
      });
      if (outcome) {
        // The outcome is durable: refresh the cockpit through the ordinary snapshot path, then show the finished run if the process sealed its trace id.
        setNonce((n) => n + 1); // the run changed what the folder is (recovery state, history): ask Kriya for the preflight again
        // Not tied to this effect's lifetime: the state change above re-runs the effect (its cleanup marks it not live), but the refresh must still finish.
        void (async () => {
          void refreshWorkspaceRef.current(); // the folder's own facts (.kriya, trace database, Git state) changed during the run
          await acquireRef.current(runWorkspace);
          if (outcome.traceRunId) selection.dispatch({ type: 'selectRun', runId: outcome.traceRunId });
          setRun((prev) => (prev && prev.launchId === launchId ? { ...prev, timing: { ...prev.timing, refreshedAt: performance.now() } } : prev));
        })();
        return;
      }
      const hidden = typeof document !== 'undefined' && document.hidden;
      const delay = more || pending !== null ? Math.min(intervals.visibleMs, 250) : hidden ? intervals.hiddenMs : now - began > intervals.slowAfterMs ? intervals.slowMs : intervals.visibleMs;
      timer = setTimeout(() => { void tick(); }, delay);
    };
    void tick();
    return () => { live = false; if (timer) clearTimeout(timer); };
  }, [port, provider, launchId, runWorkspace, selection, intervals.hiddenMs, intervals.slowMs, intervals.slowAfterMs, intervals.visibleMs]);

  // Native notifications: only for the three moments a person who left Kriya in the background must come back for, and only from Kriya's DURABLE state (a pending
  // review in a live launch; a recorded outcome) - never from a process event. Each (kind, launch, review) is asked once; the host decides whether to show it.
  const notifiedRef = useRef(new Set<string>());
  useEffect(() => {
    const ask = port?.notify;
    if (!ask || !run) return;
    const event = notificationFor(run);
    if (!event) return;
    if (notifiedRef.current.has(event.key)) return;
    notifiedRef.current.add(event.key);
    void ask({ kind: event.kind, launch_id: run.launchId }).catch(() => undefined); // a notification that cannot be shown changes nothing about the run
  }, [port, run]);

  const deciderRef = useRef<ReturnType<typeof createDecider> | null>(null);
  useEffect(() => { deciderRef.current = port ? createDecider({ port, run: () => runRef.current, set: setDecision }) : null; }, [port]);
  const decide = useCallback(async (choice: 'approve' | 'reject', displayedReviewId: string, displayedDigest: string) => { await deciderRef.current?.(choice, displayedReviewId, displayedDigest); }, []);
  const runtimeDeciderRef = useRef<ReturnType<typeof createRuntimeCommandDecider> | null>(null);
  useEffect(() => { runtimeDeciderRef.current = port ? createRuntimeCommandDecider({ port, run: () => runRef.current, set: setRuntimeDecision }) : null; }, [port]);
  const decideRuntimeCommand = useCallback(async (choice: 'approve' | 'reject', displayedReviewId: string, displayedFingerprint: string) => { await runtimeDeciderRef.current?.(choice, displayedReviewId, displayedFingerprint); }, []);
  const canDecideRuntimeCommand = typeof port?.decideRuntimeCommand === 'function';
  const verifierDeciderRef = useRef<ReturnType<typeof createVerifierRepairDecider> | null>(null);
  useEffect(() => { verifierDeciderRef.current = port ? createVerifierRepairDecider({ port, run: () => runRef.current, set: setVerifierDecision }) : null; }, [port]);
  const decideVerifierRepair = useCallback(async (choice: 'approve' | 'reject', displayedReviewId: string, displayedFingerprint: string) => { await verifierDeciderRef.current?.(choice, displayedReviewId, displayedFingerprint); }, []);
  const canDecideVerifierRepair = typeof port?.decideVerifierRepair === 'function';
  const semanticDeciderRef = useRef<ReturnType<typeof createVerifierSemanticDecider> | null>(null);
  useEffect(() => { semanticDeciderRef.current = port ? createVerifierSemanticDecider({ port, run: () => runRef.current, set: setSemanticDecision }) : null; }, [port]);
  const decideVerifierSemantic = useCallback(async (choice: VerifierSemanticWord, displayedReviewId: string, displayedFingerprint: string, rationale?: string) => { await semanticDeciderRef.current?.(choice, displayedReviewId, displayedFingerprint, rationale); }, []);
  const canDecideVerifierSemantic = typeof port?.decideVerifierSemantic === 'function';
  const planDeciderRef = useRef<ReturnType<typeof createPlanReviewDecider> | null>(null);
  useEffect(() => { planDeciderRef.current = port ? createPlanReviewDecider({ port, run: () => runRef.current, set: setPlanDecision }) : null; }, [port]);
  const decidePlanReview = useCallback(async (choice: PlanReviewWord, displayedReviewId: string, displayedFingerprint: string, corrections?: string, planCorrections?: string) => { await planDeciderRef.current?.(choice, displayedReviewId, displayedFingerprint, corrections, planCorrections); }, []);
  const canDecidePlanReview = typeof port?.decidePlanReview === 'function';

  const dismiss = useCallback(() => { setCancel((c) => (c.phase === 'cancelling' ? c : { phase: 'idle' })); setRun((prev) => (prev && prev.stage === 'finished' ? null : prev)); }, []);
  // NEW GOAL = a blank composer; RUN AGAIN = the same goal (B3). Both only act on a FINISHED run: a run in progress is never discarded by either.
  const newGoal = useCallback(() => {
    if (runRef.current && runRef.current.stage !== 'finished' && settledRef.current !== runRef.current.launchId) return;
    setGoal('');
    setRefusal(null);
    setCancel({ phase: 'idle' });
    setRun(null);
  }, []);
  const readFolderAfterCancel = useCallback(async (folder: string): Promise<FolderAfterCancel> => {
    let last = 'the recovery status could not be read';
    for (let i = 0; i < CANCEL_SETTLE_READS; i += 1) {
      const read = await provider.workspaceStatus(folder);
      if (!read.ok) return { kind: 'unconfirmed', reason: read.error.message || last };
      const status = read.data.status;
      if (typeof status !== 'string') return { kind: 'unconfirmed', reason: 'Kriya gave no recovery status' };
      if (status === 'CLEAN') return { kind: 'clean' };
      if (status !== 'RUN_ACTIVE') return { kind: 'recovery', status };
      last = 'Kriya still reports a run in progress';
      await new Promise((resolve) => setTimeout(resolve, Math.max(5, Math.round(intervals.visibleMs / 2))));
    }
    return { kind: 'unconfirmed', reason: last };
  }, [provider, intervals.visibleMs]);
  const cancelRun = useCallback(async () => {
    const current = runRef.current;
    if (!port?.cancelRun || !current || current.stage === 'finished' || cancelRef.current) return;
    cancelRef.current = true;
    setCancel({ phase: 'cancelling', launchId: current.launchId });
    try {
      let result: { cancelled: boolean; reason: string | null };
      try { result = await port.cancelRun(); } catch { result = { cancelled: false, reason: 'the host could not cancel the run' }; }
      if (!result.cancelled) { setCancel({ phase: 'idle' }); return; }          // nothing was stopped (the run had just ended): the ordinary outcome follows
      const folder = await readFolderAfterCancel(current.workspace);
      settledRef.current = current.launchId;
      setCancel({ phase: 'settled', launchId: current.launchId, folder });
      setNonce((n) => n + 1);                                                    // readiness is read from Kriya again
    } finally {
      cancelRef.current = false;
    }
  }, [port, readFolderAfterCancel]);
  const recoverProject = useCallback(async () => {
    const desktop = provider.desktop;
    if (!desktop?.recoverWorkspace) return;
    setRecoverState({ running: true, note: null });
    let result;
    try { result = await desktop.recoverWorkspace(); } catch { result = { recovered: false, status: null, code: 'HOST_ERROR', message: 'recovery could not be started', errors: [] as string[] }; }
    const folder = workspace === null ? null : await readFolderAfterCancel(workspace);
    const note: string | null = result.code === 'CONFIRMATION_DECLINED' ? 'Recovery was not confirmed; nothing was changed.' : result.code ? (result.message ?? 'Recovery could not be run.') : result.errors.length ? `Kriya reported: ${result.errors.join('; ')}` : null;
    setRecoverState({ running: false, note });
    setCancel((c) => (c.phase === 'settled' && folder ? { ...c, folder } : c));
    setNonce((n) => n + 1);
  }, [provider, workspace, readFolderAfterCancel]);
  const rerun = useCallback(() => {
    if (runRef.current && runRef.current.stage !== 'finished' && settledRef.current !== runRef.current.launchId) return;
    setCancel({ phase: 'idle' });
    setRun(null);          // the composer is what shows a refusal, so the finished card is replaced first; start() runs with the goal still in the box
    void start();
  }, [start]);
  const runAgain = useCallback(() => {
    if (runRef.current && runRef.current.stage !== 'finished' && settledRef.current !== runRef.current.launchId) return;
    setRefusal(null);
    setCancel({ phase: 'idle' });
    setRun(null);
  }, []);
  const locked = starting || cancel.phase === 'cancelling' || (run !== null && run.stage !== 'finished');
  // A decision belongs to the review it was taken on: a new review (a retry produced a new candidate) starts with no decision.
  // A runtime decision belongs to the review it was taken on: a new review starts with none.
  const shownRuntimeDecision = useMemo<RuntimeDecisionState>(() => (runtimeDecision.state === 'idle' || (run?.runtimeReview && runtimeDecision.reviewId !== run.runtimeReview.review_id) ? { state: 'idle' } : runtimeDecision), [runtimeDecision, run]);
  const shownDecision = useMemo<DecisionState>(() => (decision.state === 'idle' || (run?.review && decision.reviewId !== run.review.review_id) ? { state: 'idle' } : decision), [decision, run]);
  const shownVerifierDecision = useMemo<RuntimeDecisionState>(() => (verifierDecision.state === 'idle' || (run?.verifierReview && verifierDecision.reviewId !== run.verifierReview.review_id) ? { state: 'idle' } : verifierDecision), [verifierDecision, run]);
  const shownSemanticDecision = useMemo<SemanticDecisionState>(() => (semanticDecision.state === 'idle' || (run?.semanticReview && semanticDecision.reviewId !== run.semanticReview.review_id) ? { state: 'idle' } : semanticDecision), [semanticDecision, run]);
  const shownPlanDecision = useMemo<PlanDecisionState>(() => (planDecision.state === 'idle' || (run?.planReview && planDecision.reviewId !== run.planReview.review_id) ? { state: 'idle' } : planDecision), [planDecision, run]);
  const value = useMemo<ExecutionApi>(() => ({ canDecidePlanReview, planDecision: shownPlanDecision, decidePlanReview, canDecideVerifierSemantic, semanticDecision: shownSemanticDecision, decideVerifierSemantic, available: port !== null, goal, setGoal, preflight, refreshPreflight, preflightStale, canApproveConfiguration, approveConfiguration, canInitializeProject, initializeProject, starting, refusal, start, run, locked, dismiss, newGoal, runAgain, rerun, continueClarification, dismissedClarifications, dismissClarification, canCancel: Boolean(port?.cancelRun) && run !== null && run.stage !== 'finished' && cancel.phase === 'idle', cancelState: cancel, cancelRun, canRecover: typeof provider.desktop?.recoverWorkspace === 'function', recoverProject, recoverState, decision: shownDecision, decide, canDecideRuntimeCommand, runtimeDecision: shownRuntimeDecision, decideRuntimeCommand, canDecideVerifierRepair, verifierDecision: shownVerifierDecision, decideVerifierRepair }),
    [canDecidePlanReview, shownPlanDecision, decidePlanReview, canDecideVerifierSemantic, shownSemanticDecision, decideVerifierSemantic, port, goal, preflight, refreshPreflight, preflightStale, canApproveConfiguration, approveConfiguration, canInitializeProject, initializeProject, starting, refusal, start, run, locked, dismiss, newGoal, runAgain, rerun, continueClarification, dismissedClarifications, dismissClarification, cancel, cancelRun, recoverProject, recoverState, provider, shownDecision, decide, canDecideRuntimeCommand, shownRuntimeDecision, decideRuntimeCommand, canDecideVerifierRepair, shownVerifierDecision, decideVerifierRepair]);
  return <ExecutionContext.Provider value={value}>{children}</ExecutionContext.Provider>;
}

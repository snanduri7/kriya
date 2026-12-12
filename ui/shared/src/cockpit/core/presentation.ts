/**
 * The presentation layer: pure functions from AUTHORITATIVE facts (what Kriya recorded) to user meaning. Components render what is returned here; they do not translate.
 *
 * Rules this file keeps (PRODUCT-UX-COMPLETION):
 *  - It adds no fact. A statement appears only when the recorded fact behind it exists; an unknown gate or event is never mapped by guess - it stays in the technical layer.
 *  - It never reads prompt text. The run title is the backend's `display_goal` (the original request, resolved from structured fields); when that is absent the title is the
 *    neutral "Engineering task", never a substring of a compiled prompt.
 *  - Mechanism names (gate types, record kinds, digests, sequence numbers) are not produced for the primary surface; the technical layer keeps the exact names.
 */
import type { RunEvent, RunSummary } from '../../model/kup';
import type { GateFact } from './runFacts';

// ------------------------------------------------------------------ the run title

/** The title shown for a run: the first line of the ORIGINAL request, bounded; the neutral fallback when Kriya has no authoritative request for the row. */
export const NEUTRAL_TITLE = 'Engineering task';
export function goalTitle(displayGoal: string | null | undefined, max = 90): string {
  const text = (displayGoal ?? '').trim();
  if (text === '') return NEUTRAL_TITLE;
  const firstLine = (text.split('\n').find((l) => l.trim() !== '') ?? text).trim().replace(/\s+/g, ' ');
  return firstLine.length > max ? `${firstLine.slice(0, max - 1).trimEnd()}…` : firstLine;
}

export function formatDuration(seconds: number | null | undefined): string | null {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) return null;
  const s = Math.round(seconds);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  return m < 60 ? `${m}m ${String(s % 60).padStart(2, '0')}s` : `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m`;
}

// ------------------------------------------------------------------ history card

/** S6 (C-02): the backend's status of a run whose change IS applied while a requirement is still open (kriya/control/run_coordinator.py RESULT_STATUS_APPLIED_REQUIREMENTS_OPEN on the history row; the RunRecord's
 * terminal status is APPLIED_REQUIREMENTS_OPEN). The desktop only words it: it is never success, and it is not "not recorded" - the record says exactly this. */
export const APPLIED_REQUIREMENTS_OPEN_STATUS = 'applied_requirements_open';
export const APPLIED_REQUIREMENTS_OPEN_TERMINAL_STATUS = 'APPLIED_REQUIREMENTS_OPEN';
export const APPLIED_REQUIREMENTS_OPEN_LABEL = 'Applied, requirements open';
/** The two words the backend's row writers record for a run that failed: the direct pipeline writes 'failure', the enforce controller's own row writes 'failed' (kriya/control/run_coordinator.py
 * _reconcile_trace_rows keeps each writer's word). Both are the recorded failure; neither is "not recorded". */
export function isRecordedFailure(status: string | null | undefined): boolean {
  return status === 'failure' || status === 'failed';
}
/** The words of a recorded run status that is not success (success is worded by the requirement truth). A display mapping of the recorded value, nothing is decided here. */
export function recordedStatusLabel(status: string | null | undefined): string {
  return isRecordedFailure(status) ? 'Failed' : status === 'in_progress' ? 'Unfinished' : status === APPLIED_REQUIREMENTS_OPEN_STATUS ? APPLIED_REQUIREMENTS_OPEN_LABEL : 'Status not recorded';
}

export type CardStatus = 'success' | 'failure' | 'unfinished' | 'applied_open' | 'unknown';
export interface RunCard {
  title: string;
  /** How a completed run's card is marked: ok (ordinary), warn (applied, verification incomplete) or bad (a requirement is contradicted). Always ok for a run that did not succeed (the status words carry that). */
  tone: 'ok' | 'warn' | 'bad';
  /** true when the title is the original request; false for the neutral fallback (the UI may then say where to look). */
  titleIsRequest: boolean;
  status: CardStatus;
  statusLabel: string;
  duration: string | null;
  /** How many files the trace row lists as modified; null when the row lists none or the field is absent. */
  filesChanged: number | null;
  /** "YYYY-MM-DD HH:MM" exactly as stored (no timezone is implied), or null. */
  when: string | null;
}

export function runCard(run: Pick<RunSummary, 'display_goal' | 'status' | 'duration_sec' | 'files_modified' | 'timestamp' | 'requirement_truth'>): RunCard {
  const status: CardStatus = run.status === 'success' ? 'success' : isRecordedFailure(run.status) ? 'failure' : run.status === 'in_progress' ? 'unfinished' : run.status === APPLIED_REQUIREMENTS_OPEN_STATUS ? 'applied_open' : 'unknown';
  const files = typeof run.files_modified === 'string' ? run.files_modified.split(',').map((f) => f.trim()).filter(Boolean) : [];
  const title = goalTitle(run.display_goal);
  // A completed run is worded by the backend's requirement truth projected on the list (kriya/application/history.py); a run that recorded none is neutral 'Completed', never 'verified'.
  const completed = requirementTruthWords(parseRequirementTruth(run.requirement_truth));
  return {
    title, titleIsRequest: title !== NEUTRAL_TITLE, status, tone: status === 'success' ? completed.tone : status === 'applied_open' ? 'warn' : 'ok',
    statusLabel: status === 'success' ? completed.heading : recordedStatusLabel(run.status),
    duration: formatDuration(run.duration_sec), filesChanged: files.length === 0 ? null : files.length,
    when: typeof run.timestamp === 'string' && run.timestamp.trim() !== '' ? run.timestamp.slice(0, 16).replace('T', ' ') : null,
  };
}

// ------------------------------------------------------------------ verification, in meaning

export type GroupId = 'build' | 'tests' | 'runtime' | 'behavior' | 'safety';
export type GroupStatus = 'passed' | 'failed' | 'unknown';
export interface VerificationLine { text: string; status: GroupStatus; /** The exact recorded gate types behind this line (technical layer). */ gates: string[]; /** Which line of the closed table this is (build, tests, runtime, planned, behavior, preserved, safety); absent on the free-standing lines. */ line?: string }
export interface VerificationGroup { id: GroupId; title: string; status: GroupStatus; lines: VerificationLine[] }

/** Recorded gate type -> the meaning group and the line it supports. A gate type NOT listed here is never shown in the groups: it stays under Technical verification. */
const MAPPING: Record<string, { group: GroupId; line: string }> = {
  compile: { group: 'build', line: 'build' },
  // The runtime check records its process facts (`runtime_verification`, a validator result) and the workflow's outcome (`run_verification`, which the grading model also speaks to). The line passes only
  // when EVERY recorded side passed: the grader can withhold a pass, never create one.
  runtime_verification: { group: 'runtime', line: 'runtime' }, run_verification: { group: 'runtime', line: 'runtime' }, run_verification_hung: { group: 'runtime', line: 'runtime' },
  test: { group: 'tests', line: 'tests' }, tests: { group: 'tests', line: 'tests' }, targeted_test: { group: 'tests', line: 'tests' }, regression_test: { group: 'tests', line: 'tests' },
  // `goal_spec_compliance` is a PER-UNIT model judgment about one planned step's files; it is never the whole goal's verdict. Only `original_requirements` - recorded by the terminal gate over the
  // ORIGINAL request, after every unit - may say the requested behavior was verified.
  goal_spec_compliance: { group: 'behavior', line: 'planned' }, original_requirements: { group: 'behavior', line: 'behavior' },
  preserved_references: { group: 'safety', line: 'preserved' },
  static_analysis: { group: 'safety', line: 'safety' }, semantic_safety: { group: 'safety', line: 'safety' }, stack_contract: { group: 'safety', line: 'safety' },
};
const GROUP_ORDER: GroupId[] = ['build', 'tests', 'runtime', 'behavior', 'safety'];
const GROUP_TITLE: Record<GroupId, string> = { build: 'Build', tests: 'Tests', runtime: 'Runtime verification', behavior: 'Requested behavior', safety: 'Regression and safety' };
const LINE_ORDER = ['build', 'tests', 'runtime', 'planned', 'behavior', 'preserved', 'safety'];

/** The recorded test count behind a tests line, when the recorder persisted one. Zero cases is NOT a pass: nothing was verified by tests. */
const countedTests = (gates: readonly GateFact[]) => gates.find((g) => g.tests !== null)?.tests ?? null;

function status(gates: readonly GateFact[]): GroupStatus {
  if (gates.some((g) => g.passed === false)) return 'failed';
  return gates.length > 0 && gates.every((g) => g.passed === true) ? 'passed' : 'unknown';
}

function lineText(line: string, s: GroupStatus, gates: readonly GateFact[]): string {
  if (line === 'build') return s === 'passed' ? 'Build passed' : s === 'failed' ? 'Build failed' : 'Build: no result recorded';
  if (line === 'tests') {
    const counted = countedTests(gates);
    if (s !== 'failed' && counted !== null && counted.cases === 0) return 'No tests ran for this change';
    const detail = counted === null ? '' : counted.passed !== null ? `${counted.passed} / ${counted.cases} tests` : `${counted.cases} test${counted.cases === 1 ? '' : 's'}`;
    if (s === 'passed') return counted === null ? 'Tests passed' : counted.passed !== null ? `${detail} passed` : `Tests passed (${detail})`;
    return s === 'failed' ? (counted !== null && counted.passed !== null ? `Tests failed (${detail} passed)` : 'Tests failed') : 'Tests: no result recorded';
  }
  if (line === 'runtime') return s === 'passed' ? 'Runtime verification passed' : s === 'failed' ? 'Runtime verification failed' : 'Runtime verification: no result recorded';
  if (line === 'planned') return s === 'passed' ? 'Matches the planned change' : s === 'failed' ? 'Does not match the planned change' : 'Planned change: no result recorded';
  if (line === 'behavior') return s === 'passed' ? (gates.some((g) => g.type === 'original_requirements' && g.requirementsVerified === true) ? 'Requested behavior verified' : 'No unmet requirement recorded (not every requirement was independently verified)') : s === 'failed' ? 'Requested behavior not verified' : 'Requested behavior: no result recorded';
  if (line === 'preserved') return s === 'passed' ? 'Existing behavior preserved' : s === 'failed' ? 'Existing behavior not preserved' : 'Existing behavior: no result recorded';
  return s === 'passed' ? 'Safety checks passed' : s === 'failed' ? 'Safety checks failed' : 'Safety checks: no result recorded';
}

/** The recorded gates grouped by meaning. `technical` lists EVERY recorded gate with its exact type (nothing is dropped); `unmapped` are the ones no group covers. */
export function verificationGroups(gates: readonly GateFact[]): { groups: VerificationGroup[]; technical: GateFact[]; unmapped: GateFact[] } {
  const byLine = new Map<string, { group: GroupId; gates: GateFact[] }>();
  const unmapped: GateFact[] = [];
  for (const gate of gates) {
    const m = MAPPING[gate.type];
    if (!m) { unmapped.push(gate); continue; }
    const entry = byLine.get(m.line) ?? { group: m.group, gates: [] };
    entry.gates.push(gate);
    byLine.set(m.line, entry);
  }
  const groups: VerificationGroup[] = [];
  for (const id of GROUP_ORDER) {
    const lines: VerificationLine[] = LINE_ORDER.filter((l) => byLine.get(l)?.group === id).map((l) => {
      const entry = byLine.get(l)!;
      const noTestsRan = l === 'tests' && countedTests(entry.gates)?.cases === 0;
      // a passed run-level requirements gate that did not positively verify every requirement is not a "verified" claim (independent review B4)
      const notFullyVerified = l === 'behavior' && status(entry.gates) === 'passed' && !entry.gates.some((g) => g.type === 'original_requirements' && g.requirementsVerified === true);
      const s = (noTestsRan || notFullyVerified) && status(entry.gates) !== 'failed' ? 'unknown' : status(entry.gates);
      return { text: lineText(l, status(entry.gates), entry.gates), status: s, gates: entry.gates.map((g) => g.type), line: l };
    });
    if (lines.length === 0) continue;
    groups.push({ id, title: GROUP_TITLE[id], status: lines.some((l) => l.status === 'failed') ? 'failed' : lines.every((l) => l.status === 'passed') ? 'passed' : 'unknown', lines });
  }
  return { groups, technical: [...gates], unmapped };
}

// ------------------------------------------------------------------ engineering evidence vs. the formal requirement ledger

/** The ledger-related statements are kept out of the primary result list. "What demonstrably happened" (build, tests, runtime, the application's output, the commit) answers whether the application
 * worked; "which natural-language requirements has Kriya's formal ledger independently closed" is a different question (REQ-LEDGER-RUNTIME-CLOSURE-001), answered under its own disclosure. The two are
 * never merged and neither is derived from the other: a pending ledger does not demote a passed build, and a passed build does not close the ledger. */
export interface FormalRequirementStatus {
  headline: string;
  explanation: string;
  /** Statements that are not engineering evidence: the model's own assessment of the planned change, and a run-level requirements gate that did not positively verify every requirement. */
  notes: VerificationLine[];
}

/** The verification lines of the primary result: build, tests, runtime verification, safety - and "Requested behavior verified" ONLY when a recorded run-level verification says so (or a failure of it). */
export function primaryVerification(gates: readonly GateFact[]): VerificationLine[] {
  return verificationGroups(gates).groups.flatMap((g) => g.lines).filter((l) => !isFormalLine(l));
}
// a FAILED planned-change check is a failure the person must see: only a passing/unknown model assessment moves under the ledger
const isFormalLine = (l: VerificationLine): boolean => (l.line === 'planned' && l.status !== 'failed') || (l.line === 'behavior' && l.status === 'unknown');

/** The formal requirement status of a run that has verification results. null when there is nothing to qualify (no results), when a recorded run-level requirements verification positively verified
 * every requirement (its own wording is then in the primary list), or when that verification FAILED (the primary list already says "Requested behavior not verified"). */
export function formalRequirementStatus(gates: readonly GateFact[]): FormalRequirementStatus | null {
  if (gates.length === 0) return null;
  const run = gates.filter((g) => g.type === 'original_requirements');
  if (run.some((g) => g.passed === false || g.requirementsVerified === true)) return null;
  const lines = verificationGroups(gates).groups.flatMap((g) => g.lines);
  const primary = lines.filter((l) => !isFormalLine(l));
  const allPassed = primary.length > 0 && primary.every((l) => l.status === 'passed');
  return {
    headline: 'Requirement ledger: not fully verified',
    explanation: `${allPassed ? 'Kriya has direct evidence for the checks above. ' : ''}Some natural-language requirements of your request have not been independently closed by Kriya's formal requirement ledger.${allPassed ? ' This is separate from those checks and does not mean anything failed.' : ''}`,
    notes: lines.filter(isFormalLine),
  };
}

/** The recorded checks in one sentence for a compact place (the approval screen, history): only groups with a recorded result, nothing counted that was not recorded. */
export function verificationSummary(gates: readonly GateFact[]): VerificationLine[] {
  return verificationGroups(gates).groups.flatMap((g) => g.lines);
}

/** What a run waiting on a person's decision can honestly say about the WHOLE goal: nothing is verified yet - the run is mid-flight and continues after the decision. Never derived from a
 * per-unit judgment, and shown on every approval screen (an approval is by definition not the end of the run). */
export const OVERALL_GOAL_PENDING: VerificationLine = { text: 'Overall goal: not verified yet - Kriya continues after your decision', status: 'unknown', gates: [] };

/** The verification lines for a decision taken MID-RUN: the checks of the current change, then the explicit overall-goal line. */
export function currentChangeVerification(gates: readonly GateFact[]): VerificationLine[] {
  return [...verificationSummary(gates), OVERALL_GOAL_PENDING];
}

// ------------------------------------------------------------------ the current run, in words

/** "Current activity": one plain sentence per user-facing state. It restates the STATE the records support; it adds no detail the records do not carry. */
export function activityText(state: string, terminalActivity: 'verifying' | 'applying' | null, verifyingApplication = false): string | null {
  // The terminal stage is the run record's lifecycle state (runPhase), never "a review was approved": an approval says nothing about what runs next.
  if (terminalActivity === 'verifying') return 'Running the final checks on the complete change…';
  if (terminalActivity === 'applying') return 'Applying the verified change to your project…';
  if (verifyingApplication) return 'Running the commands you approved in an isolated worktree and checking what they print…';
  switch (state) {
    case 'STARTING': return 'Starting the run…';
    case 'PLANNING': return 'Planning the change…';
    case 'EDITING': return 'Creating or changing files…';
    case 'REPAIRING': return 'Trying again after the last version did not pass its checks…';
    case 'VALIDATING': return 'Running the build, tests and checks…';
    case 'WAITING_FOR_APPROVAL': return 'Waiting for your decision…';
    default: return null;      // the records do not say what it is doing: the line is omitted, never a placeholder
  }
}

// ------------------------------------------------------------------ what changed, in words

export interface ChangedFile { path: string; additions: number | null; deletions: number | null; changeType: 'added' | 'deleted' | 'modified' | null }
/** "3 files created" / "1 file changed" - derived only from the recorded change types; when they are not recorded the neutral "changed" is used. */
export function changeSummary(files: readonly ChangedFile[]): string {
  const n = files.length;
  const noun = `${n} file${n === 1 ? '' : 's'}`;
  if (n === 0) return 'No file change is recorded';
  if (files.every((f) => f.changeType === 'added')) return `${noun} created`;
  if (files.every((f) => f.changeType === 'deleted')) return `${noun} removed`;
  return `${noun} changed`;
}

// ------------------------------------------------------------------ the human timeline

export interface TimelineEntry { at: number; time: string; text: string; kind: 'info' | 'ok' | 'bad' }
const details = (e: RunEvent): Record<string, unknown> => (e.details !== null && typeof e.details === 'object' && !Array.isArray(e.details) ? (e.details as Record<string, unknown>) : {});
/** Local "HH:MM" of a recorded epoch-seconds timestamp (presentation only). */
export const eventClock = (epochSeconds: number): string => new Date(epochSeconds * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });

/**
 * The normal-layer timeline: a deterministic mapping from Kriya's recorded RUN EVENTS to a few plain sentences. Only the kinds listed here appear; every other kind (egress,
 * model identity, prompt composition, validation baselines, ...) stays in the technical timeline. Nothing is invented: no "plan created" line exists because no run event
 * records one; the end line comes from the trace row's own status and is placed at the time of the last recorded event.
 */
export function humanTimeline(events: readonly RunEvent[], status: string | null | undefined): TimelineEntry[] {
  const ordered = events.filter((e) => typeof e.created_at === 'number' && Number.isFinite(e.created_at)).sort((a, b) => a.created_at - b.created_at);
  if (ordered.length === 0) return [];
  const out: TimelineEntry[] = [];
  const add = (e: RunEvent, text: string, kind: TimelineEntry['kind'] = 'info') => out.push({ at: e.created_at, time: eventClock(e.created_at), text, kind });
  add(ordered[0]!, 'Run started');
  for (const e of ordered) {
    const d = details(e);
    switch (e.kind) {
      case 'attempt.started': add(e, (e.attempt ?? 1) > 1 ? 'Started another try' : 'Started working on the change'); break;
      case 'generation.completed': { const n = typeof d.file_count === 'number' ? d.file_count : null; add(e, n === null ? 'Change prepared' : `Change prepared (${n} file${n === 1 ? '' : 's'})`); break; }
      case 'candidate_gates.passed': add(e, d.passed === true ? 'Checks passed on the proposed change' : 'Checks failed on the proposed change', d.passed === true ? 'ok' : 'bad'); break;
      case 'approval.decision': add(e, d.outcome === 'approved' ? 'Change approved' : d.outcome === 'rejected' ? 'Change rejected' : 'Approval decision recorded', d.outcome === 'approved' ? 'ok' : d.outcome === 'rejected' ? 'bad' : 'info'); break;
      case 'terminal_regression.passed': add(e, d.passed === true ? 'Final verification passed' : 'Final verification failed', d.passed === true ? 'ok' : 'bad'); break;
      case 'attempt.passed': if (d.applied === true) add(e, 'Change applied to your folder', 'ok'); break;
      default: break;
    }
  }
  const last = ordered[ordered.length - 1]!;
  if (status === 'success') { const closing = requirementTruthWords(requirementTruthFromEvents(events)); add(last, closing.heading, closing.tone === 'ok' ? 'ok' : 'info'); }
  else if (status === 'failure') add(last, 'Run failed', 'bad');
  return out;
}

// ------------------------------------------------------------------ "why should I trust this result?"

export type TrustState = 'ok' | 'bad' | 'unknown';
export interface TrustItem { category: 'Goal' | 'Change' | 'Build' | 'Tests' | 'Runtime' | 'Behavior' | 'Safety' | 'Approval' | 'Final result'; text: string; state: TrustState }
export interface TrustInput {
  displayGoal: string | null;
  filesChanged: number | null;
  gates: readonly GateFact[];
  /** The recorded `approval.decision` outcome of the run, when there was one. */
  approval: 'approved' | 'rejected' | null;
  /** The evidence store's verification result (VERIFIED, ...) and whether it is sealed; null when no store was read. */
  evidence: { status: string | null; sealed: boolean | null } | null;
}

/** The user layer of evidence: eight categories, each a statement a recorded fact supports. A category with no recorded fact says so (unknown); it is never ticked. */
export function userEvidence(input: TrustInput): TrustItem[] {
  const items: TrustItem[] = [];
  items.push(input.displayGoal !== null && input.displayGoal.trim() !== '' ? { category: 'Goal', text: 'Original request recorded', state: 'ok' } : { category: 'Goal', text: 'The original request is not recorded for this run', state: 'unknown' });
  items.push(input.filesChanged !== null && input.filesChanged > 0 ? { category: 'Change', text: `${input.filesChanged} file${input.filesChanged === 1 ? '' : 's'} changed`, state: 'ok' } : { category: 'Change', text: 'No file change is recorded', state: 'unknown' });
  const { groups } = verificationGroups(input.gates);
  const category = { build: 'Build', tests: 'Tests', runtime: 'Runtime', behavior: 'Behavior', safety: 'Safety' } as const;
  for (const group of groups) for (const line of group.lines) items.push({ category: category[group.id], text: line.text, state: line.status === 'passed' ? 'ok' : line.status === 'failed' ? 'bad' : 'unknown' });
  const formal = groups.length > 0 ? formalRequirementStatus(input.gates) : null;
  if (formal) items.push({ category: 'Behavior', text: formal.headline, state: 'unknown' });
  if (input.approval === 'approved') items.push({ category: 'Approval', text: 'You approved the proposed change', state: 'ok' });
  else if (input.approval === 'rejected') items.push({ category: 'Approval', text: 'You rejected the proposed change', state: 'bad' });
  const e = input.evidence;
  items.push(e && e.status === 'VERIFIED' && e.sealed === true ? { category: 'Final result', text: 'Evidence integrity verified', state: 'ok' }
    : e ? { category: 'Final result', text: `Evidence integrity: ${e.status ?? 'not verified'}${e.sealed === false ? ' (not sealed)' : ''}`, state: e.status === 'VERIFIED' ? 'unknown' : 'bad' }
    : { category: 'Final result', text: 'No evidence store was read for this run', state: 'unknown' });
  return items;
}

// ------------------------------------------------------------------ a run that did not complete, in words

/** Plain-language words for the reasons runtime verification could not even start (Kriya's own closed table: kriya/kup/application_outcome.py BLOCKED_REASON_CODES). The raw code is shown only
 * under the technical reason. A code this table does not know gets NO sentence here - never a guess. */
export interface RuntimeStopWords { title: string; body: string; note: string }
const RUNTIME_STOP_WORDS: Record<string, RuntimeStopWords> = {
  MANAGED_SERVICE_APPROVAL_UNSUPPORTED: {
    title: 'Runtime verification could not continue',
    body: 'This goal requires Kriya to start a long-running service. This desktop version does not yet support approval for managed-service execution.',
    note: 'No service was started.',
  },
  REQUIRED_RUNTIME_VERIFICATION_DECLINED: {
    title: 'Runtime verification was not allowed',
    body: 'This goal needs Kriya to run the application to verify it, and the commands were not allowed.',
    note: 'Nothing was run.',
  },
  REQUIRED_RUNTIME_VERIFICATION_DISABLED: {
    title: 'Runtime verification is turned off',
    body: 'This goal needs Kriya to run the application to verify it, but running verification commands is turned off for this project.',
    note: 'Nothing was run.',
  },
};
export const runtimeStopWords = (code: string | null | undefined): RuntimeStopWords | null => (code && Object.prototype.hasOwnProperty.call(RUNTIME_STOP_WORDS, code) ? RUNTIME_STOP_WORDS[code]! : null);

/**
 * A run Kriya refused to START because the repository layer could not tell which files belong to the project (`membership_authority.unavailable`; kriya/repository/bound_tree.py). Only the repository
 * layer's own reason code, recorded on the run event, selects the words, and the blocking entry NAMES are the ones the backend recorded (bounded there; shown bounded here). Nothing is parsed from text.
 */
/** The typed membership stop on a launch record's `ended` section (additive field written by the backend: the repository layer's reason code and the bounded entry NAMES). null when absent or malformed. */
export interface MembershipStop { code: string; paths: string[] }
export function membershipStopOf(ended: unknown): MembershipStop | null {
  const stop = typeof ended === 'object' && ended !== null ? (ended as { membership_authority?: unknown }).membership_authority : undefined;
  if (typeof stop !== 'object' || stop === null) return null;
  const { reason_code: code, paths } = stop as { reason_code?: unknown; paths?: unknown };
  if (typeof code !== 'string') return null;
  return { code, paths: Array.isArray(paths) ? paths.filter((p): p is string => typeof p === 'string') : [] };
}
/** The VERIFIED RUN RECIPE on a launch record's `ended` section (additive field written by the backend, kriya/workflow/run_recipe.py -> kriya/control/launch.py): the user-facing steps Kriya's own
 * application runtime check really executed and saw succeed. The cockpit shows exactly these strings; it derives, rewrites and invents nothing. null when absent or malformed. */
export interface RunRecipeStep { kind: 'setup' | 'run'; command: string }
export interface RunRecipe { steps: RunRecipeStep[]; entrypoint: string | null; note: string | null; statement: string | null }
export function runRecipeOf(ended: unknown): RunRecipe | null {
  const recipe = typeof ended === 'object' && ended !== null ? (ended as { verified_run_recipe?: unknown }).verified_run_recipe : undefined;
  if (typeof recipe !== 'object' || recipe === null) return null;
  const { steps, entrypoint, environment_note: note, statement } = recipe as { steps?: unknown; entrypoint?: unknown; environment_note?: unknown; statement?: unknown };
  if (!Array.isArray(steps)) return null;
  const clean = steps.flatMap((s): RunRecipeStep[] => {
    const step = s as { kind?: unknown; command?: unknown };
    return (step?.kind === 'setup' || step?.kind === 'run') && typeof step.command === 'string' && step.command !== '' ? [{ kind: step.kind, command: step.command }] : [];
  });
  if (!clean.some((s) => s.kind === 'run')) return null;
  return { steps: clean, entrypoint: typeof entrypoint === 'string' ? entrypoint : null, note: typeof note === 'string' ? note : null, statement: typeof statement === 'string' ? statement : null };
}
export const NO_RUN_RECIPE_TEXT = 'Kriya did not run this application, so it has no verified run command.';

/** The backend's REQUIREMENT TRUTH of a finished run (kriya/workflow/requirements.py::requirement_truth, copied onto the launch record's `ended`): ALL_VERIFIED (every mandatory requirement closed by deterministic evidence or an
 * operator's acceptance), OPEN_REQUIREMENTS (the change was applied but a requirement has no independent evidence), CONTRADICTED (deterministic counter-evidence). The cockpit shows exactly this; it never recomputes it from
 * outcomes, gates or prose. null when the record carries none (a run recorded before this field existed): that is "not recorded", never "verified". */
export type RequirementTruthStatus = 'ALL_VERIFIED' | 'RESOLVED_WITH_OPERATOR_ACCEPTANCE' | 'OPEN_REQUIREMENTS' | 'CONTRADICTED';
/** `verified` counts requirements closed by deterministic evidence ONLY; `accepted` counts those an operator accepted (operator sufficiency: never called "verified"). */
export interface RequirementTruth { status: RequirementTruthStatus; verified: number; accepted: number; total: number; unresolved: Array<{ id: string; text: string; outcome: string }> }
const TRUTH_STATUSES: readonly string[] = ['ALL_VERIFIED', 'RESOLVED_WITH_OPERATOR_ACCEPTANCE', 'OPEN_REQUIREMENTS', 'CONTRADICTED'];
/** Validate one backend truth object (a launch record's `requirement_truth` or a `requirement.truth` run event's details); null when malformed. */
export function parseRequirementTruth(raw: unknown): RequirementTruth | null {
  if (typeof raw !== 'object' || raw === null) return null;
  const { status, verified, accepted, total, unresolved } = raw as { status?: unknown; verified?: unknown; accepted?: unknown; total?: unknown; unresolved?: unknown };
  if (typeof status !== 'string' || !TRUTH_STATUSES.includes(status) || !Number.isInteger(verified) || !Number.isInteger(total)) return null;
  if (accepted !== undefined && !Number.isInteger(accepted)) return null;
  const rows = Array.isArray(unresolved) ? unresolved.flatMap((u): Array<{ id: string; text: string; outcome: string }> => {
    const row = u as { id?: unknown; text?: unknown; outcome?: unknown };
    return typeof row?.id === 'string' && typeof row.text === 'string' ? [{ id: row.id, text: row.text, outcome: typeof row.outcome === 'string' ? row.outcome : 'unverified' }] : [];
  }) : [];
  return { status: status as RequirementTruthStatus, verified: verified as number, accepted: typeof accepted === 'number' ? accepted : 0, total: total as number, unresolved: rows };
}
export function requirementTruthOf(ended: unknown): RequirementTruth | null {
  return parseRequirementTruth(typeof ended === 'object' && ended !== null ? (ended as { requirement_truth?: unknown }).requirement_truth : undefined);
}
/** The run's FINAL requirement truth from its own events: the LAST `requirement.truth` event (the backend emits one at every closure; the last is final). null when the run recorded none (a run from before this event existed): never "verified". */
export function requirementTruthFromEvents(events: readonly { kind: string; details?: unknown }[] | null): RequirementTruth | null {
  const last = [...(events ?? [])].reverse().find((e) => e.kind === 'requirement.truth');
  return last ? parseRequirementTruth(last.details) : null;
}
export interface RequirementTruthWords { heading: string; badge: string | null; summary: string | null; applied: string | null; tone: 'ok' | 'warn' | 'bad' }
/** THE words for a COMPLETED run's requirement truth - the one table every surface reads (owner ruling 2026-11-08): ALL_VERIFIED 'Completed — verified'; OPEN_REQUIREMENTS 'Changes applied — verification incomplete' (apply truth and
 * verification truth are separate authorities); RESOLVED_WITH_OPERATOR_ACCEPTANCE 'Completed — requirements resolved'; no recorded truth 'Completed' (old, never 'verified'); CONTRADICTED keeps its own non-success words. Open and contradicted never show ordinary green (and never "Run succeeded": `badge` replaces that label). Accepted-by-an-operator requirements are counted apart from verified ones. */
export function requirementTruthWords(truth: RequirementTruth | null): RequirementTruthWords {
  if (truth === null) return { heading: 'Completed', badge: null, summary: null, applied: null, tone: 'ok' };
  const open = Math.max(0, truth.total - truth.verified - truth.accepted);
  const counts = `${truth.verified} of ${truth.total} requirements verified${truth.accepted > 0 ? ` · ${truth.accepted} accepted by you` : ''}`;
  // Every requirement resolved, but at least one only by the operator's acceptance: never worded as verified (human authority is not a proof); the backend decided this, it is not derived from the counts here.
  if (truth.status === 'RESOLVED_WITH_OPERATOR_ACCEPTANCE') return { heading: 'Completed — requirements resolved', badge: null, summary: `${truth.verified} verified · ${truth.accepted} accepted by you`, applied: null, tone: 'ok' };
  if (truth.status === 'ALL_VERIFIED') return { heading: 'Completed — verified', badge: null, summary: truth.total === 0 ? null : counts, applied: null, tone: 'ok' };
  if (truth.status === 'CONTRADICTED') return { heading: 'Changes applied — a requirement is contradicted', badge: 'a requirement is contradicted', summary: `${counts} · ${open} not verified, at least one contradicted by evidence`, applied: 'Your change was applied, but Kriya recorded evidence that contradicts a requirement. Review it before relying on it.', tone: 'bad' };
  return { heading: 'Changes applied — verification incomplete', badge: 'verification incomplete', summary: truth.total === 0 ? null : `${counts} · ${open} unverified`, applied: 'Your change was applied. Kriya could not independently verify every requirement, so review the result before relying on it.', tone: 'warn' };
}

/** The application run's OBSERVED OUTPUT as the backend recorded it (kriya/workflow/runtime_observation.py::observed_run_output, redacted and capped there): what the run printed, shown as evidence - it proves nothing by itself. */
export interface RuntimeObservation { command: string; exitStatus: number | null; stdout: string; truncated: boolean; stdoutLost: boolean }
export function runtimeObservationOf(ended: unknown): RuntimeObservation | null {
  const raw = typeof ended === 'object' && ended !== null ? (ended as { runtime_observation?: unknown }).runtime_observation : undefined;
  if (typeof raw !== 'object' || raw === null) return null;
  const { command, exit_status: exitStatus, stdout, truncated, stdout_lost: lost } = raw as { command?: unknown; exit_status?: unknown; stdout?: unknown; truncated?: unknown; stdout_lost?: unknown };
  if (typeof command !== 'string' || command === '' || typeof stdout !== 'string') return null;
  return { command, exitStatus: Number.isInteger(exitStatus) ? (exitStatus as number) : null, stdout, truncated: truncated === true, stdoutLost: lost === true };
}
export interface MembershipStopWords { title: string; body: string; names: string | null; action: string; note: string }
const MAX_NAMES_SHOWN = 5;
const MAX_NAME_LENGTH = 60;
export function membershipStopWords(code: string | null | undefined, paths: readonly string[]): MembershipStopWords | null {
  if (code !== 'BOUND_TREE_NON_GIT_WORKSPACE_NOT_EMPTY') return null;
  const shown = paths.slice(0, MAX_NAMES_SHOWN).map((name) => (name.length > MAX_NAME_LENGTH ? `${name.slice(0, MAX_NAME_LENGTH - 1)}…` : name));
  return {
    title: "Kriya can't start this new project because the folder already contains files that it does not own.",
    body: 'Kriya only starts a new project in an empty folder, and it will not guess which of the existing files are part of your project.',
    names: shown.length === 0 ? null : `In the way: ${shown.join(', ')}${paths.length > shown.length ? ` and ${paths.length - shown.length} more` : ''}`,
    action: 'Choose an empty folder for a new project, or open this folder as an existing project once it is a Git repository with a first commit (git init, then commit).',
    note: 'Nothing was generated and nothing in this folder was changed.',
  };
}

/**
 * What happened to a run that failed, as a sentence a person can act on. Only the recorded failure category and commit result select the words; the raw record
 * (category, exit code, commit result) stays in the technical reason. Categories this table does not know get the neutral sentence, never a guess about the cause.
 */
/** The final message for a run that used its attempts and was never applied: how many attempts, the finding about the candidate that was still open (recorded gate type -> fixed words), and that
 * nothing was applied. null unless the run really had several recorded attempts and nothing was committed - the caller then keeps the generic sentence. Raw codes stay under Technical reason. */
/**
 * The terminal failure category Kriya itself reports (kriya/workflow/outcome.py ``terminal_failure_category``, a stable short string for WHY a run failed) in plain words. A CLOSED table: a category
 * not listed here gets the generic sentence, never a guess. The renderer reads Kriya's own typed answer; it does not work out a cause. (`quality_gate_failed` is the older spelling of
 * `quality_gates_exhausted`; both read the same.)
 */
const FAILURE_WORDS: Record<string, string> = {
  quality_gates_exhausted: "The change did not pass Kriya's checks (build, tests or verification).",
  quality_gate_failed: "The change did not pass Kriya's checks (build, tests or verification).",
  requirements_unresolved: 'Kriya rejected the change because a requirement from your goal was not verified.',
  environment_failure: "Kriya could not finish verifying the change because one of its verification steps could not run in its own environment. This is not a finding about your code.",
  no_progress: 'Kriya stopped because repeated attempts were not getting closer to a passing change.',
  generation_budget_exhausted: 'Kriya ran out of the time allowed for this run.',
  containment_setup_failed: 'Kriya could not set up the isolated environment it runs checks in, so it ran nothing.',
  workspace_commit_failed: 'The verified change could not be written to your folder.',
  candidate_independent_deterministic_failure: 'A check failed for a reason unrelated to the change (a configuration problem), so retrying would not help.',
  regression_unattributed: 'Existing tests failed and Kriya could not tie the failure to the change.',
  final_review_refused: 'The final review refused the change.',
  verification_tree_mutated: 'The files changed while Kriya was verifying them, so the result could not be trusted.',
  file_integrity_unsupported: 'Kriya cannot edit one of the target files byte-exactly, so it did not touch it.',
  static_analysis_blocked: 'A static analysis check blocked the change.',
  static_analysis_unavailable: 'A required static analysis check could not run.',
  static_analysis_unknown: 'A static analysis check gave no usable answer.',
  plan_scope_revision_required: 'The change needed something the approved plan did not allow.',
  unauthorized_generation_target: 'The change tried to touch a file it was not allowed to touch.',
  // TOKENIZER-OVERHEAD-001: refused before anything was sent to the model; the fix is a setting, so the page offers Settings.
  context_budget_unsatisfiable: "Kriya did not send a request to the model because, by its estimate, the request would not fit the model's context window. Nothing was sent and nothing was changed.",
  output_budget_unsatisfiable: "Kriya did not send a request to the model because the answer it needs would not fit the model's output budget. Nothing was sent and nothing was changed.",
  // CONVERGENCE-LOOP-001: the repair loop's two stops (kriya/workflow/convergence.py).
  convergence_exhausted: "Kriya repaired the change several times, re-running the build, tests and application after each repair, and the checks still failed. Nothing was applied to your folder.",
  convergence_no_progress: "Kriya stopped repairing because a repair changed nothing or brought the project back to a state it had already checked. Nothing was applied to your folder.",
  convergence_model_failed: "Kriya was repairing the change when the model stopped answering, so the repair could not finish. Nothing was applied to your folder.",
};
/** Failure categories whose fix is a model setting (context window, output tokens, or another model): the failure card offers Settings. */
export const SETTINGS_FIXABLE_FAILURES: ReadonlySet<string> = new Set(['context_budget_unsatisfiable', 'output_budget_unsatisfiable']);
export const failureWordsFor = (category: string | null | undefined): string | null => (category ? FAILURE_WORDS[category] ?? null : null);

export function exhaustedSummary(category: string | null | undefined, commitResult: string | null | undefined, retry: { attempts: number; dominant: string | null } | null): string | null {
  if ((category !== 'quality_gate_failed' && category !== 'quality_gates_exhausted') || retry === null || retry.attempts < 2) return null;
  if (commitResult === 'COMMITTED' || commitResult === null || commitResult === undefined) return null;
  const head = retry.dominant !== null ? `Kriya could not produce a valid change after ${retry.attempts} attempts. ${retry.dominant}` : `Kriya could not produce a change that passed validation after ${retry.attempts} attempts.`;
  return `${head} Nothing was applied to your project.`;
}

export function failureSummary(category: string | null | undefined, commitResult: string | null | undefined): string {
  const nothingApplied = commitResult !== null && commitResult !== undefined && commitResult !== 'COMMITTED' ? ' Nothing was applied to your folder.' : '';
  return `${failureWordsFor(category) ?? 'Kriya could not complete the requested change.'}${nothingApplied}`;
}

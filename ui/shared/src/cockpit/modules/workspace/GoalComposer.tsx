import { useState } from 'react';
import { Badge, useCapabilities, useExecution, useProvider } from '../../core';
import { CONFIG_APPROVAL_BLOCKER, ConfigApprovalCard } from './ConfigApproval';
import { MODELS_BLOCKER, ModelQualificationCard } from './ModelQualificationCard';
import { BLOCKER_FIX, type ReadinessSummary } from './Readiness';

export const GOAL_MAX = 16000;
const MAC = typeof navigator !== 'undefined' && /Mac|iPhone|iPad/.test(navigator.platform);
export const START_SHORTCUT = MAC ? '⌘ Enter' : 'Ctrl Enter';

/** The one line under the goal box when everything needed is in place: ready, the model, how many Skills and tools Kriya can use. Nothing else competes with Start Run. */
function ContextLine({ summary, onDetails }: { summary: ReadinessSummary; onDetails(): void }) {
  const bits = [summary.model, summary.skills === null ? null : `${summary.skills} skill${summary.skills === 1 ? '' : 's'}`, summary.tools === null ? null : `${summary.tools} tool${summary.tools === 1 ? '' : 's'}`].filter(Boolean);
  return (
    <span className="ck-contextline">
      {summary.state === 'checking' ? <span className="muted" role="status">Checking this project…</span> : <Badge tone={summary.state === 'ready' ? 'ok' : 'warn'}>{summary.state === 'ready' ? '✓ Ready' : '✓ Ready, with a warning'}</Badge>}
      {bits.length ? <span className="muted"> · {bits.join(' · ')}</span> : null}{' '}
      <button type="button" className="ck-link" onClick={onDetails}>View readiness details</button>
    </span>
  );
}

/** Why Start Run is off, in plain words; null when it is on. */
export function startDisabledReason(summary: ReadinessSummary, empty: boolean, tooLong: boolean): string | null {
  if (summary.state === 'unavailable') return 'This host cannot start a run.';
  if (summary.state === 'blocked' || summary.state === 'error') return 'Kriya cannot start a run here yet (see above).';
  if (summary.state === 'checking') return 'Checking this project…';
  if (tooLong) return `The goal is longer than ${GOAL_MAX} characters.`;
  if (empty) return 'Enter a goal to start.';
  return null;
}

/** Goal entry and Start Run: the visual centre of the Project page. The readiness detail lives under "Project details"; only a blocker is allowed above the button. */
export function GoalComposer({ summary, onDetails, onRecheck }: { summary: ReadinessSummary; onDetails(): void; onRecheck(): void }) {
  const ex = useExecution();
  const empty = ex.goal.trim().length === 0;
  const tooLong = ex.goal.length > GOAL_MAX;
  const reason = startDisabledReason(summary, empty, tooLong);
  const canStart = reason === null && !ex.locked;
  const submit = () => { if (canStart && !ex.starting) void ex.start(); };
  // Configuration approval is an ACTION the person takes here (Kriya records it); every other blocker is shown as it is. Both are Kriya's own preflight.
  const blocked = summary.state === 'blocked' || summary.state === 'error';
  const approvalBlocker = ex.canApproveConfiguration && summary.state === 'blocked' ? summary.blockers.find((b) => b.code === CONFIG_APPROVAL_BLOCKER) : undefined;
  // Model qualification is likewise an action taken here (Kriya qualifies; the host only starts it after a native confirmation) - offered when this host can, for a
  // folder with its own configuration (an unconfigured folder is set up first).
  const caps = useCapabilities();
  const provider = useProvider();
  const pre = ex.preflight.state === 'ready' ? ex.preflight.data : null;
  const canQualifyHere = Boolean(provider.config?.startQualification) && caps.has('op:models.list') && Boolean(pre?.configuration.file);
  const modelsBlocker = canQualifyHere && summary.state === 'blocked' ? summary.blockers.find((b) => b.code === MODELS_BLOCKER) : undefined;
  const others = summary.blockers.filter((b) => b !== approvalBlocker && b !== modelsBlocker);
  const [approvedNote, setApprovedNote] = useState(false);
  const approvalOnly = approvalBlocker !== undefined && others.length === 0 && modelsBlocker === undefined;
  return (
    <section className="ck-composer" aria-label="Start a run">
      <h2 className="ck-composer-title">Enter a goal</h2>
      <p className="muted ck-composer-sub">What do you want Kriya to do?</p>
      <label htmlFor="ck-goal" className="sr-only">Engineering goal</label>
      <textarea id="ck-goal" className="ck-goal" rows={6} value={ex.goal} maxLength={GOAL_MAX} disabled={ex.locked} aria-describedby="ck-goal-help" autoFocus
        placeholder="Describe what you want Kriya to build, change, fix, or verify…"
        onChange={(e) => ex.setGoal(e.target.value)}
        onKeyDown={(e) => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); submit(); } }} />
      {approvalBlocker ? <ConfigApprovalCard onDetails={onDetails} onApproved={() => setApprovedNote(true)} /> : null}
      {modelsBlocker ? <ModelQualificationCard message={modelsBlocker.message} /> : null}
      {blocked && others.length ? (
        <div className="ck-state ck-blocker" role="alert">
          <strong>{approvalBlocker || modelsBlocker ? 'Also needs attention' : '⚠ Cannot start a run'}</strong>
          <ul>{others.map((b) => <li key={b.code}>{b.message} <span className="muted small">({b.code})</span>{BLOCKER_FIX[b.code] ? <div className="muted small">{BLOCKER_FIX[b.code]}</div> : null}</li>)}</ul>
          <button type="button" onClick={onRecheck}>Check again</button>{' '}
          <button type="button" className="ck-link" onClick={onDetails}>View configuration</button>
        </div>
      ) : null}
      {approvedNote && !approvalBlocker && summary.state !== 'checking' ? <div className="ck-state" role="status"><strong>✓ Configuration approved</strong></div> : null}
      {summary.warnings.length ? <div className="ck-state" role="note"><strong>⚠ A run can start, but</strong><ul>{summary.warnings.map((w) => <li key={w}>{w}</li>)}</ul><button type="button" className="ck-link" onClick={onDetails}>View readiness details</button></div> : null}
      {ex.refusal ? (
        <div className="ck-state" role="alert">
          <strong>The run was not started</strong>
          {ex.refusal.message} <span className="muted small">({ex.refusal.code})</span>
        </div>
      ) : null}
      <div className="ck-composer-foot">
        {summary.state === 'blocked' || summary.state === 'error' || summary.state === 'unavailable' ? <span /> : <ContextLine summary={summary} onDetails={onDetails} />}
        <span className="grow" />
        <span id="ck-goal-help" className="muted small">{ex.goal.length}/{GOAL_MAX}</span>
        <kbd className="ck-kbd" aria-hidden="true">{START_SHORTCUT}</kbd>
        <button type="button" className="ck-primary ck-cta ck-start" disabled={!canStart || ex.starting} aria-describedby="ck-start-why" onClick={submit}>{ex.starting ? 'Starting…' : 'Start Run'}</button>
      </div>
      <div id="ck-start-why" className={empty && !blocked && !approvalOnly ? 'ck-hint' : 'muted small'} role="status">{approvalOnly && !(approvedNote && ex.preflightStale) ? 'Approve the configuration above to start.' : reason && !blocked ? reason : ''}</div>
    </section>
  );
}

import { useState } from 'react';
import { sanitizeText } from '../../render/sanitize';
import { Badge } from '../design';
import { planChangesProblem, PLAN_CORRECTIONS_MAX_CHARS, useExecution, type PendingPlanReviewView, type PlanReviewWord } from './execution';
import { shortDigest } from './records';

const REFUSAL_HELP: Record<string, string> = {
  STALE_REVIEW: 'The plan under review is no longer the one you were shown.',
  REVIEW_EXPIRED: 'This review expired; no decision was recorded.',
  LAUNCH_ENDED: 'The run has already ended; there is nothing left to decide.',
  LAUNCH_NOT_ACTIVE: 'The run that was waiting for this decision is no longer running.',
  RATIONALE_INVALID: 'Kriya did not accept those changes (at most 2000 characters, nothing that looks like a secret). Nothing was recorded; the plan is still waiting.',
};

/** PLAN-CORRECTION-AUTHORITY-001: Kriya's reconciled status of each plan correction (kriya/workflow/goal_clarification.py). None of them means "done". */
const CORRECTION_STATUS: Record<string, { label: string; tone: 'info' | 'warn' | 'bad' | 'neutral' }> = {
  change_detected: { label: 'Changed - check it', tone: 'info' },
  unresolved: { label: 'Not resolved', tone: 'warn' },
  contradicted: { label: 'Contradicted', tone: 'bad' },
  earlier: { label: 'From an earlier review', tone: 'neutral' },
};

const AFTER: Record<PlanReviewWord, string> = {
  approve: 'Approved. Kriya is implementing this plan.',
  request_changes: 'Your changes were recorded. This run stops here; choose Replan & Review to get a new plan with your changes.',
  cancel: 'Cancelled. Nothing was implemented.',
};

/**
 * ACTION REQUIRED (PLAN-REVIEW-001, owner GO 2026-12-11): Kriya's VALIDATED plan, shown before any code is written. Approve & Continue lets this run implement it;
 * Request Changes ends the run with your corrections recorded (a replan uses them); Cancel ends it with nothing generated. Everything shown is what Kriya recorded:
 * it is a plan, not verified behaviour.
 */
export function PlanReviewCard({ review, launchId }: { review: PendingPlanReviewView; launchId: string }) {
  const ex = useExecution();
  const decision = ex.planDecision;
  const [changesOpen, setChangesOpen] = useState(false);
  const [corrections, setCorrections] = useState('');
  const [planCorrections, setPlanCorrections] = useState('');
  const plan = review.plan_review ?? {};
  const busy = decision.state === 'submitting' || decision.state === 'accepted';
  const problem = planChangesProblem(corrections.trim(), planCorrections.trim());
  const send = (word: PlanReviewWord) => {
    if (word === 'request_changes') void ex.decidePlanReview(word, review.review_id, review.candidate_digest, corrections.trim(), planCorrections.trim());
    else void ex.decidePlanReview(word, review.review_id, review.candidate_digest);
  };
  const units = plan.units ?? [];
  // KNOWLEDGE-GUARD-NOVELTY-001: what Kriya has no verified knowledge for. Approving this review is the acknowledgement of exactly these.
  const limitations = plan.knowledge_limitations ?? [];
  return (
    <section className="ck-review ck-action" aria-label="Plan review" data-review-id={review.review_id} data-subject="plan_review" tabIndex={-1}>
      <div className="ck-action-head"><span className="ck-action-flag">ACTION REQUIRED</span><strong>Review Kriya's plan before it writes any code</strong></div>
      <div className="muted small">{sanitizeText(plan.note ?? 'This is the validated plan. Nothing has been implemented yet.')}</div>

      {limitations.length > 0 ? (
        <div className="ck-why" role="note" data-testid="plan-knowledge-limitations">
          <h4 className="ck-action-sub">Knowledge Kriya does not have: your decision</h4>
          <ul>{limitations.map((k) => (
            <li key={`${k.library ?? ''}@${k.version ?? ''}`} data-source={k.source}>
              <strong className="mono">{sanitizeText(k.library ?? '')}</strong> {k.version && k.version !== 'unspecified' ? <>version <span className="mono">{sanitizeText(k.version)}</span></> : <span className="muted">(no version given)</span>}
              {' '}<Badge tone={k.source === 'goal' ? 'info' : 'warn'}>{k.source === 'goal' ? 'Named in your goal' : 'Added by the plan'}</Badge>
              <div className="muted small">Missing: {sanitizeText(k.reason ?? 'no verified knowledge')}{(k.units ?? []).length > 0 ? ` Used by ${(k.units ?? []).map(sanitizeText).join(', ')}.` : ''}</div>
            </li>
          ))}</ul>
          <div className="small">{sanitizeText(plan.knowledge_limitation_note ?? 'Continuing means the model writes that code from its own training knowledge; nothing is marked verified, and the build, tests and application run must still pass.')}</div>
        </div>
      ) : null}
      {plan.goal ? (<><h4 className="ck-action-sub">Goal</h4><pre className="ck-commands mono" data-testid="plan-goal">{sanitizeText(plan.goal)}</pre></>) : null}
      {(plan.requirements ?? []).length > 0 ? (
        <>
          <h4 className="ck-action-sub">What Kriya understood it must deliver</h4>
          <ul data-testid="plan-requirements">{(plan.requirements ?? []).map((r) => <li key={r.id}><span className="mono small">{sanitizeText(r.id ?? '')}</span> {sanitizeText(r.text ?? '')}{r.source === 'clarification' ? <span className="muted small"> (your decision)</span> : null}</li>)}</ul>
        </>
      ) : null}

      <h4 className="ck-action-sub">Plan: {units.length} {units.length === 1 ? 'step' : 'steps'}</h4>
      <ol data-testid="plan-units">
        {units.map((u) => (
          <li key={u.id}>
            <div><span className="mono small">{sanitizeText(u.id ?? '')}</span> {sanitizeText(u.description ?? '')}</div>
            {(u.files ?? []).length > 0 ? <div className="muted small mono">{(u.files ?? []).map((f) => `${f.action ?? ''} ${f.path ?? ''}`.trim()).map(sanitizeText).join(' · ')}</div> : null}
            {(u.depends_on ?? []).length > 0 ? <div className="muted small">after {(u.depends_on ?? []).map(sanitizeText).join(', ')}</div> : null}
            {(u.verification ?? []).length > 0 ? <div className="muted small">checked by: {(u.verification ?? []).map(sanitizeText).join('; ')}</div> : null}
          </li>
        ))}
      </ol>

      {(plan.choices ?? []).length > 0 ? (
        <>
          <h4 className="ck-action-sub">Design choices in this plan</h4>
          <ul data-testid="plan-choices">{(plan.choices ?? []).map((c) => <li key={c.id}><strong>{sanitizeText(c.selected ?? '')}</strong> <span className="muted small">for {sanitizeText(c.id ?? '')} (options: {(c.alternatives ?? []).map(sanitizeText).join(', ')})</span></li>)}</ul>
        </>
      ) : null}
      {(plan.acceptance ?? []).length > 0 ? (
        <>
          <h4 className="ck-action-sub">How success is judged</h4>
          <ul>{(plan.acceptance ?? []).map((a) => <li key={a.id}>{sanitizeText(a.text ?? '')}</li>)}</ul>
        </>
      ) : null}
      {(plan.invariants ?? []).length > 0 ? (
        <>
          <h4 className="ck-action-sub">What must stay true</h4>
          <ul>{(plan.invariants ?? []).map((a) => <li key={a.id}>{sanitizeText(a.text ?? '')}</li>)}</ul>
        </>
      ) : null}
      {(plan.plan_corrections ?? []).length > 0 ? (
        <>
          <h4 className="ck-action-sub">Your plan corrections: check each one</h4>
          <div className="muted small">Kriya shows only whether the plan changed where the planner says it did. Whether the change is what you asked for is your call.</div>
          <ul data-testid="plan-correction-statuses">{(plan.plan_corrections ?? []).map((c) => {
            const status = CORRECTION_STATUS[c.status ?? ''] ?? { label: 'Not resolved', tone: 'warn' as const };
            return (
              <li key={c.id} data-status={c.status}>
                <Badge tone={status.tone}>{status.label}</Badge> <span className="mono small">{sanitizeText(c.id ?? '')}</span> {sanitizeText(c.text ?? '')}
                <div className="muted small">{sanitizeText(c.detail ?? '')}{c.planner_reason ? ` Planner: ${sanitizeText(c.planner_reason)}` : ''}</div>
              </li>
            );
          })}</ul>
        </>
      ) : null}
      {(plan.prior_corrections ?? []).length > 0 ? (
        <>
          <h4 className="ck-action-sub">Your earlier changes to what the software must do</h4>
          <ul>{(plan.prior_corrections ?? []).map((text, i) => <li key={i}>{sanitizeText(text)}</li>)}</ul>
        </>
      ) : null}

      <details className="ck-tech">
        <summary>Technical details</summary>
        <div className="muted small mono">review {review.review_id} · launch {launchId} · plan {shortDigest(review.bindings.plan_hash)} · fingerprint {shortDigest(review.candidate_digest)}</div>
      </details>

      <div className="ck-runbar-head ck-decision">
        <span className="grow" />
        {decision.state === 'submitting' ? <Badge tone="info">Recording your decision…</Badge> : null}
        {!busy && !changesOpen && ex.canDecidePlanReview ? (
          <>
            <button type="button" data-decision="cancel" onClick={() => send('cancel')}>Cancel Run</button>
            {review.changes_allowed ? <button type="button" data-decision="request_changes" onClick={() => setChangesOpen(true)}>Request Changes…</button> : null}
            <button type="button" className="ck-primary" data-decision="approve" onClick={() => send('approve')}>{limitations.length > 0 ? 'Continue with Limitation' : <>Approve &amp; Continue</>}</button>
          </>
        ) : null}
      </div>
      {changesOpen && !busy ? (
        <div className="ck-why ck-edit-panel" data-testid="plan-corrections">
          <label htmlFor={`plan-corrections-plan-${review.review_id}`}><strong>Change the plan</strong> <span className="muted small">steps, dependencies, order, design details, how a step is checked</span></label>
          <textarea id={`plan-corrections-plan-${review.review_id}`} data-testid="plan-corrections-plan-input" className="ck-edit-text" rows={8} value={planCorrections} onChange={(event) => setPlanCorrections(event.target.value)} />
          <div className="muted small">{planCorrections.length}/{PLAN_CORRECTIONS_MAX_CHARS} characters. An instruction to the planner about this plan, not a requirement: the next review shows what changed for each one.</div>
          <label htmlFor={`plan-corrections-${review.review_id}`}><strong>Change what the software must do</strong> <span className="muted small">requirements, technologies, behaviour, constraints, acceptance</span></label>
          <textarea id={`plan-corrections-${review.review_id}`} data-testid="plan-corrections-input" className="ck-edit-text" rows={8} value={corrections} onChange={(event) => setCorrections(event.target.value)} />
          <div className="muted small">{corrections.length}/{PLAN_CORRECTIONS_MAX_CHARS} characters. A requirement Kriya must implement and verify, like the goal itself. Fill either box or both; Replan &amp; Review then asks the planner again (one planner call) and shows you the new plan.{(corrections.length > 0 || planCorrections.length > 0) && problem !== null ? <strong> {problem}</strong> : null}</div>
          <div className="ck-runbar-head ck-decision">
            <span className="grow" />
            <button type="button" onClick={() => setChangesOpen(false)}>Back</button>
            <button type="button" className="ck-primary" data-decision="request_changes-send" disabled={problem !== null} onClick={() => send('request_changes')}>Send Changes</button>
          </div>
        </div>
      ) : null}
      {!ex.canDecidePlanReview ? <div role="note" className="muted small">This window cannot record that decision. Use the application that started the run.</div> : null}
      {decision.state === 'accepted' ? <div className="muted small" role="status">{AFTER[decision.decision]}{decision.decision === 'approve' && limitations.length > 0 ? ' You continued without verified knowledge for the libraries listed above.' : ''}</div> : null}
      {decision.state === 'refused' ? <div role="alert"><strong>Kriya did not accept the decision</strong> ({decision.code}): {decision.message}{REFUSAL_HELP[decision.code] ? ` ${REFUSAL_HELP[decision.code]}` : ''}</div> : null}
    </section>
  );
}

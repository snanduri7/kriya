import { useState } from 'react';
import { sanitizeText } from '../../render/sanitize';
import { Badge } from '../design';
import { planCorrectionsProblem, PLAN_CORRECTIONS_MAX_CHARS, useExecution, type PendingPlanReviewView, type PlanReviewWord } from './execution';
import { shortDigest } from './records';

const REFUSAL_HELP: Record<string, string> = {
  STALE_REVIEW: 'The plan under review is no longer the one you were shown.',
  REVIEW_EXPIRED: 'This review expired; no decision was recorded.',
  LAUNCH_ENDED: 'The run has already ended; there is nothing left to decide.',
  LAUNCH_NOT_ACTIVE: 'The run that was waiting for this decision is no longer running.',
  RATIONALE_INVALID: 'Kriya did not accept those changes (at most 2000 characters, nothing that looks like a secret). Nothing was recorded; the plan is still waiting.',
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
  const plan = review.plan_review ?? {};
  const busy = decision.state === 'submitting' || decision.state === 'accepted';
  const problem = planCorrectionsProblem(corrections.trim());
  const send = (word: PlanReviewWord) => {
    if (word === 'request_changes') void ex.decidePlanReview(word, review.review_id, review.candidate_digest, corrections.trim());
    else void ex.decidePlanReview(word, review.review_id, review.candidate_digest);
  };
  const units = plan.units ?? [];
  return (
    <section className="ck-review ck-action" aria-label="Plan review" data-review-id={review.review_id} data-subject="plan_review" tabIndex={-1}>
      <div className="ck-action-head"><span className="ck-action-flag">ACTION REQUIRED</span><strong>Review Kriya's plan before it writes any code</strong></div>
      <div className="muted small">{sanitizeText(plan.note ?? 'This is the validated plan. Nothing has been implemented yet.')}</div>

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
      {(plan.prior_corrections ?? []).length > 0 ? (
        <>
          <h4 className="ck-action-sub">Your earlier changes</h4>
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
            <button type="button" className="ck-primary" data-decision="approve" onClick={() => send('approve')}>Approve &amp; Continue</button>
          </>
        ) : null}
      </div>
      {changesOpen && !busy ? (
        <div className="ck-why ck-edit-panel" data-testid="plan-corrections">
          <label htmlFor={`plan-corrections-${review.review_id}`}><strong>What should Kriya change in this plan?</strong></label>
          <textarea id={`plan-corrections-${review.review_id}`} data-testid="plan-corrections-input" className="ck-edit-text" rows={12} value={corrections} onChange={(event) => setCorrections(event.target.value)} />
          <div className="muted small">{corrections.length}/{PLAN_CORRECTIONS_MAX_CHARS} characters. Your changes become decisions Kriya must follow; Replan &amp; Review then asks the planner again (one planner call) and shows you the new plan.{corrections.length > 0 && problem !== null ? <strong> {problem}</strong> : null}</div>
          <div className="ck-runbar-head ck-decision">
            <span className="grow" />
            <button type="button" onClick={() => setChangesOpen(false)}>Back</button>
            <button type="button" className="ck-primary" data-decision="request_changes-send" disabled={problem !== null} onClick={() => send('request_changes')}>Send Changes</button>
          </div>
        </div>
      ) : null}
      {!ex.canDecidePlanReview ? <div role="note" className="muted small">This window cannot record that decision. Use the application that started the run.</div> : null}
      {decision.state === 'accepted' ? <div className="muted small" role="status">{AFTER[decision.decision]}</div> : null}
      {decision.state === 'refused' ? <div role="alert"><strong>Kriya did not accept the decision</strong> ({decision.code}): {decision.message}{REFUSAL_HELP[decision.code] ? ` ${REFUSAL_HELP[decision.code]}` : ''}</div> : null}
    </section>
  );
}

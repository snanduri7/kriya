/**
 * Clarification Required (GOAL-CLARIFICATION-001): the questions a run stopped for, BEFORE any code was generated, and the person's answers.
 *
 * Authority. Nothing here decides which questions exist, validates an answer, stores one or starts anything on its own: Kriya persisted the questions it
 * validated (model-proposed, shown as SUGGESTIONS, never as facts) and serves them through `clarification.status`; the answers go to `clarification.answer`,
 * which Kriya validates against the persisted questions and writes ONCE; the continuation is a NEW run the host starts (`continueClarification`), whose goal and
 * answers Kriya reads from its own store. An answer is never a security approval and never proof that anything is satisfied.
 *
 * The card restores itself from Kriya's records after a restart (`PendingClarifications`): a submitted answer set is shown as submitted, with Continue - never
 * offered for submission twice. Cancel closes the questions for this window (nothing is written); a window opened again offers them again from Kriya's records.
 */
import { useEffect, useState } from 'react';
import type { GoalClarificationStatus } from '../../model/kup';
import type { ClarificationAnswerInput, ProviderError } from './provider';
import { useProvider } from './context';
import { useExecution } from './execution';
import { useWorkspace } from './workspace';

/** Kriya's bound of one free-text answer (kriya/workflow/goal_clarification.py MAX_ANSWER). */
export const CLARIFICATION_ANSWER_MAX = 2000;
type Question = GoalClarificationStatus['questions']['questions'][number];
type Draft = Record<string, { option: string | null; text: string }>;
type PlanSummary = { units?: Array<{ id: string; description?: string; files?: Array<{ path?: string; action?: string }> }> };
type Load = { state: 'loading' } | { state: 'ready'; data: GoalClarificationStatus } | { state: 'error'; error: ProviderError };

const REASON_WORDS: Record<string, string> = {
  CLARIFICATION_ANSWERS_ALREADY_SUBMITTED: 'Answers for this run were already submitted; they are kept as they were and are not replaced.',
  CLARIFICATION_ANSWERS_INVALID: 'Kriya did not accept these answers.',
  CLARIFICATION_QUESTIONS_NOT_FOUND: 'Kriya has no questions recorded for this run.',
  CLARIFICATION_RECORD_UNTRUSTED: 'The recorded questions or answers could not be trusted, so nothing was used.',
};

/** The answer list to send, or the reason it cannot be sent yet (every question needs a suggested option or the person's own words; never both). Pure. */
export function clarificationAnswers(questions: readonly Question[], draft: Draft): { answers: ClarificationAnswerInput[] } | { problem: string } {
  const answers: ClarificationAnswerInput[] = [];
  for (const question of questions) {
    const entry = draft[question.id];
    const text = entry?.text.trim() ?? '';
    if (entry?.option) {
      if (!question.options.some((o) => o.id === entry.option)) return { problem: `Choose one of the listed answers for: ${question.question}` };
      answers.push({ question_id: question.id, option_id: entry.option });
    } else if (text) {
      if ([...text].length > CLARIFICATION_ANSWER_MAX) return { problem: `An answer is longer than ${CLARIFICATION_ANSWER_MAX} characters.` };
      answers.push({ question_id: question.id, text });
    } else if ((question as { optional?: unknown }).optional === true) {
      // PLAN-REVIEW-001: the plan review's one question is optional - an empty answer replans the same goal with every earlier decision
    } else {
      return { problem: 'Answer every question before submitting.' };
    }
  }
  return { answers };
}

export function GoalClarificationCard({ workspace, runId, onCancel }: { workspace: string; runId: string; onCancel(): void }) {
  const provider = useProvider();
  const ex = useExecution();
  const [load, setLoad] = useState<Load>({ state: 'loading' });
  const [nonce, setNonce] = useState(0);
  const [draft, setDraft] = useState<Draft>({});
  const [submitting, setSubmitting] = useState(false);
  const [refused, setRefused] = useState<string | null>(null);
  useEffect(() => {
    const ac = new AbortController();
    void provider.clarificationStatus(workspace, runId, ac.signal).then((r) => {
      if (!ac.signal.aborted) setLoad(r.ok ? { state: 'ready', data: r.data } : { state: 'error', error: r.error });
    });
    return () => ac.abort();
  }, [provider, workspace, runId, nonce]);

  if (load.state === 'loading') return <section className="ck-outcome" aria-label="Clarification required"><p className="muted" role="status">Reading Kriya&apos;s questions…</p></section>;
  if (load.state === 'error') {
    const reason = typeof load.error.extra.reason === 'string' ? REASON_WORDS[load.error.extra.reason] : undefined;
    return <section className="ck-outcome" aria-label="Clarification required" data-testid="clarification-unreadable"><p role="alert">The questions could not be read: {reason ?? `${load.error.code}: ${load.error.message}`}</p></section>;
  }
  const { questions: set, answers: submitted, continuation } = load.data;
  const questions = set.questions;
  const goal = set.goal.length > 600 ? `${set.goal.slice(0, 599)}…` : set.goal;
  const ready = clarificationAnswers(questions, draft);
  const continuedBy = (continuation as { continued_by?: unknown } | null | undefined)?.continued_by;
  const continued = Array.isArray(continuedBy) && continuedBy.length > 0;
  const assumptions = (set.assumptions ?? []) as Array<Record<string, unknown>>;
  // PLAN-REVIEW-001: a run that stopped at the plan review (changes requested, or nobody decided - e.g. the application was closed). Its plan summary is shown;
  // Replan & Review records the (optional) changes and starts a linked run that plans again with them and asks for review again. It never approves the old plan.
  const planReview = (set as { status?: unknown }).status === 'PLAN_REVIEW' ? ((set as { plan_review?: PlanSummary }).plan_review ?? {}) : null;

  const submit = async () => {
    if (!('answers' in ready) || submitting) return;
    setSubmitting(true);
    setRefused(null);
    const answer = await provider.clarificationAnswer(workspace, runId, ready.answers);
    setSubmitting(false);
    if (!answer.ok) {
      const reason = typeof answer.error.extra.reason === 'string' ? REASON_WORDS[answer.error.extra.reason] : undefined;
      setRefused(`${reason ?? answer.error.code}: ${answer.error.message}`);
      setNonce((n) => n + 1);   // what Kriya holds now (an earlier submission included) is read again, never assumed
      return;
    }
    setNonce((n) => n + 1);
    await ex.continueClarification(runId);
  };

  if (planReview !== null) {
    const units = planReview.units ?? [];
    const changes = submitted ? submitted.answers.filter((a) => (a.round ?? set.round) === set.round && a.answer) : [];
    return (
      <section className="ck-outcome ck-clarification" aria-label="Plan review" data-testid="plan-review-stopped" data-state={continued ? 'continued' : submitted ? 'submitted' : 'open'}>
        <h3>Plan Review</h3>
        <p>Kriya stopped before writing any code{submitted && changes.length ? ': you asked for changes to its plan' : ': the plan was not confirmed'}. Nothing was changed in your folder.</p>
        <div className="ck-goalline"><span className="muted">Goal</span><div className="small">{goal}</div></div>
        <details>
          <summary>The plan Kriya proposed ({units.length} {units.length === 1 ? 'step' : 'steps'})</summary>
          <ol>{units.map((u) => <li key={u.id}><span className="mono small">{u.id}</span> {u.description}{(u.files ?? []).length ? <div className="muted small mono">{(u.files ?? []).map((f) => `${f.action ?? ''} ${f.path ?? ''}`.trim()).join(' · ')}</div> : null}</li>)}</ol>
        </details>
        {continued ? <p className="muted small" data-testid="clarification-continued">A run already replanned from this review ({(continuedBy as string[]).join(', ')}).</p> : submitted ? (
          <>
            {changes.length ? <><h4>Your changes</h4><ul className="ck-list">{changes.map((a) => <li key={a.question_id}>{a.answer}</li>)}</ul></> : <p className="muted small">No changes: the same goal is planned again.</p>}
            <div className="ck-current-actions">
              <button type="button" className="ck-primary" disabled={ex.starting || ex.locked} onClick={() => void ex.continueClarification(runId)}>{ex.starting ? 'Starting…' : 'Replan & Review'}</button>
              <button type="button" onClick={onCancel}>Close</button>
            </div>
          </>
        ) : (
          <form onSubmit={(event) => { event.preventDefault(); void submit(); }}>
            {/* PLAN-CORRECTION-AUTHORITY-001: a review recorded since 0.0.26 asks two optional questions - "Change the plan" and "Change what the software must do" */}
            {questions.slice(0, 2).map((question) => (
              <label key={question.id} className="ck-option">
                <span><strong>{question.question}</strong> <span className="muted small">(optional)</span></span>
                <textarea className="ck-edit-text" rows={8} maxLength={CLARIFICATION_ANSWER_MAX} value={draft[question.id]?.text ?? ''} aria-label={question.id === 'plan-review-plan' ? 'Changes to the plan' : 'Changes to what the software must do'}
                  onChange={(e) => setDraft((current) => ({ ...current, [question.id]: { option: null, text: e.target.value } }))} />
              </label>
            ))}
            {'problem' in ready ? <p className="muted small">{ready.problem}</p> : null}
            {refused ? <p role="alert">{refused}</p> : null}
            <div className="ck-current-actions">
              <button type="submit" className="ck-primary" disabled={!('answers' in ready) || submitting || ex.starting || ex.locked}>{submitting ? 'Saving…' : 'Replan & Review'}</button>
              <button type="button" onClick={onCancel}>Close</button>
            </div>
            <p className="muted small">Replan &amp; Review asks the planner again (one planner call) with your changes and every earlier decision, then shows you the new plan before any code is written.</p>
          </form>
        )}
        {ex.refusal ? <p role="alert">The replan was not started: {ex.refusal.message}</p> : null}
      </section>
    );
  }

  return (
    <section className="ck-outcome ck-clarification" aria-label="Clarification required" data-testid="goal-clarification" data-state={continued ? 'continued' : submitted ? 'submitted' : 'open'}>
      <h3>Clarification Required</h3>
      <p>Kriya stopped before generating any code: the goal leaves {questions.length === 1 ? 'a decision' : `${questions.length} decisions`} open that only you can make. Nothing was changed in your folder.</p>
      <div className="ck-goalline"><span className="muted">Goal</span><div className="small" data-testid="clarification-goal">{goal}</div></div>
      {set.round > 1 ? <p className="muted small">Follow-up round {set.round}: these questions are new; your earlier answers are kept.</p> : null}
      {submitted ? (
        <div data-testid="clarification-submitted">
          <h4>Your answers</h4>
          <ul className="ck-list">{submitted.answers.filter((a) => (a.round ?? set.round) === set.round).map((a) => <li key={a.question_id}><strong>{a.question}</strong> <span>{a.answer}</span> <span className="muted small">({a.source === 'selected_option' ? 'a suggested answer you chose' : 'your own words'})</span></li>)}</ul>
          {continued ? <p className="muted small" data-testid="clarification-continued">A run already continued with these answers ({(continuedBy as string[]).join(', ')}).</p> : (
            <>
              <p className="muted small">Your answers are saved. Continue starts a new run with the goal and these answers.</p>
              <div className="ck-current-actions">
                <button type="button" className="ck-primary" disabled={ex.starting || ex.locked} onClick={() => void ex.continueClarification(runId)}>{ex.starting ? 'Starting…' : 'Continue'}</button>
                <button type="button" onClick={onCancel}>Close</button>
              </div>
            </>
          )}
        </div>
      ) : (
        <form onSubmit={(event) => { event.preventDefault(); void submit(); }}>
          {questions.map((question, index) => {
            const entry = draft[question.id] ?? { option: null, text: '' };
            const set1 = (next: { option: string | null; text: string }) => setDraft((d) => ({ ...d, [question.id]: next }));
            return (
              <fieldset key={question.id} className="ck-question" data-testid={`clarification-question-${question.id}`}>
                <legend><strong>{index + 1}. {question.question}</strong></legend>
                {question.why ? <p className="muted small">Why Kriya asks: {question.why}</p> : null}
                {question.goal_quote ? <p className="muted small">About these words of your goal: “{question.goal_quote}”</p> : null}
                {question.options.length ? (
                  <div role="radiogroup" aria-label={`Suggested answers for question ${index + 1}`}>
                    <div className="muted small">Suggested answers (proposed by the model; not facts):</div>
                    {question.options.map((option) => (
                      <label key={option.id} className="ck-option">
                        <input type="radio" name={`q-${question.id}`} checked={entry.option === option.id} onChange={() => set1({ option: option.id, text: '' })} /> {option.label}
                      </label>
                    ))}
                  </div>
                ) : null}
                <label className="ck-option">
                  <span className="muted small">{question.options.length ? 'Or answer in your own words' : 'Your answer'}</span>
                  <textarea className="ck-edit-text" rows={5} maxLength={CLARIFICATION_ANSWER_MAX} value={entry.text} aria-label={`Your answer to question ${index + 1}`} onChange={(e) => set1({ option: e.target.value.trim() ? null : entry.option, text: e.target.value })} />
                </label>
              </fieldset>
            );
          })}
          {assumptions.length ? (
            <div className="muted small" data-testid="clarification-assumptions">Kriya will otherwise assume (safe, reversible defaults, not asked): {assumptions.map((a) => `${String(a.question ?? a.id ?? '')}: ${String(a.default ?? '')}`).join('; ')}</div>
          ) : null}
          {'problem' in ready ? <p className="muted small" data-testid="clarification-problem">{ready.problem}</p> : null}
          {refused ? <p role="alert" data-testid="clarification-refused">{refused}</p> : null}
          <div className="ck-current-actions">
            <button type="submit" className="ck-primary" disabled={!('answers' in ready) || submitting || ex.starting || ex.locked}>{submitting ? 'Submitting…' : 'Submit answers'}</button>
            <button type="button" onClick={onCancel}>Cancel</button>
          </div>
          <p className="muted small">Your answers are saved once and used as your decisions for this goal. They approve nothing.</p>
        </form>
      )}
      {ex.refusal ? <p role="alert" data-testid="clarification-start-refused">The continuation was not started: {ex.refusal.message}</p> : null}
    </section>
  );
}

/** After a restart (or with no run in this window): the newest stopped run of this folder that still waits on the person, read from Kriya's records. */
export function PendingClarifications() {
  const provider = useProvider();
  const ex = useExecution();
  const workspace = useWorkspace().current?.path ?? null;
  const [pending, setPending] = useState<{ workspace: string; runIds: string[] } | null>(null);
  useEffect(() => {
    if (workspace === null) return undefined;
    const ac = new AbortController();
    void provider.clarificationPending(workspace, ac.signal).then((r) => {
      if (!ac.signal.aborted) setPending({ workspace, runIds: r.ok ? r.data.pending.filter((p) => p.error === null).map((p) => p.run_id) : [] });
    });
    return () => ac.abort();
  }, [provider, workspace, ex.run]);
  if (workspace === null || ex.run !== null || pending === null || pending.workspace !== workspace) return null;
  const open = pending.runIds.filter((id) => !ex.dismissedClarifications.has(id));
  if (!open.length) return null;
  const runId = open[0]!;
  return (
    <div data-testid="pending-clarification" data-run={runId}>
      <GoalClarificationCard workspace={workspace} runId={runId} onCancel={() => ex.dismissClarification(runId)} />
      {open.length > 1 ? <p className="muted small">{open.length - 1} more earlier run{open.length === 2 ? '' : 's'} also wait{open.length === 2 ? 's' : ''} on your answers.</p> : null}
    </div>
  );
}

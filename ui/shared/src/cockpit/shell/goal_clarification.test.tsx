/**
 * GOAL-CLARIFICATION-001 in the cockpit: a run that stopped before planning for decisions only the person can make shows "Clarification Required" (the goal, each
 * question and why, the model's suggestions labelled as suggestions, a free-text answer, Submit and Cancel); the answers go to Kriya ONCE and the continuation is a NEW
 * run the host starts with nothing but the stopped run's id. After the window loses the run (Cancel here, a restart in life) the questions come back from Kriya's records
 * (`clarification.pending`), and submitted answers are offered as Continue - never submitted twice. The scripted fixture host stands for the real one; the backend rules
 * are pinned in tests/test_goal_clarification_001.py.
 */
import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { clarificationAnswers, deriveOutcome } from '../core';
import type { LaunchStatus } from '../../model/kup';
import { CLARIFICATION_QUESTIONS, LAUNCH_ID } from '../providers/fixture/fixtureExecution';
import { renderWorkspaceShell } from '../testing/harness';

const WS = '/fixture/workspace';
const GOAL = 'Write a report of the repository modules.';

async function stopForClarification() {
  const { host } = renderWorkspaceShell({ fixture: { workspace: WS, execution: { outcome: 'clarification' } } });
  await screen.findByRole('navigation', { name: 'Destinations' });
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Destinations' })).getByRole('button', { name: 'Project' }));
  fireEvent.change(await screen.findByRole('textbox', { name: 'Engineering goal' }), { target: { value: GOAL } });
  await waitFor(() => expect(screen.getByRole('button', { name: /^Start Run$/ })).toBeEnabled());
  fireEvent.click(screen.getByRole('button', { name: /^Start Run$/ }));
  await screen.findByRole('region', { name: 'Current run' });
  act(() => host.exec!.finish());
  return { host, card: await screen.findByTestId('goal-clarification') };
}

describe('Clarification Required', () => {
  it('shows the goal, every question with why, suggestions labelled as the model\'s, and holds Submit until every question is answered', async () => {
    const { host, card } = await stopForClarification();
    expect(await screen.findByRole('heading', { name: 'Clarification required' })).toBeInTheDocument();
    expect(card).toHaveAttribute('data-state', 'open');
    expect(within(card).getByTestId('clarification-goal')).toHaveTextContent(GOAL);
    for (const q of CLARIFICATION_QUESTIONS) {
      const block = within(card).getByTestId(`clarification-question-${q.id}`);
      expect(block).toHaveTextContent(q.question);
      expect(block).toHaveTextContent(q.why);
    }
    expect(card).toHaveTextContent('proposed by the model; not facts');
    expect(card).toHaveTextContent('Log level: INFO');                   // the disclosed OPTIONAL default, never asked
    expect(card.textContent).not.toMatch(/Run again|View Changes/);      // nothing was generated: no change actions
    const submit = within(card).getByRole('button', { name: 'Submit answers' });
    expect(submit).toBeDisabled();
    fireEvent.click(within(card).getByRole('radio', { name: 'JSON' }));
    expect(submit).toBeDisabled();                                       // the second question is still open
    expect(host.exec!.clarificationSubmissions).toEqual([]);
  });

  it('Submit sends the answers ONCE and starts the continuation as a NEW run carrying only the stopped run id; it then runs to its own outcome', async () => {
    const { host, card } = await stopForClarification();
    fireEvent.click(within(card).getByRole('radio', { name: 'JSON' }));
    fireEvent.change(within(card).getByRole('textbox', { name: 'Your answer to question 2' }), { target: { value: '  reports/modules.json ' } });
    fireEvent.click(within(card).getByRole('button', { name: 'Submit answers' }));
    await waitFor(() => expect(host.exec!.starts).toHaveLength(2));
    expect(host.exec!.clarificationSubmissions.map((s) => JSON.parse(s as string))).toEqual([[{ question_id: 'd1', option_id: 'o2' }, { question_id: 'd2', text: 'reports/modules.json' }]]);
    expect(host.exec!.starts[1]).toEqual({ workspace: WS, goal: '', continue_clarification: LAUNCH_ID });
    act(() => host.exec!.finish());
    await waitFor(() => expect(screen.getByRole('region', { name: 'Current run' })).toHaveAttribute('data-outcome', 'success'));
    expect(screen.queryByTestId('goal-clarification')).toBeNull();
  });

  it('Cancel closes the questions in this window and writes nothing; a window opened again (an application restart) brings them back from Kriya\'s records', async () => {
    const { host, card } = await stopForClarification();
    fireEvent.click(within(card).getByRole('button', { name: 'Cancel' }));
    expect(await screen.findByRole('textbox', { name: 'Engineering goal' })).toBeInTheDocument();
    expect(screen.queryByTestId('pending-clarification')).toBeNull();          // not offered again in this window
    expect(host.exec!.clarificationSubmissions).toEqual([]);
    expect(host.exec!.starts).toHaveLength(1);
    cleanup();                                                                 // the window goes away; Kriya's records stay
    renderWorkspaceShell({ host, fixture: { workspace: WS, execution: { outcome: 'clarification' } } });
    await screen.findByRole('navigation', { name: 'Destinations' });
    fireEvent.click(within(screen.getByRole('navigation', { name: 'Destinations' })).getByRole('button', { name: 'Project' }));
    const restored = await screen.findByTestId('pending-clarification');      // read from clarification.pending, not window memory
    expect(restored).toHaveAttribute('data-run', LAUNCH_ID);
    expect(await within(restored).findByTestId('goal-clarification')).toHaveAttribute('data-state', 'open');
    expect(within(restored).getByTestId('clarification-goal')).toHaveTextContent(GOAL);
  });

  it('after a restart, answers Kriya already holds are shown with Continue and continue without a second submission', async () => {
    const { host } = await stopForClarification();
    expect('data' in host.exec!.clarificationAnswer(LAUNCH_ID, JSON.stringify([{ question_id: 'd1', option_id: 'o1' }, { question_id: 'd2', text: 'out.txt' }]))).toBe(true);
    cleanup();
    renderWorkspaceShell({ host, fixture: { workspace: WS, execution: { outcome: 'clarification' } } });
    await screen.findByRole('navigation', { name: 'Destinations' });
    fireEvent.click(within(screen.getByRole('navigation', { name: 'Destinations' })).getByRole('button', { name: 'Project' }));
    const restored = await screen.findByTestId('pending-clarification');
    const submitted = await within(restored).findByTestId('clarification-submitted');
    expect(submitted).toHaveTextContent('Plain text');
    expect(submitted).toHaveTextContent('out.txt');
    expect(within(restored).queryByRole('button', { name: 'Submit answers' })).toBeNull();
    fireEvent.click(within(restored).getByRole('button', { name: 'Continue' }));
    await waitFor(() => expect(host.exec!.starts).toHaveLength(2));
    expect(host.exec!.starts[1]).toEqual({ workspace: WS, goal: '', continue_clarification: LAUNCH_ID });
    expect(host.exec!.clarificationSubmissions).toHaveLength(1);
  });
});

describe('the pure parts', () => {
  const ended = (goal_clarification: Record<string, unknown> | undefined, terminal = 'FAILURE') => ({
    launch: { phase: 'ENDED', run: { run_id: LAUNCH_ID }, approval_required: null, pending_approval: null, declined_decisions: [],
      ended: { at: 'x', exit_code: 1, workflow_status: 'clarification_required', quality_gates_passed: false, failure_category: 'GOAL_CLARIFICATION_REQUIRED', trace_run_id: null, error: 'Kriya needs 2 decision(s)', note: '', ...(goal_clarification ? { goal_clarification } : {}) } },
    run_record: { found: true, terminal_status: terminal, commit_result: null }, liveness: 'ended',
  }) as unknown as LaunchStatus;

  it('the outcome is clarification_required only for Kriya\'s typed status, and a recorded SUCCESS always wins', () => {
    expect(deriveOutcome(ended({ status: 'GOAL_CLARIFICATION_REQUIRED' }), false, null)?.kind).toBe('clarification_required');
    expect(deriveOutcome(ended({ status: 'GOAL_CLARIFICATION_ROUND_LIMIT' }), false, null)?.kind).toBe('failure');
    expect(deriveOutcome(ended(undefined), false, null)?.kind).toBe('failure');
    expect(deriveOutcome(ended({ status: 'GOAL_CLARIFICATION_REQUIRED' }, 'SUCCESS'), false, null)?.kind).toBe('success');
  });

  it('answers: every question needs a listed option or non-empty words; text is trimmed; an option outside the list is refused', () => {
    const qs = CLARIFICATION_QUESTIONS as never;
    expect(clarificationAnswers(qs, { d1: { option: 'o2', text: '' } })).toEqual({ problem: 'Answer every question before submitting.' });
    expect(clarificationAnswers(qs, { d1: { option: 'o2', text: '' }, d2: { option: null, text: '   ' } })).toEqual({ problem: 'Answer every question before submitting.' });
    expect(clarificationAnswers(qs, { d1: { option: 'o9', text: '' }, d2: { option: null, text: 'x' } })).toHaveProperty('problem');
    expect(clarificationAnswers(qs, { d1: { option: 'o2', text: '' }, d2: { option: null, text: ' a.json ' } })).toEqual({ answers: [{ question_id: 'd1', option_id: 'o2' }, { question_id: 'd2', text: 'a.json' }] });
  });
});

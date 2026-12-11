/** PLAN-CORRECTION-AUTHORITY-001: a plan review that stopped unanswered (expired, the application closed) is found again after a restart and offers BOTH of its
 * optional questions - "Change the plan" and "Change what the software must do" - each sent with its own question id, or neither. */
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

const sent = vi.hoisted(() => ({ answers: [] as unknown[] }));
const status = {
  run_id: 'r1', status: 'PLAN_REVIEW', answers: null, continuation: null,
  questions: { run_id: 'r1', goal: 'Add a cache.', round: 1, status: 'PLAN_REVIEW', assumptions: [], plan_review: { units: [{ id: 's1', description: 'write the cache' }] },
    questions: [
      { id: 'plan-review-plan', question: 'What should Kriya change in the plan?', optional: true, options: [], why: '', goal_quote: '', requirement_ids: [] },
      { id: 'plan-review', question: 'What must the software do differently?', optional: true, options: [], why: '', goal_quote: '', requirement_ids: [] },
    ] },
};
vi.mock('../core/context', async (original) => ({ ...(await original<typeof import('../core/context')>()), useProvider: () => ({
  clarificationStatus: async () => ({ ok: true, data: status }),
  clarificationAnswer: async (_w: string, _r: string, answers: unknown[]) => { sent.answers.push(answers); return { ok: true, data: {} }; },
}) }));
vi.mock('../core/execution', async (original) => ({ ...(await original<typeof import('../core/execution')>()), useExecution: () => ({ starting: false, locked: false, refusal: null, continueClarification: async () => undefined }) }));

import { GoalClarificationCard } from '../core/GoalClarification';

describe('a stopped plan review', () => {
  it('offers both boxes and sends each with its own question id', async () => {
    render(<GoalClarificationCard workspace="/w" runId="r1" onCancel={() => undefined} />);
    const plan = await screen.findByLabelText('Changes to the plan');
    fireEvent.change(plan, { target: { value: ' Make s9 depend on s4. ' } });
    fireEvent.change(screen.getByLabelText('Changes to what the software must do'), { target: { value: 'Cap the cache at 100.' } });
    fireEvent.click(screen.getByText('Replan & Review'));
    await waitFor(() => expect(sent.answers).toEqual([[{ question_id: 'plan-review-plan', text: 'Make s9 depend on s4.' }, { question_id: 'plan-review', text: 'Cap the cache at 100.' }]]));
  });
});

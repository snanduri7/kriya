/** PLAN-REVIEW-001 (owner GO 2026-12-11): the plan review card and decider. Pinned: the validated plan is shown with Approve & Continue / Request Changes / Cancel Run;
 * Request Changes sends the person's trimmed corrections and nothing without them; a decision is sent only for the review and fingerprint that were SHOWN; a plan review is
 * never read as a change review when the run's outcome is derived. */
import { fireEvent, render, screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { LaunchStatus } from '../../model/kup';

const api = vi.hoisted(() => ({ current: {} as Record<string, unknown> }));
vi.mock('../core/execution', async (original) => ({ ...(await original<typeof import('../core/execution')>()), useExecution: () => api.current }));

import { PlanReviewCard, activePlanReview, activeReview, createPlanReviewDecider, notificationFor, runPhase, NO_PROGRESS, type PendingPlanReviewView, type PlanDecisionState, type RunView } from '../core';

const LAUNCH_ID = '20261211T101010-abcdef01';
const REVIEW_ID = 'ra-' + 'c1'.repeat(12);
const FP = 'sha256:' + 'd2'.repeat(32);
const pending = (over: Record<string, unknown> = {}) => ({
  review_id: REVIEW_ID, sequence: 1, kind: 'plan_review', status: 'PENDING', requested_at: '2026-12-11T10:11:00+00:00', expires_at: '2026-12-11T11:11:00+00:00', candidate_digest: FP,
  decisions: ['approve', 'request_changes', 'cancel'], changes_allowed: true, decision: null,
  bindings: { run_id: LAUNCH_ID, plan_hash: 'sha256:' + '1b'.repeat(32), effective_goal_sha256: 'e'.repeat(64), config_fingerprint: 'f'.repeat(64) },
  plan_review: { goal: 'Add a cache to the user lookup service.', requirements: [{ id: 'REQ-1', text: 'Add a cache', source: 'goal' }],
    units: [{ id: 's1', description: 'write the cache', depends_on: [], files: [{ path: 'cache.py', action: 'create' }], requirement_ids: ['REQ-1'], verification: ['compile'] }],
    choices: [], invariants: [], acceptance: [], assumptions: [], prior_corrections: [], note: 'This is Kriya\'s validated plan. Nothing has been implemented or verified yet.' },
  ...over,
}) as unknown as PendingPlanReviewView;
const statusWith = (review: unknown) => ({ liveness: 'live', launch: { phase: 'RUNNING', pending_approval: review, approval_history: [], requested_at: null }, run_record: { found: false } }) as unknown as LaunchStatus;
const idle: PlanDecisionState = { state: 'idle' };

function mount(review = pending()) {
  const sent: unknown[][] = [];
  api.current = { canDecidePlanReview: true, planDecision: idle, decidePlanReview: async (...args: unknown[]) => { sent.push(args); } };
  render(<PlanReviewCard review={review} launchId={LAUNCH_ID} />);
  return { sent, card: screen.getByRole('region', { name: 'Plan review' }) };
}

describe('plan review', () => {
  it('shows the validated plan and sends approve, cancel and request_changes with the person\'s corrections only', () => {
    const { sent, card } = mount();
    expect(within(card).getByTestId('plan-units')).toHaveTextContent('write the cache');
    expect(within(card).getByTestId('plan-units')).toHaveTextContent('create cache.py');
    expect(within(card).getAllByRole('button').map((b) => b.textContent)).toEqual(['Cancel Run', 'Request Changes…', 'Approve & Continue']);
    fireEvent.click(within(card).getByText('Approve & Continue'));
    fireEvent.click(within(card).getByText('Cancel Run'));
    fireEvent.click(within(card).getByText('Request Changes…'));
    const send = within(card).getByText('Send Changes') as HTMLButtonElement;
    expect(send.disabled).toBe(true);   // nothing is sent without corrections
    fireEvent.change(within(card).getByTestId('plan-corrections-input'), { target: { value: '  Use an LRU of 100 entries.\n ' } });
    fireEvent.click(send);
    expect(sent).toEqual([['approve', REVIEW_ID, FP], ['cancel', REVIEW_ID, FP], ['request_changes', REVIEW_ID, FP, 'Use an LRU of 100 entries.']]);
  });

  it('a decision is sent only for the review shown, and a plan review is its own subject (never a change review)', async () => {
    const decided: unknown[] = [];
    const states: PlanDecisionState[] = [];
    const run = { launchId: LAUNCH_ID, workspace: '/w', stage: 'running', planReview: pending(), review: null, runtimeReview: null, verifierReview: null } as unknown as RunView;
    const decide = createPlanReviewDecider({ port: { decidePlanReview: async (r: unknown) => { decided.push(r); return { accepted: true, code: 'ACCEPTED', message: '', launch_id: LAUNCH_ID, review_id: REVIEW_ID, decision: 'approve', decided_at: 'x' }; } } as never, run: () => run, set: (s) => states.push(s) });
    await decide('approve', REVIEW_ID, 'sha256:' + '00'.repeat(32));
    expect(decided).toEqual([]);
    expect(states.at(-1)).toMatchObject({ state: 'refused', code: 'STALE_REVIEW' });
    await decide('request_changes', REVIEW_ID, FP, '   ');
    expect(decided).toEqual([]);
    await decide('request_changes', REVIEW_ID, FP, ' Keep it in memory ');
    expect(decided).toEqual([{ workspace: '/w', launch_id: LAUNCH_ID, review_id: REVIEW_ID, plan_fingerprint: FP, decision: 'request_changes', corrections: 'Keep it in memory' }]);
    expect(activePlanReview(statusWith(pending()))?.review_id).toBe(REVIEW_ID);
    expect(activeReview(statusWith(pending()))).toBeNull();
    expect(notificationFor(run)).toMatchObject({ kind: 'approval_required' });
    expect(runPhase({ ...run, progress: NO_PROGRESS } as RunView)).toMatchObject({ state: 'WAITING_FOR_APPROVAL', needsAction: true });
  });
});

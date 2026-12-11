/**
 * PLAN-CORRECTION-AUTHORITY-001 (owner GO 0.0.26): the plan-review proxy relays the person's two Request Changes boxes in their own frame fields - the
 * "Change what the software must do" text as `rationale` (as every plan-review correction was before) and the "Change the plan" text as `plan_corrections` -
 * and nothing that is not exactly one of them. Kriya (kriya/control/review_channel.py rationale_refused) re-checks every field.
 */
import { describe, expect, it } from 'vitest';
import { PlanReviewHost } from '../src/main/plan_review_host';
import { validateDecidePlanReview } from '../src/main/ipc_contract';
import type { ChannelDecisionRequest } from '../src/main/review_channel';

const WS = '/Users/x/project';
const base = { workspace: WS, launch_id: '20261211T101010-abcdef01', review_id: 'ra-' + 'a1'.repeat(12), plan_fingerprint: 'sha256:' + 'b2'.repeat(32) };

describe('plan review requests', () => {
  it('request_changes carries either box or both; every other decision carries neither; an empty or untrimmed text is refused', () => {
    expect(validateDecidePlanReview({ ...base, decision: 'request_changes', plan_corrections: 'Make s9 depend on s4.' })).toMatchObject({ ok: true, value: { plan_corrections: 'Make s9 depend on s4.' } });
    expect(validateDecidePlanReview({ ...base, decision: 'request_changes', corrections: 'Cap the cache at 100.', plan_corrections: 'Make s9 depend on s4.' }))
      .toMatchObject({ ok: true, value: { corrections: 'Cap the cache at 100.', plan_corrections: 'Make s9 depend on s4.' } });
    expect(validateDecidePlanReview({ ...base, decision: 'request_changes' }).ok).toBe(false);
    expect(validateDecidePlanReview({ ...base, decision: 'request_changes', plan_corrections: '' }).ok).toBe(false);
    expect(validateDecidePlanReview({ ...base, decision: 'request_changes', plan_corrections: ' x ' }).ok).toBe(false);
    expect(validateDecidePlanReview({ ...base, decision: 'approve', plan_corrections: 'x' }).ok).toBe(false);
    expect(validateDecidePlanReview({ ...base, decision: 'request_changes', corrections: 'x', other: 'y' }).ok).toBe(false);
    expect(validateDecidePlanReview({ ...base, decision: 'approve' })).toEqual({ ok: true, value: { ...base, decision: 'approve' } });
  });

  it('relays each box in its own frame field', async () => {
    const sent: ChannelDecisionRequest[] = [];
    const host = new PlanReviewHost({ channel: { decide: async (r) => { sent.push(r); return { accepted: true, code: 'ACCEPTED' }; } },
      prepare: () => ({ ok: true, executable: '/k', env: {} }), currentWorkspace: () => WS });
    await host.decide({ ...base, decision: 'request_changes', plan_corrections: 'Make s9 depend on s4.' });
    await host.decide({ ...base, decision: 'request_changes', corrections: 'Cap the cache at 100.', plan_corrections: 'Make s9 depend on s4.' });
    expect(sent.map(({ rationale, plan_corrections }) => ({ rationale, plan_corrections }))).toEqual([
      { rationale: undefined, plan_corrections: 'Make s9 depend on s4.' }, { rationale: 'Cap the cache at 100.', plan_corrections: 'Make s9 depend on s4.' }]);
    expect('rationale' in (sent[0] ?? {})).toBe(false);
  });
});

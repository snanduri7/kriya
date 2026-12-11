/**
 * Plan review, host side (PLAN-REVIEW-001, owner GO 2026-12-11). Pure: no Electron import - the open-workspace check is injected.
 *
 * ONE subject: the person's decision on Kriya's VALIDATED plan before any Developer generation. Approve continues the same run; Request Changes ends it with the
 * person's corrections, which Kriya records as goal decisions of a linked replan; Cancel ends it with nothing generated. It is not a source approval or a grant: no
 * file is written by it, and Kriya's waiter binds the decision to the exact review (its id, fingerprint and the capability it drew) before the run acts on it.
 */
import { validateDecidePlanReview } from './ipc_contract';
import type { Prepared } from './execution_host';
import type { DecideApprovalResult } from './approval_host';
import { decisionAnswer, type ChannelAnswer, type ChannelDecisionRequest } from './review_channel';

export const PLAN_REVIEW_KIND = 'plan_review' as const;

export interface PlanReviewDeps {
  channel: { decide(request: ChannelDecisionRequest): Promise<ChannelAnswer> };
  now?(): Date;
  prepare(): Prepared | null;
  currentWorkspace(): string | null;
  log?(line: string): void;
}

const refused = (code: string, message: string): DecideApprovalResult => ({ accepted: false, code, message, launch_id: null, review_id: null, decision: null, decided_at: null });

export class PlanReviewHost {
  private inFlight = false;

  constructor(private readonly deps: PlanReviewDeps) {}

  async decide(raw: unknown): Promise<DecideApprovalResult> {
    const request = validateDecidePlanReview(raw);
    if (!request.ok) return refused('INVALID_REQUEST', request.message);
    if (this.inFlight) return refused('DECISION_IN_FLIGHT', 'a decision is already being recorded');
    const prepared = this.deps.prepare();
    if (prepared === null) return refused('EXECUTION_UNAVAILABLE', 'this build has no Kriya execution backend (fixture mode)');
    if (!prepared.ok) return refused('HOST_ERROR', `kriya not launched: ${prepared.message}`);
    const { workspace, decision, corrections, plan_corrections } = request.value;
    if (this.deps.currentWorkspace() !== workspace) return refused('WORKSPACE_NOT_OPEN', 'that folder is not the workspace currently open; a decision can only be recorded for the open folder');
    this.inFlight = true;
    try {
      const relay: ChannelDecisionRequest = { launch_id: request.value.launch_id, review_id: request.value.review_id, kind: PLAN_REVIEW_KIND, candidate_digest: request.value.plan_fingerprint, decision,
        ...(corrections !== undefined ? { rationale: corrections } : {}), ...(plan_corrections !== undefined ? { plan_corrections } : {}) };
      const answer = await this.deps.channel.decide(relay);
      if (!answer.accepted) this.deps.log?.(`plan-review decision not accepted: ${answer.code}`);
      return decisionAnswer(relay, answer, this.deps.now?.() ?? new Date());
    } finally {
      this.inFlight = false;
    }
  }
}

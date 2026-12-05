/**
 * DESKTOP-VERIFIER-RATIONALE-001 (owner GO 2026-12-05, live-6 run 20261205T112636-78192815 s7) against the REAL Kriya: the real `kriya generate --json --launch-id` command, launch
 * record, run coordinator, the REAL verifier semantic review path (`request_verifier_semantic_review`, the call the workflow makes), the REAL semantic authority
 * (`VerifierSemanticLedger.after_decision`, applied by fixtures/controlled_kriya.py exactly as the loop applies it), the real `launch.status` read process, the run's real private
 * review channel - and in front of them the renderer's own decider (`createVerifierSemanticDecider`) calling the main process's VerifierSemanticHost, as the IPC handler does
 * (main.ts: `verifierSemantics.decide(raw)`), with a SCRIPTED native confirmation. Only the workflow body that would call a model is the controlled stand-in.
 *
 * What this proves that the unit tests cannot: the rationale the person confirmed is the rationale Kriya records and the authority uses, byte for byte; a decision without a usable
 * rationale reaches neither the confirmation nor Kriya; a rationale the host did not normalize is refused by Kriya itself and the REAL record stays PENDING; the accepted decision
 * permits exactly one regeneration; the other two words are unchanged. No model is called. Needs the repository's .venv (skipped, loudly, when absent).
 */
import { execFileSync, spawnSync } from 'node:child_process';
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { createVerifierSemanticDecider, type SemanticDecisionState } from '@kriya-ui/shared/src/cockpit/core/execution';
import { ExecutionHost } from '../src/main/execution_host';
import { launchExecution } from '../src/main/execution_process';
import { ReviewChannelHost } from '../src/main/review_channel';
import type { KupRequest } from '../src/main/ipc_contract';
import { KriyaService } from '../src/main/kriya_service';
import { VerifierSemanticHost, semanticConfirmationDialog, type SemanticVerifierIdentity } from '../src/main/verifier_semantic_host';

const ROOT = join(__dirname, '..', '..', '..');
const PYTHON = join(ROOT, '.venv', 'bin', 'python');
const CONTROLLED = join(__dirname, 'fixtures', 'controlled_kriya.py');
const available = existsSync(PYTHON);
type Json = Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any

const FIXED_PATH = '/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin';
const gitCandidates = (path: string) => path.split(':').map((d) => `${d}/git`).filter((c) => existsSync(c)).map((c) => ({ path: c, works: spawnSync(c, ['--version'], { encoding: 'utf8' }).status === 0 }));
let counter = 0;
const mint = () => { counter += 1; return `20261205T1210${String(counter).padStart(2, '0')}-${(0xabcf0000 + counter).toString(16)}`; };
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
const RATIONALE = 'counts() expects 3, but the fixture holds 2 items and the contract defines count() as the number of items held.';

describe.skipIf(!available)('verifier semantic review with a rationale against real Kriya', () => {
  let base = ''; let state = ''; let config = ''; let home = '';
  let env: Record<string, string> = {};
  let service: KriyaService;
  let nativeAnswer = true;
  const dialogs: Array<{ decision: string; files: readonly SemanticVerifierIdentity[]; rationale?: string; detail: string }> = [];

  const read = async (request: KupRequest): Promise<Json> => {
    const out = await service.request(request);
    if (out.kind !== 'json') throw new Error(`read failed: ${out.code} ${out.message}`);
    return out.json as Json;
  };
  const executable = (name: string, script: Json): string => {
    const path = join(base, `kriya-${name}`);
    writeFileSync(path, `#!/bin/sh\nexport KRIYA_CONTROLLED_SCRIPT='${JSON.stringify(script)}'\nexec '${PYTHON}' '${CONTROLLED}' "$@"\n`);
    chmodSync(path, 0o755);
    return path;
  };
  const workspace = (name: string): string => {
    const dir = join(base, 'ws', name);
    mkdirSync(dir, { recursive: true });
    writeFileSync(join(dir, 'a.txt'), 'a');
    writeFileSync(join(dir, 'kriya.yaml'), 'llm:\n  context_window: 32768\n');
    return realpathSync(dir);
  };
  const reviewChannels = new ReviewChannelHost();
  const host = (ws: string, exe: string) => new ExecutionHost({
    channels: reviewChannels, launch: launchExecution, prepare: () => ({ ok: true, executable: exe, env: { ...env } }), currentWorkspace: () => ws, mintLaunchId: mint, now: () => new Date(),
    preflight: (w) => read({ operation: 'execution.preflight', workspace: w }), graceMs: 4000,
  });
  /** The main process's host, exactly as main.ts builds it (status = launch.status; the native confirmation is scripted and records what it was asked to show). */
  const mainHost = (ws: string) => new VerifierSemanticHost({
    channel: reviewChannels, prepare: () => ({ ok: true, executable: join(ROOT, '.venv', 'bin', 'kriya'), env: { ...env } }),
    status: (workspaceArg, launchId) => read({ operation: 'launch.status', workspace: workspaceArg, launch_id: launchId }),
    confirm: async (decision, files, rationale) => { dialogs.push({ decision, files, rationale, detail: semanticConfirmationDialog(decision, files, rationale).detail }); return nativeAnswer; },
    currentWorkspace: () => ws,
  });
  /** The renderer's decider over the IPC boundary: the port calls the main host with the request object the renderer built (main.ts' handler passes it unchanged). */
  const renderer = (ws: string, id: string, pending: Json, states: SemanticDecisionState[]) => createVerifierSemanticDecider({
    port: { decideVerifierSemantic: (request: unknown) => mainHost(ws).decide(JSON.parse(JSON.stringify(request))) } as never,
    run: () => ({ launchId: id, workspace: ws, semanticReview: pending } as never), set: (s) => states.push(s),
  });
  const status = async (ws: string, id: string): Promise<Json> => (await read({ operation: 'launch.status', workspace: ws, launch_id: id })).data as Json;
  async function untilPending(ws: string, id: string, ms = 60_000): Promise<Json> {
    const end = Date.now() + ms;
    for (;;) {
      const s = await read({ operation: 'launch.status', workspace: ws, launch_id: id });
      const pending = s.error ? null : (s.data as Json).launch.pending_approval;
      if (pending && pending.status === 'PENDING' && pending.kind === 'verifier_semantic_review') return pending;
      if (Date.now() > end) throw new Error('no pending semantic review appeared');
      await sleep(50);
    }
  }
  async function untilExited(h: ExecutionHost, ms = 60_000) { const end = Date.now() + ms; while (h.state().phase !== 'exited') { if (Date.now() > end) throw new Error('execution did not exit'); await sleep(40); } }
  const start = async (name: string) => {
    const ws = workspace(name);
    const rulingOut = join(base, `ruling-${name}.json`);
    const h = host(ws, executable(name, { outcome: 'semantic_review', step_ms: 50, ruling_out: rulingOut }));
    const id = (await h.start({ workspace: ws, goal: 'Count the widget items.' })).launch_id!;
    const pending = await untilPending(ws, id);
    return { ws, h, id, pending, ruling: () => JSON.parse(readFileSync(rulingOut, 'utf8')) as Json };
  };

  beforeAll(() => {
    base = mkdtempSync(join(tmpdir(), 'kriya-gui-semantic-'));
    state = join(base, 'state'); config = join(base, 'config'); home = join(base, 'home');
    for (const d of [state, config, home, join(base, 'ws')]) mkdirSync(d);
    let childPath = FIXED_PATH;
    if (!(gitCandidates(FIXED_PATH)[0]?.works ?? false)) {
      const working = gitCandidates(process.env.PATH ?? '').concat(gitCandidates(FIXED_PATH)).find((c) => c.works);
      if (working) { mkdirSync(join(base, 'bin')); symlinkSync(working.path, join(base, 'bin', 'git')); childPath = `${join(base, 'bin')}:${FIXED_PATH}`; }
    }
    env = { HOME: home, KRIYA_STATE_DIR: state, PYTHONDONTWRITEBYTECODE: '1', PATH: childPath };
    service = new KriyaService({ executable: join(ROOT, '.venv', 'bin', 'kriya'), cwd: config, env });
    execFileSync(PYTHON, ['-c', 'import kriya.cli'], { env: { PATH: process.env.PATH ?? '', ...env }, cwd: config });
  }, 120_000);
  afterAll(async () => { await service?.stop(); if (base) rmSync(base, { recursive: true, force: true }); });

  it('INVALID with a rationale, end to end: confirmed text = relayed text = recorded text = the authority\'s text, and exactly ONE regeneration is permitted', async () => {
    const { ws, h, id, pending, ruling } = await start('invalid');
    dialogs.length = 0; nativeAnswer = true;
    expect(pending).toMatchObject({ kind: 'verifier_semantic_review', verified: true, review_phase: 'failing_verifier', verifier_unit_id: 's7' });
    const states: SemanticDecisionState[] = [];
    await renderer(ws, id, pending, states)('expectation_invalid', pending.review_id, pending.semantic_fingerprint, `  ${RATIONALE} `);   // the person's text, untrimmed
    expect(states.at(-1)).toEqual({ state: 'accepted', reviewId: pending.review_id, decision: 'expectation_invalid' });
    expect(dialogs).toHaveLength(1);
    expect(dialogs[0]).toMatchObject({ decision: 'expectation_invalid', rationale: RATIONALE });
    expect(dialogs[0]!.files).toEqual(pending.verifier_files.map((f: Json) => ({ path: f.path, sha256: f.sha256 })));
    expect(dialogs[0]!.detail.split('\n')).toContain(RATIONALE);
    await untilExited(h);
    const done = await status(ws, id);
    expect(done.launch.pending_approval).toMatchObject({ kind: 'verifier_semantic_review', status: 'DECIDED', decision: { decision: 'expectation_invalid', rationale: RATIONALE, source: 'review-channel' } });
    const r = ruling();
    expect(r).toMatchObject({ fingerprint: pending.semantic_fingerprint, decision: 'expectation_invalid', decision_rationale: RATIONALE });
    expect(r.rulings).toEqual([
      { action: 'regenerate_verifier', reason_code: null, rationale: RATIONALE },
      { action: 'needs_review', reason_code: 'VERIFIER_SEMANTIC_REGENERATION_ALREADY_USED', rationale: null },
    ]);
    expect(done.run_record).toMatchObject({ found: true, terminal_status: 'SUCCESS' });
  }, 180_000);

  it('live-6 boundary: INVALID without a usable rationale reaches neither the confirmation nor Kriya; a non-canonical one is refused by Kriya; the REAL record stays PENDING', async () => {
    const { ws, h, id, pending, ruling } = await start('missing');
    dialogs.length = 0; nativeAnswer = true;
    const states: SemanticDecisionState[] = [];
    const decide = renderer(ws, id, pending, states);
    for (const bad of [undefined, '', '   ', 'two\nlines', 'x'.repeat(601)]) {
      await decide('expectation_invalid', pending.review_id, pending.semantic_fingerprint, bad);
      expect(states.at(-1)).toMatchObject({ state: 'refused', code: 'RATIONALE_REQUIRED' });
    }
    // the main process refuses the live-6 request shape itself (a renderer that skipped the check)
    expect(await mainHost(ws).decide({ workspace: ws, launch_id: id, review_id: pending.review_id, semantic_fingerprint: pending.semantic_fingerprint, decision: 'expectation_invalid' }))
      .toMatchObject({ accepted: false, code: 'INVALID_REQUEST' });
    expect(dialogs).toEqual([]);
    // a relay that bypasses the host's normalization: Kriya's own channel refuses it, typed, and records nothing
    const bypass = await reviewChannels.decide({ launch_id: id, review_id: pending.review_id, kind: 'verifier_semantic_review', candidate_digest: pending.semantic_fingerprint, decision: 'expectation_invalid', rationale: ` ${RATIONALE}` });
    expect(bypass).toEqual({ accepted: false, code: 'RATIONALE_INVALID' });
    // a rationale Kriya's redaction owner would change is refused by Kriya too (the host cannot see it)
    const secret = await mainHost(ws).decide({ workspace: ws, launch_id: id, review_id: pending.review_id, semantic_fingerprint: pending.semantic_fingerprint, decision: 'expectation_invalid', rationale: 'api_key=sk-abcdefghijklmnopqrstuvwx is expected' });
    expect(secret).toMatchObject({ accepted: false, code: 'RATIONALE_INVALID' });
    expect((await status(ws, id)).launch.pending_approval).toMatchObject({ status: 'PENDING', decision: null });
    // a native Cancel records nothing either
    nativeAnswer = false;
    await decide('expectation_invalid', pending.review_id, pending.semantic_fingerprint, RATIONALE);
    expect(states.at(-1)).toEqual({ state: 'declined', reviewId: pending.review_id });
    expect((await status(ws, id)).launch.pending_approval).toMatchObject({ status: 'PENDING' });
    // the review is still answerable: cannot_decide is unchanged (no confirmation, no rationale, no regeneration)
    nativeAnswer = true;
    dialogs.length = 0;
    await decide('cannot_decide', pending.review_id, pending.semantic_fingerprint, RATIONALE);
    expect(states.at(-1)).toEqual({ state: 'accepted', reviewId: pending.review_id, decision: 'cannot_decide' });
    expect(dialogs).toEqual([]);
    await untilExited(h);
    const done = await status(ws, id);
    expect(done.launch.pending_approval.decision).toMatchObject({ decision: 'cannot_decide' });
    expect(done.launch.pending_approval.decision.rationale).toBeUndefined();
    expect(ruling().rulings[0]).toEqual({ action: 'needs_review', reason_code: 'VERIFIER_SEMANTIC_CANNOT_DECIDE', rationale: null });
    expect(done.run_record).toMatchObject({ found: true, terminal_status: 'FAILURE' });
  }, 180_000);

  it('VALID is unchanged: confirmed without a rationale, recorded without one, and the authority proceeds with no regeneration; a stale fingerprint is refused first', async () => {
    const { ws, h, id, pending, ruling } = await start('valid');
    dialogs.length = 0; nativeAnswer = true;
    const states: SemanticDecisionState[] = [];
    const decide = renderer(ws, id, pending, states);
    await decide('expectation_valid', pending.review_id, 'sha256:' + '0'.repeat(64));
    expect(states.at(-1)).toMatchObject({ state: 'refused', code: 'STALE_REVIEW' });
    await decide('expectation_valid', pending.review_id, pending.semantic_fingerprint, RATIONALE);   // a rationale handed to VALID is never sent
    expect(states.at(-1)).toEqual({ state: 'accepted', reviewId: pending.review_id, decision: 'expectation_valid' });
    expect(dialogs).toHaveLength(1);
    expect(dialogs[0]!.rationale).toBeUndefined();
    await untilExited(h);
    const done = await status(ws, id);
    expect(done.launch.pending_approval.decision).toMatchObject({ decision: 'expectation_valid' });
    expect(done.launch.pending_approval.decision.rationale).toBeUndefined();
    expect(ruling().rulings).toEqual([{ action: 'proceed', reason_code: null, rationale: null }, { action: 'proceed', reason_code: null, rationale: null }]);
  }, 180_000);
});

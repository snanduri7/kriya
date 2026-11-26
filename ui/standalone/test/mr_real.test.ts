/**
 * Multi-repo cockpit against the REAL `kriya kup-stdio` (the only transport that serves it): `mr.list` / `mr.status` answer from the coordinator's
 * durable record and the approval store's OWN verification, through the same persistent transport the application uses. The record and the approval
 * are written by Kriya's own writers (mr_approval.save_coordination_state / grant_set_approval) into a disposable HOME - never an operator's
 * authority home and never an MR-2 run's record. Needs the repository's .venv (skipped, loudly, when absent). Never calls a model.
 */
import { execFileSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { validateKupRequest, type KupRequest } from '../src/main/ipc_contract';
import { buildKriyaArgv } from '../src/main/kriya_argv';
import { KriyaService } from '../src/main/kriya_service';

const ROOT = join(__dirname, '..', '..', '..');
const KRIYA = join(ROOT, '.venv', 'bin', 'kriya');
const PYTHON = join(ROOT, '.venv', 'bin', 'python');
const available = existsSync(KRIYA) && existsSync(PYTHON);

const APPROVED = 'a'.repeat(64);
const UNAPPROVED = 'b'.repeat(64);
const FAILED = 'c'.repeat(64);

// Kriya's own writers; the authority home is HOME/.kriya/authority exactly as the GUI child resolves it (no KRIYA_AUTHORITY_HOME is passed).
const SEED_MR = `
import sys
from kriya.config import mr_approval
approved, unapproved, failed = sys.argv[1:4]
def record(mr_id, state, digest):
    return {"schema": "kriya.mr.coordination/1", "mr_id": mr_id, "global_state": state, "set_digest": digest,
            "repositories": {
                "lang": {"state": "VERIFIED", "member": {"root": "/w/lang"}, "prepare_run_id": "run-l",
                         "prepare_result": {"status": "ready_to_apply", "quality_gates_passed": True, "delivered_files": ["L.java"],
                                            "refused_model_calls": ["SECRET PROMPT TEXT"]}},
                "text": {"state": "VERIFIED", "member": {"root": "/w/text"}, "prepare_run_id": "run-t",
                         "prepare_result": {"status": "ready_to_apply", "quality_gates_passed": True, "delivered_files": ["T.java"]}}},
            "events": [{"at": "t1", "event": "prepare_started", "repository": "lang"}, {"at": "t2", "event": "prepare_started", "repository": "text"}]}
member = {field: ("/w/lang" if field == "root" else "f" * 64) for field in mr_approval.MEMBER_FIELDS}
digest = mr_approval.grant_set_approval([member])
mr_approval.save_coordination_state(approved, record(approved, "READY_FOR_APPROVAL", digest))
mr_approval.save_coordination_state(unapproved, record(unapproved, "READY_FOR_APPROVAL", "d" * 64))
mr_approval.save_coordination_state(failed, record(failed, "FAILED", None))
`;

type Change = { global_state: string; terminal: boolean; set_approval: { status: string }; actions: Array<{ id: string; requires_approval: boolean }>; repositories: Array<{ name: string }> };
type Envelope<T> = { error: { code: string } | null; data: T };

describe.skipIf(!available)('multi-repo status through the real Kriya child', () => {
  let base = ''; let config = '';
  let service: KriyaService;

  const request = (raw: unknown): KupRequest => { const v = validateKupRequest(raw); if (!v.ok) throw new Error(v.message); return v.value; };
  const persistent = async <T>(raw: unknown): Promise<Envelope<T>> => {
    const out = await service.request(request(raw));
    if (out.kind !== 'json') throw new Error(`service failed: ${out.code} ${out.message}`);
    return out.json as Envelope<T>;
  };

  beforeAll(() => {
    base = mkdtempSync(join(tmpdir(), 'kriya-gui-mr-'));
    const home = join(base, 'home'); const state = join(base, 'state'); config = join(base, 'config');
    for (const d of [home, state, config]) mkdirSync(d);
    const env = { HOME: home, KRIYA_STATE_DIR: state, PYTHONDONTWRITEBYTECODE: '1' };
    execFileSync(PYTHON, ['-c', SEED_MR, APPROVED, UNAPPROVED, FAILED], { env: { PATH: process.env.PATH, ...env }, cwd: config });
    service = new KriyaService({ executable: KRIYA, cwd: config, env });
  }, 120_000);
  afterAll(async () => { await service?.stop(); if (base) rmSync(base, { recursive: true, force: true }); });

  it('mr.list lists every recorded change from the coordinator store', async () => {
    const listed = await persistent<{ available: boolean; total: number; items: Array<{ mr_id: string }> }>({ operation: 'mr.list' });
    expect(listed.error).toBeNull();
    expect(listed.data.available).toBe(true);
    expect(listed.data.items.map((i) => i.mr_id).sort()).toEqual([APPROVED, UNAPPROVED, FAILED]);
  }, 60_000);

  it('the approval status is the store\'s own verification: a real grant is APPROVED, a digest the store never granted is not', async () => {
    const approved = (await persistent<{ change: Change }>({ operation: 'mr.status', mr_id: APPROVED })).data.change;
    const unapproved = (await persistent<{ change: Change }>({ operation: 'mr.status', mr_id: UNAPPROVED })).data.change;
    expect(approved.global_state).toBe('READY_FOR_APPROVAL');
    expect(approved.set_approval.status).toBe('APPROVED');
    expect(unapproved.set_approval.status).not.toBe('APPROVED');
    expect(approved.repositories.map((r) => r.name)).toEqual(['lang', 'text']); // the coordinator's processing order
    // The next actions are the backend's one table keyed on the recorded state (kriya/application/mr_status.py::ACTIONS), not a GUI decision.
    expect(approved.actions.map((a) => a.id)).toEqual(['approve', 'apply']);
    expect(approved.actions.every((a) => a.requires_approval)).toBe(true);
    const failed = (await persistent<{ change: Change }>({ operation: 'mr.status', mr_id: FAILED })).data.change;
    expect(failed.terminal).toBe(true);
    expect(failed.actions.map((a) => a.id)).toEqual(['prepare_again']);
  }, 60_000);

  it('recorded model prompts never reach the GUI', async () => {
    const answer = await persistent<unknown>({ operation: 'mr.status', mr_id: APPROVED });
    expect(JSON.stringify(answer)).not.toContain('SECRET PROMPT TEXT');
  }, 60_000);

  it('an unknown id is an answer (found:false); a malformed id is refused before Kriya is asked', async () => {
    const unknown = await persistent<{ found: boolean; change: unknown }>({ operation: 'mr.status', mr_id: 'e'.repeat(64) });
    expect(unknown.error).toBeNull();
    expect(unknown.data.found).toBe(false);
    expect(unknown.data.change).toBeNull();
    expect(validateKupRequest({ operation: 'mr.status', mr_id: '../x' }).ok).toBe(false);
  }, 60_000);

  it('mr.* has no one-shot form: it is served only by the persistent service (the single read transport for it)', () => {
    expect(() => buildKriyaArgv(request({ operation: 'mr.list' }))).toThrow(/served only by the persistent/);
    expect(() => buildKriyaArgv(request({ operation: 'mr.status', mr_id: APPROVED }))).toThrow(/served only by the persistent/);
  });
});

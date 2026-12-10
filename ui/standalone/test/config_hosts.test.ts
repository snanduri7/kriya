/**
 * DESKTOP-CONFIG-001: the two configuration hosts. Decisions only: a Settings save reaches Kriya's canonical configuration.update with exactly the request the renderer
 * sent (and nothing is sent for another folder or during a run); Qualify launches Kriya's fixed `model qualify --model <name>` only after a native confirmation, and a
 * name that could be read as an option never reaches the confirmation.
 */
import { EventEmitter } from 'node:events';
import { describe, expect, it } from 'vitest';
import { ConfigEditHost } from '../src/main/config_edit_host';
import { QualifyHost, type QualifyChild, type QualifyInvocation } from '../src/main/qualify_host';

const WS = '/Users/me/project';
const DIGEST = 'sha256:' + 'a'.repeat(64);

describe('ConfigEditHost', () => {
  const host = (sent: unknown[], over: Partial<{ ws: string | null; run: boolean; answer: unknown }> = {}) => new ConfigEditHost({
    update: async (request) => { sent.push(request); return over.answer ?? { ok: true, envelope: { data: { outcome: 'saved', digest: DIGEST } } }; },
    currentWorkspace: () => (over.ws === undefined ? WS : over.ws),
    runActive: () => over.run ?? false,
  });

  it('forwards exactly the typed request to configuration.update and returns Kriya\'s answer', async () => {
    const sent: unknown[] = [];
    const request = { workspace: WS, base_digest: DIGEST, changes_json: '[{"path":"llm.model","value":"qwen4:latest"}]' };
    expect(await host(sent).update(request)).toEqual({ ok: true, data: { outcome: 'saved', digest: DIGEST }, code: null, message: null, reason: null });
    expect(sent).toEqual([request]);
  });

  it('passes Kriya\'s refusal through (a stale document is CONFIGURATION_STALE, never retried or overwritten)', async () => {
    const sent: unknown[] = [];
    const answer = { ok: false, error: { code: 'CONFIGURATION_STALE', message: 'changed', reason: 'configuration_changed' } };
    expect(await host(sent, { answer }).update({ workspace: WS, base_digest: DIGEST, document: 'llm: {}\n' })).toMatchObject({ ok: false, code: 'CONFIGURATION_STALE', reason: 'configuration_changed' });
    expect(sent).toHaveLength(1);
  });

  it('sends nothing for another folder, during a run, or for an ambiguous request', async () => {
    const sent: unknown[] = [];
    expect((await host(sent, { ws: '/Users/me/other' }).update({ workspace: WS, base_digest: DIGEST, changes_json: '[]' })).code).toBe('WORKSPACE_NOT_OPEN');
    expect((await host(sent, { run: true }).update({ workspace: WS, base_digest: DIGEST, changes_json: '[]' })).code).toBe('RUN_ACTIVE');
    expect((await host(sent).update({ workspace: WS, base_digest: DIGEST, changes_json: '[]', document: 'x: 1' })).code).toBe('INVALID_REQUEST');
    expect((await host(sent).update({ workspace: WS, base_digest: 'sha256:short', changes_json: '[]' })).code).toBe('INVALID_REQUEST');
    expect(sent).toEqual([]);
    // validation alone is allowed during a run (it writes nothing)
    expect((await host(sent, { run: true }).update({ workspace: WS, base_digest: DIGEST, changes_json: '[]', validate_only: true })).ok).toBe(true);
  });
});

describe('QualifyHost', () => {
  class Child extends EventEmitter implements QualifyChild {
    stdout = new EventEmitter(); stderr = new EventEmitter(); killed: string[] = [];
    kill(signal?: 'SIGINT' | 'SIGKILL') { this.killed.push(signal ?? ''); return true; }
  }
  const make = (confirmAnswer: boolean, asked: string[], launched: QualifyInvocation[], child = new Child()) => ({
    child,
    host: new QualifyHost({
      prepare: () => ({ ok: true, executable: '/App/kriya', env: { HOME: '/Users/me' } }),
      launch: (invocation) => { launched.push(invocation); return child; },
      confirm: async (_ws, model) => { asked.push(model); return confirmAnswer; },
      currentWorkspace: () => WS, runActive: () => false, now: () => new Date('2026-12-10T10:00:00Z'),
    }),
  });

  it('a declined confirmation starts nothing', async () => {
    const asked: string[] = []; const launched: QualifyInvocation[] = [];
    expect(await make(false, asked, launched).host.start({ workspace: WS, model: 'qwen4:latest' })).toEqual({ started: false, outcome: 'declined', code: null, message: null });
    expect(asked).toEqual(['qwen4:latest']);
    expect(launched).toEqual([]);
  });

  it('a confirmed start runs exactly `model qualify --model <name>` in the open folder and reports only the process outcome', async () => {
    const asked: string[] = []; const launched: QualifyInvocation[] = [];
    const { host, child } = make(true, asked, launched);
    expect((await host.start({ workspace: WS, model: 'qwen4:latest' })).started).toBe(true);
    expect(launched).toEqual([{ executable: '/App/kriya', argv: ['model', 'qualify', '--model', 'qwen4:latest'], cwd: WS, env: { HOME: '/Users/me' } }]);
    expect((await host.start({ workspace: WS, model: 'qwen4:latest' })).code).toBe('QUALIFICATION_ACTIVE');
    child.stdout.emit('data', '\u001b[32mcase 1/12 PASS\u001b[0m\npartial');
    child.emit('exit', 1, null);
    expect(host.state()).toMatchObject({ phase: 'exited', exit_code: 1, model: 'qwen4:latest', lines: ['case 1/12 PASS', 'partial'] });
  });

  it('a name that could be read as an option or shell text never reaches the confirmation', async () => {
    const asked: string[] = []; const launched: QualifyInvocation[] = [];
    const { host } = make(true, asked, launched);
    for (const model of ['--help', '-x', 'a b', 'a;rm -rf /', '']) expect((await host.start({ workspace: WS, model })).code).toBe('INVALID_REQUEST');
    expect(asked).toEqual([]);
    expect(launched).toEqual([]);
  });
});

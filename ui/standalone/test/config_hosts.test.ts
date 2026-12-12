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

// The exact shape kupQuery hands a host: the KUP envelope the service transport unwrapped (kriya_service.ts completes with `message.envelope`), or the host's own
// errorEnvelope - never the transport frame {ok, envelope}.
const kup = (data: unknown, error: unknown = null) => ({ schema_version: 1, operation: 'configuration.update', request_id: 'r1', observed_at: '2026-12-12T00:00:00Z', source: null, consistency: null, data, error });

describe('ConfigEditHost', () => {
  const host = (sent: unknown[], over: Partial<{ ws: string | null; run: boolean; answer: unknown }> = {}) => new ConfigEditHost({
    update: async (request) => { sent.push(request); return over.answer ?? kup({ outcome: 'saved', digest: DIGEST }); },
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
    const answer = kup(null, { code: 'CONFIGURATION_STALE', message: 'changed', reason: 'configuration_changed', database_state: null });
    expect(await host(sent, { answer }).update({ workspace: WS, base_digest: DIGEST, document: 'llm: {}\n' })).toMatchObject({ ok: false, code: 'CONFIGURATION_STALE', reason: 'configuration_changed' });
    expect(sent).toHaveLength(1);
  });

  it('a save Kriya made is reported as saved, never as HOST_ERROR (the 0.0.31 false "not saved"); a non-envelope answer is not a success', async () => {
    const saved = await host([], { answer: kup({ outcome: 'saved', digest: DIGEST, changed_protected_fields: ['llm.model'] }) }).update({ workspace: WS, base_digest: DIGEST, changes_json: '[]' });
    expect(saved).toMatchObject({ ok: true, code: null, data: { outcome: 'saved' } });
    // the transport frame itself (what the host used to expect) is not a KUP envelope
    expect(await host([], { answer: { ok: true, envelope: { data: { outcome: 'saved' } } } }).update({ workspace: WS, base_digest: DIGEST, changes_json: '[]' })).toMatchObject({ ok: false, code: 'INVALID_RESPONSE' });
    expect(await host([], { answer: kup(null) }).update({ workspace: WS, base_digest: DIGEST, changes_json: '[]' })).toMatchObject({ ok: false, code: 'INVALID_RESPONSE' });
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
  const make = (confirmAnswer: boolean, asked: string[][], launched: QualifyInvocation[], children: Child[] = [new Child()], env: { run?: () => boolean } = {}) => ({
    children,
    host: new QualifyHost({
      prepare: () => ({ ok: true, executable: '/App/kriya', env: { HOME: '/Users/me' } }),
      launch: (invocation) => { launched.push(invocation); const child = children[launched.length - 1]; if (!child) throw new Error('no child'); return child; },
      confirm: async (_ws, models) => { asked.push([...models]); return confirmAnswer; },
      currentWorkspace: () => WS, runActive: env.run ?? (() => false), now: () => new Date('2026-12-10T10:00:00Z'),
    }),
  });
  const argv = (model: string) => ({ executable: '/App/kriya', argv: ['model', 'qualify', '--model', model], cwd: WS, env: { HOME: '/Users/me' } });

  it('a declined confirmation starts nothing', async () => {
    const asked: string[][] = []; const launched: QualifyInvocation[] = [];
    expect(await make(false, asked, launched).host.start({ workspace: WS, models: ['qwen4:latest'] })).toEqual({ started: false, outcome: 'declined', code: null, message: null });
    expect(asked).toEqual([['qwen4:latest']]);
    expect(launched).toEqual([]);
  });

  it('a confirmed start runs exactly `model qualify --model <name>` in the open folder and reports only the process outcome', async () => {
    const asked: string[][] = []; const launched: QualifyInvocation[] = [];
    const { host, children: [child] } = make(true, asked, launched);
    expect((await host.start({ workspace: WS, models: ['qwen4:latest'] })).started).toBe(true);
    expect(launched).toEqual([argv('qwen4:latest')]);
    expect((await host.start({ workspace: WS, models: ['qwen4:latest'] })).code).toBe('QUALIFICATION_ACTIVE');
    child!.stdout.emit('data', '\u001b[32mcase 1/12 PASS\u001b[0m\npartial');
    child!.emit('exit', 1, null);
    expect(host.state()).toMatchObject({ phase: 'exited', exit_code: 1, model: 'qwen4:latest', lines: ['case 1/12 PASS', 'partial'], results: [{ model: 'qwen4:latest', exit_code: 1 }] });
  });

  // Decision: "Qualify all" is ONE confirmation naming every model, then one process per model in order (the next starts only after the previous ends);
  // Cancel ends the whole sequence, and a run that starts meanwhile stops it before the next model.
  it('one confirmation qualifies every listed model in order; cancel or a run stops the rest', async () => {
    const asked: string[][] = []; const launched: QualifyInvocation[] = [];
    const { host, children } = make(true, asked, launched, [new Child(), new Child()]);
    expect((await host.start({ workspace: WS, models: ['qwen4:latest', 'qwen3.6:35b'] })).started).toBe(true);
    expect(asked).toEqual([['qwen4:latest', 'qwen3.6:35b']]);
    expect(launched).toEqual([argv('qwen4:latest')]); // the second waits for the first
    children[0]!.emit('exit', 1, null); // a failed first model does not stop the others: the person asked for all
    expect(launched).toEqual([argv('qwen4:latest'), argv('qwen3.6:35b')]);
    expect(host.state()).toMatchObject({ phase: 'running', model: 'qwen3.6:35b', models: ['qwen4:latest', 'qwen3.6:35b'] });
    children[1]!.emit('exit', 0, null);
    expect(host.state()).toMatchObject({ phase: 'exited', results: [{ model: 'qwen4:latest', exit_code: 1 }, { model: 'qwen3.6:35b', exit_code: 0 }] });

    const cancelled: QualifyInvocation[] = [];
    const second = make(true, [], cancelled, [new Child(), new Child()]);
    await second.host.start({ workspace: WS, models: ['qwen4:latest', 'qwen3.6:35b'] });
    expect(second.host.cancel()).toEqual({ cancelled: true });
    expect(second.children[0]!.killed).toEqual(['SIGINT']);
    second.children[0]!.emit('exit', null, 'SIGINT');
    expect(cancelled).toHaveLength(1);
    expect(second.host.state()).toMatchObject({ phase: 'exited', cancelled: true });

    let run = false; const raced: QualifyInvocation[] = [];
    const third = make(true, [], raced, [new Child(), new Child()], { run: () => run });
    await third.host.start({ workspace: WS, models: ['qwen4:latest', 'qwen3.6:35b'] });
    run = true;
    third.children[0]!.emit('exit', 0, null);
    expect(raced).toHaveLength(1);
    expect(third.host.state()).toMatchObject({ phase: 'exited', diagnostic: 'a run started; the remaining models were not qualified' });
  });

  it('a name that could be read as an option or shell text never reaches the confirmation', async () => {
    const asked: string[][] = []; const launched: QualifyInvocation[] = [];
    const { host } = make(true, asked, launched);
    for (const model of ['--help', '-x', 'a b', 'a;rm -rf /', '']) expect((await host.start({ workspace: WS, models: ['qwen4:latest', model] })).code).toBe('INVALID_REQUEST');
    for (const models of [[], ['a', 'a'], Array.from({ length: 9 }, (_, i) => `m${i}`)]) expect((await host.start({ workspace: WS, models })).code).toBe('INVALID_REQUEST');
    expect((await host.start({ workspace: WS, model: 'qwen4:latest' })).code).toBe('INVALID_REQUEST'); // the old one-model shape is not accepted
    expect(asked).toEqual([]);
    expect(launched).toEqual([]);
  });
});

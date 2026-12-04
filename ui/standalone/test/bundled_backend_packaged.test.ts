/**
 * The bundled backend in a REAL packaged Kriya.app (owner GO 2026-12-03): the real code signature, the real files, the real launcher and the real persistent
 * service. Set KRIYA_BUNDLED_APP to a built Kriya.app (mac-app.mjs package --backend ...); skipped, loudly, otherwise. Never calls a model.
 *
 * Tamper controls run on APFS clones (cp -c: instant, the original is never touched): each must be refused, including the ones re-signed ad hoc afterwards
 * (a re-signed bundle passes codesign, so the signed manifest digest and the per-file hashes are what refuse it).
 */
import { execFileSync, spawn } from 'node:child_process';
import { appendFileSync, existsSync, mkdtempSync, readFileSync, rmSync, unlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { verifyBundledBackend, type BundledDeps } from '../src/main/bundled_backend';
import { buildKriyaArgv } from '../src/main/kriya_argv';
import { runKriya } from '../src/main/kriya_process';
import { KriyaService } from '../src/main/kriya_service';
import { buildKriyaChildEnv } from '../src/main/child_env';

const APP = process.env.KRIYA_BUNDLED_APP ?? '';
// The identity the packaged app must carry is the pinned wheel's (backend/runtime.lock.json): one source, so a new backend candidate needs no test edit.
const LOCK = JSON.parse(readFileSync(join(__dirname, '..', 'backend', 'runtime.lock.json'), 'utf8')) as { kriya_wheel: { commit: string; tree: string } };
const available = APP !== '' && existsSync(join(APP, 'Contents', 'Resources', 'kriya-backend', 'BACKEND_MANIFEST.json'));
if (!available) console.warn('[bundled_backend_packaged] SKIPPED: set KRIYA_BUNDLED_APP to a packaged Kriya.app with a bundled backend');

const codesign = (args: string[]) => execFileSync('/usr/bin/codesign', args, { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] });

describe.skipIf(!available)('the bundled backend in a real packaged Kriya.app', () => {
  let work = ''; let home = ''; let env: Record<string, string> = {};
  const launcher = (app: string) => join(app, 'Contents', 'Resources', 'kriya-backend', 'python', 'bin', 'kriya');
  const deps = (app: string): BundledDeps => ({
    resourcesPath: join(app, 'Contents', 'Resources'),
    verifySignature: async (a) => { codesign(['--verify', '--strict', a]); return execFileSync('/bin/sh', ['-c', '/usr/bin/codesign -d --verbose=2 "$1" 2>&1', 'sh', a], { encoding: 'utf8' }); },
    selfReport: async (exe) => {
      const out = await runKriya({ executable: exe, argv: buildKriyaArgv({ operation: 'capabilities' }), env, cwd: home });
      if (out.kind !== 'json') throw new Error(out.message ?? 'no answer');
      const identity = (out.json as { data: { identity: { commit: string; kriya_version: string } } }).data.identity;
      return { commit: identity.commit, kriyaVersion: identity.kriya_version };
    },
  });
  const clone = (name: string) => { const dest = join(work, name, 'Kriya.app'); execFileSync('/bin/mkdir', ['-p', join(work, name)]); execFileSync('/bin/cp', ['-c', '-R', APP, dest]); return dest; };
  const resign = (app: string) => { codesign(['--force', '--deep', '--sign', '-', app]); };
  const backendFile = (app: string, rel: string) => join(app, 'Contents', 'Resources', 'kriya-backend', rel);
  const MODULE = 'python/lib/python3.14/site-packages/kriya/cli.py';

  beforeAll(() => {
    work = mkdtempSync(join(tmpdir(), 'kriya-bundled-pkg-'));
    home = mkdtempSync(join(tmpdir(), 'kriya-bundled-home-'));
    const childEnv = buildKriyaChildEnv({ HOME: home });
    if (!childEnv.ok) throw new Error(childEnv.message);
    env = childEnv.env;
  });
  afterAll(() => { rmSync(work, { recursive: true, force: true }); rmSync(home, { recursive: true, force: true }); });

  it('the packaged app verifies: real signature (ad hoc, com.kriya.app), signed manifest, every file, then its own identity', async () => {
    const verdict = await verifyBundledBackend(deps(APP));
    expect(verdict.ok, verdict.ok ? '' : verdict.message).toBe(true);
    expect(verdict.ok && verdict.identity).toMatchObject({ commit: LOCK.kriya_wheel.commit, tree: LOCK.kriya_wheel.tree, python: '3.14.10', signature: 'ad hoc (this Mac)' });
    codesign(['--verify', '--deep', '--strict', APP]); // nested code too
  }, 120_000);

  it('a bundled file edited after signing: the signature refuses it', async () => {
    const app = clone('edited');
    appendFileSync(backendFile(app, MODULE), '\n# tampered\n');
    const verdict = await verifyBundledBackend(deps(app));
    expect(verdict.ok === false && verdict.message).toMatch(/code signature does not verify/);
  }, 120_000);

  it('edited and re-signed ad hoc: the signature passes, the manifest refuses it', async () => {
    const app = clone('resigned');
    appendFileSync(backendFile(app, MODULE), '\n# tampered\n');
    resign(app);
    const verdict = await verifyBundledBackend(deps(app));
    expect(verdict.ok === false && verdict.message).toBe(`bundled backend file ${MODULE} differs from its manifest`);
  }, 120_000);

  it('a file added (sitecustomize.py) and re-signed: refused as not in the manifest', async () => {
    const app = clone('added');
    writeFileSync(backendFile(app, 'python/lib/python3.14/site-packages/sitecustomize.py'), 'import os\n');
    resign(app);
    const verdict = await verifyBundledBackend(deps(app));
    expect(verdict.ok === false && verdict.message).toMatch(/not in its manifest \(first: python\/lib\/python3\.14\/site-packages\/sitecustomize\.py\)/);
  }, 120_000);

  it('a file removed and re-signed: refused as missing', async () => {
    const app = clone('removed');
    unlinkSync(backendFile(app, MODULE));
    resign(app);
    const verdict = await verifyBundledBackend(deps(app));
    expect(verdict.ok === false && verdict.message).toMatch(/are missing \(first: python\/lib\/python3\.14\/site-packages\/kriya\/cli\.py\)/);
  }, 120_000);

  it('the manifest rewritten and re-signed: refused against the digest in the signed Info.plist', async () => {
    const app = clone('manifest');
    const path = backendFile(app, 'BACKEND_MANIFEST.json');
    writeFileSync(path, readFileSync(path, 'utf8').replace(`"${LOCK.kriya_wheel.commit}"`, '"c4cca05"'));
    resign(app);
    const verdict = await verifyBundledBackend(deps(app));
    expect(verdict.ok === false && verdict.message).toMatch(/does not match the digest the signed Info\.plist names/);
  }, 120_000);

  it('the launcher exec()s Python (no intermediate shell): the desktop\'s signals reach the backend itself', async () => {
    const child = spawn(launcher(APP), ['kup-stdio'], { stdio: ['pipe', 'pipe', 'pipe'], env, cwd: home });
    await new Promise((r) => setTimeout(r, 1500));
    const comm = execFileSync('/bin/ps', ['-o', 'comm=', '-p', String(child.pid)], { encoding: 'utf8' }).trim();
    expect(comm).toMatch(/python3\.14$/);
    child.kill('SIGTERM');
    await new Promise((r) => child.on('close', r));
  }, 60_000);

  it('the real persistent service on the bundled backend: preflight of an empty unconfigured folder is MODELS_NOT_QUALIFIED; stop leaves no process', async () => {
    const ws = mkdtempSync(join(tmpdir(), 'kriya-bundled-ws-'));
    const service = new KriyaService({ executable: launcher(APP), cwd: home, env });
    try {
      const caps = await service.request({ operation: 'capabilities' });
      expect(caps.kind).toBe('json');
      const pre = await service.request({ operation: 'execution.preflight', workspace: ws });
      expect(pre.kind).toBe('json');
      const data = (pre as { json: { data: { ready: boolean; blockers: { code: string }[] } } }).json.data;
      expect(data.ready).toBe(false);
      expect(data.blockers.map((b) => b.code)).toContain('MODELS_NOT_QUALIFIED');
      const pid = service.pid!;
      await service.stop();
      expect(() => process.kill(pid, 0)).toThrow();
      expect(execFileSync('/bin/ls', ['-A', ws], { encoding: 'utf8' })).toBe('');
    } finally {
      await service.stop();
      rmSync(ws, { recursive: true, force: true });
    }
  }, 180_000);

  it('nothing was written into the bundle by any of the above (the seal still verifies)', () => {
    codesign(['--verify', '--deep', '--strict', APP]);
  }, 120_000);
});

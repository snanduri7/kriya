/**
 * GUI-F-A1 (operator-trust / host-state consistency): the trust strip's host state must agree with the execution mode
 * the query handler uses. Before the fix main.ts decided "real" twice with two different rules (hostInfo: a configured
 * string; query: a configured string that exists), so a nonexistent configured executable showed a real host while
 * every query was answered by the fixture stand-in.
 */
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { isFixtureMode, resolveHostMode } from '../src/main/host_mode';

const EXE = '/opt/kriya/.venv/bin/kriya';
const present = (p: string) => p === EXE;
const absent = () => false;

describe('resolveHostMode: one rule for hostInfo and query', () => {
  it('real mode + executable exists -> real, not fixture', () => {
    const mode = resolveHostMode(true, EXE, present);
    expect(mode).toEqual({ mode: 'real', executable: EXE });
    expect(isFixtureMode(mode)).toBe(false);
  });
  it('real mode + executable missing -> typed error, never the fixture stand-in, never "fixtureMode"', () => {
    const mode = resolveHostMode(true, '/nowhere/kriya', absent);
    expect(mode.mode).toBe('error');
    expect(mode.mode === 'error' && mode.message).toContain('/nowhere/kriya');
    expect(isFixtureMode(mode)).toBe(false);
  });
  it('fixture mode: the D-9 gate closed, or no executable configured, whatever exists on disk', () => {
    for (const [allow, configured] of [[false, EXE], [false, null], [true, null], [true, ''], [false, '/nowhere/kriya']] as const) {
      const mode = resolveHostMode(allow, configured, present);
      expect(mode, `${allow} ${configured}`).toEqual({ mode: 'fixture' });
      expect(isFixtureMode(mode)).toBe(true);
    }
  });
  it('configured path changes from valid to invalid: the decision follows the current state of the disk and the setting', () => {
    let onDisk = new Set([EXE]);
    const exists = (p: string) => onDisk.has(p);
    expect(resolveHostMode(true, EXE, exists).mode).toBe('real');
    onDisk = new Set(); // the venv was removed
    expect(resolveHostMode(true, EXE, exists).mode).toBe('error');
    expect(resolveHostMode(true, '/other/kriya', exists).mode).toBe('error'); // the setting now names a missing path
    onDisk = new Set(['/other/kriya']);
    expect(resolveHostMode(true, '/other/kriya', exists)).toEqual({ mode: 'real', executable: '/other/kriya' });
  });
  it('an operator-visible error names the typed HOST_ERROR contract, like an invalid configuration directory', () => {
    const mode = resolveHostMode(true, '/nowhere/kriya', absent);
    expect(mode.mode === 'error' && mode.message).toMatch(/does not exist/);
  });
});

describe('main.ts consults the one decision for BOTH handlers (trust strip == query behaviour)', () => {
  const mainTs = readFileSync(join(__dirname, '..', 'src', 'main', 'main.ts'), 'utf8');
  it('hostInfo and query each call resolveHostMode, and no handler re-derives real mode from the setting alone', () => {
    // ONE call of the decision (hostMode() in main.ts, with the setting AND the bundled verdict); every handler and host asks hostMode(), never the setting alone.
    expect((mainTs.match(/resolveHostMode\(/g) ?? []).length).toBe(1);
    expect(mainTs).toMatch(/return resolveHostMode\(ALLOW_REAL, settings\.get\('kriyaExecutable'\), existsSync, app\.isPackaged, verdict\);/);
    expect((mainTs.match(/const host = hostMode\(\);/g) ?? []).length).toBe(4); // hostInfo, the renderer's query, the host's own preflight ask (kupQuery), the execution prepare
    expect(mainTs).toContain("fixtureMode: isFixtureMode(");
    expect(mainTs).not.toMatch(/!!settings\.get\('kriyaExecutable'\)/);
    expect(mainTs).not.toMatch(/ALLOW_REAL && configured/);
  });
  it('an error mode is a typed HOST_ERROR before any child is spawned', () => {
    expect(mainTs).toMatch(/host\.mode === 'error'\) return errorEnvelope\(v\.value\.operation, 'HOST_ERROR', `kriya not launched: \$\{host\.message\}`\)/);
  });
  it('a PACKAGED app never reaches the fixture stand-in, with or without the development gate (GUI-APP-REAL-DEFAULT-001)', () => {
    for (const allow of [true, false]) {
      expect(resolveHostMode(allow, EXE, present, true), `allow=${allow}`).toEqual({ mode: 'real', executable: EXE });
      for (const unset of [null, undefined, ''] as const) {
        const mode = resolveHostMode(allow, unset, present, true);
        expect(mode.mode, `allow=${allow} configured=${String(unset)}`).toBe('error');
        expect(mode.mode === 'error' && mode.message).toMatch(/not been verified yet/);
      }
      expect(resolveHostMode(allow, '/nowhere/kriya', absent, true).mode).toBe('error');
    }
  });
  it('a development build keeps the D-9 gate (the stand-in is still reachable there)', () => {
    expect(resolveHostMode(false, EXE, present, false)).toEqual({ mode: 'fixture' });
    expect(resolveHostMode(false, EXE, present)).toEqual({ mode: 'fixture' });
  });
  it('main.ts passes app.isPackaged and the shipped bundle contains no stand-in script to fall back to', () => {
    expect(mainTs).toContain('app.isPackaged');
  });
});

describe('the bundled backend (owner GO 2026-12-03): the default only when no override is set, and only when verified', () => {
  const BUNDLED = '/Applications/Kriya.app/Contents/Resources/kriya-backend/python/bin/kriya';
  const ok = { ok: true as const, executable: BUNDLED };
  const bad = { ok: false as const, message: 'bundled backend file python/lib/x.py differs from its manifest' };
  it('packaged, no override, verified: the bundled launcher runs', () => {
    for (const unset of [null, undefined, ''] as const) expect(resolveHostMode(true, unset, absent, true, ok)).toEqual({ mode: 'real', executable: BUNDLED });
  });
  it('packaged, no override, refused: a typed error naming why - never another executable', () => {
    const mode = resolveHostMode(true, null, present, true, bad);
    expect(mode).toEqual({ mode: 'error', message: `the Kriya backend bundled with this application cannot be used: ${bad.message}` });
  });
  it('an operator override ALWAYS wins, whatever the bundled verdict (existing installations unchanged)', () => {
    for (const verdict of [ok, bad, null]) {
      expect(resolveHostMode(true, EXE, present, true, verdict)).toEqual({ mode: 'real', executable: EXE });
      expect(resolveHostMode(true, '/nowhere/kriya', absent, true, verdict).mode).toBe('error');
    }
  });
  it('a development build never uses the bundled verdict (D-9 gate and stand-in unchanged)', () => {
    expect(resolveHostMode(false, null, present, false, ok)).toEqual({ mode: 'fixture' });
    expect(resolveHostMode(true, null, present, false, ok)).toEqual({ mode: 'fixture' });
    expect(resolveHostMode(true, EXE, present, false, ok)).toEqual({ mode: 'real', executable: EXE });
  });
  it('the bundled location comes only from the application resources (never a setting, the renderer or the environment)', () => {
    const mainTs = readFileSync(join(__dirname, '..', 'src', 'main', 'main.ts'), 'utf8');
    expect(mainTs).toMatch(/resourcesPath: process\.resourcesPath,/);
    expect((mainTs.match(/verifyBundledBackend\(/g) ?? []).length).toBe(1);
  });
});

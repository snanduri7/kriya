/**
 * "Use the bundled backend" (owner GO 2026-12-03, decision 2): it can only CLEAR an operator override, and only after the bundled backend verified, no run is
 * active, the person confirmed natively and the settings were backed up. Every refusal changes nothing.
 */
import { describe, expect, it } from 'vitest';
import { BackendResetHost, backupName, isUseBundledResponse, useBundledDialog, type UseBundledDeps } from '../src/main/backend_reset_host';

const OVERRIDE = '/Users/me/kriya-backend-e754519/venv/bin/kriya';
const VERSION = 'Kriya 0.1.0 (commit e754519, tree 8ebc623b6c46)';

function harness(over: Partial<UseBundledDeps> = {}) {
  const log: string[] = [];
  let setting: string | null = OVERRIDE;
  const deps: UseBundledDeps = {
    override: () => setting,
    bundled: async () => ({ ok: true, versionLine: VERSION }),
    runActive: () => false,
    confirm: async (o, v) => { log.push(`confirm ${o} ${v}`); return true; },
    backup: async () => { log.push('backup'); return '/settings.json.before-bundled-X'; },
    clear: () => { log.push('clear'); setting = null; },
    ...over,
  };
  return { host: new BackendResetHost(deps), log, setting: () => setting };
}

describe('BackendResetHost.useBundled', () => {
  it('confirmed: backs up FIRST, then clears the override (and only that)', async () => {
    const h = harness();
    const result = await h.host.useBundled();
    expect(result).toEqual({ ok: true, code: null, message: `Kriya now uses ${VERSION}, bundled with this application. Previous settings: /settings.json.before-bundled-X`, backup: '/settings.json.before-bundled-X' });
    expect(h.log).toEqual([`confirm ${OVERRIDE} ${VERSION}`, 'backup', 'clear']);
    expect(h.setting()).toBeNull();
  });
  it('no override: nothing to do, nothing asked', async () => {
    const h = harness({ override: () => null });
    expect((await h.host.useBundled()).code).toBe('NOT_OVERRIDDEN');
    expect(h.log).toEqual([]);
  });
  it('the bundled backend did not verify: the override is kept (never left with no backend)', async () => {
    const h = harness({ bundled: async () => ({ ok: false, message: 'bundled backend file x differs from its manifest' }) });
    const result = await h.host.useBundled();
    expect(result.code).toBe('BUNDLED_UNAVAILABLE');
    expect(result.message).toContain('differs from its manifest');
    expect(h.log).toEqual([]);
    expect(h.setting()).toBe(OVERRIDE);
  });
  it('a run in progress: refused before asking, and re-checked after the confirmation', async () => {
    expect((await harness({ runActive: () => true }).host.useBundled()).code).toBe('RUN_ACTIVE');
    let active = false;
    const h = harness({ runActive: () => active, confirm: async () => { active = true; return true; } });
    expect((await h.host.useBundled()).code).toBe('RUN_ACTIVE');
    expect(h.setting()).toBe(OVERRIDE);
  });
  it('declined: nothing backed up, nothing changed', async () => {
    const h = harness({ confirm: async () => false });
    expect((await h.host.useBundled()).code).toBe('CONFIRMATION_DECLINED');
    expect(h.log).toEqual([]);
    expect(h.setting()).toBe(OVERRIDE);
  });
  it('the setting changed while the dialog was open: nothing changed', async () => {
    let setting: string | null = OVERRIDE;
    const h = harness({ override: () => setting, confirm: async () => { setting = '/other/kriya'; return true; } });
    expect((await h.host.useBundled()).code).toBe('HOST_ERROR');
    expect(setting).toBe('/other/kriya');
  });
  it('the backup fails: the setting is NOT cleared', async () => {
    const h = harness({ backup: async () => { throw new Error('EEXIST'); } });
    const result = await h.host.useBundled();
    expect(result.code).toBe('BACKUP_FAILED');
    expect(h.log).not.toContain('clear');
    expect(h.setting()).toBe(OVERRIDE);
  });
  it('one change at a time', async () => {
    let release: (v: boolean) => void = () => undefined;
    const h = harness({ confirm: () => new Promise<boolean>((r) => { release = r; }) });
    const first = h.host.useBundled();
    await new Promise((r) => setTimeout(r, 0));
    expect((await h.host.useBundled()).code).toBe('IN_FLIGHT');
    release(true);
    expect((await first).ok).toBe(true);
  });
});

describe('the native confirmation and the backup name', () => {
  it('Cancel is the default and the Escape action; only "Use Bundled Backend" commits', () => {
    const d = useBundledDialog(`${OVERRIDE}\u0007`, VERSION);
    expect(d.buttons).toEqual(['Cancel', 'Use Bundled Backend']);
    expect([d.defaultId, d.cancelId]).toEqual([0, 0]);
    expect(d.detail).toContain(OVERRIDE);
    expect(d.detail).not.toContain('\u0007');
    expect([0, 2, -1].map(isUseBundledResponse)).toEqual([false, false, false]);
    expect(isUseBundledResponse(1)).toBe(true);
  });
  it('the backup sits next to the settings file under a timestamped name', () => {
    expect(backupName('/a/kriya-ui-settings.json', new Date('2026-12-03T10:11:12.345Z'))).toBe('/a/kriya-ui-settings.json.before-bundled-20261203T101112Z');
  });
});

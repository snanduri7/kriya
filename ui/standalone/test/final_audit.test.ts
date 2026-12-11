/** GUI v1 hardening, Phase A: static architecture/security guards that were not yet pinned by an automated test. Each one fails on the violation it names. */
import { execFileSync } from 'node:child_process';
import { existsSync, readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { IPC_CHANNELS, ALLOWED_CHANNELS } from '../src/main/ipc_contract';

const ROOT = join(__dirname, '..');
const MAIN = join(ROOT, 'src', 'main');
const read = (...p: string[]) => readFileSync(join(...p), 'utf8');
const mainFiles = readdirSync(MAIN).filter((f) => f.endsWith('.ts'));
const DEV_ONLY = new Set(['dev_drivers.ts', 'capture.ts', 'measure.ts', 'soak.ts']);
const productMain = mainFiles.filter((f) => !DEV_ONLY.has(f));

describe('Electron main (product files) - items 2, 7, 10, 14', () => {
  it('main never parses Kriya trace or evidence content: no recorder vocabulary appears in any product main file', () => {
    const vocabulary = /candidate\.change|gate\.result|attempt\.opened|attempt\.closed|model\.request|model\.response|run_events|evidence_records|developer\.parse|unit\.opened|unit\.closed|run\.closed|payload\./;
    for (const f of productMain) { // operation NAMES (evidence.records) are request grammar; no file reads a response's records, kinds, seqs or payloads
      const src = read(MAIN, f).replace(/\/\*[\s\S]*?\*\/|\/\/.*$/gm, ''); // code, not comments
      expect(src, f).not.toMatch(vocabulary);
    }
  });
  it('the IPC surface is exactly the typed allowlist - a new channel fails here until it is classified', () => {
    expect(Object.keys(IPC_CHANNELS).sort()).toEqual(['approveConfiguration', 'cancelQualification', 'cancelRun', 'chooseProjectParent', 'chooseWorkspace', 'clipboardWrite', 'createProject', 'decideApproval', 'decidePlanReview', 'decideRuntimeCommand', 'decideVerifierRepair', 'decideVerifierSemantic', 'executionState', 'forgetWorkspace', 'hostInfo', 'initializeProject', 'notifyRun', 'openInIde', 'openSkillsFolder', 'openTerminal', 'qualificationState', 'query', 'recentWorkspaces', 'recoverWorkspace', 'rememberWorkspace', 'revealWorkspace', 'settingGet', 'settingSet', 'startQualification', 'startRun', 'updateConfiguration', 'useBundledBackend']);
    // 23 + decideVerifierRepair (the third approval kind) + decideVerifierSemantic (VERIFIER-SEMANTIC-REVIEW-001, the fourth); pinned as the ONLY two additions in the next test.
    // OLD: 24 channels. NEW INVARIANT: 25, each classified here. The old count was right for its tree; a new review kind needs its own typed channel.
    // + useBundledBackend (self-contained application, owner GO 2026-12-03): argument-less; it can only CLEAR the host-owned override (pinned in the next test).
    // + DESKTOP-CONFIG-001 (owner GO 2026-12-10): updateConfiguration (typed, validated, Kriya writes), start/state/cancelQualification (native confirmation,
    // fixed argv `model qualify --model <validated name>`), openSkillsFolder (argument-less: <open folder>/skills). 31, pinned in the next test.
    // + decidePlanReview (PLAN-REVIEW-001, owner GO 2026-12-11; the fifth review kind - its classification was missed when it was added): 32.
    expect(ALLOWED_CHANNELS).toHaveLength(32);
    const handled = [...read(MAIN, 'main.ts').matchAll(/ipcMain\.handle\(IPC_CHANNELS\.(\w+)/g)].map((m) => m[1]).sort();
    expect(handled).toEqual(Object.keys(IPC_CHANNELS).sort()); // every channel has exactly one handler, and nothing is handled that is not in the allowlist
    expect(read(MAIN, 'main.ts')).not.toMatch(/ipcMain\.(on|once|handleOnce)\(/);
  });
  it('the verifier-repair approval widened the IPC surface by exactly one classified channel, and an unclassified channel still has no way in', () => {
    // the surface BEFORE the third approval kind; the only addition is decideVerifierRepair
    const before = ['approveConfiguration', 'cancelRun', 'chooseProjectParent', 'chooseWorkspace', 'clipboardWrite', 'createProject', 'decideApproval', 'decideRuntimeCommand',
      'executionState', 'forgetWorkspace', 'hostInfo', 'initializeProject', 'notifyRun', 'openInIde', 'openTerminal', 'query', 'recentWorkspaces', 'recoverWorkspace',
      'rememberWorkspace', 'revealWorkspace', 'settingGet', 'settingSet', 'startRun'];
    expect(before.filter((name) => !(name in IPC_CHANNELS))).toEqual([]); // nothing that existed was dropped or renamed
    expect(Object.keys(IPC_CHANNELS).filter((name) => !before.includes(name))).toEqual(['decideVerifierRepair', 'decideVerifierSemantic', 'decidePlanReview', 'useBundledBackend', 'updateConfiguration', 'startQualification', 'qualificationState', 'cancelQualification', 'openSkillsFolder']);
    expect(IPC_CHANNELS.updateConfiguration).toBe('kriya:host:config:update');
    expect(IPC_CHANNELS.startQualification).toBe('kriya:host:model:qualify');
    expect(IPC_CHANNELS.openSkillsFolder).toBe('kriya:host:workspace:open-skills');
    expect(IPC_CHANNELS.useBundledBackend).toBe('kriya:host:backend:use-bundled');
    expect(IPC_CHANNELS.decideVerifierSemantic).toBe('kriya:host:execution:decide-verifier-semantic');
    expect(IPC_CHANNELS.decideVerifierRepair).toBe('kriya:host:execution:decide-verifier-repair');
    expect(new Set(ALLOWED_CHANNELS).size).toBe(ALLOWED_CHANNELS.length); // no two names share a channel (a second name could not alias the approval channel)
    const main = read(MAIN, 'main.ts');
    // every handler is registered for a channel CONSTANT of the table: a string literal, a variable or a pattern would be an unclassified way in
    expect((main.match(/ipcMain\.handle\(/g) ?? []).length).toBe((main.match(/ipcMain\.handle\(IPC_CHANNELS\.\w+,/g) ?? []).length);
    for (const f of productMain.filter((name) => name !== 'main.ts')) expect(read(MAIN, f), f).not.toMatch(/ipcMain\./);
    // the new handler does exactly two things: the sender check every handler has, and the one host that validates the request grammar itself
    const body = main.slice(main.indexOf('ipcMain.handle(IPC_CHANNELS.decideVerifierRepair'), main.indexOf('ipcMain.handle(IPC_CHANNELS.decideVerifierSemantic'));
    expect(body.replace(/\s+/g, ' ').trim()).toBe("ipcMain.handle(IPC_CHANNELS.decideVerifierRepair, async (event, raw: unknown) => { if (!fromOwnedRenderer(event)) throw new Error('unexpected sender'); return verifierRepairs.decide(raw); });");
    expect(read(MAIN, 'verifier_repair_host.ts')).toMatch(/validateDecideVerifierRepair\(/);
    // the fourth kind's handler is the same shape: the sender check, then its own host, which validates its own grammar (three words, never approve/reject)
    const semantic = main.slice(main.indexOf('ipcMain.handle(IPC_CHANNELS.decideVerifierSemantic'), main.indexOf('ipcMain.handle(IPC_CHANNELS.decidePlanReview'));
    expect(semantic.replace(/\s+/g, ' ').trim()).toBe("ipcMain.handle(IPC_CHANNELS.decideVerifierSemantic, async (event, raw: unknown) => { if (!fromOwnedRenderer(event)) throw new Error('unexpected sender'); return verifierSemantics.decide(raw); });");
    expect(read(MAIN, 'verifier_semantic_host.ts')).toMatch(/validateDecideVerifierSemantic\(/);
    // the fifth kind (PLAN-REVIEW-001) the same: the sender check, then its own host, which validates its own grammar
    const planReview = main.slice(main.indexOf('ipcMain.handle(IPC_CHANNELS.decidePlanReview'));
    expect(planReview.slice(0, planReview.indexOf('});') + 3).replace(/\s+/g, ' ').trim()).toBe("ipcMain.handle(IPC_CHANNELS.decidePlanReview, async (event, raw: unknown) => { if (!fromOwnedRenderer(event)) throw new Error('unexpected sender'); return planReviews.decide(raw); });");
    expect(read(MAIN, 'plan_review_host.ts')).toMatch(/validateDecidePlanReview\(/);
    // "Use the bundled backend": the sender check, then its own host with NO argument (the renderer names nothing), and a restart only after it reported success
    const reset = main.slice(main.indexOf('ipcMain.handle(IPC_CHANNELS.useBundledBackend'), main.indexOf('ipcMain.handle(IPC_CHANNELS.recoverWorkspace'));
    expect(reset.replace(/\s*\/\/.*$/gm, '').replace(/\s+/g, ' ').trim()).toBe("ipcMain.handle(IPC_CHANNELS.useBundledBackend, async (event) => { if (!fromOwnedRenderer(event)) throw new Error('unexpected sender'); const result = await backendReset.useBundled(); if (result.ok) setTimeout(() => { app.relaunch(); app.quit(); }, 1500); return result; });");
  });
  it('no shell anywhere: nothing spawns through a shell and no exec/eval-style API is used in a product main file', () => {
    for (const f of productMain) {
      const src = read(MAIN, f).replace(/\/\*[\s\S]*?\*\/|\/\/.*$/gm, '');
      expect(src, f).not.toMatch(/shell:\s*true|\bexecSync\(|\bexec\(|execFile\(|\beval\(|new Function\(|child_process'\)\.exec\b/);
      expect(src, f).not.toMatch(/`\$\{[^}]*\}[^`]*`\s*,\s*\{\s*shell/);
    }
  });
  it('Electron cannot broaden content visibility or any Kriya configuration: no main file names a Kriya config field, writes configuration, or passes config overrides', () => {
    for (const f of productMain) {
      const src = read(MAIN, f).replace(/\/\*[\s\S]*?\*\/|\/\/.*$/gm, '');
      expect(src, f).not.toMatch(/content_visibility|attempt_recorder|KRIYA_CONFIG|--config|--trust-file|autonomy|sensitive_paths|SECURITY_AUTHORITY/);
    }
  });
});

describe('the shipped product package - item 6', () => {
  const product = join(ROOT, 'out', 'Kriya.app');
  it.skipIf(!existsSync(product))('carries no dev driver, scripted chooser, fixture stand-in, measurement code or capture environment variable', () => {
    const out = execFileSync(process.execPath, [join(ROOT, 'scripts-check-bundle.mjs'), '--package', product], { encoding: 'utf8' });
    expect(out).toContain('check-bundle --package: OK');
  });
  it('the CLI check delegates to the tested package_check rules, the packager runs it on every product package, and the product package is patched with the fuses (the rules themselves have real bad-package negative controls in product_hardening.test.ts)', () => {
    expect(read(ROOT, 'scripts-check-bundle.mjs')).toContain("import('./package_check.mjs')");
    const packager = read(ROOT, 'mac-app.mjs');
    expect(packager).toContain("if (!evidence) execFileSync(process.execPath, [join(HERE, 'scripts-check-bundle.mjs'), '--package'");
    expect(packager).toContain('applyProductFuses(');
    expect(packager).toContain("--evidence requires an explicit --out");
  });
  it('main.ts reaches the dev drivers only through one guarded require, so a package without the file has none of their behaviour', () => {
    const main = read(MAIN, 'main.ts');
    expect(main.match(/require\('\.\/dev_drivers'\)/g)).toHaveLength(1);
    expect(main).toContain("function loadDevDrivers(): DevDrivers | null {\n  try { return (require('./dev_drivers') as typeof import('./dev_drivers')).createDevDrivers(process.env); } catch { return null; }\n}");
    for (const f of productMain.filter((x) => x !== 'main.ts')) expect(read(MAIN, f), f).not.toMatch(/dev_drivers|capture|runSoak|runMeasurement/);
  });

  it('the host never decides greenfield versus brownfield: the words appear in no product main file (Kriya\'s recorded facts decide; the cockpit has one path)', () => {
    for (const f of productMain) expect(read(MAIN, f).replace(/\/\*[\s\S]*?\*\/|\/\/.*$/gm, ''), f).not.toMatch(/greenfield|brownfield/i);
  });

  it('the host builds its error messages WITHOUT stderr: a child\'s stderr tail travels in its own field (shown only behind a Technical detail disclosure)', () => {
    const main = read(MAIN, 'main.ts');
    expect(main).not.toMatch(/\| stderr:/);
    expect(main).toContain('served.message, served.stderrTail || undefined');
    expect(main).toContain("outcome.message ?? 'unknown', outcome.stderrTail || undefined");
    expect(main).toContain('detail.slice(-600)'); // bounded
  });

  it('the packager removes exactly the dev driver files from a product package, and the checker names the same set (layered: removal, then a post-package check that fails the build)', () => {
    const packager = read(ROOT, 'mac-app.mjs');
    expect(packager).toContain("export const DEV_DRIVER_FILES = ['dev_drivers', 'capture', 'measure', 'soak'];");
    expect(packager).toContain("    if (!evidence) {\n      // The shipped product carries NO dev/evidence driver");
    expect(packager).toContain("for (const name of DEV_DRIVER_FILES) for (const ext of ['.js', '.js.map']) rmSync(join(app, 'dist', 'main', `${name}${ext}`), { force: true });");
    for (const name of ['dev_drivers', 'capture', 'measure', 'soak']) expect(existsSync(join(MAIN, `${name}.ts`)), name).toBe(true);
    // every main file that imports a driver module is itself a driver: nothing else in the product depends on them
    for (const f of productMain) expect(read(MAIN, f), f).not.toMatch(/from '\.\/(capture|measure|soak)'/);
  });
});

/**
 * The bundled backend's verification (owner GO 2026-12-03, self-contained application): every link of the trust chain refuses on its own, and the backend's own
 * version line is consulted LAST - never instead of the signature, the signed manifest digest and the files. A synthetic resources directory with controlled
 * signature/version executors; the real codesign and the real packaged app are exercised by bundled_backend_packaged.test.ts.
 */
import { createHash } from 'node:crypto';
import { appendFileSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, unlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { plistManifestDigest, verifyBundledBackend, type BundledDeps } from '../src/main/bundled_backend';

const VERSION = 'Kriya 0.1.0 (commit e754519, tree 8ebc623b6c46)';
const DETAILS = 'Executable=/x/Kriya.app/Contents/MacOS/Kriya\nIdentifier=com.kriya.app\nFormat=app bundle with Mach-O thin (arm64)\nSignature=adhoc\n';
const sha = (s: string) => createHash('sha256').update(s).digest('hex');

let resources: string;
let backend: string;
let calls: string[];

function writeManifest(files: Record<string, unknown>, overrides: Record<string, unknown> = {}): string {
  const manifest = JSON.stringify({ schema: 1, launcher: 'python/bin/kriya', kriya: { version_line: VERSION, commit: 'e754519', tree: '8ebc623b6c46' }, python: { version: '3.14.10' }, files, ...overrides });
  writeFileSync(join(backend, 'BACKEND_MANIFEST.json'), manifest);
  return sha(manifest);
}
function writePlist(digest: string | null) {
  writeFileSync(join(resources, '..', 'Info.plist'), `<?xml version="1.0"?>\n<plist><dict>\n\t<key>CFBundleIdentifier</key>\n\t<string>com.kriya.app</string>${digest ? `\n\t<key>KriyaBackendManifestSHA256</key>\n\t<string>${digest}</string>` : ''}\n</dict></plist>\n`);
}
function deps(over: Partial<BundledDeps> = {}): BundledDeps {
  return {
    resourcesPath: resources,
    verifySignature: async () => { calls.push('signature'); return DETAILS; },
    selfReport: async (exe) => { calls.push(`self-report ${exe}`); return { commit: 'e754519f9b7d1e387ddad692bc373f0542fc5681', kriyaVersion: '0.1.0' }; },
    ...over,
  };
}

beforeEach(() => {
  const root = mkdtempSync(join(tmpdir(), 'kriya-bundled-'));
  resources = join(root, 'Kriya.app', 'Contents', 'Resources');
  backend = join(resources, 'kriya-backend');
  mkdirSync(join(backend, 'python', 'bin'), { recursive: true });
  mkdirSync(join(backend, 'python', 'lib'), { recursive: true });
  writeFileSync(join(backend, 'python', 'bin', 'kriya'), '#!/bin/sh\n');
  writeFileSync(join(backend, 'python', 'lib', 'mod.py'), 'x = 1\n');
  symlinkSync('kriya', join(backend, 'python', 'bin', 'kriya-link'));
  writePlist(writeManifest({ 'python/bin/kriya': { sha256: sha('#!/bin/sh\n') }, 'python/lib/mod.py': { sha256: sha('x = 1\n') }, 'python/bin/kriya-link': { symlink: 'kriya' } }));
  calls = [];
});
afterEach(() => { rmSync(join(resources, '..', '..', '..'), { recursive: true, force: true }); });

describe('verifyBundledBackend: the trust chain, in order', () => {
  it('an intact bundle verifies: the launcher from the manifest, the identity from the signed manifest, self-report consulted last', async () => {
    const verdict = await verifyBundledBackend(deps());
    expect(verdict).toEqual({ ok: true, executable: join(backend, 'python', 'bin', 'kriya'),
      identity: { versionLine: VERSION, commit: 'e754519', tree: '8ebc623b6c46', python: '3.14.10', manifestSha256: expect.stringMatching(/^[0-9a-f]{64}$/), signature: 'ad hoc (this Mac)' } });
    expect(calls).toEqual(['signature', `self-report ${join(backend, 'python', 'bin', 'kriya')}`]);
  });
  it('no bundled backend at all: refused, nothing run', async () => {
    rmSync(backend, { recursive: true });
    expect(await verifyBundledBackend(deps())).toEqual({ ok: false, message: 'this application has no bundled Kriya backend' });
    expect(calls).toEqual([]);
  });
  it('a signature that does not verify is refused before any file is read and the backend is never run', async () => {
    const verdict = await verifyBundledBackend(deps({ verifySignature: async () => { calls.push('signature'); throw new Error('a sealed resource is modified'); } }));
    expect(verdict.ok === false && verdict.message).toMatch(/code signature does not verify \(a sealed resource is modified\)/);
    expect(calls).toEqual(['signature']);
  });
  it('a valid signature with another identifier is refused', async () => {
    const verdict = await verifyBundledBackend(deps({ verifySignature: async () => DETAILS.replace('com.kriya.app', 'com.other.app') }));
    expect(verdict.ok === false && verdict.message).toMatch(/not signed as com\.kriya\.app/);
  });
  it('Info.plist without the manifest digest is refused', async () => {
    writePlist(null);
    const verdict = await verifyBundledBackend(deps());
    expect(verdict.ok === false && verdict.message).toMatch(/Info\.plist does not name the backend manifest/);
  });
  it('a manifest that is not the one the signed Info.plist names is refused (an edited manifest)', async () => {
    appendFileSync(join(backend, 'BACKEND_MANIFEST.json'), ' ');
    const verdict = await verifyBundledBackend(deps());
    expect(verdict.ok === false && verdict.message).toMatch(/does not match the digest the signed Info\.plist names/);
    expect(calls).toEqual(['signature']);
  });
  it('a missing manifest is refused', async () => {
    unlinkSync(join(backend, 'BACKEND_MANIFEST.json'));
    expect((await verifyBundledBackend(deps())).ok).toBe(false);
  });
  it('a manifest of another schema or launcher is refused even when its digest is the signed one', async () => {
    writePlist(writeManifest({}, { launcher: '../../evil' }));
    const verdict = await verifyBundledBackend(deps());
    expect(verdict.ok === false && verdict.message).toMatch(/not a backend manifest this version reads/);
  });
  it('a modified file is refused and the backend is never run', async () => {
    appendFileSync(join(backend, 'python', 'lib', 'mod.py'), 'import os\n');
    const verdict = await verifyBundledBackend(deps());
    expect(verdict.ok === false && verdict.message).toBe('bundled backend file python/lib/mod.py differs from its manifest');
    expect(calls).toEqual(['signature']);
  });
  it('a missing file is refused', async () => {
    unlinkSync(join(backend, 'python', 'lib', 'mod.py'));
    const verdict = await verifyBundledBackend(deps());
    expect(verdict.ok === false && verdict.message).toMatch(/1 bundled backend file\(s\) are missing \(first: python\/lib\/mod\.py\)/);
  });
  it('an added file (e.g. a .pth or sitecustomize dropped in) is refused', async () => {
    writeFileSync(join(backend, 'python', 'lib', 'sitecustomize.py'), 'import os\n');
    const verdict = await verifyBundledBackend(deps());
    expect(verdict.ok === false && verdict.message).toMatch(/not in its manifest \(first: python\/lib\/sitecustomize\.py\)/);
  });
  it('a symlink re-pointed is refused; a file replaced by a symlink is refused', async () => {
    unlinkSync(join(backend, 'python', 'bin', 'kriya-link'));
    symlinkSync('/opt/homebrew/bin/python3', join(backend, 'python', 'bin', 'kriya-link'));
    expect(await verifyBundledBackend(deps())).toEqual({ ok: false, message: 'bundled backend link python/bin/kriya-link differs from its manifest' });
    unlinkSync(join(backend, 'python', 'bin', 'kriya-link'));
    symlinkSync('kriya', join(backend, 'python', 'bin', 'kriya-link'));
    unlinkSync(join(backend, 'python', 'lib', 'mod.py'));
    symlinkSync('/etc/hosts', join(backend, 'python', 'lib', 'mod.py'));
    expect(await verifyBundledBackend(deps())).toEqual({ ok: false, message: 'bundled backend file python/lib/mod.py differs from its manifest' });
  });
  it('self-reporting alone is never enough: a backend that reports another version is refused', async () => {
    const other = await verifyBundledBackend(deps({ selfReport: async () => ({ commit: 'c4cca05aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', kriyaVersion: '0.1.0' }) }));
    expect(other.ok === false && other.message).toBe('the bundled backend reports Kriya 0.1.0 (commit c4cca05), its manifest says Kriya 0.1.0 (commit e754519, tree 8ebc623b6c46)');
    const version = await verifyBundledBackend(deps({ selfReport: async () => ({ commit: 'e754519f9b7d1e387ddad692bc373f0542fc5681', kriyaVersion: '0.2.0' }) }));
    expect(version.ok).toBe(false);
  });
  it('a backend that does not start is refused with the reason', async () => {
    const verdict = await verifyBundledBackend(deps({ selfReport: async () => { throw new Error('exit 70'); } }));
    expect(verdict.ok === false && verdict.message).toBe('the bundled backend did not start (exit 70)');
  });
});

describe('plistManifestDigest', () => {
  it('reads only a 64-hex digest under the exact key', () => {
    const d = 'a'.repeat(64);
    expect(plistManifestDigest(`<key>KriyaBackendManifestSHA256</key>\n\t<string>${d}</string>`)).toBe(d);
    expect(plistManifestDigest(`<key>KriyaBackendManifestSHA256</key><string>${d.slice(1)}</string>`)).toBeNull();
    expect(plistManifestDigest(`<key>OtherKey</key><string>${d}</string>`)).toBeNull();
  });
});

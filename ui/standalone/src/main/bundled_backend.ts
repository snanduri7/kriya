/**
 * The Kriya backend bundled INSIDE Kriya.app (owner GO 2026-12-03: a self-contained macOS application). This module only VERIFIES it; which executable runs is
 * still decided in exactly one place, resolveHostMode (host_mode.ts), which takes this verdict as one input.
 *
 * Trust chain, checked in this order before the bundled launcher is ever used, each a typed refusal naming what failed:
 *   1. the application's code signature verifies (`codesign --verify --strict`, which also checks the sealed resources, i.e. every bundled file) and its
 *      identifier is com.kriya.app. On this Mac the signature is ad hoc: it proves the bundle is intact (nothing changed, added or removed since it was
 *      signed), NOT who built it - publisher identity needs Developer ID signing, which is out of scope (owner decision 3);
 *   2. Info.plist (bound into that signature) names the sha256 of BACKEND_MANIFEST.json, and the manifest on disk has exactly that digest;
 *   3. every file under kriya-backend/ is exactly the manifest's set (nothing missing, nothing extra) with the manifest's sha256 (symlinks: their target);
 *   4. only then, the backend's own identity (the KUP capabilities answer, through the allowlisted argv grammar) must name the manifest's commit and version -
 *      self-reporting is the LAST check, never the only one.
 * The location comes from the application's own resources directory only: never from a setting, the renderer, a project or the environment.
 */
import { createHash } from 'node:crypto';
import { lstat, readFile, readdir, readlink } from 'node:fs/promises';
import { join, relative, sep } from 'node:path';

export const BUNDLED_BACKEND_DIR = 'kriya-backend';
export const BACKEND_MANIFEST = 'BACKEND_MANIFEST.json';
export const INFO_PLIST_MANIFEST_KEY = 'KriyaBackendManifestSHA256';
export const BUNDLE_IDENTIFIER = 'com.kriya.app';
const MANIFEST_SCHEMA = 1;

export interface BundledIdentity { versionLine: string; commit: string; tree: string; python: string; manifestSha256: string; signature: string }
export type BundledBackend = { ok: true; executable: string; identity: BundledIdentity } | { ok: false; message: string };

export interface BundledDeps {
  /** Contents/Resources of the running application (Electron's process.resourcesPath). */
  resourcesPath: string;
  /** `codesign --verify --strict <app>` then the signature's details; resolves the details text (`codesign -d --verbose=2`), rejects with the reason. */
  verifySignature(appPath: string): Promise<string>;
  /** The bundled launcher's own identity (its KUP `capabilities` answer: `identity.commit`, `identity.kriya_version`); rejects with the reason. */
  selfReport(executable: string): Promise<{ commit: string; kriyaVersion: string }>;
}

type ManifestEntry = { sha256: string } | { symlink: string };
interface Manifest { schema: number; launcher: string; kriya: { version_line: string; commit: string; tree: string }; python: { version: string }; files: Record<string, ManifestEntry> }

const refuse = (message: string): BundledBackend => ({ ok: false, message });
const sha256 = (bytes: Buffer | string) => createHash('sha256').update(bytes).digest('hex');

/** The manifest digest Info.plist carries (XML plist, as the packager writes it); null when absent. */
export function plistManifestDigest(plistText: string): string | null {
  const match = plistText.match(new RegExp(`<key>${INFO_PLIST_MANIFEST_KEY}</key>\\s*<string>([0-9a-f]{64})</string>`));
  return match?.[1] ?? null;
}

function parseManifest(text: string): Manifest | null {
  let raw: unknown;
  try { raw = JSON.parse(text); } catch { return null; }
  const m = raw as Partial<Manifest> | null;
  if (!m || typeof m !== 'object' || m.schema !== MANIFEST_SCHEMA || m.launcher !== 'python/bin/kriya' || !m.files || typeof m.files !== 'object') return null;
  if (typeof m.kriya?.version_line !== 'string' || typeof m.kriya.commit !== 'string' || typeof m.kriya.tree !== 'string' || typeof m.python?.version !== 'string') return null;
  return m as Manifest;
}

/** Every file and symlink under root, relative, '/'-separated (a directory that is a symlink is reported as a symlink, never followed). */
async function listTree(root: string): Promise<Map<string, ManifestEntry | 'file'>> {
  const out = new Map<string, ManifestEntry | 'file'>();
  const walk = async (dir: string): Promise<void> => {
    for (const entry of await readdir(dir, { withFileTypes: true })) {
      const full = join(dir, entry.name);
      const rel = relative(root, full).split(sep).join('/');
      if (entry.isSymbolicLink()) out.set(rel, { symlink: await readlink(full) });
      else if (entry.isDirectory()) await walk(full);
      else if (entry.isFile()) out.set(rel, 'file');
      else out.set(rel, { symlink: '<not a regular file>' });
    }
  };
  await walk(root);
  return out;
}

export async function verifyBundledBackend(deps: BundledDeps): Promise<BundledBackend> {
  const root = join(deps.resourcesPath, BUNDLED_BACKEND_DIR);
  const appPath = join(deps.resourcesPath, '..', '..');
  try { if (!(await lstat(root)).isDirectory()) return refuse(`${root} is not a directory`); } catch { return refuse('this application has no bundled Kriya backend'); }
  let details: string;
  try { details = await deps.verifySignature(appPath); } catch (error) { return refuse(`the application's code signature does not verify (${error instanceof Error ? error.message : String(error)}): the bundle was changed after it was built`); }
  if (!new RegExp(`^Identifier=${BUNDLE_IDENTIFIER.replace(/\./g, '\\.')}$`, 'm').test(details)) return refuse(`the application is not signed as ${BUNDLE_IDENTIFIER}`);
  const signature = /^Signature=adhoc$/m.test(details) ? 'ad hoc (this Mac)' : (details.match(/^Authority=(.+)$/m)?.[1] ?? 'unknown');
  let expected: string | null;
  try { expected = plistManifestDigest(await readFile(join(deps.resourcesPath, '..', 'Info.plist'), 'utf8')); } catch { expected = null; }
  if (!expected) return refuse(`Info.plist does not name the backend manifest (${INFO_PLIST_MANIFEST_KEY})`);
  let manifestBytes: Buffer;
  try { manifestBytes = await readFile(join(root, BACKEND_MANIFEST)); } catch { return refuse(`${BACKEND_MANIFEST} is missing`); }
  if (sha256(manifestBytes) !== expected) return refuse(`${BACKEND_MANIFEST} does not match the digest the signed Info.plist names`);
  const manifest = parseManifest(manifestBytes.toString('utf8'));
  if (!manifest) return refuse(`${BACKEND_MANIFEST} is not a backend manifest this version reads`);
  const actual = await listTree(root);
  actual.delete(BACKEND_MANIFEST);
  const missing = Object.keys(manifest.files).filter((p) => !actual.has(p));
  const extra = [...actual.keys()].filter((p) => !(p in manifest.files));
  if (missing.length) return refuse(`${missing.length} bundled backend file(s) are missing (first: ${missing[0]})`);
  if (extra.length) return refuse(`${extra.length} file(s) in the bundled backend are not in its manifest (first: ${extra[0]})`);
  for (const [path, want] of Object.entries(manifest.files)) {
    const have = actual.get(path)!;
    if ('symlink' in want) {
      if (have === 'file' || !('symlink' in have) || have.symlink !== want.symlink) return refuse(`bundled backend link ${path} differs from its manifest`);
    } else if (have !== 'file' || sha256(await readFile(join(root, path))) !== want.sha256) {
      return refuse(`bundled backend file ${path} differs from its manifest`);
    }
  }
  const executable = join(root, ...manifest.launcher.split('/'));
  let reported: { commit: string; kriyaVersion: string };
  try { reported = await deps.selfReport(executable); } catch (error) { return refuse(`the bundled backend did not start (${error instanceof Error ? error.message : String(error)})`); }
  const claimed = `Kriya ${reported.kriyaVersion} (commit ${reported.commit.slice(0, 7)}`;
  if (!reported.commit.startsWith(manifest.kriya.commit) || !manifest.kriya.version_line.startsWith(claimed)) {
    return refuse(`the bundled backend reports ${claimed}), its manifest says ${manifest.kriya.version_line}`);
  }
  return { ok: true, executable, identity: { versionLine: manifest.kriya.version_line, commit: manifest.kriya.commit, tree: manifest.kriya.tree, python: manifest.python.version, manifestSha256: expected, signature } };
}

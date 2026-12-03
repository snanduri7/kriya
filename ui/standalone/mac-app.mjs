#!/usr/bin/env node
/**
 * macOS application identity for the Kriya GUI (development tooling; macOS only; no dependencies).
 *
 * Electron's stock bundle is "Electron.app": the menu-bar title, the Dock label, "About/Hide/Quit Electron", the process name and the helper
 * apps all come from that bundle, so no amount of window-title code can rename them. This script rebrands a COPY of the stock bundle:
 * Kriya.app, executable `Kriya`, helpers `Kriya Helper*`, identifier com.kriya.app, the Kriya icon when one is supplied.
 *
 *   node mac-app.mjs package --backend DIR [--out DIR] [--icon FILE.icns]
 *                                                            build DIR/Kriya.app with the built app inside (default out/) and the self-contained Kriya
 *                                                            backend DIR (backend/build_backend.py output) at Contents/Resources/kriya-backend; the product
 *                                                            package refuses to build without one unless --no-backend says so explicitly
 *   node mac-app.mjs start   [--icon FILE.icns]               dev/test launch through a rebranded dev bundle (.dev/Kriya.app) pointing at this directory
 *   node mac-app.mjs verify  [PATH/Kriya.app]                 check that no user-visible part of the bundle still says Electron
 *
 * The icon is NOT invented here: it is taken from --icon or assets/Kriya.icns. Without one, Electron's default icon file stays and a warning
 * says so (an approved Kriya icon is an owner-supplied asset).
 */
import { execFileSync, spawn, spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';
import { cpSync, existsSync, mkdirSync, readFileSync, readdirSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { FRAMEWORK_BINARY, applyProductFuses } from './fuses.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const PRODUCT = 'Kriya';
const BUNDLE_ID = 'com.kriya.app';
const ELECTRON_APP = join(HERE, '..', 'node_modules', 'electron', 'dist', 'Electron.app');
const DEFAULT_ICON = join(HERE, 'assets', 'Kriya.icns');
const pkg = JSON.parse(readFileSync(join(HERE, 'package.json'), 'utf8'));
export const BACKEND_PLIST_KEY = 'KriyaBackendManifestSHA256';

const plutil = (args) => execFileSync('/usr/bin/plutil', args, { encoding: 'utf8' });
const plistSet = (file, key, value) => plutil(['-replace', key, '-string', value, file]);
const plistJson = (file) => JSON.parse(plutil(['-convert', 'json', '-o', '-', file]));
const argValue = (flag) => { const i = process.argv.indexOf(flag); return i >= 0 ? process.argv[i + 1] : undefined; };

function requireMac() {
  if (process.platform !== 'darwin') throw new Error('mac-app.mjs builds a macOS application bundle: run it on macOS');
  if (!existsSync(ELECTRON_APP)) throw new Error(`the stock Electron bundle is missing (${ELECTRON_APP}); run npm install in ui/`);
}

/** The dev/evidence drivers: present in an evidence or dev build, ABSENT from the shipped product. */
export const DEV_DRIVER_FILES = ['dev_drivers', 'capture', 'measure', 'soak'];

export function rebrand(dest, { icon, appDir, evidence = false, backend = null }) {
  rmSync(dest, { recursive: true, force: true });
  mkdirSync(dirname(dest), { recursive: true });
  cpSync(ELECTRON_APP, dest, { recursive: true, verbatimSymlinks: true });
  const contents = join(dest, 'Contents');
  renameSync(join(contents, 'MacOS', 'Electron'), join(contents, 'MacOS', PRODUCT));
  const info = join(contents, 'Info.plist');
  plistSet(info, 'CFBundleName', PRODUCT);
  plistSet(info, 'CFBundleDisplayName', PRODUCT);
  plistSet(info, 'CFBundleExecutable', PRODUCT);
  plistSet(info, 'CFBundleIdentifier', BUNDLE_ID);
  plistSet(info, 'CFBundleShortVersionString', pkg.version);
  plistSet(info, 'CFBundleVersion', pkg.version);
  // Helper apps: renamed exactly as Electron derives them from the application name ("<Name> Helper", "<Name> Helper (GPU)", ...).
  const frameworks = join(contents, 'Frameworks');
  for (const entry of readdirSync(frameworks).filter((n) => /^Electron Helper.*\.app$/.test(n))) {
    const helperName = entry.replace(/^Electron/, PRODUCT).replace(/\.app$/, '');
    const oldName = entry.replace(/\.app$/, '');
    const oldApp = join(frameworks, entry);
    const newApp = join(frameworks, `${helperName}.app`);
    renameSync(join(oldApp, 'Contents', 'MacOS', oldName), join(oldApp, 'Contents', 'MacOS', helperName));
    const hinfo = join(oldApp, 'Contents', 'Info.plist');
    plistSet(hinfo, 'CFBundleName', helperName);
    plistSet(hinfo, 'CFBundleDisplayName', helperName);
    plistSet(hinfo, 'CFBundleExecutable', helperName);
    plistSet(hinfo, 'CFBundleIdentifier', plistJson(hinfo).CFBundleIdentifier.replace(/^com\.github\.Electron/, BUNDLE_ID));
    renameSync(oldApp, newApp);
  }
  let iconNote = 'no approved Kriya icon supplied: the Electron default icon file remains (supply assets/Kriya.icns or --icon)';
  if (icon) {
    if (!existsSync(icon)) throw new Error(`icon file not found: ${icon}`);
    cpSync(icon, join(contents, 'Resources', 'Kriya.icns'));
    rmSync(join(contents, 'Resources', 'electron.icns'), { force: true });
    plistSet(info, 'CFBundleIconFile', 'Kriya.icns');
    iconNote = `icon: ${icon}`;
  }
  if (appDir) {
    // Packaged application: the built main process and renderer live inside the bundle (no node_modules: main uses Electron and Node built-ins only).
    const app = join(contents, 'Resources', 'app');
    mkdirSync(join(app, 'dist'), { recursive: true });
    writeFileSync(join(app, 'package.json'), JSON.stringify({ name: pkg.name, productName: PRODUCT, version: pkg.version, main: pkg.main, private: true }, null, 2));
    cpSync(join(appDir, 'dist', 'main'), join(app, 'dist', 'main'), { recursive: true });
    if (!evidence) {
      // The shipped product carries NO dev/evidence driver (capture, scripted chooser, measure, soak, tracing, fixture stand-in): its files are not packaged.
      for (const name of DEV_DRIVER_FILES) for (const ext of ['.js', '.js.map']) rmSync(join(app, 'dist', 'main', `${name}${ext}`), { force: true });
    }
    cpSync(join(appDir, 'dist', 'renderer'), join(app, 'dist', 'renderer'), { recursive: true });
  }
  if (backend) {
    // The self-contained backend (owner GO 2026-12-03). Its manifest's sha256 goes into Info.plist, which the code signature below binds: the host trusts the
    // manifest only through that signed digest (src/main/bundled_backend.ts), and every bundled file only through the manifest.
    const manifest = join(backend, 'BACKEND_MANIFEST.json');
    if (!existsSync(manifest)) throw new Error(`${backend} has no BACKEND_MANIFEST.json (build it with backend/build_backend.py)`);
    cpSync(backend, join(contents, 'Resources', 'kriya-backend'), { recursive: true, verbatimSymlinks: true });
    plutil(['-insert', BACKEND_PLIST_KEY, '-string', createHash('sha256').update(readFileSync(manifest)).digest('hex'), info]);
  }
  if (appDir && !evidence) {
    // The product's Electron fuses: RunAsNode, NODE_OPTIONS and --inspect OFF (the stock bundle ships them on). Patched BEFORE the re-sign below.
    const framework = join(dest, ...FRAMEWORK_BINARY);
    writeFileSync(framework, applyProductFuses(readFileSync(framework)));
  }
  execFileSync('/usr/bin/codesign', ['--force', '--deep', '--sign', '-', dest], { stdio: 'pipe' }); // ad-hoc: a modified bundle must be re-signed to launch on Apple silicon
  return iconNote;
}

/** codesign prints its details on stderr. */
function readCodesignDetails(app) {
  const done = spawnSync('/usr/bin/codesign', ['-d', '--verbose=2', app], { encoding: 'utf8' });
  if (done.status !== 0) throw new Error(`codesign -d failed: ${done.stderr}`);
  return `${done.stdout}${done.stderr}`;
}

/** Findings (empty = the bundle presents itself as Kriya everywhere a user can see a name). */
export function verifyBundle(app) {
  const findings = [];
  const contents = join(app, 'Contents');
  if (!existsSync(contents)) return [`not an application bundle: ${app}`];
  const info = plistJson(join(contents, 'Info.plist'));
  const expect = (cond, msg) => { if (!cond) findings.push(msg); };
  expect(app.endsWith(`${PRODUCT}.app`), `bundle directory is not ${PRODUCT}.app: ${app}`);
  for (const key of ['CFBundleName', 'CFBundleDisplayName', 'CFBundleExecutable']) expect(info[key] === PRODUCT, `Info.plist ${key} is ${JSON.stringify(info[key])}, not ${PRODUCT}`);
  expect(info.CFBundleIdentifier === BUNDLE_ID, `CFBundleIdentifier is ${JSON.stringify(info.CFBundleIdentifier)}, not ${BUNDLE_ID}`);
  expect(existsSync(join(contents, 'MacOS', PRODUCT)), `executable Contents/MacOS/${PRODUCT} is missing`);
  expect(!existsSync(join(contents, 'MacOS', 'Electron')), 'Contents/MacOS/Electron still exists');
  const frameworks = join(contents, 'Frameworks');
  for (const entry of existsSync(frameworks) ? readdirSync(frameworks).filter((n) => n.endsWith('.app')) : []) {
    expect(!/electron/i.test(entry), `helper app still named ${entry}`);
    const hinfo = plistJson(join(frameworks, entry, 'Contents', 'Info.plist'));
    for (const key of ['CFBundleName', 'CFBundleDisplayName', 'CFBundleExecutable', 'CFBundleIdentifier']) if (hinfo[key] !== undefined) expect(!/electron/i.test(String(hinfo[key])), `helper ${entry}: ${key} is ${hinfo[key]}`);
    expect(existsSync(join(frameworks, entry, 'Contents', 'MacOS', entry.replace(/\.app$/, ''))), `helper ${entry} has no executable of its own name`);
  }
  for (const key of ['NSHumanReadableCopyright']) if (info[key] !== undefined) expect(!/electron/i.test(String(info[key])), `${key} mentions Electron`);
  if (info.CFBundleIconFile === 'electron.icns') findings.push('WARNING (not an identity failure): the Electron default icon is still in use; an approved Kriya icon is not supplied');
  return findings;
}

const command = process.argv[2];
if (process.argv[1] === fileURLToPath(import.meta.url)) try {
  if (command === 'package') {
    requireMac();
    const out = resolve(argValue('--out') ?? join(HERE, 'out'));
    const icon = argValue('--icon') ?? (existsSync(DEFAULT_ICON) ? DEFAULT_ICON : undefined);
    if (!existsSync(join(HERE, 'dist', 'main', 'main.js')) || !existsSync(join(HERE, 'dist', 'renderer', 'index.html'))) throw new Error('build first: npm run build:cockpit (or build)');
    // The packaged product is the cockpit and carries no fixture or retired-inspector code: refuse to package anything else.
    execFileSync(process.execPath, [join(HERE, 'scripts-check-bundle.mjs')], { stdio: 'inherit' });
    const mode = JSON.parse(readFileSync(join(HERE, 'dist', 'renderer', 'ui-mode.json'), 'utf8')).ui;
    if (mode !== 'cockpit') throw new Error(`dist/renderer is a "${mode}" build; only the cockpit is packaged (npm run build)`);
    const evidence = process.argv.includes('--evidence');
    if (evidence && argValue('--out') === undefined) throw new Error('--evidence requires an explicit --out directory: an evidence package must never overwrite the product package (out/Kriya.app)');
    const backendArg = argValue('--backend');
    if (!evidence && !backendArg && !process.argv.includes('--no-backend')) throw new Error('the product package needs its bundled backend: --backend DIR (backend/build_backend.py output), or --no-backend to build one without');
    const backend = backendArg ? resolve(backendArg) : null;
    const note = rebrand(join(out, `${PRODUCT}.app`), { icon, appDir: HERE, evidence, backend });
    if (!evidence) execFileSync(process.execPath, [join(HERE, 'scripts-check-bundle.mjs'), '--package', join(out, `${PRODUCT}.app`)], { stdio: 'inherit' });
    if (backend) {
      // The SAME verification the application runs at launch (dist/main/bundled_backend.js): a package whose backend it would refuse is never produced.
      const { verifyBundledBackend } = createRequire(import.meta.url)(join(HERE, 'dist', 'main', 'bundled_backend.js'));
      const resources = join(out, `${PRODUCT}.app`, 'Contents', 'Resources');
      const text = (file, args, env) => execFileSync(file, args, { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], ...(env ? { env } : {}) });
      const verdict = await verifyBundledBackend({
        resourcesPath: resources,
        verifySignature: async (app) => { execFileSync('/usr/bin/codesign', ['--verify', '--strict', app], { stdio: 'pipe' }); return readCodesignDetails(app); },
        selfReport: async (exe) => {
          const identity = JSON.parse(text(exe, ['traces', '--json', '--capabilities'], { PATH: '/usr/bin:/bin:/usr/sbin:/sbin', HOME: process.env.HOME ?? '/', PYTHONDONTWRITEBYTECODE: '1' })).data.identity;
          return { commit: identity.commit, kriyaVersion: identity.kriya_version };
        },
      });
      if (!verdict.ok) throw new Error(`the packaged bundled backend does not verify: ${verdict.message}`);
      console.log(`  bundled backend: ${verdict.identity.versionLine}, Python ${verdict.identity.python}, manifest ${verdict.identity.manifestSha256}, signature ${verdict.identity.signature}`);
    }
    const findings = verifyBundle(join(out, `${PRODUCT}.app`));
    console.log(`packaged ${join(out, `${PRODUCT}.app`)}\n  ${note}`);
    for (const f of findings) console.log(`  ${f}`);
    process.exit(findings.some((f) => !f.startsWith('WARNING')) ? 1 : 0);
  } else if (command === 'start') {
    requireMac();
    const dev = join(HERE, '.dev', `${PRODUCT}.app`);
    const stamp = join(HERE, '.dev', 'electron-version');
    const wanted = JSON.parse(readFileSync(join(HERE, '..', 'node_modules', 'electron', 'package.json'), 'utf8')).version;
    const icon = argValue('--icon') ?? (existsSync(DEFAULT_ICON) ? DEFAULT_ICON : undefined);
    if (!existsSync(dev) || !existsSync(stamp) || readFileSync(stamp, 'utf8') !== wanted) {
      const note = rebrand(dev, { icon });
      writeFileSync(stamp, wanted);
      console.log(`dev bundle ${dev} (${note})`);
    }
    // dev/test launch: the rebranded bundle runs this directory as its app, exactly as `electron .` would (arguments after `start` are passed through).
    const passthrough = process.argv.slice(3).filter((a, i, all) => a !== '--icon' && all[i - 1] !== '--icon');
    const child = spawn(join(dev, 'Contents', 'MacOS', PRODUCT), [HERE, ...passthrough], { stdio: 'inherit', env: process.env });
    child.on('exit', (code) => process.exit(code ?? 0));
  } else if (command === 'verify') {
    requireMac();
    const app = resolve(process.argv[3] ?? join(HERE, 'out', `${PRODUCT}.app`));
    const findings = verifyBundle(app);
    for (const f of findings) console.log(f);
    if (!findings.length) console.log(`identity OK: ${app}`);
    process.exit(findings.some((f) => !f.startsWith('WARNING')) ? 1 : 0);
  } else {
    console.error('usage: node mac-app.mjs package|start|verify');
    process.exit(2);
  }
} catch (e) {
  console.error(`mac-app: ${e instanceof Error ? e.message : String(e)}`);
  process.exit(1);
}

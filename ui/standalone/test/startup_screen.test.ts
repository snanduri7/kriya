/**
 * Launch never shows an empty white window (owner report 2026-12-11: 1-2 s of white at every launch). Measured cause: the renderer draws nothing until hostInfo
 * answers, and hostInfo waits for the bundled-engine verification (codesign ~0.75 s + `kriya capabilities` ~0.9 s + manifest hashing); meanwhile the window showed the
 * empty page, white in macOS light mode. Decision checked here: the window paints in the cockpit's colour and appears only once the static startup screen has painted;
 * that screen lives in the HTML itself (no script needed), uses a linked stylesheet (the CSP allows no inline style) and is replaced by the first React render.
 */
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';

const ROOT = join(__dirname, '..');
const read = (...p: string[]) => readFileSync(join(ROOT, ...p), 'utf8');
const html = read('src', 'renderer', 'index.html');
const css = read('src', 'renderer', 'startup.css');
const mainTs = read('src', 'main', 'main.ts');
const cockpitBg = /--ck-bg:\s*(#[0-9a-f]{6})/i.exec(read('..', 'shared', 'src', 'cockpit', 'design', 'cockpit.css'))?.[1];

describe('launch: no white window', () => {
  it('the startup screen is static HTML inside #root, so it paints before any script and the first render replaces it', () => {
    const root = /<div id="root">([\s\S]*?)\n    <\/div>\n/.exec(html)?.[1] ?? '';
    expect(root).toContain('data-kriya-startup');
    expect(root).toContain('Starting Kriya…');
    expect(html).toMatch(/<link rel="stylesheet" href="\.\/startup\.css" \/>/);
    expect(html).not.toMatch(/\sstyle=/); // the CSP (style-src 'self') would drop inline styles
  });
  it('window, startup screen and cockpit share one background colour', () => {
    expect(cockpitBg).toBe('#0e1116');
    expect(mainTs).toContain(`const WINDOW_BACKGROUND = '${cockpitBg}';`);
    expect(/\.ck-boot \{[^}]*background: (#[0-9a-f]{6})/i.exec(css)?.[1]).toBe(cockpitBg);
  });
  it('the window is created hidden and shown on its first paint, with a fallback so it always appears', () => {
    const create = /new BrowserWindow\(\{([\s\S]*?)\}\);/.exec(mainTs)?.[1] ?? '';
    expect(create).toContain('backgroundColor: WINDOW_BACKGROUND, show: false');
    expect(mainTs).toContain("win.once('ready-to-show', reveal);");
    expect(mainTs).toMatch(/setTimeout\(reveal, WINDOW_REVEAL_FALLBACK_MS\);\n\s*void win\.loadFile\(RENDERER_INDEX\);/);
  });
  it('a start that fails says so on the startup screen instead of spinning forever', () => {
    const entry = read('src', 'renderer', 'main.tsx');
    expect(entry).toMatch(/start\(\)\.catch\(/);
    expect(entry).toContain('Kriya could not start: ');
  });
});

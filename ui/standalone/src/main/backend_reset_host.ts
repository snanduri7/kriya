/**
 * "Use the bundled backend" (owner GO 2026-12-03, decision 2): the ONE way the application changes the host-owned kriyaExecutable setting, and it can only CLEAR
 * an operator override so that resolveHostMode falls back to the verified bundled backend. Pure: the setting, the bundled verdict, the run-active check, the native
 * confirmation, the backup and the write are injected, so every rule is tested with controlled executors.
 *
 * The request carries NOTHING (no path, no value): the renderer can never name an executable. Refused, changing nothing, when: there is no override to clear; the
 * bundled backend did not verify (clearing would leave the application with no backend); a run is in progress; the person did not confirm in a NATIVE dialog
 * (Cancel is the default and the Escape action); the settings file could not be backed up byte for byte first.
 */

export const USE_BUNDLED_BUTTONS = ['Cancel', 'Use Bundled Backend'] as const;
export const USE_BUNDLED_INDEX = 1;
export interface UseBundledDialog { type: 'question'; title: string; message: string; detail: string; buttons: string[]; defaultId: number; cancelId: number; noLink: true }

/** The native confirmation. Its text names the override being cleared and the bundled backend's identity (both host facts, never renderer text). */
export function useBundledDialog(override: string, bundledVersion: string): UseBundledDialog {
  // eslint-disable-next-line no-control-regex -- control characters are exactly what is being removed
  const clean = (s: string) => s.replace(/[\u0000-\u001f\u007f]/g, ' ');
  return {
    type: 'question', title: 'Use the Bundled Backend', message: 'Use the Kriya backend bundled with this application?',
    detail: `Kriya will stop using the backend set on this computer (${clean(override)}) and use ${clean(bundledVersion)}, which ships inside this application. `
      + 'The settings file is backed up first. Your projects, their configuration and approvals are not changed.',
    buttons: [...USE_BUNDLED_BUTTONS], defaultId: 0, cancelId: 0, noLink: true,
  };
}
export const isUseBundledResponse = (response: number): boolean => response === USE_BUNDLED_INDEX;

export type UseBundledCode = 'NOT_OVERRIDDEN' | 'BUNDLED_UNAVAILABLE' | 'RUN_ACTIVE' | 'CONFIRMATION_DECLINED' | 'BACKUP_FAILED' | 'IN_FLIGHT' | 'HOST_ERROR';
export interface UseBundledResult { ok: boolean; code: UseBundledCode | null; message: string; backup: string | null }

export interface UseBundledDeps {
  /** The current operator override (the kriyaExecutable setting), null when none. */
  override(): string | null;
  /** The bundled backend's verified version line, or the reason it cannot be used. */
  bundled(): Promise<{ ok: true; versionLine: string } | { ok: false; message: string }>;
  runActive(): boolean;
  confirm(override: string, bundledVersion: string): Promise<boolean>;
  /** Copy the settings file to a NEW file (never overwriting) and verify it byte for byte; resolves its path, rejects with the reason. */
  backup(): Promise<string>;
  /** Clear the override (kriyaExecutable = null) through the settings store; nothing else changes. */
  clear(): void;
  log?(line: string): void;
}

const refused = (code: UseBundledCode, message: string): UseBundledResult => ({ ok: false, code, message, backup: null });

export class BackendResetHost {
  private inFlight = false;
  constructor(private readonly deps: UseBundledDeps) {}

  async useBundled(): Promise<UseBundledResult> {
    const override = this.deps.override();
    if (!override) return refused('NOT_OVERRIDDEN', 'Kriya already uses the backend bundled with this application');
    if (this.deps.runActive()) return refused('RUN_ACTIVE', 'a run is in progress; change the backend when it has ended');
    if (this.inFlight) return refused('IN_FLIGHT', 'the backend is already being changed');
    this.inFlight = true;
    try {
      const bundled = await this.deps.bundled();
      if (!bundled.ok) return refused('BUNDLED_UNAVAILABLE', `the bundled backend cannot be used, so the current one is kept: ${bundled.message}`);
      if (!(await this.deps.confirm(override, bundled.versionLine))) return refused('CONFIRMATION_DECLINED', 'not confirmed; nothing was changed');
      if (this.deps.runActive()) return refused('RUN_ACTIVE', 'a run started meanwhile; nothing was changed');
      if (this.deps.override() !== override) return refused('HOST_ERROR', 'the backend setting changed meanwhile; nothing was changed');
      let backup: string;
      try { backup = await this.deps.backup(); } catch (error) { return refused('BACKUP_FAILED', `the settings could not be backed up, so nothing was changed (${error instanceof Error ? error.message : String(error)})`); }
      try { this.deps.clear(); } catch (error) {
        this.deps.log?.(`use bundled backend: ${error instanceof Error ? error.message : String(error)}`);
        return { ok: false, code: 'HOST_ERROR', message: `the setting could not be written; the backup is ${backup}`, backup };
      }
      return { ok: true, code: null, message: `Kriya now uses ${bundled.versionLine}, bundled with this application. Previous settings: ${backup}`, backup };
    } finally {
      this.inFlight = false;
    }
  }
}

/** Backup file name next to the settings file: never an existing name (the caller opens it with O_EXCL). */
export function backupName(settingsFile: string, now: Date): string {
  return `${settingsFile}.before-bundled-${now.toISOString().replace(/[-:]/g, '').replace(/\.\d+Z$/, 'Z')}`;
}

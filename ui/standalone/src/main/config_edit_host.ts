/**
 * DESKTOP-CONFIG-001: saving the open folder's kriya.yaml, host side. Pure: no Electron import, no `child_process` import - the Kriya call and the open-workspace check are
 * injected.
 *
 * A narrow proxy: ONE typed request ({workspace, base_digest} + exactly one of changes_json / document, optional validate_only), checked against its closed grammar, against
 * the folder currently open in this host and against a run of this host being active; then Kriya's `configuration.update` answers. Kriya is the writer and the judge: it
 * refuses a stale digest (CONFIGURATION_STALE), validates the result exactly as a run resolves it, writes atomically and keeps history outside the folder. The host never
 * writes the file, never approves the configuration (a protected change still needs `configuration.approve`) and never qualifies a model.
 */
import { validateUpdateConfiguration } from './ipc_contract';

export interface ConfigEditDeps {
  update(request: { workspace: string; base_digest: string; changes_json?: string; document?: string; validate_only?: boolean }): Promise<unknown>;
  currentWorkspace(): string | null;
  runActive(): boolean;
  log?(line: string): void;
}

export interface ConfigEditResult { ok: boolean; data: unknown; code: string | null; message: string | null; reason: string | null }

const refused = (code: string, message: string, reason: string | null = null): ConfigEditResult => ({ ok: false, data: null, code, message, reason });
function isObject(value: unknown): value is Record<string, unknown> { return typeof value === 'object' && value !== null && !Array.isArray(value); }

export class ConfigEditHost {
  private inFlight = false;

  constructor(private readonly deps: ConfigEditDeps) {}

  async update(raw: unknown): Promise<ConfigEditResult> {
    const request = validateUpdateConfiguration(raw);
    if (!request.ok) return refused('INVALID_REQUEST', request.message);
    if (this.deps.currentWorkspace() !== request.value.workspace) return refused('WORKSPACE_NOT_OPEN', 'that folder is not the workspace currently open; only the open folder\'s configuration is edited here');
    if (!request.value.validate_only && this.deps.runActive()) return refused('RUN_ACTIVE', 'a run is in progress in this window; save the configuration after it ends (a running run keeps the configuration it started with)');
    if (this.inFlight) return refused('SAVE_IN_FLIGHT', 'a save is already in progress');
    this.inFlight = true;
    try {
      let envelope: unknown;
      try {
        envelope = await this.deps.update(request.value);
      } catch (error) {
        this.deps.log?.(`configuration.update: ${error instanceof Error ? error.message : String(error)}`);
        return refused('HOST_ERROR', 'Kriya could not be asked to save the configuration; nothing was saved');
      }
      // The answer is the KUP envelope itself ({..., data, error}), exactly as every other KUP host reads it: the service transport unwraps its own frame. A save that Kriya
      // made is a success here; reading any other shape as a refusal would report a written file as "not saved" (measured 2026-12-12, 0.0.31).
      if (!isObject(envelope) || !('error' in envelope) || !('data' in envelope)) return refused('INVALID_RESPONSE', 'Kriya returned something that is not a KUP envelope; reload the configuration to see what is on disk');
      if (isObject(envelope.error)) {
        const error = envelope.error;
        return refused(typeof error.code === 'string' ? error.code : 'HOST_ERROR', typeof error.message === 'string' ? error.message : 'the configuration was not saved', typeof error.reason === 'string' ? error.reason : null);
      }
      if (!isObject(envelope.data)) return refused('INVALID_RESPONSE', 'Kriya did not report what it saved; reload the configuration to see what is on disk');
      return { ok: true, data: envelope.data, code: null, message: null, reason: null };
    } finally {
      this.inFlight = false;
    }
  }
}

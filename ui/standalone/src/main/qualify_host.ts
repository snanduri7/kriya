/**
 * DESKTOP-CONFIG-001: Qualify, host side. Pure: no Electron import, no `child_process` import - the launch, the native confirmation and the open-workspace check are injected.
 *
 * The ONLY thing it can run is Kriya's own qualification of models of the open folder's configuration, one process per model, one after another ("Qualify all" is ONE
 * click and ONE confirmation naming every model): `kriya model qualify --model <model>` with the open folder as the
 * working directory (configuration discovery, exactly as a run there), the host's fixed child environment and no shell. The qualification logic, its cases, its record and
 * its identity binding are all Kriya's (kriya/core/model_qualification.py); this host only starts the process after the person's explicit click AND a native confirmation
 * created here (it sends the qualification cases to the local model and can take many minutes), streams the process's own output lines, and reports how the process ended.
 * It never reports "qualified": whether a binding is qualified is Kriya's answer (models.list / execution.preflight), read again after the process ends.
 * One qualification at a time; never while a run of this host is active (both would compete for the same local model).
 */
import { validateStartQualification } from './ipc_contract';

export interface QualifyChild {
  stdout: { on(event: 'data', listener: (chunk: Buffer | string) => void): unknown } | null;
  stderr: { on(event: 'data', listener: (chunk: Buffer | string) => void): unknown } | null;
  on(event: 'exit', listener: (code: number | null, signal: string | null) => void): unknown;
  on(event: 'error', listener: (error: Error) => void): unknown;
  kill(signal?: 'SIGINT' | 'SIGKILL'): boolean;
}
export interface QualifyInvocation { executable: string; argv: readonly string[]; cwd: string; env: Readonly<Record<string, string>> }
export interface QualifyDeps {
  prepare(): { ok: true; executable: string; env: Readonly<Record<string, string>> } | { ok: false; message: string } | null;
  launch(invocation: QualifyInvocation): QualifyChild;
  confirm(workspace: string, models: readonly string[]): Promise<boolean>;
  currentWorkspace(): string | null;
  runActive(): boolean;
  now(): Date;
  log?(line: string): void;
}
export type QualifyPhase = 'idle' | 'running' | 'exited';
/** One finished process of the sequence (the process outcome only; whether the model is qualified is Kriya's answer, read again). */
export interface QualifyResult { model: string; exit_code: number | null; signal: string | null; diagnostic: string | null }
export interface QualifyState { phase: QualifyPhase; workspace: string | null; model: string | null; models: string[]; results: QualifyResult[]; started_at: string | null; ended_at: string | null; exit_code: number | null; signal: string | null; cancelled: boolean; lines: string[]; diagnostic: string | null }
export interface QualifyStartResult { started: boolean; outcome: 'started' | 'declined' | 'refused'; code: string | null; message: string | null }

export const MAX_LINES = 400;
const LINE_CHARS = 2000;
/** The fixed command line: the model is validated by the IPC grammar and passed as ONE argument (never shell text). */
export function qualifyArgv(model: string): string[] { return ['model', 'qualify', '--model', model]; }

const IDLE: QualifyState = { phase: 'idle', workspace: null, model: null, models: [], results: [], started_at: null, ended_at: null, exit_code: null, signal: null, cancelled: false, lines: [], diagnostic: null };

export class QualifyHost {
  private current: QualifyState = { ...IDLE, lines: [] };
  private child: QualifyChild | null = null;
  private pending = '';
  private confirming = false;

  constructor(private readonly deps: QualifyDeps) {}

  active(): boolean { return this.current.phase === 'running' || this.confirming; }

  state(): QualifyState { return { ...this.current, models: [...this.current.models], results: this.current.results.map((r) => ({ ...r })), lines: [...this.current.lines] }; }

  private refuse(code: string, message: string): QualifyStartResult { return { started: false, outcome: 'refused', code, message }; }

  private append(text: string): void {
    // eslint-disable-next-line no-control-regex -- terminal colour codes from click.secho are display noise here
    const clean = (this.pending + text).replace(/\u001b\[[0-9;]*m/g, '');
    const parts = clean.split(/\r?\n/);
    this.pending = parts.pop() ?? '';
    for (const line of parts) this.current.lines.push(line.slice(0, LINE_CHARS));
    if (this.current.lines.length > MAX_LINES) this.current.lines.splice(0, this.current.lines.length - MAX_LINES);
  }

  async start(raw: unknown): Promise<QualifyStartResult> {
    const request = validateStartQualification(raw);
    if (!request.ok) return this.refuse('INVALID_REQUEST', request.message);
    const { workspace, models } = request.value;
    if (this.deps.currentWorkspace() !== workspace) return this.refuse('WORKSPACE_NOT_OPEN', 'that folder is not the workspace currently open');
    if (this.active()) return this.refuse('QUALIFICATION_ACTIVE', 'a qualification is already running');
    if (this.deps.runActive()) return this.refuse('RUN_ACTIVE', 'a run is in progress in this window; qualify after it ends');
    this.confirming = true;
    let confirmed = false;
    try {
      confirmed = await this.deps.confirm(workspace, models);
    } catch (error) {
      this.deps.log?.(`qualification confirmation: ${error instanceof Error ? error.message : String(error)}`);
      return this.refuse('HOST_ERROR', 'The confirmation could not be shown; nothing was started');
    } finally {
      this.confirming = false;
    }
    if (!confirmed) return { started: false, outcome: 'declined', code: null, message: null };
    if (this.deps.currentWorkspace() !== workspace) return this.refuse('WORKSPACE_NOT_OPEN', 'the open folder changed while the confirmation was shown; nothing was started');
    if (this.deps.runActive()) return this.refuse('RUN_ACTIVE', 'a run started while the confirmation was shown; nothing was started');
    const prepared = this.deps.prepare();
    if (prepared === null || !prepared.ok) return this.refuse('HOST_ERROR', prepared === null ? 'this build has no Kriya backend' : prepared.message);
    this.current = { ...IDLE, lines: [], models: [...models], results: [], phase: 'running', workspace, model: models[0] ?? null, started_at: this.deps.now().toISOString() };
    if (!this.launchNext(prepared, 0)) return this.refuse('HOST_ERROR', 'Kriya could not be started');
    return { started: true, outcome: 'started', code: null, message: null };
  }

  /** Start the process for models[index]; false when it could not be spawned (the sequence then ends, recorded). */
  private launchNext(prepared: { executable: string; env: Readonly<Record<string, string>> }, index: number): boolean {
    const model = this.current.models[index];
    const workspace = this.current.workspace;
    if (model === undefined || workspace === null) return false;
    this.pending = '';
    this.current = { ...this.current, model };
    if (this.current.models.length > 1) this.current.lines.push(`== ${model} (${index + 1} of ${this.current.models.length}) ==`);
    let child: QualifyChild;
    try {
      child = this.deps.launch({ executable: prepared.executable, argv: qualifyArgv(model), cwd: workspace, env: prepared.env });
    } catch (error) {
      const diagnostic = `spawn failed: ${error instanceof Error ? error.message : String(error)}`;
      this.current = { ...this.current, phase: 'exited', ended_at: this.deps.now().toISOString(), diagnostic, results: [...this.current.results, { model, exit_code: null, signal: null, diagnostic }] };
      return false;
    }
    this.child = child;
    child.stdout?.on('data', (chunk) => { if (this.child === child) this.append(String(chunk)); });
    child.stderr?.on('data', (chunk) => { if (this.child === child) this.append(String(chunk)); });
    const finish = (code: number | null, signal: string | null, diagnostic: string | null) => {
      if (this.child !== child || this.current.phase !== 'running') return;
      if (this.pending) { this.current.lines.push(this.pending.slice(0, LINE_CHARS)); this.pending = ''; }
      this.child = null;
      const results = [...this.current.results, { model, exit_code: code, signal, diagnostic }];
      const next = index + 1;
      // The next model starts only when the person did not cancel, the folder is still the open one and no run started meanwhile.
      const blocked = this.current.cancelled ? null : this.deps.currentWorkspace() !== workspace ? 'the open folder changed; the remaining models were not qualified'
        : this.deps.runActive() ? 'a run started; the remaining models were not qualified' : null;
      if (next < this.current.models.length && !this.current.cancelled && blocked === null) {
        const again = this.deps.prepare();
        if (again !== null && again.ok) {
          this.current = { ...this.current, results, exit_code: code, signal };
          this.launchNext(again, next);
          return;
        }
      }
      this.current = { ...this.current, phase: 'exited', ended_at: this.deps.now().toISOString(), exit_code: code, signal, results,
        diagnostic: diagnostic ?? (next < this.current.models.length && !this.current.cancelled ? blocked ?? 'Kriya could not be started for the next model' : null) };
    };
    child.on('exit', (code, signal) => finish(code, signal, null));
    child.on('error', (error) => finish(null, null, `process error: ${error.message}`));
    return true;
  }

  cancel(): { cancelled: boolean } {
    if (this.current.phase !== 'running' || this.child === null) return { cancelled: false };
    this.current = { ...this.current, cancelled: true };
    this.child.kill('SIGINT');
    const child = this.child;
    setTimeout(() => { if (this.child === child) child.kill('SIGKILL'); }, 5000);
    return { cancelled: true };
  }
}

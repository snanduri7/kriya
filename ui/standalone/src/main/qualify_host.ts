/**
 * DESKTOP-CONFIG-001: Qualify, host side. Pure: no Electron import, no `child_process` import - the launch, the native confirmation and the open-workspace check are injected.
 *
 * The ONLY thing it can run is Kriya's own qualification of ONE model of the open folder's configuration: `kriya model qualify --model <model>` with the open folder as the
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
  confirm(workspace: string, model: string): Promise<boolean>;
  currentWorkspace(): string | null;
  runActive(): boolean;
  now(): Date;
  log?(line: string): void;
}
export type QualifyPhase = 'idle' | 'running' | 'exited';
export interface QualifyState { phase: QualifyPhase; workspace: string | null; model: string | null; started_at: string | null; ended_at: string | null; exit_code: number | null; signal: string | null; cancelled: boolean; lines: string[]; diagnostic: string | null }
export interface QualifyStartResult { started: boolean; outcome: 'started' | 'declined' | 'refused'; code: string | null; message: string | null }

export const MAX_LINES = 400;
const LINE_CHARS = 2000;
/** The fixed command line: the model is validated by the IPC grammar and passed as ONE argument (never shell text). */
export function qualifyArgv(model: string): string[] { return ['model', 'qualify', '--model', model]; }

const IDLE: QualifyState = { phase: 'idle', workspace: null, model: null, started_at: null, ended_at: null, exit_code: null, signal: null, cancelled: false, lines: [], diagnostic: null };

export class QualifyHost {
  private current: QualifyState = { ...IDLE, lines: [] };
  private child: QualifyChild | null = null;
  private pending = '';
  private confirming = false;

  constructor(private readonly deps: QualifyDeps) {}

  active(): boolean { return this.current.phase === 'running' || this.confirming; }

  state(): QualifyState { return { ...this.current, lines: [...this.current.lines] }; }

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
    const { workspace, model } = request.value;
    if (this.deps.currentWorkspace() !== workspace) return this.refuse('WORKSPACE_NOT_OPEN', 'that folder is not the workspace currently open');
    if (this.active()) return this.refuse('QUALIFICATION_ACTIVE', 'a qualification is already running');
    if (this.deps.runActive()) return this.refuse('RUN_ACTIVE', 'a run is in progress in this window; qualify after it ends');
    this.confirming = true;
    let confirmed = false;
    try {
      confirmed = await this.deps.confirm(workspace, model);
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
    this.pending = '';
    this.current = { ...IDLE, lines: [], phase: 'running', workspace, model, started_at: this.deps.now().toISOString() };
    let child: QualifyChild;
    try {
      child = this.deps.launch({ executable: prepared.executable, argv: qualifyArgv(model), cwd: workspace, env: prepared.env });
    } catch (error) {
      this.current = { ...this.current, phase: 'exited', ended_at: this.deps.now().toISOString(), diagnostic: `spawn failed: ${error instanceof Error ? error.message : String(error)}` };
      return this.refuse('HOST_ERROR', 'Kriya could not be started');
    }
    this.child = child;
    child.stdout?.on('data', (chunk) => this.append(String(chunk)));
    child.stderr?.on('data', (chunk) => this.append(String(chunk)));
    const finish = (code: number | null, signal: string | null, diagnostic: string | null) => {
      if (this.current.phase !== 'running') return;
      if (this.pending) { this.current.lines.push(this.pending.slice(0, LINE_CHARS)); this.pending = ''; }
      this.current = { ...this.current, phase: 'exited', ended_at: this.deps.now().toISOString(), exit_code: code, signal, diagnostic };
      this.child = null;
    };
    child.on('exit', (code, signal) => finish(code, signal, null));
    child.on('error', (error) => finish(null, null, `process error: ${error.message}`));
    return { started: true, outcome: 'started', code: null, message: null };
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

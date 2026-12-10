import { useCallback, useEffect, useRef, useState } from 'react';
import { Badge } from '../design';
import { useProvider } from './context';
import { useWorkspacePath } from './workspace';
import { useElapsed } from './elapsed';
import type { UIProvider } from './provider';

type ConfigPort = NonNullable<UIProvider['config']>;
export type QualificationProcess = Awaited<ReturnType<NonNullable<ConfigPort['qualificationState']>>>;
type Tone = 'ok' | 'warn' | 'bad' | 'info' | 'neutral';

/** Kriya's qualification statuses in plain words. The code itself stays visible as the badge's title; the status is always Kriya's answer, never the page's. */
const WORDS: Record<string, { label: string; tone: Tone }> = {
  QUALIFIED: { label: 'Qualified', tone: 'ok' },
  MISSING: { label: 'Not qualified yet', tone: 'warn' },
  STALE: { label: 'Needs qualifying again', tone: 'warn' },
  NOT_QUALIFIED: { label: 'Did not pass qualification', tone: 'bad' },
  RUNTIME_NOT_EXACT: { label: 'Model server changed', tone: 'bad' },
};

export function QualificationBadge({ status }: { status: string }) {
  const word = WORDS[status] ?? { label: status.toLowerCase().replace(/_/g, ' '), tone: 'neutral' as Tone };
  return <Badge tone={word.tone} title={status}>{word.label}</Badge>;
}

/** The distinct models (in binding order) whose binding Kriya does not report QUALIFIED: exactly what a run's admission would refuse. */
export function modelsNeedingQualification(rows: ReadonlyArray<{ model?: string | null; status?: string | null }>): string[] {
  const out: string[] = [];
  for (const row of rows) if (row.model && row.status !== 'QUALIFIED' && !out.includes(row.model)) out.push(row.model);
  return out;
}

/** One row per distinct model: the worst status any of its bindings has (QUALIFIED only when every binding is). */
export function statusByModel(rows: ReadonlyArray<{ model?: string | null; status?: string | null; reasons?: readonly string[] }>): Map<string, { status: string; reasons: readonly string[] }> {
  const map = new Map<string, { status: string; reasons: readonly string[] }>();
  for (const row of rows) {
    const key = String(row.model ?? '');
    const prev = map.get(key);
    if (!prev || prev.status === 'QUALIFIED') map.set(key, { status: String(row.status ?? 'UNKNOWN'), reasons: row.reasons ?? [] });
  }
  return map;
}

/**
 * DESKTOP-CONFIG-001: the host's qualification process as the page sees it. `start(models)` asks the host, which shows ONE native confirmation naming every model and
 * then runs Kriya's own `kriya model qualify` for each, in order. `onEnded` runs once the process ends, so the caller asks Kriya again: the host never says "qualified".
 */
export function useModelQualification(onEnded?: () => void) {
  const provider = useProvider();
  const workspace = useWorkspacePath();
  const port = provider.config;
  const [state, setState] = useState<QualificationProcess | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const ended = useRef(onEnded);
  useEffect(() => { ended.current = onEnded; }, [onEnded]);

  const read = useCallback(async () => {
    if (!port?.qualificationState) return;
    const next = await port.qualificationState();
    setState((previous) => {
      if (previous?.phase === 'running' && next.phase === 'exited') queueMicrotask(() => ended.current?.());
      return next;
    });
  }, [port]);

  useEffect(() => {
    if (!port?.qualificationState) return undefined;
    let live = true;
    const tick = () => { if (live) void read(); };
    tick();
    const timer = setInterval(tick, 2000);
    return () => { live = false; clearInterval(timer); };
  }, [port, read]);

  const start = useCallback(async (models: string[]) => {
    setNote(null);
    if (!port?.startQualification || !workspace || models.length === 0) return;
    const result = await port.startQualification({ workspace, models });
    if (result.outcome === 'declined') setNote('Nothing was started.');
    else if (!result.started) setNote(`${result.message ?? 'Qualification could not start'} (${result.code})`);
    else await read();
  }, [port, workspace, read]);

  const cancel = useCallback(async () => { if (port?.cancelQualification) { await port.cancelQualification(); await read(); } }, [port, read]);

  return { available: Boolean(port?.startQualification && workspace), state, running: state?.phase === 'running', note, start, cancel };
}

export type ModelQualification = ReturnType<typeof useModelQualification>;

function processOutcome(r: QualificationProcess['results'][number], cancelled: boolean): string {
  if (r.diagnostic) return r.diagnostic;
  if (r.exit_code === 0) return 'finished';
  if (cancelled && r.exit_code === null) return 'cancelled';
  return `ended with exit ${r.exit_code ?? r.signal ?? '?'}`;
}

/** The running (or last) qualification: which model, how far through the list, how long, Cancel, and the process's own output behind a disclosure. */
export function QualificationProgress({ q }: { q: ModelQualification }) {
  const s = q.state;
  const elapsed = useElapsed(s?.started_at ?? null, q.running, s?.ended_at ?? null);
  if (!s || s.phase === 'idle') return q.note ? <div className="muted small" role="status">{q.note}</div> : null;
  const total = s.models.length || 1;
  const position = Math.min(s.results.length + (q.running ? 1 : 0), total);
  return (
    <div className="ck-qualify" role="status" aria-label="Qualification" data-testid="qualification-progress">
      <div className="ck-qualify-head">
        {q.running ? <span className="ck-spinner" aria-hidden="true" /> : null}
        <strong>{q.running ? `Qualifying ${s.model}${total > 1 ? ` (${position} of ${total})` : ''}…` : s.cancelled ? 'Qualification cancelled' : 'Qualification finished'}</strong>
        {elapsed ? <span className="muted small">{elapsed}</span> : null}
        <span className="grow" />
        {q.running ? <button type="button" onClick={() => { void q.cancel(); }}>Cancel</button> : null}
      </div>
      {q.running ? <div className="ck-progress" aria-hidden="true"><div style={{ width: `${Math.round(((position - 1) / total) * 100)}%` }} /></div> : null}
      {s.results.length ? (
        <ul className="ck-qualify-results">
          {s.results.map((r) => <li key={r.model}><span className="mono">{r.model}</span> <span className="muted small">{processOutcome(r, s.cancelled)}</span></li>)}
        </ul>
      ) : null}
      {!q.running ? <div className="muted small">The status on each model is Kriya&apos;s own answer, read again after qualification.{s.diagnostic ? ` ${s.diagnostic}` : ''}</div> : null}
      {q.running ? <div className="muted small">This can take many minutes. You can keep working; runs wait until it ends.</div> : null}
      <details className="ck-qualify-log"><summary>Show progress log</summary><pre className="mono small">{s.lines.slice(-60).join('\n')}</pre></details>
      {q.note ? <div className="muted small">{q.note}</div> : null}
    </div>
  );
}

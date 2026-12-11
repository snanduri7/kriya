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

/**
 * What each of Kriya's qualification checks means when it fails, in plain words (the capability codes of kriya/core/model_qualification.py CAPABILITIES).
 * `server` marks checks of how the model SERVER handles requests: qualifying the same model again with the same settings is expected to fail the same way.
 * An unknown code is shown as Kriya sent it, never guessed at.
 */
const CHECKS: Record<string, { failed: string; server?: true }> = {
  plain_completion: { failed: 'The model did not give a normal answer to a simple request.' },
  finish_reason_stop: { failed: 'The model did not report correctly when it had finished answering.' },
  structured_json: { failed: 'The model did not return valid JSON when asked to.' },
  schema_constrained_json: { failed: 'The model did not follow a required JSON format.' },
  multiline_json: { failed: 'The model broke JSON that contains multi-line text.' },
  native_tool_calls: { failed: 'The model did not call a tool correctly.' },
  multiple_tool_calls: { failed: 'The model did not handle several tool calls in one answer.' },
  tool_argument_integrity: { failed: 'The model changed the tool arguments it was asked to send.' },
  streaming_assembly: { failed: 'The streamed answer did not match the complete answer.' },
  output_truncation: { failed: 'The answer was cut at the length limit without saying so.' },
  reasoning_behavior: { failed: 'The model’s thinking output did not behave as configured.' },
  full_file_raw_content: { failed: 'The model could not return a whole file unchanged.' },
  anchored_edit_protocol: { failed: 'The model did not follow Kriya’s file-edit format.' },
  structured_redirect: { failed: 'The model did not say correctly when a fix belongs in another file.' },
  malformed_output_recovery: { failed: 'The model did not recover after Kriya pointed out a malformed answer.' },
  tokenizer_measurement: { failed: 'Kriya could not measure the model’s token counts reliably.' },
  context_capacity: { failed: 'The model lost text near the start or end of a full context window.' },
  timeout_semantics: { failed: 'The model server did not handle a request time-out correctly.', server: true },
  cancellation_semantics: { failed: 'The model server did not stop cleanly when a request was cancelled.', server: true },
  endpoint_error_semantics: { failed: 'The model server did not report errors the way Kriya expects.', server: true },
  endpoint_restart_semantics: { failed: 'The model server did not behave correctly across a restart.', server: true },
  over_context_refusal: {
    failed: 'The model server answered a prompt larger than the context window instead of refusing it, so Kriya cannot trust the context limit for this model.',
    server: true,
  },
};

function checkName(code: string): string { return code.replace(/_/g, ' '); }

/** One of Kriya's reasons (`<check>: FAIL`, `<check>: UNAVAILABLE`, `<check>: not run`, or a sentence) in plain words; the original stays available as `code`. */
export function explainReason(reason: string): { text: string; code: string; server: boolean } {
  const match = /^([a-z_]+): (.+)$/.exec(reason);
  const check = match ? CHECKS[match[1]!] : undefined;
  if (!match || !check) return { text: reason, code: reason, server: false };
  const outcome = match[2]!;
  if (outcome === 'FAIL') return { text: check.failed, code: reason, server: Boolean(check.server) };
  if (outcome === 'UNAVAILABLE') return { text: `The “${checkName(match[1]!)}” check could not run, so it did not pass.`, code: reason, server: false };
  return { text: `The “${checkName(match[1]!)}” check has not been run for these settings on this computer.`, code: reason, server: false };
}

/**
 * Why a model is not qualified, in plain words (Kriya's own reasons from models.list), and what to do about it. For a failed server check the advice is to choose another
 * model or another build of it, because qualifying the same thing again is expected to fail the same way. Nothing here changes a status.
 */
export function QualificationWhy({ status, reasons, onChooseOther, chooseLabel = 'Choose another model' }: { status: string; reasons: readonly string[]; onChooseOther?: () => void; chooseLabel?: string }) {
  if (status === 'QUALIFIED' || reasons.length === 0) return null;
  const explained = reasons.map(explainReason);
  const failed = status === 'NOT_QUALIFIED';
  const serverFailure = failed && explained.some((e) => e.server);
  return (
    <div className={`ck-why${failed ? ' bad' : ''}`} role="note" aria-label="Why it is not qualified">
      <strong>{failed ? 'Why it did not pass' : 'Why'}</strong>
      <ul>{explained.map((e) => <li key={e.code} title={e.code}>{e.text} <span className="mono muted small">({e.code})</span></li>)}</ul>
      {failed ? (
        <div className="ck-why-next">
          <span className="muted small">{serverFailure
            ? 'This is how the model server runs this model, so qualifying it again with the same settings is expected to fail the same way. Choose another model, or another build of this one.'
            : 'You can qualify it again, or choose another model.'}</span>
          {onChooseOther ? <button type="button" className="ck-link" onClick={onChooseOther}>{chooseLabel}</button> : null}
        </div>
      ) : null}
    </div>
  );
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

import { useMemo } from 'react';
import { AvailabilityView, Badge, OPEN_TARGETS, Panel, gateKey, payloadOf, useDispatch, useModuleSelection, useRunEvidence, type EvidenceRecord, type ModuleDefinition, type Tone } from '../../core';

interface Node { key: string; seq: number; label: string; tone: Tone; unitId: string | null; attempt: string | null; gateId: string | null }
interface Attempt { number: number; nodes: Node[] }
interface Unit { id: string; attempts: Attempt[]; loose: Node[] }

const num = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? v : null);
const text = (v: unknown): string | null => (typeof v === 'string' && v.trim() !== '' ? v.trim() : null);
const count = (n: number) => n.toLocaleString('en-US');
/** A recorded reason, bounded for one line (the full text stays on the Selected record). */
const bounded = (v: string, max = 140) => (v.length > max ? `${v.slice(0, max - 1).trimEnd()}…` : v);

/**
 * DESKTOP-LIVE-EXECUTION-VISIBILITY-001: the RECORDED meaning of the investigation and run events the recorder mirrors, in words. A kind not in this
 * table keeps its recorded name ("event: <kind>") - never a guessed meaning. The details of a mirrored event (the tool's verb and paths) sit in the
 * record's blob, not its payload: they are on the Selected record, not invented here.
 */
const EVENT_WORDS: Readonly<Record<string, { label: string; tone: Tone }>> = {
  'investigation.turn': { label: 'Developer investigation step', tone: 'neutral' },
  'investigation.completed': { label: 'investigation finished', tone: 'neutral' },
  'investigation.no_progress': { label: 'investigation made no progress', tone: 'warn' },
  'failure.recorded': { label: 'failure recorded', tone: 'bad' },
  'attempt.failed': { label: 'attempt failed', tone: 'bad' },
  'model.transition': { label: 'model transition', tone: 'warn' },
  'generation.completed': { label: 'Developer finished its answer', tone: 'neutral' },
};

/** One model call: who was asked, how it ended, how long it took and the token counts - each part only when recorded. */
function modelCall(r: EvidenceRecord, p: Record<string, unknown>): Pick<Node, 'label' | 'tone'> {
  const parts = [`model call${r.call_seq != null ? ` #${r.call_seq}` : ''} (${r.role ?? 'role not recorded'})`];
  const status = text(p.status);
  const failed = status !== null && status !== 'OK';
  if (failed) parts.push(`failed: ${text(p.backend_status) ?? status}${text(p.backend_error) ? ` (${text(p.backend_error)!.split('\n')[0]!.slice(0, 120)})` : ''}`);
  else if (text(p.finish_reason)) parts.push(text(p.finish_reason)!);
  const elapsed = num(p.elapsed_seconds);
  if (elapsed !== null) parts.push(`${elapsed.toFixed(1)} s`);
  const sent = num(p.prompt_tokens); const got = num(p.completion_tokens);
  if (sent !== null && got !== null) parts.push(`${count(sent)} → ${count(got)} tokens`);
  return { label: parts.join(' · '), tone: failed ? 'bad' : 'neutral' };
}

function describe(r: EvidenceRecord): Pick<Node, 'label' | 'tone'> | null {
  const p = payloadOf(r);
  switch (r.kind) {
    case 'gate.result': return { label: `${String(p.gate ?? 'gate')} ${p.success === true ? 'passed' : p.success === false ? 'failed' : '(result not recorded)'}`, tone: p.success === true ? 'ok' : p.success === false ? 'bad' : 'neutral' };
    case 'candidate.change': {
      // Staged, refused and (on the run's close) committed are kept apart: this is the recorded decision for ONE file, never the run's delivery.
      const added = num(p.lines_added); const removed = num(p.lines_removed);
      const lines = added !== null && removed !== null ? ` (+${added} −${removed})` : '';
      return { label: `${String(p.decision ?? 'change')}: ${String(p.path ?? 'path not recorded')}${lines}`, tone: p.decision === 'REFUSED' ? 'warn' : 'neutral' };
    }
    case 'model.result': return modelCall(r, p);
    case 'model.request': return { label: `model call${r.call_seq != null ? ` #${r.call_seq}` : ''} (${r.role ?? 'role not recorded'})`, tone: 'neutral' };
    // The recorder mirrors the trace row's gate outcomes and run events into the store; they are recorded facts, shown as such.
    case 'mirror.gate_outcome': return { label: `${String(p.type ?? 'gate')} ${p.success === true ? 'passed' : p.success === false ? 'failed' : '(result not recorded)'} (mirrored outcome)`, tone: p.success === true ? 'ok' : p.success === false ? 'bad' : 'neutral' };
    case 'mirror.event': {
      const kind = text(p.kind);
      const known = kind !== null ? EVENT_WORDS[kind] : undefined;
      if (!known) return { label: `event: ${kind ?? 'kind not recorded'}`, tone: 'neutral' };
      const failureType = kind === 'failure.recorded' ? text(p.failure_type) : null;
      return { label: failureType ? `${known.label} (${failureType})` : known.label, tone: known.tone };
    }
    case 'fallback.decision': {
      const requested = text(p.requested); const selected = text(p.selected);
      if (p.fallback === true && selected) return { label: `fallback decision (${String(p.phase ?? 'phase not recorded')}): ${requested ?? 'requested model not recorded'} → ${selected}`, tone: 'warn' };
      if (p.fallback === false && selected) return { label: `model selected (${String(p.phase ?? 'phase not recorded')}): ${selected}`, tone: 'neutral' };
      return { label: `fallback decision (${String(p.phase ?? 'phase not recorded')})`, tone: 'warn' };
    }
    case 'recovery.decision': {
      // The recovery coordinator's own decision and its own recorded reason; the timeline adds no judgement of its own.
      const decision = (p.retry_decision && typeof p.retry_decision === 'object' ? p.retry_decision : {}) as Record<string, unknown>;
      const reason = text(decision.reason);
      if (p.retry === true) return { label: `recovery decision: retry${text(p.action) ? ` (${text(p.action)})` : ''}${reason ? ` - ${bounded(reason)}` : ''}`, tone: 'warn' };
      if (p.stop_loop === true || p.retry === false) {
        const why = text(p.stop_reason_code) ?? text(p.no_progress_reason) ?? reason;
        return { label: `recovery decision: stop${why ? ` - ${bounded(why)}` : ''}`, tone: 'bad' };
      }
      return { label: 'recovery decision', tone: 'warn' };
    }
    case 'attempt.closed': return { label: `attempt closed: ${String(p.outcome ?? 'outcome not recorded')}`, tone: 'neutral' };
    case 'diagnosis': {
      const files = Array.isArray(p.likely_files) ? p.likely_files.filter((f): f is string => typeof f === 'string') : [];
      const where = files.length ? ` - likely ${files[0]!.split('/').pop()}${files.length > 1 ? ` (+${files.length - 1} more)` : ''}` : '';
      return { label: `diagnosis ${String(p.reason_code ?? '')}`.trim() + where, tone: 'warn' };
    }
    case 'regression.decision': return { label: `regression ${String(p.classification ?? 'decision')}`, tone: 'bad' };
    case 'retry.delta': return { label: 'retry delta', tone: 'neutral' };
    case 'attempt.concluded': return { label: p.succeeded === true ? 'attempt succeeded' : 'attempt failed', tone: p.succeeded === true ? 'ok' : 'bad' };
    case 'run.closed': {
      const commit = text(p.commit_result);
      const calls = num(p.model_calls);
      return { label: `run closed: ${String(p.terminal_status ?? 'not recorded')}${commit ? ` · ${commit === 'COMMITTED' ? 'changes committed' : commit === 'NOT_COMMITTED' ? 'nothing committed' : commit}` : ''}${calls !== null ? ` · ${calls} model call${calls === 1 ? '' : 's'}` : ''}`, tone: 'neutral' };
    }
    default: return null;
  }
}

/** The one hierarchical navigator: unit > attempt > recorded nodes. Structure comes only from recorded identity fields. */
export function buildTree(records: readonly EvidenceRecord[]): { units: Unit[]; run: Node[] } {
  const units = new Map<string, Unit>();
  const run: Node[] = [];
  // A call recorded as model.result is one node; its model.request (when the wire was captured too) is the same call.
  const answered = new Set(records.filter((r) => r.kind === 'model.result').map((r) => r.call_seq));
  for (const r of records) {
    if (r.kind === 'model.request' && answered.has(r.call_seq)) continue;
    const d = describe(r);
    if (!d) continue;
    const p = payloadOf(r);
    const attempt = r.attempt_number ?? null;
    const node: Node = { key: `${r.seq}`, seq: r.seq, ...d, unitId: r.unit_id ?? null, attempt: attempt === null ? null : String(attempt), gateId: attempt !== null && (r.kind === 'gate.result' || r.kind === 'mirror.gate_outcome') ? gateKey(attempt, String(r.kind === 'gate.result' ? p.gate : p.type), r.seq) : null };
    if (!r.unit_id) { run.push(node); continue; }
    const unit = units.get(r.unit_id) ?? { id: r.unit_id, attempts: [], loose: [] };
    units.set(unit.id, unit);
    if (attempt === null) { unit.loose.push(node); continue; }
    let a = unit.attempts.find((x) => x.number === attempt);
    if (!a) { a = { number: attempt, nodes: [] }; unit.attempts.push(a); }
    a.nodes.push(node);
  }
  return { units: [...units.values()], run };
}

function Timeline() {
  const evidence = useRunEvidence();
  const dispatch = useDispatch();
  const seq = useModuleSelection('eventSeq');
  const attempt = useModuleSelection('attempt');
  const tree = useMemo(() => (evidence.state === 'ready' || evidence.state === 'degraded' ? buildTree(evidence.data.records) : null), [evidence]);
  const pick = (n: Node) => dispatch({ type: 'selectTimelineNode', node: { unitId: n.unitId, attempt: n.attempt, eventSeq: n.seq, gateId: n.gateId } });
  const row = (n: Node) => (
    <li key={n.key}>
      <button type="button" aria-selected={n.seq === seq} onClick={() => pick(n)}><Badge tone={n.tone}>{n.seq}</Badge> {n.label}</button>
    </li>
  );
  return (
    <Panel title="Timeline">
      {evidence.state === 'degraded' ? <p style={{ margin: '0 0 6px' }}><Badge tone="warn" title={evidence.reasons.join(' ')}>unsealed store</Badge> <span className="muted small">details in the trust strip</span></p> : null}
      <AvailabilityView value={evidence}>
        {(data) => (
          <>
            <ul className="ck-tree root" role="tree" aria-label="Execution timeline">
              {tree?.run.map(row)}
              {tree?.units.map((u) => (
                <li key={u.id}>
                  <div className="ck-group">Unit {u.id}</div>
                  <ul className="ck-tree">
                    {u.loose.map(row)}
                    {u.attempts.sort((a, b) => a.number - b.number).map((a) => (
                      <li key={a.number}>
                        <button type="button" aria-selected={attempt === String(a.number)} onClick={() => dispatch({ type: 'selectTimelineNode', node: { unitId: u.id, attempt: String(a.number), eventSeq: null, gateId: null } })}>Attempt {a.number}</button>
                        <ul className="ck-tree">{a.nodes.map(row)}</ul>
                      </li>
                    ))}
                  </ul>
                </li>
              ))}
            </ul>
            <Detail records={data.records} seq={seq} />
          </>
        )}
      </AvailabilityView>
    </Panel>
  );
}

function Detail({ records, seq }: { records: readonly EvidenceRecord[]; seq: number | null }) {
  const dispatch = useDispatch();
  const r = records.find((x) => x.seq === seq);
  if (!r) return <p className="muted">Select a node to see exactly what was recorded.</p>;
  return (
    <div aria-label="Selected record">
      <div className="ck-group">Record {r.seq} · {r.kind} · provenance {r.provenance}{r.phase_provenance ? <> · phase <Badge tone="info">DERIVED</Badge></> : null}</div>
      <div style={{ display: 'flex', gap: 6, margin: '4px 0' }}>
        {r.kind === 'gate.result' || r.kind === 'mirror.gate_outcome' ? <button type="button" className="small" onClick={() => { const p = payloadOf(r); dispatch({ type: 'selectGate', gateId: gateKey(r.attempt_number ?? null, String(r.kind === 'gate.result' ? p.gate : p.type), r.seq) }); dispatch({ type: 'centralTab', tab: OPEN_TARGETS.validation }); }}>Open in Validation</button> : null}
        {r.kind === 'candidate.change' ? <button type="button" className="small" onClick={() => { const p = payloadOf(r); if (typeof p.path === 'string') dispatch({ type: 'selectFile', filePath: p.path }); dispatch({ type: 'centralTab', tab: OPEN_TARGETS.changes }); }}>Open in Changes</button> : null}
        <button type="button" className="small" onClick={() => dispatch({ type: 'centralTab', tab: OPEN_TARGETS.evidence })}>Open evidence</button>
      </div>
      <pre className="mono" style={{ whiteSpace: 'pre-wrap', margin: 0 }}>{JSON.stringify(payloadOf(r), null, 1)}</pre>
    </div>
  );
}

export const timelineModule: ModuleDefinition = {
  id: 'timeline',
  placement: { page: 'runs', surface: 'inspector', label: 'Timeline', order: 10 },
  requiredCapabilities: ['evidence'], optionalCapabilities: [], selectionDependencies: ['runId', 'eventSeq', 'attempt'],
  whenUnavailable: 'explain',
  render: Timeline,
};

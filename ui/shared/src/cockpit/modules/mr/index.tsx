import { useState } from 'react';
import { Badge, CopyText, KeyValue, Panel, hasData, toAvailability, useAsync, useProvider, whyNot, type Availability, type ModuleDefinition } from '../../core';
import type { Tone } from '../../design';
import type { MrAction, MrChange, MrRepository, MrList } from '../../../model/kup';

/**
 * Multi-repository changes (MR cockpit). Everything shown is what Kriya's `mr.list` / `mr.status` returned: the coordinator's durable
 * record and the approval store's own verdict. This page decides nothing - not readiness, approval, recovery or success - and changes
 * nothing: the next steps are the ones the backend lists for the recorded state, shown with the command a person runs.
 */

/** Presentation only (a colour per recorded state); an unrecorded state is shown neutrally, as written. */
const STATE_TONE: Record<string, Tone> = {
  APPLIED: 'ok', FAILED: 'bad', RECOVERY_REQUIRED: 'bad', READY_FOR_APPROVAL: 'warn', PREPARING: 'info', APPLYING: 'info',
  READY_TO_APPLY: 'info', PREPARED: 'info', VERIFIED: 'info',
};
const tone = (state: string | null | undefined): Tone => (state ? STATE_TONE[state] ?? 'neutral' : 'neutral');
const STATE_TEXT: Record<string, string> = {
  PREPARING: 'Kriya is preparing each repository in order. Nothing has been written to any repository.',
  READY_FOR_APPROVAL: 'Every repository is prepared and preflighted. Nothing is applied until a person approves the complete set.',
  APPLYING: 'The approved set is being applied, one repository at a time, in order.',
  APPLIED: 'Every repository of the approved set was applied.',
  FAILED: 'The change stopped before any repository was changed.',
  RECOVERY_REQUIRED: 'Some repositories may be applied and others not. Kriya never claims the set is atomic and takes no automatic action.',
};
const APPROVAL_TEXT: Record<string, string> = {
  APPROVED: 'The approval store verifies a person’s approval of exactly this set.',
  MISSING: 'No approval of this set is recorded yet.',
  INVALID: 'An approval is on file but does not verify for this set; it is not used.',
  NOT_REQUESTED: 'The set has not reached approval.',
};
const short = (digest: string | null | undefined, n = 12) => (digest ? <span className="mono" title={digest}>{digest.slice(0, n)}</span> : '—');

function Phase({ label, phase }: { label: string; phase: MrRepository['prepare'] }) {
  if (!phase) return <span className="muted small">{label}: not run</span>;
  return (
    <span className="small">
      {label}: <strong>{phase.status ?? 'unknown'}</strong>
      {phase.quality_gates_passed === false ? <> <Badge tone="bad">gates failed</Badge></> : null}
      {phase.reason_codes.length ? <> <span className="mono">{phase.reason_codes.join(', ')}</span></> : null}
    </span>
  );
}

function Repositories({ change }: { change: MrChange }) {
  return (
    <table className="ck-table" aria-label="Repositories">
      <thead><tr><th>#</th><th>Repository</th><th>State</th><th>Progress</th><th>Base</th><th>Changed files</th></tr></thead>
      <tbody>
        {change.repositories.map((r) => (
          <tr key={r.name}>
            <td>{r.order + 1}</td>
            <td><strong>{r.name}</strong>{r.root ? <div className="muted small mono" style={{ overflowWrap: 'anywhere' }}>{r.root}</div> : null}</td>
            <td><Badge tone={tone(r.state)}>{r.state ?? 'unknown'}</Badge></td>
            <td><div><Phase label="Prepare" phase={r.prepare} /></div><div><Phase label="Preflight" phase={r.preflight} /></div><div><Phase label="Apply" phase={r.apply} /></div>
              {r.latest_event ? <div className="muted small">Latest: {r.latest_event.event}{Object.entries(r.latest_event.detail).map(([k, v]) => ` · ${k} ${v ?? ''}`).join('')}</div> : null}</td>
            <td>{short(r.base_commit, 10)}</td>
            <td>{r.changed_files.length === 0 ? <span className="muted">none recorded</span> : (
              <details><summary>{r.changed_files.length} file{r.changed_files.length === 1 ? '' : 's'}</summary>
                <ul className="small mono">{r.changed_files.map((f) => <li key={f} style={{ overflowWrap: 'anywhere' }}>{f}</li>)}</ul></details>)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function Actions({ actions, terminal }: { actions: readonly MrAction[]; terminal: boolean }) {
  if (actions.length === 0) return <p className="muted" role="status">{terminal ? 'Nothing further to do: this change has ended.' : 'Kriya lists no next step for this state.'}</p>;
  return (
    <ul aria-label="Next steps" style={{ paddingLeft: 18 }}>
      {actions.map((a) => (
        <li key={a.id} style={{ marginBottom: 6 }}>
          <strong>{a.label}</strong> {a.requires_approval ? <Badge tone="warn">needs a person’s approval</Badge> : null}
          <div className="muted small">{a.why}</div>
          {a.command ? <div className="small"><span className="mono">{a.command}</span> <CopyText text={a.command} what="command" /></div> : null}
        </li>
      ))}
    </ul>
  );
}

function ChangeDetail({ mrId, nonce }: { mrId: string; nonce: number }) {
  const provider = useProvider();
  const detail = useAsync(`mr:${mrId}:${nonce}`, async (signal) => toAvailability(await provider.mrStatus(mrId, signal)), { state: 'loading' } as Availability<never>);
  const note = whyNot(detail, 'this change');
  if (note || !hasData(detail)) return <p className="muted" role="status">{note}</p>;
  const c = detail.data.change;
  if (!detail.data.found || !c) return <p className="muted" role="status">Kriya has no record of this change any more. Refresh the list.</p>;
  return (
    <section aria-label={`Change ${c.mr_id ?? mrId}`}>
      <h4 style={{ margin: '8px 0' }}>Change {short(c.mr_id)} <Badge tone={tone(c.global_state)}>{c.global_state}</Badge></h4>
      <p role="status">{STATE_TEXT[c.global_state] ?? `Kriya recorded the state ${c.global_state}, which this version of the application does not describe.`}</p>
      <KeyValue items={[
        ['Repositories', `${c.repositories.length}, applied in this order`],
        ['Set approval', <span key="a"><Badge tone={c.set_approval.status === 'APPROVED' ? 'ok' : c.set_approval.status === 'INVALID' ? 'bad' : 'neutral'}>{c.set_approval.status}</Badge> {APPROVAL_TEXT[c.set_approval.status]}</span>],
        ['Set digest', c.set_approval.set_digest ? <span key="d">{short(c.set_approval.set_digest, 16)} <CopyText text={c.set_approval.set_digest} what="set digest" /></span> : '—'],
        ['Promoted artifact', c.promotion ? <span key="p" className="mono">{c.promotion.gav}</span> : 'None'],
      ]} />
      <h5 style={{ margin: '12px 0 4px' }}>Repositories</h5>
      <Repositories change={c} />
      {c.promotion ? (
        <>
          <h5 style={{ margin: '12px 0 4px' }}>Promoted upstream artifact</h5>
          <p className="muted small">The downstream repository was verified against exactly these bytes (read-only to its build).</p>
          <ul className="small">{c.promotion.files.map((f) => <li key={f.name}><span className="mono">{f.name}</span> {short(f.sha256, 16)}</li>)}</ul>
        </>
      ) : null}
      <h5 style={{ margin: '12px 0 4px' }}>Next steps</h5>
      <Actions actions={c.actions} terminal={c.terminal} />
      <h5 style={{ margin: '12px 0 4px' }}>Events{c.events_total > c.events.length ? ` (latest ${c.events.length} of ${c.events_total})` : ''}</h5>
      <ol className="small" aria-label="Events">
        {c.events.map((e, i) => (
          <li key={`${e.at}-${i}`}><span className="mono">{e.at}</span> {e.event}{e.repository ? ` · ${e.repository}` : ''}{Object.entries(e.detail).map(([k, v]) => ` · ${k} ${v ?? ''}`).join('')}</li>
        ))}
      </ol>
    </section>
  );
}

function ChangesTable({ list, selected, onSelect }: { list: MrList; selected: string | null; onSelect(id: string): void }) {
  return (
    <table className="ck-table" aria-label="Multi-repository changes">
      <thead><tr><th>Change</th><th>State</th><th>Repositories</th><th>Last update</th></tr></thead>
      <tbody>
        {list.items.map((m) => (
          <tr key={m.mr_id ?? ''}>
            <td><button type="button" className="ck-quiet" aria-pressed={m.mr_id === selected} aria-label={`Show change ${m.mr_id?.slice(0, 12)}`} onClick={() => m.mr_id && onSelect(m.mr_id)}>{short(m.mr_id)}</button></td>
            <td><Badge tone={tone(m.global_state)}>{m.global_state ?? 'unknown'}</Badge></td>
            <td className="small">{m.repositories.join(' → ')}</td>
            <td className="small mono">{m.updated_at ?? '—'}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function MultiRepository() {
  const provider = useProvider();
  const [nonce, setNonce] = useState(0);
  const [chosen, setChosen] = useState<string | null>(null);
  const list = useAsync(`mr-list:${nonce}`, async (signal) => toAvailability(await provider.mrList(signal)), { state: 'loading' } as Availability<never>);
  const note = whyNot(list, 'multi-repository changes');
  let body;
  if (note || !hasData(list)) body = <p className="muted" role="status">{note}</p>;
  else if (!list.data.available) body = <p className="muted" role="status">Kriya could not read its record of multi-repository changes: {list.data.unavailable_reason}</p>;
  else if (list.data.items.length === 0) body = <p className="muted" role="status">No multi-repository change is recorded. One is started with <span className="mono">kriya mr prepare &lt;manifest&gt;</span>.</p>;
  else {
    const selected = chosen !== null && list.data.items.some((m) => m.mr_id === chosen) ? chosen : list.data.items[0]?.mr_id ?? null;
    body = (
      <>
        <ChangesTable list={list.data} selected={selected} onSelect={setChosen} />
        {list.data.truncated ? <p className="muted small" role="note">Showing the latest {list.data.items.length} of {list.data.total} changes.</p> : null}
        {selected ? <ChangeDetail mrId={selected} nonce={nonce} /> : null}
      </>
    );
  }
  return (
    <Panel title="Multi-repository changes">
      <p className="muted">One change across several repositories: each is prepared and verified in dependency order, one person approves the complete set, then each is applied in order.
        {' '}<button type="button" className="ck-quiet" onClick={() => setNonce((n) => n + 1)}>Refresh</button></p>
      {body}
      <p className="muted small">Read-only. Approval is interactive in a terminal (<span className="mono">kriya mr approve</span>); this application never approves or applies a change.</p>
    </Panel>
  );
}

export const mrModule: ModuleDefinition = {
  id: 'mr',
  placement: { page: 'multi-repo', surface: 'page', label: 'Multi-repo', order: 10 },
  requiredCapabilities: ['op:mr.list', 'op:mr.status'], optionalCapabilities: [], selectionDependencies: [],
  render: MultiRepository,
};

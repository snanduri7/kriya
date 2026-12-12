import { Badge, KeyValue, hasData, useExecution, type Availability, type PreflightState } from '../../core';
import type { ExecutionContext, ExecutionModelProbe, ExecutionPreflight } from '../../../model/kup';

const SOURCES: Record<string, string> = {
  packaged_default: 'Packaged defaults (this folder has no kriya.yaml)',
  auto_discovered_cwd: 'kriya.yaml in this folder',
  auto_discovered_install_dir: 'kriya.yaml in the Kriya installation',
};
const STATE_SOURCE: Record<string, string> = { env: 'KRIYA_STATE_DIR', config: 'paths.state in the configuration', default: 'Kriya default (~/.kriya/state)' };
const AUTHORITY: Record<string, string> = {
  no_findings: 'No findings: this folder\'s configuration sets nothing only an operator may set',
  approved: 'Operator-only fields are present and covered by a durable approval',   // exact diagnostics: shown under Technical details only
  refused: 'Needs approval: operator-controlled settings have not been approved yet',
  failed: 'The configuration could not be loaded',
};

/** Who can fix a blocker, keyed on Kriya's closed blocker codes. The code and Kriya's own message are always shown too; this only says what authority acts next. */
const BLOCKER_FIX: Record<string, string> = {
  // Shown only by a host that cannot record the approval itself; on the desktop the Project page offers Review & Approve instead.
  CONFIG_AUTHORITY_REFUSED: 'This window cannot record the approval. In a terminal, run `kriya authority approve` in this folder, then check again.',
  // On the desktop the Project page offers Qualify (one confirmation for every model) instead; this line is for a host without it.
  MODELS_NOT_QUALIFIED: 'Qualify the models in Settings → Models (Qualify), or choose models that are already qualified.',
  CONFIG_LOAD_FAILED: 'Fix the kriya.yaml in this folder (or the Kriya installation). Kriya will not guess a configuration.',
  RUN_ACTIVE: 'Wait for the other run to finish; one run owns a folder at a time.',
  RECOVERY_REQUIRED: 'The last run left the folder mid-change. Recover it with `kriya runs recover` in a terminal, then check again.',
  STATE_DIRECTORY_INVALID: 'The state location comes from the operator environment (KRIYA_STATE_DIR) or configuration; an operator must fix it.',
  STATE_DIRECTORY_NOT_OBSERVABLE: 'A run here would record somewhere this application does not read. An operator must align KRIYA_STATE_DIR.',
  TOOL_UNAVAILABLE: 'Install or repair the tool (on macOS, accepting the Xcode license makes /usr/bin/git work), then check again.',
};

const AUTHORITY_TONE = { no_findings: 'ok', approved: 'warn', refused: 'bad', failed: 'bad' } as const;

export interface Row { label: string; tone: 'ok' | 'warn' | 'bad' | 'info' | 'neutral'; status: string; detail?: string }

/** The model-server row from the probe: only what the probe measured. */
function modelRow(probe: Availability<ExecutionModelProbe>): Row {
  if (probe.state === 'loading') return { label: 'Model server', tone: 'info', status: 'Checking…' };
  if (!hasData(probe)) return { label: 'Model server', tone: 'neutral', status: 'Not checked', detail: probe.state === 'error' ? `${probe.message} (${probe.code})` : probe.state === 'unavailable' ? probe.detail : undefined };
  if (!probe.data.available) return { label: 'Model server', tone: 'neutral', status: 'Not checked', detail: 'The configuration did not load, so there is nothing to check.' };
  const bad = probe.data.roles.filter((r) => r.state === 'unreachable' || r.state === 'error' || r.state === 'model_missing');
  const unchecked = probe.data.roles.filter((r) => r.state === 'not_probed' || r.state === 'unreadable');
  if (bad.length) {
    const down = probe.data.endpoints.filter((e) => e.state !== 'reachable' && e.state !== 'not_probed');
    const missing = bad.filter((r) => r.state === 'model_missing');
    const detail = [down.length ? `${down.map((e) => `${e.endpoint}: ${e.state}${e.reason ? ` (${e.reason})` : ''}`).join('; ')}. Start the model server (for example Ollama); this application cannot.` : '',
      missing.length ? `Not served: ${[...new Set(missing.map((r) => r.model))].join(', ')}. Pull or load the model on the server.` : ''].filter(Boolean).join(' ');
    return { label: 'Model server', tone: 'bad', status: down.length ? 'Not reachable' : 'A configured model is not served', detail };
  }
  if (unchecked.length) return { label: 'Model server', tone: 'warn', status: 'Not checked', detail: unchecked.map((r) => `${r.model} at ${r.endpoint}: ${r.state === 'not_probed' ? 'non-local endpoint, not contacted under local_only' : 'unreadable answer'}`).join('; ') };
  return { label: 'Model server', tone: 'ok', status: 'Answering; configured models are served', detail: `${probe.data.endpoints.map((e) => e.endpoint).join(', ')} (checked now)` };
}

export function checklist(pre: ExecutionPreflight, probe: Availability<ExecutionModelProbe>): Row[] {
  const c = pre.configuration;
  const git = pre.toolchains.tools.find((t) => t.tool === 'git');
  const rows: Row[] = [
    { label: 'Workspace', tone: pre.recovery.status === 'CLEAN' ? 'ok' : pre.recovery.status === 'RUN_ACTIVE' ? 'info' : 'bad', status: pre.recovery.status === 'CLEAN' ? 'Clean' : `Recovery state ${pre.recovery.status}`, detail: pre.workspace.name },
    { label: 'Configuration', tone: c.status === 'loaded' ? (AUTHORITY_TONE[c.authority.status as keyof typeof AUTHORITY_TONE] ?? 'warn') : 'bad', status: AUTHORITY[c.authority.status] ?? c.authority.status, detail: SOURCES[c.source] ?? c.source },
    { label: 'Run state', tone: pre.state.directory ? (pre.state.observable_by_cockpit === false ? 'bad' : 'ok') : 'bad', status: pre.state.directory ? (pre.state.observable_by_cockpit === false ? 'Not read by this app' : 'Recorded where this app reads') : 'Not resolved', detail: pre.state.directory ?? undefined },
    { label: 'Git (needed by every run)', tone: git ? (git.available ? 'ok' : 'bad') : 'neutral', status: git ? (git.available ? 'Available' : 'Unavailable') : 'Not reported', detail: git && !git.available && typeof git.reason === 'string' ? git.reason : undefined },
    modelRow(probe),
    { label: 'Approvals', tone: pre.interaction.approvals === 'change_review' ? 'ok' : pre.interaction.approvals === 'configured_mode' ? 'warn' : 'neutral', status: pre.interaction.approvals === 'change_review' ? 'Every change is held for your review' : pre.interaction.approvals === 'configured_mode' ? `Autonomy mode ${pre.interaction.autonomy_mode}` : 'Unknown', detail: pre.interaction.note },
  ];
  return rows;
}

function ToolsLine({ data }: { data: ExecutionPreflight }) {
  const tools = data.toolchains.tools;
  const seen = tools.filter((t) => t.available).map((t) => t.tool);
  const missing = tools.filter((t) => !t.available);
  const why = missing.map((t) => `${t.tool}: ${typeof t.reason === 'string' ? t.reason : 'not found'}`).join('; ');
  return <span title={`${data.toolchains.note}${why ? ` Unavailable - ${why}` : ''}`}>{seen.length ? seen.join(', ') : 'none'}{missing.length ? <span className="muted"> · unavailable: {missing.map((t) => t.tool).join(', ')}</span> : null}</span>;
}

/** Kriya's execution preflight, compactly and in its own words. The cockpit resolves nothing: every line is a field of the answer. */
export function PreflightSummary({ data }: { data: ExecutionPreflight }) {
  const c = data.configuration;
  const model = data.model;
  return (
    <KeyValue items={[
      ['Workspace', <span key="w"><strong>{data.workspace.name}</strong> <span className="muted mono" title={data.workspace.identity}>{data.workspace.identity.slice(0, 12)}…</span></span>],
      ['Configuration', <span key="c">{SOURCES[c.source] ?? c.source}{c.file ? <span className="muted mono"> · {c.file}</span> : null}</span>],
      ['Authority', <Badge key="a" tone={c.authority.status === 'refused' || c.authority.status === 'failed' ? 'bad' : c.authority.status === 'approved' ? 'warn' : 'ok'}>{AUTHORITY[c.authority.status] ?? c.authority.status}</Badge>],
      ['State directory', data.state.directory ? <span key="s"><span className="mono">{data.state.directory}</span> <span className="muted">({STATE_SOURCE[data.state.source ?? ''] ?? data.state.source})</span>{data.state.observable_by_cockpit === false ? <Badge tone="bad"> not read by this cockpit</Badge> : null}</span> : 'Not resolved'],
      ['Models', model ? <span key="m"><span className="mono">{model.model}</span> <span className="muted">via {model.provider} at {model.endpoint}, context {model.context_window}{model.fallback_chain.length ? `, fallback ${model.fallback_chain.join(' → ')}` : ''}</span></span> : 'Not resolved (configuration did not load)'],
      ['Approvals', data.interaction.note],
      ['Tools a run can see', <ToolsLine key="t" data={data} />],
      ['Configuration digest', c.fingerprint ? <span key="f" className="mono" title={c.fingerprint}>{c.fingerprint.slice(0, 16)}…</span> : 'Not recorded'],
    ]} />
  );
}

export function preflightBody(state: PreflightState) {
  switch (state.state) {
    case 'unavailable': return <p className="muted" role="status">{state.reason}</p>;
    case 'idle':
    case 'loading': return <p className="muted" role="status">Asking Kriya what a run here would be…</p>;
    case 'error': return <div className="ck-state" role="alert"><strong>The execution preflight could not be read</strong>{state.error.message} <span className="muted small">({state.error.code})</span></div>;
    case 'ready': return <PreflightSummary data={state.data} />;
    default: return null;
  }
}

/**
 * The Project folder fact, one row per recovery status Kriya reports (kriya/control/recovery.py STATUS_*). B1 (owner walkthrough 2026-11-07): this used to be `status === 'CLEAN' ? Ready : Needs recovery`,
 * so a run IN PROGRESS (RUN_ACTIVE) was shown as a broken folder. Every status states its own meaning; a status this table does not know is shown as exactly that - never as a recovery - and a test
 * reads the backend's status list so a new one cannot be added without a row here.
 */
export const FOLDER_FACTS: Record<string, { status: string; tone: ProjectFact['tone']; note?: string }> = {
  CLEAN: { status: 'Ready', tone: 'ok' },
  RUN_ACTIVE: { status: 'A run is in progress', tone: 'info', note: 'One run owns a folder at a time; this clears when the run ends.' },
  RECOVERY_AVAILABLE: { status: 'Needs recovery', tone: 'bad', note: 'A previous run was interrupted. Kriya can restore the folder to a consistent state.' },
  COMPLETE_PARTIAL_REQUIRED: { status: 'Needs recovery', tone: 'bad', note: 'A previous change was only partly applied. Recovery can complete or undo it.' },
  MANUAL_ACTION_REQUIRED: { status: 'Needs your attention', tone: 'bad', note: 'Kriya cannot settle the state of this folder on its own. See the technical details.' },
};
export function folderFact(status: string): ProjectFact {
  const known = FOLDER_FACTS[status];
  return known ? { id: 'folder', label: 'Project folder', ...known } : { id: 'folder', label: 'Project folder', status: 'State not recognised', tone: 'neutral', note: `Kriya reported the folder state "${status}", which this version does not describe.` };
}

/** The four facts a person needs about a project, in words (Demo V2). Each is derived from the same Kriya answer as the technical checklist; the exact authority/storage diagnostics stay under Technical details. */
export interface ProjectFact { id: 'folder' | 'configuration' | 'git' | 'model'; label: string; status: string; tone: 'ok' | 'warn' | 'bad' | 'info' | 'neutral'; note?: string }
export function projectFacts(pre: ExecutionPreflight, probe: Availability<ExecutionModelProbe>): ProjectFact[] {
  const c = pre.configuration;
  const git = pre.toolchains.tools.find((t) => t.tool === 'git');
  const model = modelRow(probe);
  const configuration: ProjectFact = c.status !== 'loaded' ? { id: 'configuration', label: 'Configuration', status: 'Could not be loaded', tone: 'bad' }
    : c.authority.status === 'approved' ? { id: 'configuration', label: 'Configuration', status: 'Approved', tone: 'ok', note: 'Protected project settings are approved. Kriya will ask again if they change.' }
    : c.authority.status === 'no_findings' ? { id: 'configuration', label: 'Configuration', status: 'Ready', tone: 'ok' }
    : { id: 'configuration', label: 'Configuration', status: 'Needs your approval', tone: 'warn', note: 'Protected project settings have not been approved yet.' };
  return [
    folderFact(pre.recovery.status),
    configuration,
    git ? (git.available ? { id: 'git', label: 'Git', status: 'Ready', tone: 'ok' } : { id: 'git', label: 'Git', status: 'Unavailable', tone: 'bad' }) : { id: 'git', label: 'Git', status: 'Not reported', tone: 'neutral' },
    model.tone === 'ok' ? { id: 'model', label: 'Model', status: 'Connected', tone: 'ok' } : model.tone === 'bad' ? { id: 'model', label: 'Model', status: model.status === 'Not reachable' ? 'Not reachable' : 'Not available', tone: 'bad' }
      : model.status === 'Checking…' ? { id: 'model', label: 'Model', status: 'Checking…', tone: 'info' } : { id: 'model', label: 'Model', status: 'Not checked', tone: 'neutral' },
  ];
}
const FACT_MARK = { ok: '✓', warn: '⚠', bad: '✕', info: '•', neutral: '○' } as const;

/** Project details, primary layer: four plain lines. Everything technical is one disclosure below. */
export function ProjectFacts({ pre, probe }: { pre: ExecutionPreflight; probe: Availability<ExecutionModelProbe> }) {
  const facts = projectFacts(pre, probe);
  return (
    <ul className="ck-project-facts" aria-label="Project details summary" data-testid="project-facts">
      {facts.map((f) => (
        <li key={f.id} data-status={f.tone}>
          <span aria-hidden="true">{FACT_MARK[f.tone]}</span> <span className="ck-fact-label">{f.label}</span> <span className="ck-fact-status">{f.status}</span>
          {f.note ? <div className="muted small">{f.note}</div> : null}
        </li>
      ))}
    </ul>
  );
}

export function ReadinessChecklist({ pre, probe }: { pre: ExecutionPreflight; probe: Availability<ExecutionModelProbe> }) {
  const rows = checklist(pre, probe);
  const warn = rows.find((r) => r.tone === 'bad' && pre.ready);
  return (
    <section aria-label="Readiness" className="ck-readiness">
      <div className="ck-readiness-head">
        <strong>Readiness</strong>{' '}
        {!pre.ready ? <Badge tone="bad">not ready</Badge> : warn ? <Badge tone="warn">ready to start, with a warning</Badge> : <Badge tone="ok">ready</Badge>}
        <span className="muted small"> Facts Kriya reported for this folder, each with its source.</span>
      </div>
      <ul className="ck-checks">
        {rows.map((r) => (
          <li key={r.label}>
            <span className="ck-check-label">{r.label}</span> <Badge tone={r.tone}>{r.status}</Badge>
            {r.detail ? <div className="muted small">{r.detail}</div> : null}
          </li>
        ))}
      </ul>
    </section>
  );
}


/** Whether a run can start from here, said in one place. `blocked` is Kriya's own preflight (`ready: false` and its blocker codes); `warnings` are checklist rows that are red while Kriya still allows a start. */
export interface ReadinessSummary {
  state: 'checking' | 'ready' | 'ready_with_warning' | 'blocked' | 'error' | 'unavailable';
  blockers: ReadonlyArray<{ code: string; message: string }>;
  warnings: string[];
  model: string | null;
  skills: number | null;
  tools: number | null;
}
export { BLOCKER_FIX };

export function summarizeReadiness(ex: ReturnType<typeof useExecution>, probe: Availability<ExecutionModelProbe>, context: Availability<ExecutionContext>): ReadinessSummary {
  const pre = ex.preflight.state === 'ready' ? ex.preflight.data : null;
  const skills = hasData(context) && context.data.skills ? context.data.skills.total : null;
  const tools = hasData(context) && context.data.tools ? context.data.tools.mcp_servers.length + context.data.tools.plugins.enabled.length : null;
  const model = pre?.model?.model ?? null;
  const none = { blockers: [], warnings: [], model, skills, tools };
  if (!ex.available) return { ...none, state: 'unavailable' };
  if (ex.preflight.state === 'error') return { ...none, state: 'error', blockers: [{ code: ex.preflight.error.code, message: ex.preflight.error.message }] };
  if (!pre) return { ...none, state: 'checking' };
  if (!pre.ready) return { ...none, state: 'blocked', blockers: pre.blockers };
  // MODEL-QUALIFICATION-ADVISORY-001: Kriya's own cautions (e.g. a model admitted without full qualification) are shown with the warnings beside Start Run; starting is the acknowledgement.
  const warnings = [...(pre.cautions ?? []), ...checklist(pre, probe).filter((r) => r.tone === 'bad').map((r) => `${r.label}: ${r.status}`)];
  return { ...none, state: warnings.length ? 'ready_with_warning' : 'ready', warnings };
}

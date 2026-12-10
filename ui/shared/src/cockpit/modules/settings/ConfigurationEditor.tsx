import { useCallback, useEffect, useMemo, useState } from 'react';
import { Badge, Panel, toAvailability, useAsync, useCapabilities, useExecution, useProvider, useWorkspacePath } from '../../core';
import type { ConfigurationDocument, ModelsList, ConfigurationUpdate } from '../../../model/kup';
import type { UIProvider } from '../../core';

type ConfigPort = NonNullable<UIProvider['config']>;
type UpdateConfigurationResult = Awaited<ReturnType<ConfigPort['updateConfiguration']>>;
type QualificationState = Awaited<ReturnType<NonNullable<ConfigPort['qualificationState']>>>;

type Binding = ConfigurationDocument['bindings'][number];
type Edits = Record<string, unknown>;
type Tone = 'ok' | 'warn' | 'bad' | 'info' | 'neutral';
const STATUS_TONE: Record<string, Tone> = { QUALIFIED: 'ok', MISSING: 'warn', STALE: 'warn', NOT_QUALIFIED: 'bad', RUNTIME_NOT_EXACT: 'bad' };
const ROLE_WORDS: Record<string, string> = { primary: 'Primary model (Developer and every role without its own model)', fallback: 'Fallback model' };

/** A refusal or failure in Kriya's own words, with its code. */
function Refusal({ result }: { result: { code: string | null; message: string | null } }) {
  return <div className="ck-state" role="alert"><strong>Not saved.</strong> {result.message} <span className="muted small">({result.code})</span></div>;
}

function numberOrNull(text: string): number | null {
  if (text.trim() === '') return null;
  const n = Number(text);
  return Number.isFinite(n) ? n : null;
}

/**
 * DESKTOP-CONFIG-001: edit THIS folder's kriya.yaml through Kriya. Every value shown is Kriya's (`configuration.document`, `models.list`); every save is ONE typed request
 * to the host (`configuration.update` with the digest of the document shown): Kriya refuses a stale document, validates the result exactly as a run resolves it and writes
 * it. Nothing here approves the configuration (a protected change is approved on the Project page, through Kriya's approval) or decides qualification: Qualify runs Kriya's
 * own `kriya model qualify` after a native confirmation, and the status shown is always Kriya's answer read again.
 */
export function ConfigurationEditor() {
  const provider = useProvider();
  const caps = useCapabilities();
  const workspace = useWorkspacePath();
  const ex = useExecution();
  const port = provider.config;
  const supported = caps.has('op:configuration.document') && port !== null;
  const [nonce, setNonce] = useState(0);
  const doc = useAsync<ConfigurationDocument>(supported && workspace ? `config-doc:${workspace}:${nonce}` : null, async (signal) => toAvailability(await provider.configurationDocument(workspace!, signal)), { state: 'loading' });
  const models = useAsync<ModelsList>(supported && workspace ? `models:${workspace}:${nonce}` : null, async (signal) => toAvailability(await provider.modelsList(workspace!, signal)), { state: 'loading' });
  const [edits, setEdits] = useState<Edits>({});
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState<ConfigurationUpdate | null>(null);
  const [refusal, setRefusal] = useState<UpdateConfigurationResult | null>(null);
  const [advanced, setAdvanced] = useState<string | null>(null);
  const [qualify, setQualify] = useState<QualificationState | null>(null);
  const [qualifyNote, setQualifyNote] = useState<string | null>(null);
  const [skillsNote, setSkillsNote] = useState<string | null>(null);

  const reload = useCallback(() => { setEdits({}); setNonce((n) => n + 1); ex.refreshPreflight(); }, [ex]);
  const data = doc.state === 'ready' ? doc.data : null;

  // The qualification process: read the host's state while it runs; once it ends, Kriya is asked again (the status is never the host's).
  useEffect(() => {
    if (!port?.qualificationState) return undefined;
    let live = true;
    const tick = async () => {
      const state = await port.qualificationState!();
      if (!live) return;
      setQualify((previous) => {
        if (previous?.phase === 'running' && state.phase === 'exited') setNonce((n) => n + 1);
        return state;
      });
    };
    void tick();
    const timer = setInterval(() => { void tick(); }, 2000);
    return () => { live = false; clearInterval(timer); };
  }, [port]);

  const statusOf = useMemo(() => {
    const map = new Map<string, { status: string; reasons: string[] }>();
    if (models.state === 'ready') for (const row of models.data.qualification.bindings) {
      const key = String(row.model ?? '');
      const prev = map.get(key);
      if (!prev || prev.status === 'QUALIFIED') map.set(key, { status: String(row.status ?? 'UNKNOWN'), reasons: row.reasons });
    }
    return map;
  }, [models]);

  if (!supported) return null;
  if (!workspace) return <Panel title="Configuration"><p className="muted">Open a project folder to edit its configuration.</p></Panel>;
  if (doc.state === 'loading') return <Panel title="Configuration"><p className="muted" role="status">Reading this folder&apos;s configuration…</p></Panel>;
  if (doc.state !== 'ready') return <Panel title="Configuration"><div className="ck-state" role="alert">{doc.state === 'error' ? `${doc.message} (${doc.code})` : 'Kriya did not answer.'} <button type="button" onClick={reload}>Try again</button></div></Panel>;
  const d = data!;
  const value = (path: string, fallback: unknown) => (path in edits ? edits[path] : fallback);
  const set = (path: string, v: unknown) => { setSaved(null); setRefusal(null); setEdits((e) => ({ ...e, [path]: v })); };
  const effect = (path: string) => d.fields.find((f) => f.path === path);
  const dirty = Object.keys(edits).length > 0;
  const installed = models.state === 'ready' ? models.data.installed.map((m) => m.name) : [];

  const save = async (request: { changes_json?: string; document?: string; validate_only?: boolean }) => {
    if (!d.digest) return;
    setSaving(true); setRefusal(null); setSaved(null);
    const result = await port!.updateConfiguration({ workspace, base_digest: d.digest, ...request });
    setSaving(false);
    if (!result.ok) { setRefusal(result); return; }
    const answer = result.data as ConfigurationUpdate;
    setSaved(answer);
    if (answer.outcome !== 'valid') { setAdvanced(null); reload(); }
  };
  const saveEdits = () => save({ changes_json: JSON.stringify(Object.entries(edits).map(([path, v]) => ({ path, value: v }))) });

  const startQualify = async (model: string) => {
    setQualifyNote(null);
    if (!port?.startQualification) return;
    const result = await port.startQualification({ workspace, model });
    if (result.outcome === 'declined') setQualifyNote('Nothing was started.');
    else if (!result.started) setQualifyNote(`${result.message} (${result.code})`);
    else if (port.qualificationState) setQualify(await port.qualificationState());
  };
  const running = qualify?.phase === 'running';

  const bindingRow = (b: Binding) => {
    const model = String(value(`${b.path}.model`, b.model));
    const status = statusOf.get(model);
    const savedModel = b.model;
    const ceilingEffect = effect(b.context_ceiling_path);
    return (
      <fieldset key={b.path} className="ck-config-binding" aria-label={ROLE_WORDS[b.role] ?? b.role} style={{ margin: '6px 0', padding: 8 }}>
        <legend>{ROLE_WORDS[b.role] ?? b.role} <span className="muted small mono">{b.path}</span></legend>
        <label>Model{' '}
          <select aria-label={`${b.path} model`} value={model} onChange={(e) => set(`${b.path}.model`, e.target.value)} disabled={!d.editable}>
            {[...new Set([b.model, ...installed])].map((name) => <option key={name} value={name}>{name}{installed.length && !installed.includes(name) ? ' (not installed)' : ''}</option>)}
          </select>
        </label>{' '}
        {status ? <Badge tone={STATUS_TONE[status.status] ?? 'neutral'}>{status.status}</Badge> : <span className="muted small">{model !== savedModel ? 'assessed after you save' : 'not assessed'}</span>}
        {status && status.status !== 'QUALIFIED' && status.reasons.length ? <div className="muted small">{status.reasons[0]}</div> : null}
        {status && status.status !== 'QUALIFIED' && model === savedModel && !dirty && port?.startQualification ? (
          <div><button type="button" disabled={running || ex.locked} onClick={() => { void startQualify(model); }}>Qualify {model}…</button> <span className="muted small">Runs Kriya&apos;s qualification against this model as configured here (asks you to confirm first).</span></div>
        ) : null}
        <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', marginTop: 4 }}>
          <label>Temperature <input aria-label={`${b.path} temperature`} type="number" step="0.05" min="0" max="2" style={{ width: 70 }} value={String(value(`${b.path}.temperature`, b.temperature))} onChange={(e) => set(`${b.path}.temperature`, numberOrNull(e.target.value))} disabled={!d.editable} /></label>
          <label>Max output tokens <input aria-label={`${b.path} max tokens`} type="number" min="1" style={{ width: 90 }} value={String(value(`${b.path}.max_tokens`, b.max_tokens ?? ''))} onChange={(e) => set(`${b.path}.max_tokens`, numberOrNull(e.target.value))} disabled={!d.editable} /></label>
          <label><input aria-label={`${b.path} thinking`} type="checkbox" checked={Boolean(value(`${b.path}.reasoning`, b.reasoning))} onChange={(e) => set(`${b.path}.reasoning`, e.target.checked)} disabled={!d.editable} /> Thinking (off sends think:false; on uses the model&apos;s default)</label>
          <label>Context window <input aria-label={`${b.path} context window`} type="number" min="1024" step="1024" style={{ width: 90 }} value={String(value(b.context_window_path, b.context_window ?? ''))} onChange={(e) => set(b.context_window_path, numberOrNull(e.target.value))} disabled={!d.editable} /> <span className="muted small mono">{b.context_window_path}</span></label>
          <label>Context ceiling <input aria-label={`${b.path} context ceiling`} type="number" min="1024" step="1024" style={{ width: 90 }} value={String(value(b.context_ceiling_path, b.context_ceiling ?? ''))} onChange={(e) => set(b.context_ceiling_path, numberOrNull(e.target.value))} disabled={!d.editable} /> {ceilingEffect?.approval === 'required' ? <Badge tone="warn">needs approval</Badge> : null}</label>
        </div>
        <div className="muted small">Server {b.endpoint} · runtime {b.inference_runtime ?? 'default'} · changing the model or its sampling/context settings needs qualification under production; the endpoint and ceilings are operator settings (approval).</div>
      </fieldset>
    );
  };

  const skills = d.skills;
  const disabled = (value('skills.disabled', skills?.disabled ?? []) as string[]);
  const toggleSkill = (id: string, enabled: boolean) => set('skills.disabled', enabled ? disabled.filter((x) => x !== id) : [...new Set([...disabled, id])]);

  return (
    <section aria-label="Edit configuration" data-testid="configuration-editor" style={{ display: 'grid', gap: 8 }}>
      <Panel title="Configuration file">
        <div>File: <span className="mono">{d.file ?? 'none'}</span>{d.digest ? <span className="muted small mono" title={d.digest}> · {d.digest.slice(7, 19)}</span> : null} {d.runtime_profile ? <Badge tone="info">{`runtime profile: ${d.runtime_profile}`}</Badge> : null}</div>
        {!d.editable ? <div className="ck-state" role="status">{d.not_editable_message}</div> : null}
        {d.load_error ? <div className="ck-state" role="alert"><strong>This configuration does not load.</strong> {d.load_error} <span className="muted small">Fix it below in the advanced editor.</span></div> : null}
        <div style={{ display: 'flex', gap: 8, marginTop: 6 }}>
          <button type="button" onClick={reload}>Reload</button>
          {d.file ? <button type="button" onClick={() => { void provider.openInEditor(d.file!); }}>Open in editor</button> : null}
          {d.editable ? <button type="button" onClick={() => setAdvanced(advanced === null ? d.document ?? '' : null)}>{advanced === null ? 'Advanced: edit the YAML' : 'Close the YAML editor'}</button> : null}
        </div>
        <p className="muted small">Saved through Kriya: it refuses a file that changed since it was shown, validates the result exactly as a run would, keeps comments and unknown settings, and keeps the previous version in {d.history_directory ?? 'its history'} (outside the project). Saving never approves anything.</p>
      </Panel>
      {advanced !== null ? (
        <Panel title="Advanced: kriya.yaml">
          <textarea aria-label="kriya.yaml" className="mono" spellCheck={false} style={{ width: '100%', minHeight: 320 }} value={advanced} onChange={(e) => { setSaved(null); setRefusal(null); setAdvanced(e.target.value); }} />
          <div style={{ display: 'flex', gap: 8 }}>
            <button type="button" disabled={saving} onClick={() => { void save({ document: advanced, validate_only: true }); }}>Validate</button>
            <button type="button" className="ck-primary" disabled={saving} onClick={() => { void save({ document: advanced }); }}>Save file</button>
          </div>
        </Panel>
      ) : null}
      {d.bindings.length ? (
        <Panel title="Models">
          {models.state === 'ready' && models.data.problem ? <div className="ck-state" role="status">Installed models could not be listed: {models.data.problem}</div> : null}
          {models.state === 'ready' && models.data.qualification.enforced ? <p className="muted small">This project uses the production runtime profile: a run is admitted only when every model binding is QUALIFIED for its exact runtime and settings.</p> : null}
          {d.bindings.map(bindingRow)}
          {qualify && qualify.phase !== 'idle' ? (
            <div className="ck-state" role="status" aria-label="Qualification" data-testid="qualification-progress">
              <strong>{qualify.phase === 'running' ? `Qualifying ${qualify.model}…` : `Qualification of ${qualify.model} ended (${qualify.cancelled ? 'cancelled' : qualify.exit_code === 0 ? 'exit 0' : `exit ${qualify.exit_code ?? qualify.signal ?? '?'}`})`}</strong>
              {qualify.phase === 'running' && port?.cancelQualification ? <> <button type="button" onClick={() => { void port.cancelQualification!(); }}>Cancel</button></> : null}
              <pre className="mono small" style={{ maxHeight: 220, overflow: 'auto', whiteSpace: 'pre-wrap' }}>{qualify.lines.slice(-40).join('\n')}</pre>
              {qualify.phase === 'exited' ? <div className="muted small">The status above is Kriya&apos;s, read again after the qualification ended.</div> : null}
            </div>
          ) : null}
          {qualifyNote ? <div className="muted small" role="status">{qualifyNote}</div> : null}
        </Panel>
      ) : null}
      {skills ? (
        <Panel title="Skills">
          {skills.error ? <div className="ck-state" role="alert">{skills.error}</div> : null}
          <label><input type="checkbox" aria-label="Load Kriya's built-in Skills" checked={Boolean(value('skills.load_global', skills.load_global))} onChange={(e) => set('skills.load_global', e.target.checked)} disabled={!d.editable} /> Load Kriya&apos;s built-in Skills</label>{' '}
          <label><input type="checkbox" aria-label="Load this project's Skills folder" checked={Boolean(value('skills.load_cwd', skills.load_cwd))} onChange={(e) => set('skills.load_cwd', e.target.checked)} disabled={!d.editable} /> Load this project&apos;s skills folder</label>
          <ul aria-label="Available Skills" style={{ margin: '6px 0' }}>
            {skills.available.map((s) => (
              <li key={s.id}><label><input type="checkbox" aria-label={`Skill ${s.id}`} checked={!disabled.includes(s.id)} onChange={(e) => toggleSkill(s.id, e.target.checked)} disabled={!d.editable} /> <span className="mono">{s.name}</span></label> <span className="muted small">{s.scope}{s.description ? ` · ${s.description}` : ''}</span></li>
            ))}
            {skills.available.length === 0 ? <li className="muted small">No Skills found.</li> : null}
          </ul>
          <p className="muted small">A disabled Skill is not loaded at all: a library it would have covered is reported as missing knowledge, never filled in.</p>
          {port?.openSkillsFolder ? <button type="button" onClick={() => { void port.openSkillsFolder!().then((r) => setSkillsNote(r.revealed ? null : r.reason)); }}>Open project Skills folder</button> : null}
          <span className="muted small mono"> {skills.project_folder}</span>
          {skillsNote ? <div className="muted small" role="status">{skillsNote}</div> : null}
        </Panel>
      ) : null}
      {d.editable && advanced === null ? (
        <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
          <button type="button" className="ck-primary" disabled={!dirty || saving} onClick={() => { void saveEdits(); }}>{saving ? 'Saving…' : 'Save configuration'}</button>
          <button type="button" disabled={!dirty || saving} onClick={() => setEdits({})}>Discard changes</button>
          {dirty ? <span className="muted small">{Object.keys(edits).length} unsaved change(s)</span> : null}
        </div>
      ) : null}
      {refusal ? <Refusal result={refusal} /> : null}
      {saved ? (
        <div className="ck-state" role="status" data-testid="configuration-saved">
          <strong>{saved.outcome === 'valid' ? 'The configuration is valid (not saved yet).' : saved.outcome === 'unchanged' ? 'Nothing changed.' : 'Configuration saved.'}</strong>
          {saved.approval_required ? <div>Operator-controlled settings changed ({saved.changed_protected_fields.join(', ') || 'see the approval'}): approve the configuration on the Project page before the next run.</div> : null}
          {saved.qualification && saved.qualification.enforced && !saved.qualification.all_qualified ? <div>Not every model is qualified for these settings yet; use Qualify above before starting a run.</div> : null}
          <div className="muted small">New runs use the saved settings; a run that already started keeps the configuration it started with.</div>
        </div>
      ) : null}
    </section>
  );
}

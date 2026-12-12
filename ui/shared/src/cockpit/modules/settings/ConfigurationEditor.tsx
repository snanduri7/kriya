import { useCallback, useState } from 'react';
import { Badge, Panel, PROJECT_PAGE, QualificationBadge, QualificationProgress, QualificationWhy, modelsNeedingQualification, statusByModel, toAvailability, useAsync, useCapabilities, useExecution, useModelQualification, useNavigate, useProvider, useWorkspacePath } from '../../core';
import type { ConfigurationDocument, ModelsList, ConfigurationUpdate } from '../../../model/kup';
import type { UIProvider } from '../../core';

type ConfigPort = NonNullable<UIProvider['config']>;
type UpdateConfigurationResult = Awaited<ReturnType<ConfigPort['updateConfiguration']>>;

type Binding = ConfigurationDocument['bindings'][number];
type Edits = Record<string, unknown>;
const ROLE_WORDS: Record<string, { title: string; help: string }> = {
  primary: { title: 'Primary model', help: 'Used by the Developer and every role without its own model' },
  fallback: { title: 'Fallback model', help: 'Used when the primary model cannot answer' },
};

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
 * The save bar is always on screen (sticky at the bottom of the page) and Qualify is never hidden: while there are unsaved edits it is shown disabled, saying why.
 */
export function ConfigurationEditor() {
  const provider = useProvider();
  const caps = useCapabilities();
  const workspace = useWorkspacePath();
  const ex = useExecution();
  const go = useNavigate();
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
  const [skillsNote, setSkillsNote] = useState<string | null>(null);

  const reload = useCallback(() => { setEdits({}); setNonce((n) => n + 1); ex.refreshPreflight(); }, [ex]);
  // Once a qualification ends, Kriya is asked again (the status is never the host's).
  const q = useModelQualification(useCallback(() => { setNonce((n) => n + 1); ex.refreshPreflight(); }, [ex]));
  const data = doc.state === 'ready' ? doc.data : null;
  const rows = models.state === 'ready' ? models.data.qualification.bindings : [];
  const statusOf = statusByModel(rows);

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
  const enforced = models.state === 'ready' && models.data.qualification.enforced;
  // MODEL-QUALIFICATION-ADVISORY-001: only a configuration that REQUIRES qualified models stops a run for an unqualified one; under advisory admission qualifying is optional (it adds measured limits).
  const required = enforced && models.state === 'ready' && models.data.qualification.mode === 'required';
  const needing = enforced ? modelsNeedingQualification(rows) : [];
  const blockedWhy = (model: string) => (models.state === 'ready' ? models.data.qualification.bindings.find((row) => row.model === model && row.admission === 'blocked')?.admission_reasons ?? null : null);
  // C-09: a model name has exactly one set of settings, so two cards may not name the same model (Kriya refuses the save; say it before Save, on the card).
  const chosenModel = (b: Binding) => String(value(`${b.path}.model`, b.model));
  const sameModelAs = (b: Binding): Binding | null => {
    const index = d.bindings.indexOf(b);
    return d.bindings.slice(0, index).find((other) => chosenModel(other).toLowerCase() === chosenModel(b).toLowerCase()) ?? null;
  };
  const duplicateModel = d.bindings.some((b) => sameModelAs(b) !== null);
  const canQualify = q.available && !dirty && !q.running && !ex.locked;
  const qualifyBlockedWhy = dirty ? 'Save your changes first' : q.running ? 'A qualification is running' : ex.locked ? 'Wait for the run to finish' : null;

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

  const bindingCard = (b: Binding) => {
    const model = String(value(`${b.path}.model`, b.model));
    const changed = model !== b.model;
    const status = changed ? undefined : statusOf.get(model);
    const ceilingEffect = effect(b.context_ceiling_path);
    const words = ROLE_WORDS[b.role] ?? { title: b.role, help: '' };
    const qualified = status?.status === 'QUALIFIED';
    const selectId = `ck-model-select-${b.path.replace(/[^A-Za-z0-9_-]/g, '-')}`;
    return (
      <fieldset key={b.path} className="ck-model-card" aria-label={words.title}>
        <legend title={b.path}>{words.title}</legend>
        <div className="ck-model-head">
          <span className="muted small">{words.help}</span>
          <span className="grow" />
          {status ? <QualificationBadge status={status.status} /> : <span className="muted small">{changed ? 'checked after you save' : 'not checked'}</span>}
          {enforced && !qualified && port?.startQualification ? (
            <button type="button" disabled={!canQualify || changed} title={changed ? 'Save your changes first' : qualifyBlockedWhy ?? undefined} onClick={() => { void q.start([model]); }}>{status?.status === 'NOT_QUALIFIED' ? `Qualify ${model} again…` : `Qualify ${model}…`}</button>
          ) : null}
        </div>
        {sameModelAs(b) ? <div className="ck-state" role="alert" data-testid="same-model-conflict"><strong>{words.title} is the same model as {(ROLE_WORDS[sameModelAs(b)!.role] ?? { title: sameModelAs(b)!.role }).title}.</strong> A model can have only one set of settings, and a fallback to the same model would only retry the model that just failed. Choose a different model.</div> : null}
        {!changed && blockedWhy(model) ? <div className="ck-state" role="alert"><strong>A run cannot use this model:</strong> {blockedWhy(model)!.join('; ')}</div> : null}
        {status && !qualified ? <QualificationWhy status={status.status} reasons={status.reasons} onChooseOther={d.editable ? () => {
          const select = document.getElementById(selectId);
          select?.scrollIntoView?.({ block: 'center', behavior: 'smooth' });
          select?.focus();
        } : undefined} /> : null}
        <label className="ck-field ck-field-wide">
          <span>Model</span>
          <select id={selectId} aria-label={`${b.path} model`} value={model} onChange={(e) => set(`${b.path}.model`, e.target.value)} disabled={!d.editable}>
            {[...new Set([b.model, ...installed])].map((name) => <option key={name} value={name}>{name}{installed.length && !installed.includes(name) ? ' (not installed)' : ''}</option>)}
          </select>
        </label>
        <div className="ck-field-grid">
          <label className="ck-field"><span>Temperature</span><input aria-label={`${b.path} temperature`} type="number" step="0.05" min="0" max="2" value={String(value(`${b.path}.temperature`, b.temperature))} onChange={(e) => set(`${b.path}.temperature`, numberOrNull(e.target.value))} disabled={!d.editable} /></label>
          <label className="ck-field"><span>Max output tokens</span><input aria-label={`${b.path} max tokens`} type="number" min="1" value={String(value(`${b.path}.max_tokens`, b.max_tokens ?? ''))} onChange={(e) => set(`${b.path}.max_tokens`, numberOrNull(e.target.value))} disabled={!d.editable} /></label>
          <label className="ck-field"><span title={b.context_window_path}>Context window</span><input aria-label={`${b.path} context window`} type="number" min="1024" step="1024" value={String(value(b.context_window_path, b.context_window ?? ''))} onChange={(e) => set(b.context_window_path, numberOrNull(e.target.value))} disabled={!d.editable} /></label>
          <label className="ck-field"><span>Context ceiling {ceilingEffect?.approval === 'required' ? <Badge tone="warn">needs approval</Badge> : null}</span><input aria-label={`${b.path} context ceiling`} type="number" min="1024" step="1024" value={String(value(b.context_ceiling_path, b.context_ceiling ?? ''))} onChange={(e) => set(b.context_ceiling_path, numberOrNull(e.target.value))} disabled={!d.editable} /></label>
        </div>
        <label className="ck-check"><input aria-label={`${b.path} thinking`} type="checkbox" checked={Boolean(value(`${b.path}.reasoning`, b.reasoning))} onChange={(e) => set(`${b.path}.reasoning`, e.target.checked)} disabled={!d.editable} /> Thinking <span className="muted small">(off sends think:false; on uses the model&apos;s default)</span></label>
        <div className="muted small ck-model-foot">Server {b.endpoint} · runtime {b.inference_runtime ?? 'default'}</div>
      </fieldset>
    );
  };

  const skills = d.skills;
  const disabled = (value('skills.disabled', skills?.disabled ?? []) as string[]);
  const toggleSkill = (id: string, enabled: boolean) => set('skills.disabled', enabled ? disabled.filter((x) => x !== id) : [...new Set([...disabled, id])]);
  const changeCount = Object.keys(edits).length;
  const qualificationPending = Boolean(saved?.qualification?.enforced && saved.qualification.mode === 'required' && !saved.qualification.all_qualified);

  return (
    <section aria-label="Edit configuration" data-testid="configuration-editor" className="ck-config">
      <Panel title="Project configuration">
        <div className="ck-config-file">
          <span className="mono small">{d.file ?? 'none'}</span>
          {d.runtime_profile ? <Badge tone="info">{`${d.runtime_profile} profile`}</Badge> : null}
          <span className="grow" />
          <button type="button" onClick={reload}>Reload</button>
          {d.file ? <button type="button" onClick={() => { void provider.openInEditor(d.file!); }}>Open in editor</button> : null}
          {d.editable ? <button type="button" onClick={() => setAdvanced(advanced === null ? d.document ?? '' : null)}>{advanced === null ? 'Edit YAML' : 'Close YAML editor'}</button> : null}
        </div>
        {!d.editable ? <div className="ck-state" role="status">{d.not_editable_message}</div> : null}
        {d.load_error ? <div className="ck-state" role="alert"><strong>This configuration does not load.</strong> {d.load_error} <span className="muted small">Fix it with Edit YAML.</span></div> : null}
        <p className="muted small" style={{ margin: '6px 0 0' }}>Kriya validates every save exactly as a run would, keeps your comments, refuses a file that changed since it was shown, and keeps the previous version outside the project. Saving never approves anything.</p>
      </Panel>
      {advanced !== null ? (
        <Panel title="kriya.yaml">
          <textarea aria-label="kriya.yaml" className="mono ck-yaml" spellCheck={false} value={advanced} onChange={(e) => { setSaved(null); setRefusal(null); setAdvanced(e.target.value); }} />
        </Panel>
      ) : null}
      {d.bindings.length && advanced === null ? (
        <Panel title="Models">
          {models.state === 'ready' && models.data.problem ? <div className="ck-state" role="status">Installed models could not be listed: {models.data.problem}</div> : null}
          {needing.length && port?.startQualification ? (
            <div className="ck-qualify-call" role="region" aria-label="Models to qualify">
              <div>
                <strong>{required ? (needing.length === 1 ? '1 model needs qualifying before a run can start' : `${needing.length} models need qualifying before a run can start`) : (needing.length === 1 ? '1 model is not fully qualified (a run can still start, with a caution)' : `${needing.length} models are not fully qualified (a run can still start, with a caution)`)}</strong>
                <div className="muted small">{needing.join(' · ')}</div>
              </div>
              <span className="grow" />
              {qualifyBlockedWhy && !q.running ? <span className="muted small">{qualifyBlockedWhy}</span> : null}
              <button type="button" className="ck-primary ck-cta" disabled={!canQualify} title={qualifyBlockedWhy ?? undefined} onClick={() => { void q.start(needing); }}>{needing.length === 1 ? 'Qualify model' : `Qualify all ${needing.length} models`}</button>
            </div>
          ) : null}
          <QualificationProgress q={q} />
          <div className="ck-model-grid">{d.bindings.map(bindingCard)}</div>
          {required ? <p className="muted small" style={{ margin: 0 }}>This project requires qualified models: a run starts only when every model is qualified for its exact settings. Changing a model or its settings means qualifying it again.</p>
            : enforced ? <p className="muted small" style={{ margin: 0 }}>A model that is not fully qualified can still run, with a caution before Start Run; Kriya refuses a model only when it is known not to work (not served, or a failed operation it needs). Qualifying a model records its measured limits for these exact settings.</p> : null}
        </Panel>
      ) : null}
      {skills && advanced === null ? (
        <Panel title="Skills">
          {skills.error ? <div className="ck-state" role="alert">{skills.error}</div> : null}
          <div className="ck-check-row">
            <label className="ck-check"><input type="checkbox" aria-label="Load Kriya's built-in Skills" checked={Boolean(value('skills.load_global', skills.load_global))} onChange={(e) => set('skills.load_global', e.target.checked)} disabled={!d.editable} /> Kriya&apos;s built-in Skills</label>
            <label className="ck-check"><input type="checkbox" aria-label="Load this project's Skills folder" checked={Boolean(value('skills.load_cwd', skills.load_cwd))} onChange={(e) => set('skills.load_cwd', e.target.checked)} disabled={!d.editable} /> This project&apos;s skills folder</label>
            <span className="grow" />
            {port?.openSkillsFolder ? <button type="button" title={skills.project_folder} onClick={() => { void port.openSkillsFolder!().then((r) => setSkillsNote(r.revealed ? null : r.reason)); }}>Open project Skills folder</button> : null}
          </div>
          <ul aria-label="Available Skills" className="ck-skill-list">
            {skills.available.map((s) => (
              <li key={s.id}><label className="ck-check"><input type="checkbox" aria-label={`Skill ${s.id}`} checked={!disabled.includes(s.id)} onChange={(e) => toggleSkill(s.id, e.target.checked)} disabled={!d.editable} /> <span className="mono">{s.name}</span></label> <span className="muted small">{s.scope}{s.description ? ` · ${s.description}` : ''}</span></li>
            ))}
            {skills.available.length === 0 ? <li className="muted small">No Skills found.</li> : null}
          </ul>
          <p className="muted small" style={{ margin: 0 }}>A disabled Skill is not loaded at all: a library it would have covered is reported as missing knowledge, never filled in.</p>
          {skillsNote ? <div className="muted small" role="status">{skillsNote}</div> : null}
        </Panel>
      ) : null}
      {d.review && advanced === null ? (
        <Panel title="Runs">
          <label className="ck-check"><input type="checkbox" aria-label="Confirm plan before implementation" checked={Boolean(value('autonomy.confirm_plan_before_implementation', d.review.confirm_plan_before_implementation ?? true))} onChange={(e) => set('autonomy.confirm_plan_before_implementation', e.target.checked)} disabled={!d.editable} /> Confirm plan before implementation</label>
          <p className="muted small" style={{ margin: 0 }}>Kriya shows its validated plan and waits for Approve, Request Changes or Cancel before writing any code. Turning this off is a change that needs your approval.</p>
          <div className="ck-field-grid">
            <label className="ck-field"><span>Time budget (minutes) {(effect('autonomy.generation_time_budget_seconds')?.approval === 'required') ? <Badge tone="warn">over 60 needs approval</Badge> : null}</span>
              <input aria-label="Time budget minutes" type="number" min="1" max="120" step="5"
                value={(() => { const seconds = value('autonomy.generation_time_budget_seconds', d.review.generation_time_budget_seconds ?? null); return typeof seconds === 'number' ? String(Math.round(seconds / 60)) : ''; })()}
                onChange={(e) => { const minutes = numberOrNull(e.target.value); set('autonomy.generation_time_budget_seconds', minutes === null ? null : Math.round(minutes * 60)); }} disabled={!d.editable} /></label>
            <label className="ck-field"><span>Self-correction turns {(effect('autonomy.self_correction_loop_max_turns')?.approval === 'required') ? <Badge tone="warn">needs approval</Badge> : null}</span>
              <input aria-label="Self-correction turns" type="number" min="1" max="20" step="1"
                value={String(value('autonomy.self_correction_loop_max_turns', d.review.self_correction_loop_max_turns ?? ''))}
                onChange={(e) => set('autonomy.self_correction_loop_max_turns', numberOrNull(e.target.value))} disabled={!d.editable} /></label>
          </div>
          <p className="muted small" style={{ margin: 0 }}>The time budget bounds one run&apos;s generation (up to 60 minutes saves as is; up to 120 needs your approval). Self-correction turns are how many times the Developer may fix its own build or test failure in one unit.</p>
        </Panel>
      ) : null}
      {d.editable ? (
        <div className={`ck-savebar${dirty || advanced !== null ? ' dirty' : ''}`} role="region" aria-label="Save configuration bar">
          <div className="ck-savebar-row">
            {advanced !== null ? <span><strong>Editing kriya.yaml</strong> <span className="muted small">Validate checks it without saving.</span></span>
              : dirty ? <span><span className="ck-dot" aria-hidden="true" /> <strong>{changeCount === 1 ? '1 unsaved change' : `${changeCount} unsaved changes`}</strong></span>
                : <span className="muted">No unsaved changes</span>}
            <span className="grow" />
            {advanced !== null ? (
              <>
                <button type="button" onClick={() => setAdvanced(null)}>Cancel</button>
                <button type="button" disabled={saving} onClick={() => { void save({ document: advanced, validate_only: true }); }}>Validate</button>
                <button type="button" className="ck-primary ck-cta" disabled={saving} onClick={() => { void save({ document: advanced }); }}>{saving ? 'Saving…' : 'Save file'}</button>
              </>
            ) : (
              <>
                <button type="button" disabled={!dirty || saving} onClick={() => setEdits({})}>Discard changes</button>
                {duplicateModel ? <span className="muted small">Choose different models first</span> : null}
                <button type="button" className="ck-primary ck-cta" disabled={!dirty || saving || duplicateModel} title={duplicateModel ? 'Two model cards name the same model' : undefined} onClick={() => { void saveEdits(); }}>{saving ? 'Saving…' : 'Save configuration'}</button>
              </>
            )}
          </div>
          {refusal ? <div className="ck-savebar-msg bad" role="alert"><strong>Not saved.</strong> {refusal.message} <span className="muted small">({refusal.code})</span>{refusal.code === 'CONFIGURATION_STALE' ? <> <button type="button" onClick={reload}>Reload</button></> : null}</div> : null}
          {saved ? (
            <div className="ck-savebar-msg" role="status" data-testid="configuration-saved">
              <strong>{saved.outcome === 'valid' ? '✓ The configuration is valid (not saved yet).' : saved.outcome === 'unchanged' ? 'Nothing changed.' : '✓ Configuration saved.'}</strong>{' '}
              {saved.approval_required ? <span>Operator-controlled settings changed ({saved.changed_protected_fields.join(', ') || 'see the approval'}): approve them before the next run. <button type="button" className="ck-link" onClick={() => go(PROJECT_PAGE)}>Review &amp; approve</button></span> : null}
              {qualificationPending ? <span>Next: qualify the models for these settings. {needing.length && canQualify ? <button type="button" className="ck-link" onClick={() => { void q.start(needing); }}>Qualify now</button> : null}</span> : null}
              {!saved.approval_required && !qualificationPending && saved.outcome === 'saved' ? <span className="muted small">New runs use these settings; a run already in progress keeps its own.</span> : null}
            </div>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}

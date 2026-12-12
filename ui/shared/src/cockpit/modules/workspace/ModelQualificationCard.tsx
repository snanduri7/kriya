import { useCallback, useState } from 'react';
import { Badge, QualificationBadge, QualificationProgress, QualificationWhy, SETTINGS_PAGE, modelsNeedingQualification, statusByModel, toAvailability, useAsync, useExecution, useModelQualification, useNavigate, useProvider, useWorkspacePath } from '../../core';
import type { ModelsList } from '../../../model/kup';

/** The blocker code Kriya's preflight raises while a model binding of the folder's configuration is not QUALIFIED. */
export const MODELS_BLOCKER = 'MODELS_NOT_QUALIFIED';

/**
 * ACTION REQUIRED (DESKTOP-CONFIG-001): Kriya will not run until every model the configuration can use is qualified for its exact settings. The card replaces the
 * generic blocker for that one code: it names each model once (Kriya's models.list), and Qualify runs Kriya's own qualification of all of them after ONE native
 * confirmation, right here. Kriya's full refusal stays available under Details. Whether a model is qualified is always Kriya's answer, read again when it ends.
 */
export function ModelQualificationCard({ message }: { message: string }) {
  const provider = useProvider();
  const workspace = useWorkspacePath();
  const ex = useExecution();
  const go = useNavigate();
  const [nonce, setNonce] = useState(0);
  const models = useAsync<ModelsList>(workspace ? `models-card:${workspace}:${nonce}` : null, async (signal) => toAvailability(await provider.modelsList(workspace!, signal)), { state: 'loading' });
  const q = useModelQualification(useCallback(() => { setNonce((n) => n + 1); ex.refreshPreflight(); }, [ex]));
  const rows = models.state === 'ready' ? models.data.qualification.bindings : [];
  const needing = modelsNeedingQualification(rows);
  const statusOf = statusByModel(rows);
  const canQualify = q.available && !q.running && !ex.locked && needing.length > 0;
  // A model that ran qualification and failed it: the card says why, and changing the model is the way forward (re-qualifying stays possible).
  const failed = needing.filter((m) => statusOf.get(m)?.status === 'NOT_QUALIFIED');
  const onlyFailed = needing.length > 0 && failed.length === needing.length;
  // MODEL-QUALIFICATION-ADVISORY-001: under advisory admission this card appears only for a model Kriya refuses as not working here (not served,
  // or a failed operation it needs) - say that, with Kriya's reasons, and point to choosing another model; qualifying cannot fix it.
  const required = models.state === 'ready' && models.data.qualification.mode === 'required';
  const incompatible = models.state === 'ready' && !required
    ? [...new Map(rows.filter((r) => r.admission === 'blocked' && r.model).map((r) => [r.model as string, r.admission_reasons ?? []])).entries()] : [];
  if (incompatible.length) {
    return (
      <section className="ck-state ck-action ck-models-card" aria-label="Model cannot run">
        <div className="ck-action-head"><span className="ck-action-flag">ACTION REQUIRED</span><strong>{incompatible.length > 1 ? `${incompatible.length} models cannot run here` : `${incompatible[0]?.[0] ?? 'The model'} cannot run here`}</strong></div>
        <ul>{incompatible.map(([m, why]) => <li key={m}><span className="mono">{m}</span> <span className="small">{why.join('; ')}</span></li>)}</ul>
        <div className="ck-runbar-head"><button type="button" className="ck-primary ck-cta" onClick={() => go(SETTINGS_PAGE)}>Choose another model in Settings</button></div>
        <details><summary className="muted small">Details</summary><div className="muted small" style={{ marginTop: 4 }}>{message} <span>({MODELS_BLOCKER})</span></div></details>
      </section>
    );
  }
  const title = onlyFailed
    ? (failed.length > 1 ? `${failed.length} models did not pass qualification` : `${failed[0]} did not pass qualification`)
    : needing.length > 1 ? `Qualify ${needing.length} models before the first run` : 'Qualify the model before the first run';
  return (
    <section className="ck-state ck-action ck-models-card" aria-label="Model qualification">
      <div className="ck-action-head"><span className="ck-action-flag">ACTION REQUIRED</span><strong>{title}</strong></div>
      {onlyFailed ? <p style={{ margin: '2px 0' }}>Kriya will not run a model that did not pass qualification. Choose another model in Settings, or qualify again if the reason below is about the model&apos;s answers.</p> : null}
      <p style={{ margin: '2px 0' }} hidden={onlyFailed}>This project runs only models Kriya has qualified for their exact settings on this computer. Qualifying sends Kriya&apos;s test cases to each model; it can take several minutes per model and changes nothing in the project.</p>
      {models.state === 'loading' ? <div className="muted small" role="status">Checking the models…</div> : null}
      {needing.length ? (
        <ul aria-label="Models to qualify">
          {needing.map((m) => (
            <li key={m}>
              <span className="mono">{m}</span> <QualificationBadge status={statusOf.get(m)?.status ?? 'MISSING'} />
              {statusOf.get(m)?.status === 'NOT_QUALIFIED' ? <QualificationWhy status="NOT_QUALIFIED" reasons={statusOf.get(m)?.reasons ?? []} /> : null}
            </li>
          ))}
        </ul>
      ) : null}
      <div className="ck-runbar-head">
        {q.available && needing.length ? <button type="button" className={onlyFailed ? undefined : 'ck-primary ck-cta'} disabled={!canQualify} onClick={() => { void q.start(needing); }}>{q.running ? 'Qualifying…' : onlyFailed ? (needing.length > 1 ? `Qualify ${needing.length} models again` : 'Qualify again') : needing.length > 1 ? `Qualify ${needing.length} models` : 'Qualify model'}</button> : null}
        <button type="button" className={onlyFailed ? 'ck-primary ck-cta' : 'ck-link'} onClick={() => go(SETTINGS_PAGE)}>{onlyFailed ? 'Choose another model in Settings' : 'Change models in Settings'}</button>
        <Badge tone="warn">Not qualified</Badge>
      </div>
      <QualificationProgress q={q} />
      <details><summary className="muted small">Details</summary><div className="muted small" style={{ marginTop: 4 }}>{message} <span>({MODELS_BLOCKER})</span></div></details>
    </section>
  );
}
